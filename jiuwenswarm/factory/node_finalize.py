"""Preliminary and final node contracts: the strict check between them.

The planner writes a preliminary node contract: the node's goal, ports, dependencies, the criteria
it must keep, a ceiling on limits and authority, and *slots* the scheduler fills at run time. Just
before the node runs, the scheduler agent proposes the final contract from what it knows then
(accepted upstream outputs, failures so far, the machine's state, which capsules fit). This module
is the control code that admits or refuses that proposal. It never writes a contract.

The rule is strict: a final contract may be more concrete or stricter than its preliminary
contract, never weaker.

* The proposal is validated first (``shape_problems``): it is one schema-valid node contract with
  unique ports and verifier entries and only finite numbers. A malformed proposal is refused
  before anything is compared.
* Values compare by JSON type (``same``): ``true`` is not ``1``, ``1`` is not ``1.0``, and object
  key order does not matter. Unless a rule below says otherwise a field stays exactly equal.
* Identity stays: node_id, kind, objective, predecessors, inputs and hands_to are unchanged
  (``inputs`` and ``predecessors`` as sequences).
* Sets: requirement ids, evidence obligations and criteria of an output only grow; the authority
  ceiling's effects only shrink. Every output, criterion (verbatim) and task checker stays.
* A verifier keeps its capability, seal and minimum declared stage, and a review is never switched off
  or made weaker (none < advisory < blocking). Each pinned verifier input stays exactly equal
  (opaque nested values and digests included), unless the preliminary contract declares a
  direction for it in ``bounds`` and the pinned value is a declared numeric quantity: a number, a
  [low, high] range, or ``{"value": <number or range>, "unit": "<unit>"}``. A bound may declare
  the unit (``{"direction": "lower", "unit": "ms"}``); the unit and the value's form never change.
  ``inside``: the range may only narrow; ``lower``: the value may only go down; ``higher``: only up.
  Endpoints are allowed. Hand-authored contracts use slots for new checker inputs. Native planner advice permits the scheduler to pin additional declared checker inputs.
* node_limits never exceed the preliminary values; limits may be added. Workspace access only narrows.
* Every slot is filled, within its declared range, and the final contract declares no slots. A
  criteria slot needs at least one criterion that is not already in the preliminary contract.
* ``ccs`` names the cataloged capsules the scheduler binds. Hand-authored
  ``work.eligible_ccs`` limits those choices. The native planner's binding shortlist is advisory.
  A revision retains prior output coverage and explicit tool floors and can replace a
  scheduler-selected tool with another tool on that output.

``diff`` is the readable change list (path, before, after) shown in briefs and boards. ``edits``
is the lossless record: ordered add/remove/replace operations with array positions, so
``apply_edits(prelim, edits(prelim, final))`` rebuilds the final contract exactly and
``apply_edits(final, invert_edits(...))`` rebuilds the preliminary one.

A preliminary contract that cannot be met as written is a matter for the planner (a new plan) or the
contract owner (a spec gap), never for the scheduler to relax.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
from functools import lru_cache

from .node_contract import (SCHEMA, V1_CONVERSION_REQUIRED, cc_problems,
                            checker_tools, retained_checks)

PRELIMINARY, FINAL = 'preliminary', 'final'
IDENTITY = ('node_id', 'kind', 'objective', 'predecessors', 'inputs', 'hands_to', 'branch')
DIRECTIONS = ('inside', 'lower', 'higher')
WORKSPACE_RANK = {'none': 0, 'read': 1, 'write': 2}
SLOT_KINDS = ('range', 'number', 'integer', 'text', 'ccs', 'criteria')
EDITS_FORMAT = 'factory.json-edits/1'
MAX_SHAPE_PROBLEMS = 20


def is_preliminary(contract_node):
    return isinstance(contract_node, dict) and contract_node.get('stage') == PRELIMINARY


def digest(value):
    """sha256 of canonical JSON."""
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                     ensure_ascii=False).encode('utf-8')).hexdigest()


# -- typed values --------------------------------------------------------------------------------------------

def canonical(value):
    """Canonical JSON text that keeps JSON types apart: true and 1, 1 and 1.0, [a, b] and [b, a] differ."""
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=True)


def same(a, b):
    """JSON-type-aware deep equality (object key order does not matter)."""
    return canonical(a) == canonical(b)


def non_finite(value, path=''):
    """Paths of NaN or infinite numbers inside a JSON value."""
    if isinstance(value, float):
        return [] if math.isfinite(value) else [path or '(value)']
    if isinstance(value, dict):
        return [p for key, item in value.items() for p in non_finite(item, f'{path}.{key}' if path else str(key))]
    if isinstance(value, list):
        return [p for index, item in enumerate(value) for p in non_finite(item, f'{path}[{index}]')]
    return []


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _range(value):
    return isinstance(value, list) and len(value) == 2 and all(map(_number, value)) and value[0] <= value[1]


def _bound(spec):
    """(direction, unit or None) of a bounds entry: "lower" or {"direction": "lower", "unit": "ms"}."""
    if isinstance(spec, str):
        return spec, None
    if isinstance(spec, dict):
        return spec.get('direction'), spec.get('unit')
    return None, None


def _quantity(value):
    """(magnitude, unit or None) of a declared numeric quantity, or None.

    A quantity is a finite number, a [low, high] range of them, or {"value": either, "unit": text}."""
    if isinstance(value, dict):
        if set(value) == {'value', 'unit'} and isinstance(value['unit'], str) and value['unit'] \
                and (_number(value['value']) or _range(value['value'])):
            return value['value'], value['unit']
        return None
    if _number(value) or _range(value):
        return value, None
    return None


def _by(items, key):
    return {item[key]: item for item in items or [] if isinstance(item, dict) and key in item}


# -- paths ---------------------------------------------------------------------------------------------------

def _input_verifier(node, output, key):
    """Resolve an output-addressed input on the declaration that owns its slot or bound."""
    capsules = [v for v in node['verifiers'] if v['output'] == output and v.get('verifier')]
    if not capsules:
        raise ValueError(f'no verifier for output {output} with input {key}')
    pinned = [v for v in capsules if key in v.get('inputs', {})]
    owners = pinned or capsules
    if len(owners) != 1:
        raise ValueError(f'ambiguous input {key} on output {output}: several capsule verifiers')
    return owners[0]['verifier']


def _checker_path(path):
    prefix, sep, key = path.partition('.inputs.')
    cc, tools, selector = prefix.removeprefix('ccs.').partition('.checker.tools.')
    output, dot, capability = selector.partition('.')
    if path.startswith('ccs.') and sep and tools and cc and dot and key and '.' not in key:
        return output, f'{cc}.{capability}', key
    return None


def resolve(node, path, *, declared_in=None):
    """Value at a slot/bound path, or a KeyError. Paths:

    ``ccs.<cc>.checker.tools.<output>.<capability>.inputs.<key>``, ``outputs.<output>.criteria``, ``node_limits.<key>``,
    ``ccs``, ``work.capability``.
    """
    parts = path.split('.')
    if path == 'ccs':
        return [c['cc'] for c in node['ccs']]
    if parsed := _checker_path(path):
        output, tool, key = parsed
        for name, row in checker_tools(node):
            if (name, row['tool']) == (output, tool):
                return row.get('inputs', {})[key]
        raise KeyError(path)
    if parts[0] == 'verifiers' and len(parts) == 4 and parts[2] == 'inputs':
        owner = _input_verifier(node if declared_in is None else declared_in, parts[1], parts[3])
        verifier = next((v for v in node['verifiers'] if v['output'] == parts[1] and v.get('verifier') == owner), None)
        if verifier is None or parts[3] not in (verifier.get('inputs') or {}):
            raise KeyError(path)
        return verifier['inputs'][parts[3]]
    if parts[0] == 'outputs' and len(parts) == 3 and parts[2] == 'criteria':
        output = _by(node.get('outputs'), 'name').get(parts[1])
        if output is None:
            raise KeyError(path)
        return output.get('criteria', [])
    if parts[0] in ('node_limits', 'work') and len(parts) == 2:
        block = node.get(parts[0]) or {}
        if parts[1] not in block:
            raise KeyError(path)
        return block[parts[1]]
    raise KeyError(path)


def path_problems(node, path):
    """Problems with a slot/bound path against a preliminary contract's structure."""
    parts = path.split('.')
    if parsed := _checker_path(path):
        output, tool, _ = parsed
        if 'ccs' in node and any((name, row['tool']) == (output, tool) for name, row in checker_tools(node)):
            return []
        return [f'{path}: no checker tool {tool} for {output}']
    if 'verifiers' in node and parts[0] == 'verifiers' and len(parts) == 4 and parts[2] == 'inputs':
        try:
            _input_verifier(node, parts[1], parts[3])
        except ValueError as exc:
            return [f'{path}: {exc}']
        return []
    if parts[0] == 'outputs' and len(parts) == 3 and parts[2] == 'criteria':
        return [] if parts[1] in _by(node.get('outputs'), 'name') else [f'{path}: no output {parts[1]}']
    if parts[0] == 'node_limits' and len(parts) == 2 and parts[1] in ('time_s', 'turns', 'build_attempts', 'gpu_launches', 'fix_turns'):
        return []
    if path in (('ccs' if 'ccs' in node else 'work.bound_ccs'), 'work.capability'):
        return []
    return [f'{path}: not a slot or bound path']


def preliminary_problems(node):
    """Structural problems of a preliminary contract's slots and bounds (beyond the schema)."""
    found = []
    ids = [s['id'] for s in node.get('slots', [])]
    if len(set(ids)) != len(ids):
        found.append(f'{node["node_id"]}/slots: slot ids must be unique')
    paths = [s['at'] for s in node.get('slots', [])]
    if len(set(paths)) != len(paths):
        found.append(f'{node["node_id"]}/slots: one slot per path')
    for slot in node.get('slots', []):
        found += [f'{node["node_id"]}/slots/{slot["id"]}: {p}' for p in path_problems(node, slot['at'])]
        within = slot.get('within')
        if within is not None and not _range(within):
            found.append(f'{node["node_id"]}/slots/{slot["id"]}: within must be [low, high]')
        cc_slot = 'ccs' if 'ccs' in node else 'work.bound_ccs'
        if slot['kind'] == 'ccs' and slot['at'] != cc_slot:
            found.append(f'{node["node_id"]}/slots/{slot["id"]}: a ccs slot fills {cc_slot}')
        if slot['kind'] == 'criteria' and not slot['at'].startswith('outputs.'):
            found.append(f'{node["node_id"]}/slots/{slot["id"]}: a criteria slot fills outputs.<output>.criteria')
    for path, spec in (node.get('bounds') or {}).items():
        where = f'{node["node_id"]}/bounds/{path}'
        problems = path_problems(node, path)
        found += [f'{node["node_id"]}/bounds: {p}' for p in problems]
        if not (_checker_path(path) if 'ccs' in node else path.startswith('verifiers.')):
            found.append(f'{where}: bounds direct pinned verifier inputs only')
            continue
        direction, unit = _bound(spec)
        if direction not in DIRECTIONS:
            found.append(f'{where}: direction must be one of {", ".join(DIRECTIONS)}')
            continue
        if problems:
            continue
        try:
            pinned = resolve(node, path)
        except KeyError:
            found.append(f'{where}: a bound tightens a pinned verifier input; none is pinned at this path')
            continue
        quantity = _quantity(pinned)
        if quantity is None:
            found.append(f'{where}: bounds apply only to a declared numeric quantity (a finite number, a [low, high] '
                         'range, or {"value", "unit"}); other pinned inputs stay exactly equal')
            continue
        magnitude, has_unit = quantity
        if unit is not None and unit != has_unit:
            found.append(f'{where}: the bound declares unit {unit!r}; the pinned value has {has_unit!r}')
        if direction == 'inside' and not _range(magnitude):
            found.append(f'{where}: an inside bound needs a pinned [low, high] range')
        if direction in ('lower', 'higher') and not _number(magnitude):
            found.append(f'{where}: a {direction} bound needs a pinned number')
    if node.get('stage') == FINAL and (node.get('slots') or node.get('bounds')):
        found.append(f'{node["node_id"]}: a final contract declares no slots or bounds')
    return found


# -- proposal shape ------------------------------------------------------------------------------------------

@lru_cache(maxsize=2)
def _validator(schema_path):
    import jsonschema
    schema = json.loads(schema_path.read_text(encoding='utf-8'))
    return jsonschema.Draft202012Validator(
        {'$schema': schema['$schema'], '$defs': schema['$defs'], '$ref': '#/$defs/node'})


def shape_problems(final):
    """Why a proposal is not one well-formed node contract; checked before any comparison."""
    if not isinstance(final, dict):
        return ['the final contract must be an object']
    if 'verifiers' in final:
        return [V1_CONVERSION_REQUIRED]
    errors = sorted(_validator(SCHEMA).iter_errors(final), key=lambda e: [str(p) for p in e.absolute_path])
    found = [(f'final {"/".join(map(str, e.absolute_path)) or "(contract)"}: {e.message}')[:300]
             for e in errors[:MAX_SHAPE_PROBLEMS]]
    found += [f'final {p}: numbers must be finite (no NaN or infinity)' for p in non_finite(final)[:MAX_SHAPE_PROBLEMS]]
    if not errors:
        found.extend(cc_problems(final))
    for field, key in (('outputs', 'name'), ('inputs', 'name')):
        items = final.get(field)
        if isinstance(items, list):
            names = [item.get(key) for item in items if isinstance(item, dict)]
            repeated = sorted({str(n) for n in names if names.count(n) > 1})
            if repeated:
                found.append(f'final {field}: each {key} appears once; repeated: ' + ', '.join(repeated))
    return found


# -- the check -----------------------------------------------------------------------------------------------

def _slot_value_problems(slot, value, prelim):
    kind, name, within = slot['kind'], slot['id'], slot.get('within')
    if kind == 'range':
        if not _range(value):
            return [f'slot {name}: needs a [low, high] range of finite numbers']
        if within and (value[0] < within[0] or value[1] > within[1]):
            return [f'slot {name}: {value} is outside the allowed {within}']
    elif kind in ('number', 'integer'):
        if not _number(value) or (kind == 'integer' and not isinstance(value, int)):
            return [f'slot {name}: needs {"an integer" if kind == "integer" else "a finite number"}']
        if within and not within[0] <= value <= within[1]:
            return [f'slot {name}: {value} is outside the allowed {within}']
    elif kind == 'text':
        if not isinstance(value, str) or not value.strip():
            return [f'slot {name}: needs nonempty text']
    elif kind == 'ccs':
        if not isinstance(value, list) or not value:
            return [f'slot {name}: needs at least one bound capsule']
    elif kind == 'criteria':
        try:
            before = resolve(prelim, slot['at'])
        except KeyError:
            before = []
        known = {canonical(c) for c in before}
        new = {canonical(c) for c in value if isinstance(c, str) and c.strip()} - known if isinstance(value, list) else set()
        if not new:
            return [f'slot {name}: add at least one new concrete criterion to {slot["at"]} (a repeat of a '
                    'preliminary criterion does not fill it)']
    return []


def _direction_problems(path, spec, before, after):
    direction, unit = _bound(spec)
    was, now = _quantity(before), _quantity(after)
    if was is None:  # not a declared numeric quantity: exact
        return [] if same(before, after) else [f'{path}: pinned input must stay {canonical(before)[:200]}']
    form = ('a [low, high] range' if _range(was[0]) else 'a number') + (f' in {was[1]}' if was[1] else '')
    if now is None or now[1] != was[1] or (unit is not None and now[1] != unit) or _range(now[0]) != _range(was[0]):
        return [f'{path}: must stay {form}; got {canonical(after)[:200]}']
    low, high = was[0], now[0]
    if direction == 'inside':
        if not (_range(low) and _range(high)):
            return [f'{path}: an inside bound needs [low, high] ranges']
        if high[0] < low[0] or high[1] > low[1]:
            return [f'{path}: {high} widens {low}; a range may only narrow']
    elif direction == 'lower':
        if not (_number(low) and _number(high)) or high > low:
            return [f'{path}: {high} is above {low}; it may only go down']
    elif direction == 'higher':
        if not (_number(low) and _number(high)) or high < low:
            return [f'{path}: {high} is below {low}; it may only go up']
    else:
        return [f'{path}: the bound has no known direction; the value stays {canonical(before)[:200]}'] \
            if not same(before, after) else []
    return []


def check_final(prelim, final, *, known_ccs=None, planner_advice=False, enforce_no_extra_review=False):
    """Every reason the proposed final contract may not replace the preliminary one; empty to admit."""
    if isinstance(prelim, dict) and 'verifiers' in prelim:
        return [V1_CONVERSION_REQUIRED]
    if not is_preliminary(prelim):
        return ['the node contract is not preliminary; it needs no finalization']
    found = shape_problems(final)
    if found:
        return found
    return _compare(prelim, final, known_ccs, planner_advice=planner_advice, enforce_no_extra_review=enforce_no_extra_review)


def check_revision(prelim, previous, final, *, known_ccs, planner_advice=False, enforce_no_extra_review=False):
    """Check prior commitments after the proposed final passed preliminary admission."""
    before = dict(previous, stage=PRELIMINARY)
    if 'bounds' in prelim:
        before['bounds'] = prelim['bounds']
    return _compare(before, final, known_ccs, planner_advice=planner_advice, revising=True, enforce_no_extra_review=enforce_no_extra_review)


def _texts(values):
    return {canonical(v) for v in values or []}


def _compare(prelim, final, known_ccs, *, planner_advice=False, revising=False, enforce_no_extra_review=False):
    found = []
    if final.get('stage') != FINAL:
        found.append('the final contract must say stage: final')
    if 'slots' in final or 'bounds' in final:
        found.append('a final contract declares no slots or bounds')
    for field in IDENTITY:
        if not same(final.get(field), prelim.get(field)):
            found.append(f'{field} must stay as the preliminary contract has it')
    for field, label in (('requirement_ids', 'requirement ids'), ('evidence_obligations', 'evidence obligations')):
        missing = _texts(prelim.get(field)) - _texts(final.get(field))
        if missing:
            found.append(f'{label} dropped: ' + ', '.join(sorted(json.loads(m) for m in missing)))
    slots = {s['at']: s for s in prelim.get('slots', [])}

    before_outputs, after_outputs = _by(prelim.get('outputs'), 'name'), _by(final.get('outputs'), 'name')
    for name, output in before_outputs.items():
        after = after_outputs.get(name)
        if after is None:
            found.append(f'output {name} dropped')
            continue
        if not same(after.get('kind'), output.get('kind')):
            found.append(f'output {name}: kind must stay {output.get("kind")}')
        if output.get('required', True) is not False and after.get('required', True) is False:
            found.append(f'output {name}: a required output stays required')
        if output.get('require_report') and not after.get('require_report'):
            found.append(f'output {name}: the passing lab report remains required')
        kept = _texts(after.get('criteria'))
        lost = [c for c in output.get('criteria', []) if canonical(c) not in kept]
        if lost:
            found.append(f'output {name}: criteria must be kept word for word; missing: ' + ' | '.join(lost))

    found.extend(retained_checks(prelim, final, prelim['node_id'], planner_advice=planner_advice, revising=revising, enforce_no_extra_review=enforce_no_extra_review))

    before_limits, after_limits = prelim.get('node_limits') or {}, final.get('node_limits') or {}
    for key, value in before_limits.items():
        if key not in after_limits:
            found.append(f'node_limits.{key}: dropped (a ceiling stays)')
        elif not _number(after_limits[key]) or after_limits[key] > value:
            found.append(f'node_limits.{key}: {after_limits[key]} exceeds the ceiling {value}')

    before_ceiling, after_ceiling = prelim.get('authority_ceiling') or {}, final.get('authority_ceiling') or {}
    if 'effects' in before_ceiling:
        if 'effects' not in after_ceiling:
            found.append('authority_ceiling.effects: must be stated')
        else:
            extra = set(after_ceiling['effects']) - set(before_ceiling['effects'])
            if extra:
                found.append('authority_ceiling.effects: adds ' + ', '.join(sorted(extra)))
    if 'workspace' in before_ceiling:
        after_ws = after_ceiling.get('workspace')
        if after_ws not in WORKSPACE_RANK or WORKSPACE_RANK[after_ws] > WORKSPACE_RANK[before_ceiling['workspace']]:
            found.append(f'authority_ceiling.workspace: may not be wider than {before_ceiling["workspace"]}')

    before_work, after_work = prelim.get('work') or {}, final.get('work') or {}
    if not revising and before_work.get('capability') and 'work.capability' not in slots \
            and not same(after_work.get('capability'), before_work['capability']):
        found.append(f'work.capability must stay {before_work["capability"]}')
    bound = [entry['cc'] for entry in final['ccs']]
    if not bound:
        found.append('ccs: the final contract binds at least one capsule')
    else:
        eligible = before_work.get('eligible_ccs')
        if eligible and not (planner_advice or revising):
            outside = [c for c in bound if c not in eligible]
            if outside:
                found.append('ccs outside work.eligible_ccs: ' + ', '.join(outside))
        if known_ccs is not None:
            unknown = [c for c in bound if c not in known_ccs]
            if unknown:
                found.append('ccs names unknown capsules: ' + ', '.join(unknown))
    if not revising and 'eligible_ccs' in after_work and (before_work.get('eligible_ccs') is None
                                         or _texts(after_work['eligible_ccs']) != _texts(before_work['eligible_ccs'])):
        found.append('work.eligible_ccs stays as the planner set it')

    for path, slot in slots.items():
        try:
            value = resolve(final, path, declared_in=prelim)
        except KeyError:
            found.append(f'slot {slot["id"]}: {path} is not filled')
            continue
        found += _slot_value_problems(slot, value, prelim)
    return found


# -- change records ------------------------------------------------------------------------------------------

def diff(before, after, path=''):
    """Readable flat list of changes between two JSON values: {path, before, after} (typed comparison).

    Lists of named objects are compared by name, so this view does not show reordering; ``edits`` is the
    lossless record."""
    if isinstance(before, dict) and isinstance(after, dict):
        changes = []
        for key in sorted(set(before) | set(after)):
            sub = f'{path}.{key}' if path else key
            if key not in before:
                changes.append(dict(path=sub, before=None, after=after[key]))
            elif key not in after:
                changes.append(dict(path=sub, before=before[key], after=None))
            else:
                changes += diff(before[key], after[key], sub)
        return changes
    if isinstance(before, list) and isinstance(after, list) and path.endswith('.checker.tools'):
        def by_output_and_tool(rows):
            return {f'{output}.{row["tool"].rpartition(".")[2]}':
                    {key: value for key, value in row.items() if key != 'outputs'}
                    for row in rows for output in row['outputs']}

        return diff(by_output_and_tool(before), by_output_and_tool(after), path)
    if isinstance(before, list) and isinstance(after, list) and before and after \
            and all(isinstance(x, dict) for x in before + after):
        key = next((k for k in ('cc', 'output', 'name', 'id') if all(k in x for x in before + after)), None)
        if key:
            return diff({x[key]: x for x in before}, {x[key]: x for x in after}, path)
    return [] if same(before, after) else [dict(path=path, before=before, after=after)]


def _list_identity(before, after):
    """How list items are matched: by a unique name field shared by every object, else by typed value."""
    items = before + after
    if items and all(isinstance(x, dict) and isinstance(x.get('tool'), str)
                     and isinstance(x.get('outputs'), list) and all(isinstance(o, str) for o in x['outputs'])
                     for x in items):
        def tool_identity(row):
            return canonical([row['tool'], sorted(row['outputs'])])

        if all(len({tool_identity(row) for row in side}) == len(side) for side in (before, after)):
            return tool_identity
    for key in ('cc', 'output', 'name', 'id'):
        if items and all(isinstance(x, dict) and isinstance(x.get(key), str) for x in items):
            if all(len({x[key] for x in side}) == len(side) for side in (before, after)):
                return lambda x, key=key: 'key:' + x[key]
    return lambda x: 'value:' + canonical(x)


def _list_edits(before, after, path):
    ident = _list_identity(before, after)
    a, b = [ident(x) for x in before], [ident(x) for x in after]
    n, m = len(a), len(b)
    common = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        for j in range(m - 1, -1, -1):
            common[i][j] = common[i + 1][j + 1] + 1 if a[i] == b[j] else max(common[i + 1][j], common[i][j + 1])
    steps, i, j = [], 0, 0
    while i < n or j < m:
        if i < n and j < m and a[i] == b[j]:
            steps.append(('keep', i, j))
            i, j = i + 1, j + 1
        elif i < n and (j == m or common[i + 1][j] >= common[i][j + 1]):
            steps.append(('remove', i, None))
            i += 1
        else:
            steps.append(('add', None, j))
            j += 1
    ops, position, k = [], 0, 0
    while k < len(steps):
        step, i, j = steps[k]
        if step == 'keep':
            ops += edits(before[i], after[j], [*path, position])
            position += 1
        elif step == 'remove' and k + 1 < len(steps) and steps[k + 1][0] == 'add':
            ops.append(dict(op='replace', path=[*path, position], before=before[i], value=after[steps[k + 1][2]]))
            position += 1
            k += 1
        elif step == 'remove':
            ops.append(dict(op='remove', path=[*path, position], before=before[i]))
        else:
            ops.append(dict(op='add', path=[*path, position], value=after[j]))
            position += 1
        k += 1
    return ops


def edits(before, after, path=None):
    """Lossless, ordered edit script from ``before`` to ``after``.

    Each operation is ``{op: add|remove|replace, path: [object key or array index, ...], before?, value?}``.
    Operations apply in order (an array index is the position at that moment, as in JSON Patch), so array
    order changes are recorded. Comparison is typed: ``true`` replacing ``1`` is a change."""
    path = list(path or [])
    if isinstance(before, dict) and isinstance(after, dict):
        ops = []
        for key in sorted(set(before) | set(after)):
            if key not in after:
                ops.append(dict(op='remove', path=[*path, key], before=before[key]))
            elif key not in before:
                ops.append(dict(op='add', path=[*path, key], value=after[key]))
            else:
                ops += edits(before[key], after[key], [*path, key])
        return ops
    if isinstance(before, list) and isinstance(after, list):
        return _list_edits(before, after, path)
    return [] if same(before, after) else [dict(op='replace', path=path, before=before, value=after)]


def _index(container, part):
    if isinstance(container, list):
        if not isinstance(part, int) or isinstance(part, bool):
            raise ValueError(f'array position {part!r} is not an integer')
        return part
    if isinstance(container, dict):
        if not isinstance(part, str):
            raise ValueError(f'object key {part!r} is not text')
        return part
    raise ValueError('edit path goes through a scalar')


def apply_edits(value, ops):
    """Apply an ``edits`` script; every remove and replace must find the value it recorded (else ValueError)."""
    result = copy.deepcopy(value)
    for op in ops:
        kind, path = op.get('op'), op.get('path')
        if kind not in ('add', 'remove', 'replace') or not isinstance(path, list):
            raise ValueError(f'not an edit: {op!r}'[:200])
        if not path:
            if kind != 'replace' or not same(result, op.get('before')):
                raise ValueError('a whole-value edit must replace the recorded value')
            result = copy.deepcopy(op['value'])
            continue
        parent = result
        for part in path[:-1]:
            parent = parent[_index(parent, part)]
        last = _index(parent, path[-1])
        if kind == 'add':
            if isinstance(parent, list):
                if not 0 <= last <= len(parent):
                    raise ValueError(f'add at {path}: position out of range')
                parent.insert(last, copy.deepcopy(op['value']))
            else:
                if last in parent:
                    raise ValueError(f'add at {path}: the key exists')
                parent[last] = copy.deepcopy(op['value'])
            continue
        if isinstance(parent, list) and not 0 <= last < len(parent) or isinstance(parent, dict) and last not in parent:
            raise ValueError(f'{kind} at {path}: nothing there')
        if not same(parent[last], op.get('before')):
            raise ValueError(f'{kind} at {path}: the recorded value differs')
        if kind == 'remove':
            del parent[last]
        else:
            parent[last] = copy.deepcopy(op['value'])
    return result


def invert_edits(ops):
    """The script that undoes ``ops`` (apply it to the result to get the original back)."""
    inverse = []
    for op in reversed(ops):
        if op['op'] == 'add':
            inverse.append(dict(op='remove', path=op['path'], before=op['value']))
        elif op['op'] == 'remove':
            inverse.append(dict(op='add', path=op['path'], value=op['before']))
        else:
            inverse.append(dict(op='replace', path=op['path'], before=op['value'], value=op['before']))
    return inverse


def draft_final(prelim):
    """A starting point for the scheduler: the preliminary contract as a final one with empty slots."""
    final = copy.deepcopy(prelim)
    final['stage'] = FINAL
    final.pop('slots', None)
    final.pop('bounds', None)
    return final


def deterministic_final(host, task, graph, node, prelim, known, *, contracts=None):
    """SC-05: Deterministically finalize a ready node with zero LLM turns when unambiguous.

    Returns a validated final node contract dict, or None to defer to the LLM scheduler
    (for example when non-CC dynamic slots, unfixed bounds, unresolved upstream inputs,
    or post-failure reopenings require model judgment).
    """
    if not isinstance(prelim, dict):
        return None
    if node.get('checks_after') or node.get('reopen'):
        return None
    if any(s.get('at') != 'ccs' for s in (prelim.get('slots') or [])):
        return None
    if prelim.get('bounds'):
        return None

    from . import cc_roster
    from .contract import load_for_task
    from .node_contract import dispatched_catalog
    from .scheduler import (
        _contracts,
        _resolve,
        capsule_roots,
        planner_binding_advice,
        proposal_problems,
        selected_catalog,
    )

    resolved_inputs = _resolve(host, task, prelim, graph.get('nodes', []), node)
    if any(isinstance(v, dict) and v.get('pending') for v in resolved_inputs.values()):
        return None

    selected = selected_catalog(host, task['task_id'], node['node_id'])
    node_known = dict(known)
    node_known.update({cc: dict(pin, purpose='Qualified capsule returned for this node') for cc, pin in selected.items()})

    final = draft_final(prelim)
    constraints = task.get('constraints') or {}
    exploratory = bool(
        constraints.get('lab_delivery') == 'custody'
        or constraints.get('exploratory_source_delivery')
        or constraints.get('actor_only_source_delivery')
    )
    if exploratory and (prelim.get('verifier') or {}).get('review') is not True:
        final['verifier'] = dict(final.get('verifier') or {}, review=False)

    if not final.get('ccs'):
        work = prelim.get('work') or {}
        candidates = []
        cap = work.get('capability')
        if isinstance(cap, str) and '.' in cap:
            cc_prefix = cap.rpartition('.')[0]
            if cc_prefix in node_known:
                candidates.append(cc_prefix)
        if not candidates:
            eligible = [c for c in (work.get('eligible_ccs') or []) if c in node_known]
            if len(eligible) == 1:
                candidates = eligible
            elif len(eligible) > 1:
                filtered = [c for c in eligible if cc_roster.is_default_allowed(c, profile='mimo_spark')]
                if len(filtered) == 1:
                    candidates = filtered
                elif node.get('kind') == 'inspect' and 'factory.engine_inspector' in filtered:
                    candidates = ['factory.engine_inspector']
        if not candidates:
            defaults = [c for c in cc_roster.default_ccs_for_kind(node.get('kind', '')) if c in node_known]
            if len(defaults) == 1:
                candidates = defaults
        if not candidates:
            return None
        outputs = [o['name'] for o in (final.get('outputs') or []) if o.get('required', True)] or [
            o['name'] for o in (final.get('outputs') or [])
        ]
        if not outputs:
            return None
        final['ccs'] = [dict(cc=cc_id, outputs=outputs, checker=dict(tools=[])) for cc_id in candidates]

    # Ensure every bound CC is present in known catalog.
    if any(entry.get('cc') not in node_known for entry in (final.get('ccs') or [])):
        return None

    doc = contracts if contracts is not None else _contracts(host, task)
    try:
        contract = load_for_task(task, task['contract_id']) if doc and task.get('contract_id') else None
        with dispatched_catalog(host, task['task_id'], capsule_roots(selected),
                                candidate=(prelim['node_id'], selected) if selected else None):
            if shape_problems(final):
                return None
            problems = proposal_problems(
                contract,
                doc,
                prelim,
                final,
                node_known,
                task,
                planner_advice=planner_binding_advice(host, task, prelim),
            )
    except Exception as exc:
        from . import telemetry
        telemetry.emit(
            host.home,
            'scheduler.auto_finalize_error',
            task['task_id'],
            node_id=node['node_id'],
            error=f'{type(exc).__name__}: {exc}',
        )
        return None
    if problems:
        return None
    return final

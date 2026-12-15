"""Node contracts: what each step of building an inference engine takes, produces and must pass.

A task contract (format 2) can carry its node contracts under
``extensions["factory.node-contracts"]`` (schema ``schemas/node-contract-2.schema.json``).
Field names follow the M1 Node Execution Contract where the meaning is the same.

Where node contracts sit in the pipeline::

    contract (with node contracts) -> planner (orders them into a task graph)
      -> factory: scheduler + CC sign-offs + one node verdict, node by node
      -> lab manager (the deliver node's lab request) -> lab agent

This module only reads and checks them. ``planner.py`` turns them into a task graph,
``scheduler.py`` says which can run, ``node_check.py`` verifies their outputs.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import json
from pathlib import Path
from functools import lru_cache

import yaml

EXTENSION = 'factory.node-contracts'
FORMAT = 'factory.node-contracts/2'
LEGACY_FORMAT = 'factory.node-contracts/1'
V1_CONVERSION_REQUIRED = (
    'node contract format 1 uses per-output verifiers; convert it with scripts/factory/convert_node_contracts.py'
)
# Capsule evidence ladder, weakest first.
STAGES = ('fixture', 'native CC execution', 'compile', 'runtime acceptance', 'hardware measurement')
SCHEMA = Path(__file__).with_name('schemas') / 'node-contract-2.schema.json'
# These ports have dedicated host checks. An evidence port can cite host records, but its
# generic link check alone cannot establish that its criteria were met.
HOST_VERIFIED_PORTS = ('source_bundle', 'image', 'lab_request', 'release')


def default_node_review(kind, outputs, obligations=()):
    return not (
        kind in ('build', 'deliver') and isinstance(outputs, list) and outputs
        and all(isinstance(out, dict) and out.get('kind') in HOST_VERIFIED_PORTS for out in outputs)
        and isinstance(obligations, (tuple, list)) and 'semantic_assessment' not in obligations
    )


def with_default_verifier(node):
    """Fill the host-only default in a validation view without changing the source contract."""
    if isinstance(node, dict) and node.get('verifier', {}) == {} and not default_node_review(
            node.get('kind'), node.get('outputs'), node.get('evidence_obligations') or ()):
        return dict(node, verifier=dict(review=False))
    return node


def node_review(node):
    return with_default_verifier(node).get('verifier', {}).get('review', True)


def verifier_stage_problem(verifier):
    stage = verifier.get('stage')
    if 'stage' in verifier and (stage not in STAGES or not verifier.get('verifier')):
        return f'a stage needs a verifier capability and is one of: {", ".join(STAGES)}'
    if verifier.get('verifier') and not stage:
        return f'a capsule verifier requires a stage ({verifier["verifier"]})'
    return None


@lru_cache(maxsize=256)
def _declaration(content):
    return yaml.safe_load(content)


def candidate_input_aliases(spec, defs):
    """Read optional synonymous candidate ports explicitly declared by a checker."""
    from jiuwenswarm.ccv2.ccv2 import port

    prefix = 'candidate_input_alias:'
    aliases = tuple(g.removeprefix(prefix) for g in spec.get('guarantees', ()) if g.startswith(prefix))
    takes = spec.get('takes', {})
    if any(key not in takes or not port(takes[key], defs)['optional'] for key in aliases):
        raise ValueError('candidate_input_alias must name an optional input port')
    if aliases and any(g.startswith('candidate_input:') for g in spec['guarantees']):
        raise ValueError('candidate_input_alias cannot be combined with candidate_input')
    return aliases


def candidate_input_problem(kind, entry, declaration):
    from jiuwenswarm.ccv2.ccv2 import port
    name = entry['verifier']
    capability = name.rpartition('.')[2]
    spec = declaration['capabilities'].get(capability)
    if spec is None:
        return f'{name} is not a verify capability declared by {declaration["id"]}'
    takes = spec.get('takes', {})
    if kind == 'diff' and {'checkout', 'diff_path'}.intersection(takes):
        return None
    if kind == 'evidence':
        defs = declaration.get('defs', {})
        pinned = entry.get('inputs') or {}
        aliases = candidate_input_aliases(spec, defs)
        if any(key not in pinned for key in aliases) or any(
            (entry.get('seal') or key not in pinned) and not port(value, defs)['optional']
            for key, value in takes.items()
        ):
            return None
    return f'{name} has no candidate-bound input for a {kind} output'


def duplicate_verifiers(entries, output_field):
    """A capsule can judge an output once, regardless of which capability it names."""
    seen, problems = set(), []
    for entry in entries:
        output = entry[output_field]
        verifier = entry.get('verifier')
        capsule = verifier.rpartition('.')[0] if verifier else None
        key = (output, capsule)
        if key in seen:
            problems.append(f'{output}: duplicate {capsule or "non-capsule"} verifier entry')
        seen.add(key)
    return problems


def checker_tools(node):
    """Yield each declared capsule checker tool and the output it judges."""
    for bound in node['ccs']:
        for row in bound['checker']['tools']:
            for output in row['outputs']:
                yield output, row


def require_checker_runner(host, release, capability):
    """Check whether the sealed release permits dispatch of this checker operation."""
    from jiuwenswarm.ccv2.ccv2 import CCError
    try:
        host.native_runner_for(release, capability)
    except (CCError, OSError) as exc:
        raise ValueError(f'Checker {capability} cannot run on pinned release {release}: {exc}') from exc


def checker_input_path(tool, output, key):
    cc, _, cap = tool.rpartition('.')
    return f'ccs.{cc}.checker.tools.{output}.{cap}.inputs.{key}'


def checker_seal_port(declaration, capability, requested=True):
    """Resolve a requested seal from the pinned capability's declared evidence port."""
    from jiuwenswarm.ccv2.ccv2 import port
    verdict_ports = {'done', 'verified', 'checks', 'stage_reached', 'not_done_because'}
    ports = []
    for name, value in declaration['capabilities'][capability]['gives'].items():
        if name in verdict_ports:
            continue
        spec = port(value, declaration.get('defs', {}))
        if spec['kind'] == 'json' and spec.get('schema', {}).get('type', 'object') == 'object':
            ports.append(name)
    if isinstance(requested, str):
        if requested in ports:
            return requested
        detail = f'declared evidence port is {ports[0]}' if len(ports) == 1 else f'declared evidence ports are {sorted(ports)}'
        raise ValueError(f'{declaration["id"]}.{capability}: cannot seal {requested}; {detail}')
    if len(ports) != 1:
        raise ValueError(f'{declaration["id"]}.{capability}: sealing needs one declared JSON evidence port, '
                         f'found {sorted(ports)}')
    return ports[0]


def retained_verifiers(previous, proposed, node_id, *, output_field='name'):
    """Preserve every admitted entry and its stage floor across a revision."""
    indexed = {(v[output_field], v.get('verifier')): v for v in proposed}
    problems = []
    for entry in previous:
        name, verifier = entry[output_field], entry.get('verifier')
        after = indexed.get((name, verifier))
        label = f'{name} ({verifier or "non-capsule"})'
        if after is None:
            problems.append(f'{node_id}/verifiers/{label}: revision removed the verifier entry')
        elif entry.get('stage') and (not after.get('stage') or
                STAGES.index(after['stage']) < STAGES.index(entry['stage'])):
            problems.append(f'{node_id}/verifiers/{name}: a capsule verifier requires a stage at least '
                            f'{entry["stage"]} to retain its admitted requirement ({verifier})')
    return problems


def retained_checks(previous, proposed, node_id, *, planner_advice=False, revising=False, enforce_no_extra_review=False):
    """Keep task checks and the evidence coverage of a previous scheduler final."""
    from .node_finalize import _direction_problems, same
    if ('ccs' in previous) != ('ccs' in proposed):
        return [f'{node_id}: revision changed the node check format']
    if 'ccs' not in previous:
        if 'verifiers' in previous:
            return retained_verifiers(previous['verifiers'], proposed['verifiers'], node_id, output_field='output')
        from .node_check import outputs_of
        return retained_verifiers(outputs_of(previous), outputs_of(proposed) if proposed else [], node_id)
    after = {entry['cc']: entry for entry in proposed['ccs']}
    problems = []
    assigned = {output for entry in proposed['ccs'] for output in entry['outputs']}
    for entry in previous['ccs']:
        cc = entry['cc']
        if revising or (planner_advice and not entry['checker']['tools']):
            missing = set(entry['outputs']) - assigned
            if missing:
                problems.append(f'{node_id}/{cc}: revision removed checked outputs without a replacement binding: '
                                + ', '.join(sorted(missing)))
            continue
        if cc not in after:
            problems.append(f'{node_id}: revision removed bound CC {cc}')
            continue
        if set(entry['outputs']) - set(after[cc]['outputs']):
            problems.append(f'{node_id}/{cc}: revision removed checked outputs')
    old_tools = {(output, row['tool']): row for output, row in checker_tools(previous)}
    new_tools = {(output, row['tool']): row for output, row in checker_tools(proposed)}
    replacements = {}
    if revising:
        for output, tool in new_tools.keys() - old_tools.keys():
            replacements[output] = replacements.get(output, 0) + 1
    bounds = previous.get('bounds', {})
    slots = {slot['at'] for slot in previous.get('slots', [])}
    for (output, tool), old in old_tools.items():
        where = f'{node_id}/{output}/{tool}'
        new = new_tools.get((output, tool))
        if new is None:
            # A scheduler-selected tool with no explicit floor can be exchanged for
            # another tool covering that output. The preliminary comparison independently
            # retains every task tool, including those without stage, seal or input pins.
            if revising and replacements.get(output) and not (old.get('stage') or old.get('seal') or old.get('inputs')):
                replacements[output] -= 1
                continue
            problems.append(f'{where}: revision removed checker tool for this output')
            continue
        old_seal, new_seal = old.get('seal'), new.get('seal')
        if old_seal and (not new_seal or isinstance(old_seal, str) and new_seal != old_seal):
            problems.append(f'{where}: revision must retain the checker seal')
        if 'stage' in old and ('stage' not in new or STAGES.index(new['stage']) < STAGES.index(old['stage'])):
            problems.append(f'{where}: checker stage must remain at least {old["stage"]}')
        old_inputs, new_inputs = old.get('inputs', {}), new.get('inputs', {})
        for key, value in old_inputs.items():
            path = checker_input_path(tool, output, key)
            if key not in new_inputs:
                problems.append(f'{path}: pinned input dropped')
            elif path in bounds:
                problems.extend(_direction_problems(path, bounds[path], value, new_inputs[key]))
            elif not same(value, new_inputs[key]):
                problems.append(f'{path}: pinned input must stay unchanged')
        if previous.get('stage') == 'preliminary' and not planner_advice:
            for key in sorted(new_inputs.keys() - old_inputs.keys()):
                path = checker_input_path(tool, output, key)
                if path not in slots:
                    problems.append(f'{path}: new checker inputs come only through a slot')
    previous_review, proposed_review = node_review(previous), node_review(proposed)
    if previous_review and not proposed_review:
        problems.append(f'{node_id}: the node verifier review must stay on')
    if enforce_no_extra_review and not previous_review:
        if proposed_review:
            problems.append(f'{node_id}: host-verified exploratory/custody node must keep verifier.review false')
        if not any(s.get('at') == 'ccs' for s in (previous.get('slots') or [])):
            prev_ccs = {entry['cc'] for entry in previous.get('ccs', [])}
            extra_ccs = sorted({entry['cc'] for entry in proposed.get('ccs', [])} - prev_ccs)
            if extra_ccs:
                problems.append(f'{node_id}: host-verified exploratory/custody node cannot add extra CCs {extra_ccs}')
    return problems


_catalog = ContextVar('node_contract_catalog', default=None)


@contextmanager
def dispatched_catalog(host, task_id, roots=None, *, candidate=None):
    """Resolve each dispatched node against its sealed releases during a host operation."""
    from .final_binding import BINDING_KIND
    from jiuwenswarm.ccv2.ccv2 import Host
    from .scheduler import FINAL_KIND
    from .scheduler_actions import CC_RESOLVED_KIND
    outer = _catalog.get()
    if not candidate and outer and outer[:2] == (host.home, task_id):
        yield
        return
    from .profile_gaps import task_releases
    offered = task_releases(host, task_id)
    pins, selected = {}, {}
    for kind, raw in host._db.execute(
            'SELECT kind, "values" FROM observations WHERE task_id=? AND (kind=? OR '
            '(kind IN (?,?) AND host_run != ?)) ORDER BY rowid',
            (task_id, FINAL_KIND, BINDING_KIND, CC_RESOLVED_KIND, '{}')):
        record = json.loads(raw)
        if kind == BINDING_KIND:
            pins[record['node_contract']] = record['releases']
        elif kind == CC_RESOLVED_KIND and 'selected' in record:
            release = record['selected']
            selected.setdefault(record['node_id'], {})[release['cc']] = release
        elif kind == FINAL_KIND:
            # Newly admitted finals can be checked by the graph before their first dispatch.
            for cc, release in (offered | selected.get(record['node_id'], {})).items():
                if record.get('cc_releases', {}).get(cc) == release['release']:
                    pins.setdefault(record['node_contract'], {})[cc] = release
    if candidate:
        name, replacements = candidate
        pins.setdefault(name, {}).update(replacements)
    token = _catalog.set((host.home, task_id, Host(host.home / 'ccstore') if pins else None, pins, roots))
    try:
        yield
    finally:
        _catalog.reset(token)


def cc_problems(node, roots=None):
    from .cc_roles import release_kit
    from .node_check import capsule_folder
    from jiuwenswarm.ccv2.roles import read_audience_roles
    outputs = {o['name']: o for o in node['outputs']}
    found, seen = [], set()
    for entry in node['ccs']:
        cc, checker = entry['cc'], entry['checker']
        if cc in seen:
            found.append(f'duplicate bound CC {cc}')
        seen.add(cc)
        for name in set(entry['outputs']) - outputs.keys():
            found.append(f'{cc}: no output {name}')
        try:
            catalog = _catalog.get()
            pin = catalog[3].get(node['node_id'], {}).get(cc) if catalog else None
            # The fallback below supplies declarations across nodes, not an execution pin for this node.
            node_pin = pin
            if catalog and pin is None:
                releases = {parts[cc]['release'] for parts in catalog[3].values() if cc in parts}
                if len(releases) == 1:
                    pin = {'release': releases.pop()}
            if pin:
                try:
                    decl, folder = catalog[2].release(pin['release'])
                except (ValueError, OSError) as exc:
                    raise ValueError(f'Cannot read pinned release {pin["release"]}: {exc}') from exc
                if decl['id'] != cc:
                    raise ValueError(f'Pinned release {pin["release"]} belongs to {decl["id"]}')
            else:
                folder = capsule_folder(cc, roots if roots is not None or not catalog else catalog[4])
                decl = _declaration((folder / 'cc.yaml').read_bytes())
            review_on = node_review(node)
            if checker['tools'] or review_on:
                release_kit(decl, folder, 'checker', require_rules=review_on)
            roles = read_audience_roles(decl, folder)
            used = set()
            bound_outputs = set(entry['outputs'])
            for row in checker['tools']:
                tool = row['tool']
                owner, _, name = tool.rpartition('.')
                if owner != cc or roles['capabilities'].get(name, {}).get('for') != 'checker':
                    found.append(f'{tool} must be a checker-only capability of {cc}')
                    continue
                if node_pin:
                    require_checker_runner(catalog[2], node_pin['release'], name)
                takes = decl['capabilities'][name].get('takes', {})
                pinned = row.get('inputs', {}).keys()
                if pinned & {'checkout', 'diff_path'}:
                    found.append(f'{tool}: checkout and diff_path are set by the host')
                unknown = pinned - takes.keys()
                if unknown:
                    found.append(f'{tool}: unknown pinned checker inputs {sorted(unknown)}')
                if pinned:
                    from jsonschema import Draft202012Validator
                    from jiuwenswarm.ccv2.ccv2 import port
                    for key in sorted(pinned & takes.keys()):
                        value = row['inputs'][key]
                        spec = port(takes[key], decl.get('defs', {}))
                        if spec['kind'] == 'text' and not isinstance(value, str):
                            found.append(f'{tool}.{key}: expected text')
                        if 'schema' in spec:
                            error = next(Draft202012Validator(spec['schema']).iter_errors(value), None)
                            if error:
                                found.append(f'{tool}.{key}: {error.message}')
                for output in row['outputs']:
                    if output not in bound_outputs:
                        found.append(f'{tool}: {output} is not a bound output of {cc}')
                        continue
                    if (tool, output) in used:
                        found.append(f'{tool}: duplicate checker tool for {output}')
                    used.add((tool, output))
                    if output not in outputs:
                        continue
                    kind = outputs[output]['kind']
                    if row.get('seal') and kind != 'evidence':
                        found.append(f'{tool}: sealing requires an evidence output')
                    problem = candidate_input_problem(kind, dict(row, verifier=tool), decl)
                    if problem:
                        found.append(problem)
                if row.get('seal') and all(outputs.get(o, {}).get('kind') == 'evidence' for o in row['outputs']):
                    checker_seal_port(decl, name, row['seal'])
        except (OSError, ValueError, yaml.YAMLError) as exc:
            found.append(f'{cc}: {exc}')
    return found


@lru_cache(maxsize=1)
def _validator():
    import jsonschema
    return jsonschema.Draft202012Validator(json.loads(SCHEMA.read_text(encoding='utf-8')))


def _schema_problems(document):
    if isinstance(document, dict) and isinstance(document.get('nodes'), list):
        document = dict(document, nodes=[with_default_verifier(node) for node in document['nodes']])
    return [f"{'/'.join(map(str, e.absolute_path)) or '(document)'}: {e.message}"
            for e in sorted(_validator().iter_errors(document), key=lambda e: list(e.absolute_path))]


def order(nodes):
    """Kahn order (ties by declaration order); raises on a cycle or a missing predecessor."""
    by_id = {n['node_id']: n for n in nodes}
    pending = {n['node_id']: set(n.get('predecessors', [])) for n in nodes}
    for key, deps in pending.items():
        missing = deps - set(by_id)
        if missing:
            raise ValueError(f'{key}: unknown predecessors {sorted(missing)}')
    done, result = set(), []
    while pending:
        ready = [n['node_id'] for n in nodes if n['node_id'] in pending and pending[n['node_id']] <= done]
        if not ready:
            raise ValueError('node contracts form a cycle: ' + ', '.join(sorted(pending)))
        for key in ready:
            result.append(key)
            done.add(key)
            del pending[key]
    return result


def uses_v1(document):
    if not isinstance(document, dict):
        return False
    nodes = document.get('nodes')
    return document.get('format') == LEGACY_FORMAT or (
        isinstance(nodes, list) and any(isinstance(node, dict) and 'verifiers' in node for node in nodes))


def problems(document, contract=None, *, roots=None):
    """Schema and graph problems of a node-contracts document; empty when valid."""
    if uses_v1(document):
        return [V1_CONVERSION_REQUIRED]
    found = _schema_problems(document)
    if found:
        return found
    nodes = document['nodes']
    ids = [n['node_id'] for n in nodes]
    if len(set(ids)) != len(ids):
        return ['nodes: node_id values must be unique']
    by_id = {n['node_id']: n for n in nodes}
    try:
        order(nodes)
    except ValueError as exc:
        found.append(str(exc))
    ws_ext = ((contract or {}).get('extensions') or {}).get('factory.workspace-resources')
    ws_resource_ids = {
        str(r['id'])
        for r in ((ws_ext.get('resources') if isinstance(ws_ext, dict) else []) or [])
        if isinstance(r, dict) and r.get('id')
    }
    contract_inputs = set((contract or {}).get('inputs') or {}) | ws_resource_ids
    known_requirements = set()
    if contract:
        from .contract_v2 import arm_ids, check_ids, metric_ids
        known_requirements = set(arm_ids(contract)) | set(check_ids(contract)) | set(metric_ids(contract))
    from .node_finalize import preliminary_problems
    for node in nodes:
        found += preliminary_problems(node)
        key = node['node_id']
        outputs = [o['name'] for o in node['outputs']]
        if len(set(outputs)) != len(outputs):
            found.append(f'{key}: output names must be unique')
        names = [i['name'] for i in node.get('inputs', [])]
        if len(set(names)) != len(names):
            found.append(f'{key}: input names must be unique')
        for item in node.get('inputs', []):
            source = item['from']
            if source.startswith('contract:'):
                if contract is not None and source[9:] not in contract_inputs:
                    found.append(f'{key}/inputs/{item["name"]}: the contract has no input {source[9:]}')
            elif not source.startswith('task:'):
                producer, _, port = source.partition('.')
                if producer not in by_id or port not in {o['name'] for o in by_id[producer]['outputs']}:
                    found.append(f'{key}/inputs/{item["name"]}: no node output {source}')
                elif producer not in node.get('predecessors', []):
                    found.append(f'{key}/inputs/{item["name"]}: {producer} must be a predecessor')
        if not node['ccs'] and not (node.get('stage') == 'preliminary'
                                  and any(slot['kind'] == 'ccs' and slot['at'] == 'ccs'
                                          for slot in node.get('slots', []))):
            found.append(f'{key}/ccs: bind a capsule or declare a preliminary capsule binding slot')
        found.extend(f'{key}: {problem}' for problem in cc_problems(node, roots))
        if known_requirements:
            for requirement in set(node.get('requirement_ids', [])) - known_requirements:
                found.append(f'{key}/requirement_ids: the contract has no arm, check or metric {requirement}')
        target = node['hands_to']
        terminal = (document.get('staged_release') or {}).get('release_gate') == key and target == 'operator'
        if target != 'lab_manager' and not terminal and (
                target not in by_id or key not in by_id[target].get('predecessors', [])):
            found.append(f'{key}/hands_to: {target} must be a node that lists {key} as a predecessor')
    leaves = [n for n in nodes if not any(n['node_id'] in m.get('predecessors', []) for m in nodes)]
    delivers = [n for n in nodes if n['kind'] == 'deliver']
    staged = document.get('staged_release')
    if staged:
        found += _staged_problems(staged, by_id, leaves, delivers)
    elif not delivers or {n['node_id'] for n in leaves} != {n['node_id'] for n in delivers}:
        found.append('nodes: every leaf must be a deliver node and every deliver node must be a terminal leaf handing to lab_manager')
    if not staged and any(o['kind'] == 'release' for n in nodes for o in n['outputs']):
        found.append('nodes: a release output requires staged_release')
    for node in delivers:
        if node['hands_to'] != 'lab_manager':
            found.append(f'{node["node_id"]}/hands_to: the deliver node hands to lab_manager')
        if not any(o['kind'] == 'lab_request' and o.get('required', True) for o in node['outputs']):
            found.append(f'{node["node_id"]}/outputs: the deliver node produces a required lab_request')
    for node in nodes:
        if node['hands_to'] == 'lab_manager' and node['kind'] != 'deliver':
            found.append(f'{node["node_id"]}/hands_to: only the deliver node hands to lab_manager')
    return found


def _staged_problems(staged, by_id, leaves, delivers):
    factory_id, _, factory_port = staged['factory_stage'].partition('.')
    runtime_id, _, runtime_port = staged['runtime_stage'].partition('.')
    release_id = staged['release_gate']
    factory = by_id.get(factory_id, {})
    runtime = by_id.get(runtime_id, {})
    release = by_id.get(release_id, {})
    matching_delivers = [
        d for d in delivers
        if factory_id in d.get('predecessors', []) and d['node_id'] in runtime.get('predecessors', [])
    ]
    delivery = matching_delivers[0] if matching_delivers else (delivers[0] if len(delivers) == 1 else {})
    found = []
    for stage_id, stage_port, stage in ((factory_id, factory_port, factory), (runtime_id, runtime_port, runtime)):
        output = next((out for out in stage.get('outputs', []) if out['name'] == stage_port), {})
        tools = [row for name, row in checker_tools(stage) if name == stage_port] if stage else []
        source_only_factory = (
            stage_id == factory_id
            and output.get('kind') in ('source_bundle', 'diff')
            and output.get('required', True)
        )
        if source_only_factory:
            continue
        if len(tools) != 1:
            found.append(f'staged_release: {stage_id}.{stage_port} needs exactly one capsule checker tool')
            continue
        tool = tools[0]
        if output.get('kind') != 'evidence' or not output.get('required', True):
            found.append(f'staged_release: {stage_id}.{stage_port} needs a required evidence output checked by a capsule')
        if stage_id == factory_id and not tool.get('seal'):
            found.append('staged_release: the factory-stage checker tool must seal its output for delivery')
        if stage_id == runtime_id and tool.get('stage') != 'hardware measurement':
            found.append('staged_release: the runtime checker tool requires hardware measurement')
    if not delivery or factory_id not in delivery.get('predecessors', []) or runtime.get('kind') != 'measure' \
            or delivery.get('node_id') not in runtime.get('predecessors', []):
        found.append('staged_release: the factory stage must precede delivery and delivery must precede measurement')
    valid_leaves = bool(release) and release in leaves and all(n is release or n['kind'] == 'deliver' for n in leaves)
    if not valid_leaves or release.get('kind') != 'accept' or release.get('hands_to') != 'operator' \
            or runtime_id not in release.get('predecessors', []) \
            or not any(o['kind'] == 'release' and o.get('required', True) for o in release.get('outputs', [])):
        found.append('staged_release: the sole leaf must be an accept node with a required release output after measurement')
    return found


def from_contract(contract):
    """The node-contracts document a format-2 contract carries, or None."""
    extensions = (contract or {}).get('extensions')
    return extensions.get(EXTENSION) if isinstance(extensions, dict) else None


def for_task(task):
    """The node contracts of a task's contract (validated), or None when it has none."""
    from .contract import load_for_task
    contract = load_for_task(task, task['contract_id'])
    document = from_contract(contract)
    if document is None:
        return None
    if document.get('staged_release'):
        from .contract_v2 import file_sha256
        expected = (task.get('constraints') or {}).get('contract_sha256')
        if expected != file_sha256(contract.path):
            raise ValueError('Staged release requires the unchanged task-pinned contract')
    # Format-2 validation above already checked the entire document. Older container formats
    # do not run the format-2 validator, so validate their extension explicitly.
    if contract.get('schema') != 'factory.contract/2':
        found = problems(document, contract)
        if found:
            raise ValueError(f'Contract {task["contract_id"]} node contracts are invalid: ' + '; '.join(found[:8]))
    return document


def node(document, node_id):
    for item in (document or {}).get('nodes', []):
        if item['node_id'] == node_id:
            return item
    return None


def check_spec(node_contract):
    """Contract-owned evidence ports, part checks and node review for the task graph."""
    if 'ccs' in node_contract:
        return dict(outputs=node_contract['outputs'], ccs=node_contract['ccs'],
                    verifier=dict(review=node_review(node_contract)))
    kinds = {o['name']: o for o in node_contract['outputs']}
    outputs = []
    for verifier in node_contract['verifiers']:
        output = kinds[verifier['output']]
        entry = dict(name=output['name'], kind=output['kind'], required=output.get('required', True))
        for field in ('verifier', 'stage', 'inputs', 'seal'):
            if verifier.get(field):
                entry[field] = verifier[field]
        if verifier.get('review'):
            entry['review'] = verifier['review']  # true (blocking) or "advisory"
        if output.get('criteria'):
            entry['criteria'] = list(output['criteria'])
        outputs.append(entry)
    return dict(outputs=outputs)


def obligation_problems(node_contract, host_checked=()):
    """Must-keep criteria that no mandatory decision covers; empty when every one is covered.

    A required output's criteria are judged by a host check (source_bundle, image, lab_request, release, or an
    evidence output a host_check extension judges: name it in ``host_checked``), a capsule verifier or a
    blocking review. A generic evidence check only finds the cited records, and an advisory review decides
    nothing, so neither covers a criterion. ``semantic_assessment`` also needs an independent review (advisory
    or blocking) of every reviewable output with criteria. Used when a node closes (node_check) and usable at
    final admission.
    """
    key = node_contract.get('node_id', '?')
    obligations = set(node_contract.get('evidence_obligations') or [])
    found = []
    for output in node_contract.get('outputs', []):
        if not output.get('required', True) or not output.get('criteria'):
            continue
        if 'ccs' in node_contract:
            entries = [dict(verifier=row['tool']) for name, row in checker_tools(node_contract) if name == output['name']]
            entries.append(dict(review=node_review(node_contract)))
        else:
            entries = [v for v in node_contract['verifiers'] if v['output'] == output['name']]
        reviewable = output['kind'] in ('diff', 'evidence')
        host_verified = (output['name'] in host_checked) or (
            output['kind'] == 'diff' and 'semantic_assessment' not in obligations
        )
        if reviewable and not host_verified and not any(
                v.get('verifier') or v.get('review') is True for v in entries):
            found.append(f'{key}/outputs/{output["name"]}: its criteria have no mandatory decision (a capsule verifier, '
                         'a blocking review or a named host check; an advisory review decides nothing)')
        if 'semantic_assessment' in obligations and reviewable and not any(v.get('review') for v in entries):
            found.append(f'{key}/outputs/{output["name"]}: semantic_assessment needs an independent review')
    return found

"""Plan IR (``factory.plan-ir/1``): task step topology decoupled from raw CC selection.

In decoupled mode, steps declare task semantics (``id``, ``kind``, ``objective``,
``depends_on``, plus optional ``parts`` / ``needs`` / ``feature``), and the Planner's
CC Resolver selects matching CC Library capsules strictly from the task's ``intent.contract/2``
semantics. When any task capability lacks a realizable CC in the catalog, the IR may
instead declare ``missing_capabilities`` to trigger a CC Library build request.

Schema example (decoupled mode):
```json
{
  "format": "factory.plan-ir/1",
  "preflight": [{"part": "<scope part or unit>", "add": true, "why": "..."}],
  "merge": {"option": "M1|M2|M3", "why": "..."},
  "priority": [["<part_a>", "<part_b>"]],
  "steps": [
    {"id": "inspect_engine", "kind": "inspect", "objective": "...", "depends_on": []},
    {"id": "preflight_unit", "kind": "investigate", "parts": ["<part>"], "objective": "...", "depends_on": ["inspect_engine"]},
    {"id": "integrate_unit", "kind": "integrate", "parts": ["<part>"], "objective": "...", "depends_on": ["preflight_unit"]},
    {"id": "combine", "kind": "merge", "objective": "...", "depends_on": ["integrate_unit"]},
    {"id": "build_candidate", "kind": "build", "objective": "...", "depends_on": ["combine"]},
    {"id": "deliver", "kind": "deliver", "objective": "...", "depends_on": ["build_candidate"]}
  ]
}
```
Steps may include ``cc_hints``, a list of installed CC IDs the Scheduler
can consider. Hints do not resolve scope parts or create output obligations.
Explicit ``selected_capsules`` and ``steps[*].capsules`` remain supported for
deterministic benchmarks and replay compatibility.
"""
from __future__ import annotations

import copy
import re

from . import plan_catalog

FORMAT = 'factory.plan-ir/1'
FIELDS = {
    'format', 'steps', 'selected_capsules', 'unrealizable', 'missing_capabilities',
    'units', 'preflight', 'merge', 'priority', 'criteria', 'limits',
    # Optional admitted handoff / provenance projection fields (#133/#146/#160/#161)
    'contract', 'graph_id', 'delivery', 'delivery_mode', 'arms', 'comparison_policy',
    'stock_report_ref', 'shared_stock_policy', 'provenance', 'delivery_routes',
    'cc_bindings', 'producer', 'consumer',
}
LAB_OWNED_STEP_KINDS = frozenset({'measure', 'accept', 'report', 'decide'})
STEP_KINDS = {
    'inspect', 'investigate', 'integrate', 'merge', 'build', 'tune', 'deliver',
}
STEP_FIELDS = {
    'id', 'kind', 'objective', 'depends_on', 'capsules', 'cc_hints',
    'parts', 'needs', 'feature', 'branch', 'arm', 'pack', 'candidate_id',
    'limits', 'criteria', 'outputs', 'workspace',
}
ROUTE_TOKEN = re.compile(r'^[A-Za-z0-9][A-Za-z0-9+._-]{0,63}$')
OUTPUT_KINDS = {'diff', 'source_bundle', 'image', 'lab_request', 'evidence'}
SOURCE_WORKBENCH = 'factory.source_workbench'
SOURCE_WORKBENCH_CHECK = 'verify_change'
PURE_BUILD_ALLOWED_CCS = frozenset({
    'factory.builder',
    'factory.lab_manager',
    'factory.engine_inspector',
    'factory.source_workbench',
})
NO_CODE_CHANGE_ANALYSIS_KINDS = frozenset({'measure', 'accept', 'report', 'investigate', 'decide'})
_ANALYSIS_STOP_TOKENS = frozenset({
    'analysis', 'the', 'and', 'for', 'with', 'from', 'into', 'across', 'engine',
    'model', 'build', 'run', 'runs', 'target', 'spark', 'dgx', 'llama', 'cpp',
    'check', 'checks', 'verify', 'report', 'measure', 'arm', 'arms', 'pinned',
    'revision', 'candidate', 'profile',
})
ID = re.compile(r'^[a-z][a-z0-9_]{0,31}$')
UNIT_ID = re.compile(r'^[a-z][a-z0-9_]{0,19}$')
TEXT = 600
MAX_STEPS = 16


def _text(value):
    return isinstance(value, str) and value.strip() and len(value) <= TEXT


def _match_tokens(raw: str) -> set[str]:
    return {t for t in re.findall(r'[a-z0-9]+', (raw or '').lower()) if len(t) > 2}


def is_allowed_no_code_change_cc(
    capsule_id: str,
    capsule_entry: dict | None = None,
    *,
    step_kind: str | None = None,
) -> bool:
    """True when ``capsule_id`` may be bound on a ``no_code_change`` task.

    Capsules that change engine source or compile feature/weight packs stay excluded;
    read-only ``analysis.*`` measurement instruments are allowed on evaluation/profiling steps.
    """
    if capsule_id in PURE_BUILD_ALLOWED_CCS:
        return True
    if not isinstance(capsule_id, str) or not capsule_id.startswith('analysis.'):
        return False
    if capsule_entry is not None and (capsule_entry.get('builder') or capsule_entry.get('realizable')):
        return False
    if step_kind is not None and step_kind not in NO_CODE_CHANGE_ANALYSIS_KINDS:
        return False
    return True


def _match_helper_for_step(step: dict, catalog_capsules: dict, selection: dict) -> list[str]:
    helpers = ((selection.get('cc_resolution') or {}).get('helper_ccs_by_kind') or {})
    no_code_change = bool(selection.get('no_code_change'))
    skind = step.get('kind', '')
    raw_needs = step.get('needs')
    safe_needs = [str(x) for x in raw_needs] if isinstance(raw_needs, list) else []
    reqs_text = ' '.join([
        str(step.get('objective') or ''),
        str(step.get('feature') or ''),
        *safe_needs,
    ]).lower()
    req_toks = _match_tokens(reqs_text) - _ANALYSIS_STOP_TOKENS
    bound: list[str] = []

    if skind in NO_CODE_CHANGE_ANALYSIS_KINDS:
        # Check read-only analysis.* measurement instruments first when the step asks for that analysis
        for cid, cap in sorted(catalog_capsules.items()):
            if cap.get('realizable') or cap.get('builder'):
                continue
            if not cid.startswith('analysis.'):
                continue
            id_domain_toks = _match_tokens(cid.removeprefix('analysis.').replace('_', ' ')) - _ANALYSIS_STOP_TOKENS
            cid_toks = (_match_tokens(cid.replace('.', ' ').replace('_', ' ') + ' ' + str(cap.get('summary') or ''))
                        - _ANALYSIS_STOP_TOKENS)
            if (id_domain_toks & req_toks) and len(cid_toks & req_toks) >= 2:
                bound.append(cid)
                break

    for h in helpers.get(skind, []):
        if h in catalog_capsules and h not in bound and (not no_code_change or h in PURE_BUILD_ALLOWED_CCS):
            bound.append(h)
    if no_code_change and not bound and 'factory.source_workbench' in catalog_capsules:
        bound.append('factory.source_workbench')
    return bound


def _match_open_means_part(
    part: str,
    step: dict,
    open_means_cands: list[dict],
    by_cap: dict[str, dict],
) -> str | None:
    """Resolve an exact eligible CC ID or a semantic hint ranked for open means."""
    from .plan_select import _PART_DOMAIN_SYNONYMS

    skind = str(step.get('kind') or '')
    part_clean = part.strip()
    part_low = part_clean.lower()

    def _eligible(oc: dict) -> bool:
        cid = oc.get('capsule')
        if not cid or cid not in by_cap:
            return False
        ckind = by_cap[cid].get('kind')
        if skind == 'integrate' and ckind != 'builder':
            return False
        if skind == 'build' and ckind == 'builder':
            return False
        return True

    if _eligible({'capsule': part_clean}):
        return part_clean
    if '.' in part_clean:
        return None  # An explicit CC ID must match exactly.
    pool = [oc for oc in open_means_cands if isinstance(oc, dict) and _eligible(oc)]
    if not pool:
        return None

    # 1. Exact unit match
    for oc in pool:
        if part_low == str(oc.get('unit') or '').lower():
            return oc['capsule']

    raw_needs = step.get('needs') if isinstance(step.get('needs'), list) else []
    step_toks = _match_tokens(' '.join([
        str(step.get('id') or '').replace('_', ' '),
        str(step.get('objective') or ''),
        str(step.get('feature') or ''),
        *[str(x) for x in raw_needs if isinstance(x, str)],
    ]))

    def _cand_tokens(oc: dict) -> set[str]:
        cand = by_cap[oc['capsule']]
        return _match_tokens(' '.join([
            oc['capsule'].replace('.', ' ').replace('_', ' '),
            str(oc.get('unit') or '').replace('_', ' '),
            str(cand.get('component') or '').replace('_', ' '),
            ' '.join(str(s) for s in (cand.get('features') or {}).get('slices') or []),
            ' '.join(str(nt).replace('-', ' ') for nt in (oc.get('node_types') or [])),
        ]))

    # 2. Exact node_type match among ranked open-means candidates
    nt_matches = [
        oc for oc in pool
        if part_low in {str(nt).lower() for nt in (oc.get('node_types') or [])}
    ]
    if nt_matches:
        if len(nt_matches) == 1:
            return nt_matches[0]['capsule']
        best_oc = max(
            nt_matches,
            key=lambda oc: (len(step_toks & _cand_tokens(oc)), float(oc.get('score') or 0.0)),
        )
        return best_oc['capsule']

    # 3. Domain-synonym / token match against ranked open-means candidates
    part_toks = _match_tokens(part_low.replace('-', ' ').replace('_', ' '))
    syn_toks = set(_PART_DOMAIN_SYNONYMS.get(part_low, set()))
    query_toks = part_toks | syn_toks
    best_cid, best_key = None, (0, -1.0)
    for oc in pool:
        ctoks = _cand_tokens(oc)
        part_hits = len(query_toks & ctoks)
        if part_hits == 0:
            continue
        step_hits = len(step_toks & ctoks)
        key = (part_hits * 3 + step_hits, float(oc.get('score') or 0.0))
        if key > best_key:
            best_key = key
            best_cid = oc['capsule']
    return best_cid


def _match_primary_for_step(step: dict, selection: dict) -> tuple[list[str], list[str]]:
    """Resolve primary builder/tool CC(s) for a decoupled step using ``parts``/``needs``/``feature``."""
    cc_res = selection.get('cc_resolution') or {}
    part_to_cap = cc_res.get('part_to_capsule') or {}
    open_means = bool(selection.get('open_means') or cc_res.get('open_means'))
    open_means_cands = [c for c in (cc_res.get('open_means_candidates') or []) if isinstance(c, dict)]
    unchanged_parts = {
        *(str(p) for p in (selection.get('relied_on_parts') or []) if isinstance(p, str) and p),
        *(str(p) for p in (selection.get('acted_through_parts') or []) if isinstance(p, str) and p),
        *(
            str(p['part'])
            for p in (selection.get('unchanged_parts') or [])
            if isinstance(p, dict) and p.get('part')
        ),
        *(
            str(s['part'])
            for s in (selection.get('stays') or [])
            if isinstance(s, dict) and s.get('part') and s['part'] not in part_to_cap
        ),
    }
    gaps = {g['part']: g for g in (cc_res.get('gaps') or [])}
    optional_gaps = {g['part']: g for g in (cc_res.get('optional_gaps') or [])}
    candidates = selection.get('candidates') or []
    by_cap = {c['capsule']: c for c in candidates}
    open_means_pool = [
        by_cap[oc['capsule']]
        for oc in open_means_cands
        if oc.get('capsule') in by_cap
    ]

    matched: list[str] = []
    errors: list[str] = []
    sid = step.get('id', '?')
    skind = step.get('kind', '')
    raw_parts_val = step.get('parts')
    raw_needs_val = step.get('needs')
    raw_parts = raw_parts_val if isinstance(raw_parts_val, list) else []
    raw_needs = [str(x) for x in raw_needs_val if isinstance(x, str)] if isinstance(raw_needs_val, list) else []
    raw_feature = str(step.get('feature') or '') if isinstance(step.get('feature'), str) else ''

    for part in raw_parts:
        if not isinstance(part, str) or not part.strip():
            continue
        if part in part_to_cap:
            cid = part_to_cap[part]
            if cid not in matched:
                matched.append(cid)
        elif part in gaps:
            errors.append(
                f'steps/{sid}/parts: missing CC Library capability for {part!r}; '
                f'emit missing_capabilities instead'
            )
        elif part in optional_gaps:
            has_other_resolved = any(isinstance(p, str) and p in part_to_cap for p in raw_parts)
            if not has_other_resolved and skind in {'integrate', 'build'}:
                errors.append(
                    f'steps/{sid}/parts: optional part {part!r} has no available CC and was skipped by selection; '
                    f'remove step {sid!r} or omit {part!r} instead of emitting missing_capabilities'
                )
        elif part in unchanged_parts:
            if skind in {'integrate', 'build'}:
                errors.append(
                    f"steps/{sid}/parts: {part!r} is an unchanged boundary part ('stays'); "
                    f'only changed parts {sorted(part_to_cap)} take code integration'
                )
        elif open_means:
            cid = _match_open_means_part(part, step, open_means_cands, by_cap)
            if cid:
                if cid not in matched:
                    matched.append(cid)
            elif skind in {'integrate', 'build'}:
                valid_hints = sorted({
                    *(str(nt) for oc in open_means_cands for nt in (oc.get('node_types') or [])),
                    *(str(oc.get('unit') or '') for oc in open_means_cands if oc.get('unit')),
                })
                errors.append(
                    f'steps/{sid}/parts: open-means part {part!r} did not match any eligible optimization candidate; '
                    f'choose from selection.cc_resolution.open_means_candidates ({valid_hints})'
                )
        else:
            errors.append(
                f'steps/{sid}/parts: unknown or unresolved task scope part {part!r}; '
                f'valid changed parts are {sorted(part_to_cap)}'
            )

    if not matched and (raw_needs or raw_feature):
        qtoks = _match_tokens(' '.join([*raw_needs, raw_feature]))
        search_pool = open_means_pool if (open_means and open_means_pool) else candidates
        best_cid, best_hits = None, 0
        for cand in search_pool:
            if skind == 'integrate' and cand.get('kind') != 'builder':
                continue
            if skind == 'build' and cand.get('kind') == 'builder':
                continue
            ctoks = _match_tokens(' '.join([
                cand['capsule'].replace('.', ' ').replace('_', ' '),
                str(cand.get('component') or '').replace('_', ' '),
                ' '.join(cand['features'].get('slices') or []),
            ]))
            hits = len(qtoks & ctoks)
            if hits > best_hits:
                best_hits, best_cid = hits, cand['capsule']
        if best_cid and best_hits > 0:
            matched.append(best_cid)

    if not matched and skind == 'integrate':
        # Try matching step objective or step id cleanly against resolved task parts/units (or open-means candidates)
        obj_toks = _match_tokens(f"{sid.replace('_', ' ')} {step.get('objective') or ''}")
        best_cid, best_hits = None, 0
        if open_means and open_means_pool:
            for cand in open_means_pool:
                if cand.get('kind') != 'builder':
                    continue
                cid = cand['capsule']
                ctoks = _match_tokens(' '.join([
                    str(cand.get('unit') or '').replace('_', ' '),
                    cid.replace('.', ' ').replace('_', ' '),
                    str(cand.get('component') or '').replace('_', ' '),
                    ' '.join(cand['features'].get('slices') or []),
                ]))
                hits = len(obj_toks & ctoks)
                if hits > best_hits:
                    best_hits, best_cid = hits, cid
        else:
            for r in cc_res.get('resolved', []):
                cid = r['capsule']
                if cid not in by_cap or by_cap[cid].get('kind') != 'builder':
                    continue
                ctoks = _match_tokens(
                    f"{r['part']} {r['unit']} {cid.replace('.', ' ').replace('_', ' ')}"
                )
                hits = len(obj_toks & ctoks)
                if hits > best_hits:
                    best_hits, best_cid = hits, cid
        if best_cid and best_hits > 0:
            matched.append(best_cid)

    return matched, errors


def resolve_ir(ir, selection, catalog=None):
    """Resolve a decoupled or explicit ``factory.plan-ir/1`` against ``selection['cc_resolution']``.

    Returns ``(normalized_ir, cc_resolution_artifact, problems)``.
    """
    catalog = catalog or plan_catalog.load()
    catalog_capsules = catalog['capsules']
    if not isinstance(ir, dict):
        return ir, {}, []

    norm = copy.deepcopy(ir)
    cc_res = selection.get('cc_resolution') or {}
    open_means = bool(selection.get('open_means') or cc_res.get('open_means'))
    open_means_cands = [c for c in (cc_res.get('open_means_candidates') or []) if isinstance(c, dict)]
    part_to_unit = cc_res.get('part_to_unit') or {}
    part_to_cap = cc_res.get('part_to_capsule') or {}
    offered = {c['capsule']: c for c in selection.get('candidates', [])}
    explicit_selected = 'selected_capsules' in norm

    steps_raw = norm.get('steps')
    problems: list[str] = []
    step_bindings: list[dict] = []
    resolved_primaries: list[tuple[str, str]] = []
    seen_primaries: set[str] = set()

    if isinstance(steps_raw, list):
        for step in steps_raw:
            if not isinstance(step, dict):
                continue
            sid = str(step.get('id') or '')
            skind = str(step.get('kind') or '')
            explicit_caps = step.get('capsules') if isinstance(step.get('capsules'), list) else None

            if explicit_caps is not None:
                bound = list(explicit_caps)
                primaries = [c for c in bound if isinstance(c, str) and c in offered]
                helpers = [c for c in bound if isinstance(c, str) and c not in offered]
            else:
                primaries, p_errs = _match_primary_for_step(step, selection)
                problems.extend(p_errs)
                helpers = _match_helper_for_step(step, catalog_capsules, selection)
                # For tool compiler steps resolved under build, add engine.precision_lab if present
                if skind == 'build' and primaries and 'engine.precision_lab' in catalog_capsules:
                    helpers = ['engine.precision_lab']
                bound = list(dict.fromkeys([*primaries, *helpers]))
            if skind == 'integrate' and step.get('workspace', 'write') == 'write':
                workbench = catalog_capsules.get(SOURCE_WORKBENCH) or {}
                if SOURCE_WORKBENCH_CHECK not in (workbench.get('checker') or []):
                    problems.append(f'steps/{sid}: writable integration requires a usable '
                                    f'{SOURCE_WORKBENCH}.{SOURCE_WORKBENCH_CHECK} checker')
                elif SOURCE_WORKBENCH not in bound:
                    bound.append(SOURCE_WORKBENCH)
                    helpers.append(SOURCE_WORKBENCH)
            step['capsules'] = bound

            if skind in {'integrate', 'build'} or (skind in {'inspect', 'investigate'} and (step.get('parts') or step.get('needs') or step.get('feature'))):
                for cid in primaries:
                    if cid not in seen_primaries:
                        seen_primaries.add(cid)
                        matched_part = next((p for p, mapped in part_to_cap.items() if mapped == cid), None)
                        why = (
                            f"Resolved from task requirement part {matched_part!r} via Planner CC Matcher"
                            if matched_part else f"Resolved for step {sid} ({skind})"
                        )
                        resolved_primaries.append((cid, why))

            step_bindings.append({
                'step_id': sid,
                'kind': skind,
                **({'branch': step['branch']} if isinstance(step.get('branch'), str) and step['branch'] else {}),
                **({'arm': step['arm']} if isinstance(step.get('arm'), str) and step['arm'] else {}),
                **({'pack': step['pack']} if isinstance(step.get('pack'), str) and step['pack'] else {}),
                **({'candidate_id': step['candidate_id']} if isinstance(step.get('candidate_id'), str) and step['candidate_id'] else {}),
                'requested_parts': list(step['parts']) if isinstance(step.get('parts'), list) else [],
                'requested_needs': list(step['needs']) if isinstance(step.get('needs'), list) else [],
                'requested_feature': step.get('feature'),
                'resolved_primary_ccs': primaries,
                'resolved_helper_ccs': helpers,
                'bound_ccs': bound,
                'resolution_source': 'explicit_ir' if explicit_caps is not None else 'planner_task_matcher',
            })

    if not explicit_selected:
        if resolved_primaries:
            norm['selected_capsules'] = [{'capsule': cid, 'why': why} for cid, why in resolved_primaries]
        elif cc_res.get('resolved'):
            norm['selected_capsules'] = [
                {'capsule': r['capsule'], 'why': r['why']}
                for r in cc_res['resolved']
            ]
        elif selection.get('no_code_change'):
            norm['selected_capsules'] = []
        # Verify all resolved task changed parts were actually realized by at least one execution step
        if isinstance(steps_raw, list):
            bound_all = {c for b in step_bindings for c in b['bound_ccs'] if isinstance(c, str)}
            missing_parts = [
                r['part']
                for r in cc_res.get('resolved', [])
                if r['capsule'] not in bound_all
            ]
            if missing_parts:
                problems.append(
                    f'steps: missing step(s) for resolved task scope part(s) {missing_parts}'
                )

    # Build effective part/capsule -> unit lookup (including open-means step bindings)
    eff_part_to_unit = dict(part_to_unit)
    selected_cap_ids = {
        item['capsule']
        for item in (norm.get('selected_capsules') or [])
        if isinstance(item, dict) and isinstance(item.get('capsule'), str)
    }
    for cid in selected_cap_ids:
        if cid in offered and offered[cid].get('unit'):
            eff_part_to_unit.setdefault(cid, offered[cid]['unit'])
    if open_means:
        for binding in step_bindings:
            req_parts = binding.get('requested_parts') or []
            prim_ccs = binding.get('resolved_primary_ccs') or []
            if len(req_parts) == 1 and len(prim_ccs) == 1 and prim_ccs[0] in offered:
                eff_part_to_unit.setdefault(req_parts[0], offered[prim_ccs[0]]['unit'])
        for oc in open_means_cands:
            cid = oc.get('capsule')
            if cid in selected_cap_ids and oc.get('unit'):
                for nt in (oc.get('node_types') or []):
                    if isinstance(nt, str) and nt:
                        eff_part_to_unit.setdefault(nt, oc['unit'])

    # Normalize preflight items: allow either {"part": ..., "add": ..., "why": ...} or {"unit": ..., ...}
    if isinstance(norm.get('preflight'), list):
        fixed_pf = []
        for item in norm['preflight']:
            if isinstance(item, dict) and 'part' in item and 'unit' not in item:
                copy_item = dict(item)
                part_val = copy_item.pop('part')
                copy_item['unit'] = eff_part_to_unit.get(part_val, part_val) if isinstance(part_val, str) else part_val
                fixed_pf.append(copy_item)
            elif isinstance(item, dict) and isinstance(item.get('unit'), str) and item['unit'] in eff_part_to_unit:
                copy_item = dict(item)
                copy_item['unit'] = eff_part_to_unit[item['unit']]
                fixed_pf.append(copy_item)
            else:
                fixed_pf.append(item)
        norm['preflight'] = fixed_pf

    # Normalize priority pairs: allow part names or unit names
    if isinstance(norm.get('priority'), list):
        fixed_prio = []
        for pair in norm['priority']:
            if isinstance(pair, list) and len(pair) == 2 and isinstance(pair[0], str) and isinstance(pair[1], str):
                fixed_prio.append([eff_part_to_unit.get(pair[0], pair[0]), eff_part_to_unit.get(pair[1], pair[1])])
            else:
                fixed_prio.append(pair)
        norm['priority'] = fixed_prio

    artifact = {
        'format': 'factory.cc-resolution/1',
        'task_id': selection.get('task_id'),
        'catalog_sha256': catalog['sha256'],
        'selection_mode': (
            'explicit_ir_verified'
            if explicit_selected
            else ('open_means_task_driven' if open_means else 'decoupled_task_driven')
        ),
        'open_means': open_means,
        'hints_ignored': True,
        'part_resolutions': list(cc_res.get('resolved') or []),
        'part_to_capsule': dict(cc_res.get('part_to_capsule') or {}),
        'open_means_candidates': list(open_means_cands),
        'missing_capabilities': list(cc_res.get('gaps') or []),
        'optional_gaps': list(cc_res.get('optional_gaps') or []),
        'skipped_optional_parts': list(cc_res.get('skipped_optional_parts') or []),
        'selected_capsules': list(norm.get('selected_capsules') or []),
        'step_bindings': step_bindings,
    }
    return norm, artifact, problems


def units_of(ir, selection):
    """{unit id: {'capsules': [...], 'diff_capsules': [...], 'tool_capsules': [...]}}."""
    from .plan_select import unit_name
    by_cap = {c['capsule']: c for c in selection['candidates']}
    selected = [item['capsule'] for item in ir.get('selected_capsules', []) if isinstance(item, dict)]

    def build_entry(caps):
        return dict(
            capsules=list(caps),
            diff_capsules=[c for c in caps if by_cap.get(c, {}).get('kind') == 'builder'],
            tool_capsules=[c for c in caps if by_cap.get(c, {}).get('kind') != 'builder'],
        )

    if ir.get('units'):
        return {u['id']: build_entry(u['capsules'])
                for u in ir['units'] if isinstance(u, dict) and isinstance(u.get('capsules'), list)}
    result = {}
    for cap in selected:
        base = by_cap.get(cap, {}).get('unit') or unit_name(cap)
        uid = base
        idx = 2
        while uid in result:
            suffix = f'_{idx}'
            uid = base[:20 - len(suffix)] + suffix
            idx += 1
        result[uid] = build_entry([cap])
    return result


def diff_units(units):
    """Unit ids whose capsules produce code diffs."""
    return sorted(u for u, spec in units.items() if spec['diff_capsules'])


def options_for(units, selection, catalog=None):
    from .plan_select import interference, merge_options, unit_components
    diffs = diff_units(units)
    components = unit_components({u: units[u] for u in diffs}, catalog=catalog)
    return merge_options(diffs, interference(components))


def toposort_steps(steps):
    """Order steps by ``depends_on`` (ties by declaration order); returns (ordered, cycle_problems)."""
    by_id = {s['id']: s for s in steps}
    pending = {s['id']: set(s.get('depends_on') or []) for s in steps}
    done, ordered = set(), []
    while pending:
        ready = [s['id'] for s in steps if s['id'] in pending and pending[s['id']] <= done]
        if not ready:
            return [], ['steps contain a dependency cycle: ' + ', '.join(sorted(pending))]
        for sid in ready:
            ordered.append(by_id[sid])
            done.add(sid)
            del pending[sid]
    return ordered, []


def _validate_step_limits(key, limits, found):
    if not isinstance(limits, dict) or set(limits) - {'turns', 'build_attempts', 'time_s'} \
            or not all(type(v) is int and v >= 0 for v in limits.values()):
        found.append(f'limits/{key}: only turns, build_attempts and time_s, as non-negative integers')


def _validate_steps(steps_raw, catalog_capsules, selected, found, *, require_capsules: bool = True):
    if not isinstance(steps_raw, list) or not (1 <= len(steps_raw) <= 32):
        found.append('steps must be a non-empty list of 1..32 step objects')
        return
    step_ids = []
    seen_ids = set()
    valid_steps = []
    for idx, step in enumerate(steps_raw):
        if not isinstance(step, dict):
            found.append(f'steps[{idx}]: each step must be a JSON object')
            continue
        unknown = set(step) - STEP_FIELDS
        if unknown:
            found.append(f'steps[{idx}]: unknown field(s) {sorted(unknown)}')
        sid = step.get('id')
        if not isinstance(sid, str) or not ID.fullmatch(sid):
            found.append(f'steps[{idx}]/id: must match {ID.pattern}')
            continue
        if sid in seen_ids:
            found.append(f'steps/{sid}: duplicate step id')
            continue
        seen_ids.add(sid)
        step_ids.append(sid)
        kind = step.get('kind')
        if kind in LAB_OWNED_STEP_KINDS:
            found.append(
                f'steps/{sid}/kind: {kind!r} belongs to lab_manager / lab_agent / verifier after delivery; '
                f'graph.json must stop at build and deliver — remove {sid!r} and connect build directly to deliver'
            )
        elif kind not in STEP_KINDS:
            found.append(f'steps/{sid}/kind: {kind!r} not in {sorted(STEP_KINDS)}')
        if not _text(step.get('objective')):
            found.append(f'steps/{sid}/objective: non-empty summary of at most {TEXT} chars required')
        deps = step.get('depends_on')
        if not isinstance(deps, list) or not all(isinstance(d, str) for d in deps):
            found.append(f'steps/{sid}/depends_on: must be a list of step ids')
        for field in ('capsules', 'cc_hints'):
            if field not in step and (field != 'capsules' or not require_capsules):
                continue
            caps = step.get(field)
            if not isinstance(caps, list) or not all(isinstance(c, str) for c in caps):
                found.append(f'steps/{sid}/{field}: must be a list of CC Library capsule ids')
            else:
                for cid in caps:
                    if cid not in catalog_capsules:
                        found.append(f'steps/{sid}/{field}: unknown CC Library capsule {cid!r}')
        if 'parts' in step:
            pts = step['parts']
            if not isinstance(pts, list) or not all(isinstance(p, str) and p.strip() for p in pts):
                found.append(f'steps/{sid}/parts: must be a list of non-empty task scope part strings')
        if 'needs' in step:
            nds = step['needs']
            if not isinstance(nds, list) or not all(_text(n) for n in nds):
                found.append(f'steps/{sid}/needs: must be a list of short capability requirement strings')
        if 'feature' in step and not _text(step['feature']):
            found.append(f'steps/{sid}/feature: must be a non-empty string of at most {TEXT} chars')
        if 'limits' in step:
            _validate_step_limits(sid, step['limits'], found)
        if 'criteria' in step:
            crit = step['criteria']
            if not isinstance(crit, list) or not all(_text(c) for c in crit):
                found.append(f'steps/{sid}/criteria: must be a list of short sentences')
        if 'outputs' in step:
            outs = step['outputs']
            if not isinstance(outs, list) or not outs:
                found.append(f'steps/{sid}/outputs: must be a non-empty list of {{name, kind}} objects')
            else:
                for o in outs:
                    oname = (o or {}).get('name') or (o or {}).get('port') if isinstance(o, dict) else None
                    okind = (o or {}).get('kind') if isinstance(o, dict) else None
                    if not isinstance(oname, str) or not ID.fullmatch(oname) or okind not in OUTPUT_KINDS:
                        found.append(f'steps/{sid}/outputs: invalid output spec {o!r}')
        if 'workspace' in step and step['workspace'] not in {'none', 'read', 'write'}:
            found.append(f'steps/{sid}/workspace: must be none, read, or write')
        if 'branch' in step:
            bval = step['branch']
            if not isinstance(bval, str) or not ID.fullmatch(bval):
                found.append(f'steps/{sid}/branch: must match {ID.pattern}')
        for rfield in ('arm', 'pack', 'candidate_id'):
            if rfield in step:
                rval = step[rfield]
                if not isinstance(rval, str) or not ROUTE_TOKEN.fullmatch(rval):
                    found.append(f'steps/{sid}/{rfield}: must match {ROUTE_TOKEN.pattern}')
        valid_steps.append(step)

    if len(valid_steps) != len(steps_raw):
        return
    if len(valid_steps) > MAX_STEPS:
        found.append(
            f'steps: {len(valid_steps)} steps exceeds the {MAX_STEPS}-step TaskGraph bound '
            '(causing TLC interleaving explosion and exceeding turn budgets); consolidate hardware preflights '
            'into one preflight_portability step, omit stock reference/instrument build steps, and stop the '
            'TaskGraph at build_candidate -> deliver (leave benchmarking and verification to lab_manager, lab_agent, and verifier)'
        )

    step_by_id = {s['id']: s for s in valid_steps}
    for step in valid_steps:
        sid = step['id']
        deps = step.get('depends_on')
        if not isinstance(deps, list):
            continue
        for dep in deps:
            if not isinstance(dep, str):
                continue
            if dep == sid:
                found.append(f'steps/{sid}/depends_on: step cannot depend on itself')
            elif dep not in seen_ids:
                found.append(f'steps/{sid}/depends_on: unknown step {dep!r}')
        if step.get('kind') not in {'build', 'deliver'}:
            build_deps = [
                d for d in deps
                if isinstance(d, str)
                and d in step_by_id
                and step_by_id[d].get('kind') == 'build'
                and not any(tok in d for tok in ('prepare', 'stage', 'model_files'))
            ]
            if build_deps:
                found.append(
                    f'steps/{sid}: non-deliver step ({step.get("kind")!r}) cannot run after build step(s) {build_deps}; '
                    f'graph.json must stop at build and deliver — leave post-build benchmarking and verification '
                    f'to lab_manager, lab_agent, and verifier'
                )

    if not any('depends_on' in p or 'cycle' in p for p in found):
        _, cyc = toposort_steps(valid_steps)
        found.extend(cyc)

    delivers = [s for s in valid_steps if s.get('kind') == 'deliver']
    if not delivers:
        found.append('steps: must contain at least one deliver step')
    else:
        for dstep in delivers:
            did = dstep['id']
            if any(isinstance(s.get('depends_on'), list) and did in s['depends_on'] for s in valid_steps):
                found.append(f'steps/{did}: deliver step must be a terminal leaf with no downstream steps')

    bound_caps = {
        c
        for s in valid_steps
        if isinstance(s.get('capsules'), list)
        for c in s['capsules']
        if isinstance(c, str)
    }
    missing_selected = [c for c in selected if c not in bound_caps]
    if missing_selected:
        found.append(f'steps: selected_capsules {missing_selected} are not bound to any step')


def _has_shared_diff_sink(steps_raw) -> bool:
    """True when at least two unrelated diff-producing steps converge on a shared build/deliver sink."""
    if not isinstance(steps_raw, list) or not steps_raw:
        return True
    valid = [s for s in steps_raw if isinstance(s, dict) and isinstance(s.get('id'), str)]
    ids = {s['id'] for s in valid}
    children: dict[str, list[str]] = {sid: [] for sid in ids}
    for s in valid:
        for dep in (s.get('depends_on') or []):
            if isinstance(dep, str) and dep in children:
                children[dep].append(s['id'])
    below: dict[str, set[str]] = {}
    for sid in ids:
        seen: set[str] = set()
        stack = list(children[sid])
        while stack:
            nxt = stack.pop()
            if nxt not in seen:
                seen.add(nxt)
                stack.extend(children[nxt])
        below[sid] = seen
    diff_steps = sorted(
        s['id'] for s in valid
        if s.get('kind') in {'integrate', 'tune'}
        or any(isinstance(o, dict) and o.get('kind') == 'diff' for o in (s.get('outputs') or []))
    )
    sinks = {s['id'] for s in valid if s.get('kind') in {'build', 'deliver'}}
    for idx, u in enumerate(diff_steps):
        for v in diff_steps[idx + 1:]:
            if v in below[u] or u in below[v]:
                continue
            if (below[u] & below[v]) & sinks:
                return True
    return False


def problems(ir, selection, catalog=None):
    """Every way the decisions leave the offered options or step rules; empty when valid."""
    catalog = catalog or plan_catalog.load()
    catalog_capsules = catalog['capsules']
    if not isinstance(ir, dict) or ir.get('format') != FORMAT:
        return [f'the reply must be one JSON object with "format": "{FORMAT}"']
    found = [f'unknown field {k}' for k in sorted(set(ir) - FIELDS)]
    if 'unrealizable' in ir:
        unr = ir['unrealizable']
        if not isinstance(unr, dict) or set(unr) != {'why'} or not _text(unr.get('why')):
            found.append('unrealizable must be {"why": "..."}')
        if ir.get('selected_capsules') or 'missing_capabilities' in ir or ir.get('steps'):
            found.append('unrealizable cannot be combined with selected_capsules, missing_capabilities, or steps')
        return found

    if 'missing_capabilities' in ir:
        mc = ir['missing_capabilities']
        if not isinstance(mc, list) or not mc:
            found.append('missing_capabilities must be a non-empty list of {part, why/requested_feature, ...} items')
        else:
            for item in mc:
                if not isinstance(item, dict) or not _text(item.get('part')) or not _text(
                    item.get('why') or item.get('requested_feature') or item.get('required_behavior')
                ):
                    found.append(f'missing_capabilities item {item!r}: needs part and why/requested_feature')
        if ir.get('selected_capsules') or ir.get('steps'):
            found.append('missing_capabilities cannot be combined with selected_capsules or steps')
        return found

    decoupled = 'selected_capsules' not in ir
    no_code_change = bool(selection.get('no_code_change'))
    norm_ir, _, res_problems = resolve_ir(ir, selection, catalog=catalog)
    found.extend(res_problems)
    offered = {c['capsule']: c for c in selection['candidates']}
    selected_list = norm_ir.get('selected_capsules')
    if no_code_change:
        if not isinstance(selected_list, list):
            return found + ['selected_capsules must be a list ([] for no-code-change build/delivery tasks)']
    elif not isinstance(selected_list, list) or not selected_list:
        if selection.get('open_means'):
            return found + [
                'open-means task must bind at least one concrete optimization candidate from '
                'selection.cc_resolution.open_means_candidates in an integrate step (via parts, needs, or feature)'
            ]
        return found + ['selected_capsules must list at least one {"capsule", "why"} from selection.candidates']

    selected = []
    seen = set()
    for item in selected_list:
        if not isinstance(item, dict) or set(item) != {'capsule', 'why'} or not isinstance(item.get('capsule'), str) or not _text(item.get('why')):
            found.append(f'selected_capsules {item!r}: needs exactly capsule and a why of at most {TEXT} characters')
            continue
        cap = item['capsule']
        if cap in seen:
            found.append(f'selected_capsules: {cap} is listed twice')
            continue
        if cap not in offered:
            found.append(f'selected_capsules: {cap} is not among offered candidates {sorted(offered)}')
            continue
        seen.add(cap)
        selected.append(cap)

    if selected and selection.get('objective_kind') == 'improve' and all(c.startswith('observability.') for c in selected):
        found.append(
            'selected_capsules: an improve objective cannot be satisfied solely by observability/telemetry '
            'instrumentation; select at least one genuine optimization candidate from '
            'selection.cc_resolution.open_means_candidates'
        )

    if found:
        return found

    slices = {c['capsule']: set(c['features']['slices']) for c in selection['candidates']}
    if 'units' in norm_ir:
        units_raw = norm_ir['units']
        if not isinstance(units_raw, list) or not all(
            isinstance(u, dict) and isinstance(u.get('capsules'), list) and all(isinstance(c, str) for c in u['capsules'])
            for u in units_raw
        ):
            return ['units must place every selected capsule in exactly one unit']
        grouped = [c for u in units_raw for c in u['capsules']]
        if sorted(grouped) != sorted(selected):
            return ['units must place every selected capsule in exactly one unit']
        for unit in units_raw:
            if set(unit) != {'id', 'capsules'} or not isinstance(unit['id'], str) or not UNIT_ID.fullmatch(unit['id']):
                found.append(f'unit {unit!r}: needs an id matching {UNIT_ID.pattern} and capsules')
                continue
            caps = unit['capsules']
            if not caps or len(caps) > 2:
                found.append(f'unit {unit["id"]}: 1 or at most 2 capsules may share one integration step')
            if len(caps) == 2:
                a, b = caps
                if offered[a]['kind'] != 'builder' or offered[b]['kind'] != 'builder':
                    found.append(f'unit {unit["id"]}: tool capsules cannot share a unit with another capsule')
                elif not (slices[a] & slices[b]):
                    found.append(f'unit {unit["id"]}: {a} and {b} share no ontology slice, so they integrate separately')
        if len({u['id'] for u in units_raw if isinstance(u.get('id'), str)}) != len(units_raw):
            found.append('unit ids must be unique')
        if found:
            return found

    units = units_of(norm_ir, selection)
    risky_caps = {r['capsule'] for r in selection['risks']}
    risky_units = {u for u, spec in units.items() if set(spec['capsules']) & risky_caps}
    decided = {}
    pf = norm_ir.get('preflight', [])
    if not isinstance(pf, list):
        found.append('preflight must be a list of {unit, add, why}')
    else:
        for item in pf:
            unit_key = item.get('unit') if isinstance(item, dict) else None
            if not isinstance(item, dict) or set(item) != {'unit', 'add', 'why'} or not isinstance(item.get('add'), bool) \
                    or not _text(item.get('why')) or not isinstance(unit_key, str) or unit_key not in units:
                found.append(f'preflight {item!r}: needs unit (one of {sorted(units)}), add (true/false) and why')
                continue
            decided[unit_key] = item['add']
    for unit in sorted(risky_units - set(decided)):
        found.append(f'preflight {unit}: decide whether to add a preflight step for its hardware risk, and why')

    diffs = diff_units(units)
    steps_raw = norm_ir.get('steps')
    needs_merge = len(diffs) >= 2 and _has_shared_diff_sink(steps_raw)
    if needs_merge:
        merge = norm_ir.get('merge')
        offered_merges = options_for(units, selection, catalog=catalog)
        if not isinstance(merge, dict) or set(merge) != {'option', 'why'} or not isinstance(merge.get('option'), str) or not _text(merge.get('why')):
            found.append('merge must be {"option": ..., "why": ...}')
        elif merge['option'] not in offered_merges:
            found.append(f'merge option {merge["option"]} is not offered for these units; '
                         f'offered: {sorted(offered_merges)}')
    elif 'merge' in norm_ir:
        if len(diffs) < 2:
            found.append('merge: fewer than two code-diff units are selected, so there is nothing to merge')
        else:
            merge = norm_ir.get('merge')
            offered_merges = options_for(units, selection, catalog=catalog)
            if not isinstance(merge, dict) or set(merge) != {'option', 'why'} or not isinstance(merge.get('option'), str) or not _text(merge.get('why')):
                found.append('merge must be {"option": ..., "why": ...}')
            elif merge['option'] not in offered_merges:
                found.append(f'merge option {merge["option"]} is not offered for these units; '
                             f'offered: {sorted(offered_merges)}')

    prio = norm_ir.get('priority', [])
    if not isinstance(prio, list):
        found.append('priority must be a list of [unit_a, unit_b] pairs')
    else:
        for pair in prio:
            if not (isinstance(pair, list) and len(pair) == 2 and all(isinstance(p, str) and p in units for p in pair) and pair[0] != pair[1]):
                found.append(f'priority {pair!r}: must be [unit, unit] with two different units of {sorted(units)}')

    criteria_map = norm_ir.get('criteria')
    if criteria_map is not None:
        if not isinstance(criteria_map, dict):
            found.append('criteria must be an object mapping step id to a list of sentences')
        else:
            for key, items in criteria_map.items():
                if not isinstance(items, list) or not all(_text(i) for i in items):
                    found.append(f'criteria/{key}: a list of sentences of at most {TEXT} characters')
    limits_map = norm_ir.get('limits')
    if limits_map is not None:
        if not isinstance(limits_map, dict):
            found.append('limits must be an object mapping step id to limit overrides')
        else:
            for key, limits in limits_map.items():
                _validate_step_limits(key, limits, found)

    _validate_steps(steps_raw, catalog_capsules, selected, found, require_capsules=not decoupled)
    delivery = selection.get('delivery') if isinstance(selection.get('delivery'), dict) else {}
    model_pack = selection.get('model_pack') if isinstance(selection.get('model_pack'), dict) else {}
    staged_packs = [p for p in (model_pack.get('staged_packs') or []) if isinstance(p, dict)]
    ref_pack = model_pack.get('reference_pack') if isinstance(model_pack.get('reference_pack'), dict) else None
    declared_arms = set(selection.get('arms') or [])
    if isinstance(steps_raw, list):
        deliver_steps = [s for s in steps_raw if isinstance(s, dict) and s.get('kind') == 'deliver']
        if delivery.get('declared'):
            min_d = int(delivery.get('min_deliveries') or 1)
            max_d = int(delivery.get('max_deliveries') or min_d)
            # A wave expands at dispatch. Its sinks describe the work, not each combination.
            if delivery.get('matrix_wave'):
                min_d, max_d = 1, min(max_d, MAX_STEPS - 1)
            if not (min_d <= len(deliver_steps) <= max_d):
                found.append(
                    f'steps: contract delivery requires {min_d}..{max_d} terminal deliver step(s), got {len(deliver_steps)}'
                )
        if delivery.get('mode') == 'source_only':
            for step in steps_raw:
                if not isinstance(step, dict) or step.get('kind') != 'build':
                    continue
                scaps = step.get('capsules') or []
                is_tool_compiler = any(
                    cid in catalog_capsules
                    and not catalog_capsules[cid].get('builder')
                    and catalog_capsules[cid].get('realizable')
                    for cid in scaps
                    if isinstance(cid, str)
                )
                if not is_tool_compiler:
                    found.append(
                        f'steps/{step.get("id", "?")}: build step is disallowed when delivery.mode is source_only '
                        f'(deliver source directly for custody)'
                    )

        seen_deliver_arms: set[str] = set()
        seen_deliver_packs: set[str] = set()
        valid_staged_pack_ids = {p['pack_id'] for p in staged_packs if p.get('pack_id')}
        ref_pack_id = (ref_pack or {}).get('pack_id') or ''
        for dstep in deliver_steps:
            did = dstep.get('id', '?')
            d_arm = dstep.get('arm')
            if isinstance(d_arm, str) and d_arm:
                if declared_arms and d_arm not in declared_arms:
                    found.append(f'steps/{did}/arm: {d_arm!r} is not declared in contract arms {sorted(declared_arms)}')
                if delivery.get('distinct') and d_arm in seen_deliver_arms:
                    found.append(f'steps/{did}/arm: duplicate delivery arm {d_arm!r} when delivery.distinct is true')
                seen_deliver_arms.add(d_arm)
            d_pack = dstep.get('pack')
            if isinstance(d_pack, str) and d_pack:
                if ref_pack_id and d_pack == ref_pack_id:
                    found.append(
                        f'steps/{did}/pack: {d_pack!r} is the separate reference pack; treatment delivery must target a treatment pack'
                    )
                elif valid_staged_pack_ids and d_pack not in valid_staged_pack_ids:
                    found.append(
                        f'steps/{did}/pack: {d_pack!r} is not among staged treatment packs {sorted(valid_staged_pack_ids)}'
                    )
                if delivery.get('distinct') and d_pack in seen_deliver_packs:
                    found.append(f'steps/{did}/pack: duplicate delivery pack {d_pack!r} when delivery.distinct is true')
                seen_deliver_packs.add(d_pack)
        if valid_staged_pack_ids and seen_deliver_packs:
            missing_packs = sorted(valid_staged_pack_ids - seen_deliver_packs)
            if missing_packs:
                found.append(f'steps: missing delivery route(s) for staged pack(s) {missing_packs}')
    if no_code_change and isinstance(steps_raw, list):
        for step in steps_raw:
            if not isinstance(step, dict):
                continue
            sid = step.get('id', '?')
            skind = step.get('kind')
            if skind in {'integrate', 'merge', 'tune'}:
                found.append(
                    f'steps/{sid}/kind: {skind!r} modifies source code, which is forbidden when scope.parts has no changed parts'
                )
            for cid in (step.get('capsules') or []):
                if isinstance(cid, str) and cid in catalog_capsules:
                    if not is_allowed_no_code_change_cc(cid, catalog_capsules[cid], step_kind=skind):
                        found.append(
                            f'steps/{sid}/capsules: {cid!r} is a source-changing or disallowed capsule for {skind!r} on a no-code-change task'
                        )
    if not found and isinstance(steps_raw, list):
        for unit, add in decided.items():
            if not add:
                continue
            unit_caps = set(units[unit]['capsules'])
            has_preflight = any(
                s['kind'] in {'inspect', 'investigate'}
                and s['depends_on']
                and (s['id'] == f'preflight_{unit}' or bool(unit_caps & set(s.get('capsules') or [])))
                for s in steps_raw
            )
            if not has_preflight:
                found.append(
                    f'preflight/{unit}: add=true requires an applicability inspect/investigate step (e.g. preflight_{unit}) in steps'
                )
        if needs_merge and isinstance(norm_ir.get('merge'), dict):
            has_merge_step = any(s['kind'] == 'merge' or s['id'] in {'combine', 'merge_1'} for s in steps_raw)
            if not has_merge_step:
                found.append('steps: >=2 converging diff units require merge step(s) (e.g. kind="merge" / id="combine") before build/deliver')
    return found

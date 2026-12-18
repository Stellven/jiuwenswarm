"""Plan IR + CC Library -> node contracts + plan: autonomous step DAG compiler.

The model inspects the full CC Library (``plan_catalog.prompt_view``) and host selection
context (``plan_select.context``), chooses capsules, and designs its own TaskGraph ``steps``
(step id, kind, objective, depends_on, CC choices, optional limits/criteria/outputs).
This module validates those choices and compiles them deterministically into a
single-solution ``factory.node-contracts/2`` document and ``factory.plan/1`` schedule,
ready for M1+M2 static checks and internal 2-pass TLC formal verification.
"""
from __future__ import annotations

import re

from . import plan_catalog
from . import plan_checks
from . import plan_ir
from . import requirements as req
from . import tla_graph
from .node_contract import default_node_review
from .plan_select import interference, merge_options, unit_components

PLANNER = 'factory.ai_planner'
CIO = 'captured_input_and_output'
DEFAULT_LIMITS = {
    'inspect': {'turns': 10},
    'investigate': {'turns': 10},
    'preflight': {'turns': 10},
    'integrate': {'turns': 40, 'build_attempts': 0},
    'merge': {'turns': 20},
    'build': {'turns': 15, 'build_attempts': 3},
    'measure': {'turns': 15},
    'decide': {'turns': 10},
    'tune': {'turns': 20},
    'accept': {'turns': 10},
    'report': {'turns': 10},
    'deliver': {'turns': 10},
}
EVIDENCE = {
    'inspect': [CIO],
    'investigate': [CIO, 'semantic_assessment'],
    'preflight': [CIO, 'semantic_assessment'],
    'integrate': [CIO, 'mandatory_checks', 'semantic_assessment'],
    'merge': [CIO, 'semantic_assessment'],
    'build': [CIO, 'invocation_observation'],
    'measure': [CIO, 'invocation_observation'],
    'decide': [CIO, 'semantic_assessment'],
    'tune': [CIO, 'mandatory_checks'],
    'accept': [CIO, 'semantic_assessment'],
    'report': [CIO],
    'deliver': [CIO, 'invocation_observation'],
}
HELPFUL = {
    'inspect': ['factory.engine_inspector', 'factory.source_workbench'],
    'merge': ['factory.integration_skill', 'factory.source_workbench'],
    'build': ['factory.lab_manager', 'factory.builder'],
    'measure': ['factory.lab_manager'],
    'deliver': ['factory.lab_manager'],
}
WORKSPACE = {
    'inspect': 'read',
    'investigate': 'read',
    'preflight': 'read',
    'integrate': 'write',
    'merge': 'write',
    'build': 'read',
    'measure': 'read',
    'decide': 'read',
    'tune': 'write',
    'accept': 'read',
    'report': 'read',
    'deliver': 'none',
}
MAX_CRITERIA = 12
MAX_CRITERION_LEN = 600
MAX_NODE_INPUTS = 16

_KNOWN_ONTOLOGY_PARTS = frozenset({
    'residency-policy', 'expert-cache', 'expert-fetch', 'storage-reader',
    'expert-source', 'telemetry', 'placement', 'batch-layout', 'nvfp4-reader',
    'model-loading', 'expert-scale-wiring', 'weight-pack-compiler', 'prefix-reuse',
    'positional-state-store', 'memory-planning', 'draft-proposal',
    'draft-verification', 'layer-compute', 'configuration',
})

_NON_PREFLIGHT_STEP_TOKENS = (
    'review', 'invariant', 'prepare', 'seed', 'profile', 'ranking',
    'protocol', 'defect', 'audit', 'baseline', 'model', 'source_map',
    'inspect_engine',
)

_PREFLIGHT_HINT_TOKENS = (
    'preflight', 'portability', 'applicability', 'hardware', 'arch', 'sm_', 'cuda',
)

_STEP_STOP_WORDS = frozenset({
    'the', 'and', 'for', 'with', 'from', 'into', 'that', 'this', 'all', 'each',
    'step', 'node', 'run', 'runs', 'verify', 'check', 'checks', 'against',
    'target', 'engine', 'model', 'arm', 'arms', 'candidate', 'pinned', 'commit',
    'output', 'outputs', 'evidence', 'artifact', 'artifacts', 'contract',
})


class CompileError(ValueError):
    def __init__(self, problems):
        super().__init__('; '.join(problems))
        self.problems = problems


def _clean_text(text) -> str:
    return ' '.join(str(text or '').split())


def _clip(text, limit: int = MAX_CRITERION_LEN) -> str:
    cleaned = _clean_text(text)
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[:max(1, limit - 3)].rstrip() + '...'


def _pack_criteria(
    priority_items: list[str],
    detail_items: list[str],
    *,
    max_items: int = MAX_CRITERIA,
    max_len: int = MAX_CRITERION_LEN,
) -> list[str]:
    """Deterministically pack criteria into ``<= max_items`` strings of ``<= max_len`` chars with zero ID loss.

    ``priority_items`` (e.g. ``step['criteria']`` and step objective) stay at the front and are never
    truncated off the tail. When total items exceed ``max_items``, overflow items are compacted from
    their trailing prose (preserving leading ``[ID]`` tags) and grouped with ``' ; '`` within ``max_len``.
    """
    seen: set[str] = set()
    p_clean: list[str] = []
    for raw in priority_items:
        txt = _clean_text(raw)
        if txt and txt not in seen:
            seen.add(txt)
            p_clean.append(txt)
    d_clean: list[str] = []
    for raw in detail_items:
        txt = _clean_text(raw)
        if txt and txt not in seen:
            seen.add(txt)
            d_clean.append(txt)

    total = len(p_clean) + len(d_clean)
    if total == 0:
        return ['Satisfy the node contract objective.']
    if total <= max_items:
        return [_clip(x, max_len) for x in [*p_clean, *d_clean]]

    if d_clean:
        keep_p = min(len(p_clean), max(1, max_items - 3)) if p_clean else 0
    else:
        keep_p = max(0, max_items - 1)
    head = [_clip(x, max_len) for x in p_clean[:keep_p]]
    remaining = p_clean[keep_p:] + d_clean
    slots = max(1, max_items - len(head))

    def _bucketize(items: list[str], item_cap: int) -> list[str]:
        buckets: list[str] = []
        cur = ''
        for raw in items:
            piece = _clip(raw, min(item_cap, max_len))
            if not cur:
                cur = piece
            elif len(cur) + 3 + len(piece) <= max_len:
                cur = f'{cur} ; {piece}'
            else:
                buckets.append(cur)
                cur = piece
        if cur:
            buckets.append(cur)
        return buckets

    for cap in (max_len, 320, 240, 180, 140, 110, 85, 65, 50, 38, 28, 20):
        packed = _bucketize(remaining, cap)
        if len(packed) <= slots:
            return head + packed

    # Extreme fallback (>200 items): preserve leading [ID] tags or prefixes within slots
    tags = []
    for raw in remaining:
        m = re.match(r'^(\[[^\]]+\])', raw)
        tags.append(m.group(1) if m else raw[:16])
    packed_tags = _bucketize(tags, 24)
    return (head + packed_tags)[:max_items]


def _sanitize_cc_obligations(
    raw_lines: list[str],
    valid_ob_ids: set[str],
    allowed_parts: set[str],
    task_arms: set[str],
) -> list[str]:
    """Ensure reusable CC ``correctness_obligations`` never inject foreign obligation IDs, parts, or arms."""
    foreign_parts = {p.lower() for p in (_KNOWN_ONTOLOGY_PARTS - allowed_parts)}
    foreign_tokens = set(foreign_parts)
    if 'telemetry' not in allowed_parts:
        foreign_tokens.update({'runtime_event_recorder', 'telemetry'})
    if 'expert-fetch' not in allowed_parts:
        foreign_tokens.update({'expert-fetch', 'expert_demand_predictor'})

    sanitized: list[str] = []
    for raw in raw_lines or []:
        txt = _clean_text(raw)
        if not txt:
            continue

        # Scrub parenthetical or inline foreign O<digits> citations not belonging to this task
        def _scrub_paren_obs(match: re.Match) -> str:
            inner = match.group(1)
            obs_found = re.findall(r'\bO\d+\b', inner)
            if obs_found and any(oid not in valid_ob_ids for oid in obs_found):
                # If the parenthetical is purely obligation IDs/slashes/commas, drop it cleanly
                if re.fullmatch(r'[\s,/;andorO0-9-]+', inner):
                    return ''
                cleaned_inner = re.sub(
                    r'\bO\d+(?:/O\d+)*\b',
                    lambda m2: m2.group(0) if all(x in valid_ob_ids for x in m2.group(0).split('/')) else '',
                    inner,
                )
                cleaned_inner = re.sub(r'\s+', ' ', cleaned_inner).strip(' ,;/')
                return f'({cleaned_inner})' if cleaned_inner else ''
            return match.group(0)

        txt = re.sub(r'\(([^)]*)\)', _scrub_paren_obs, txt)
        txt = re.sub(
            r'\bO\d+(?:/O\d+)*\b',
            lambda m: m.group(0) if all(x in valid_ob_ids for x in m.group(0).split('/')) else '',
            txt,
        )
        txt = re.sub(r'\s+', ' ', txt).strip(' ,;.')
        if not txt:
            continue

        # Drop clauses that reference foreign ontology parts or foreign on-<feature> arms
        clauses = [c.strip() for c in re.split(r'(?<=[.;])\s+', txt) if c.strip()]
        kept_clauses: list[str] = []
        for clause in clauses:
            low_c = clause.lower()
            if any(fp in low_c for fp in foreign_tokens):
                continue
            named_on_arms = set(re.findall(r'\bon-[a-z0-9-]+\b', low_c))
            if named_on_arms and not (named_on_arms <= {a.lower() for a in task_arms}):
                continue
            kept_clauses.append(clause)
        if kept_clauses:
            joined = ' '.join(kept_clauses)
            if not joined.endswith('.'):
                joined += '.'
            sanitized.append(joined)
    return sanitized


def _slug_id(raw: str) -> str:
    cleaned = re.sub(r'[^a-z0-9_]', '_', str(raw or '').lower())[:32].strip('_')
    return cleaned if cleaned and cleaned[0].isalpha() else ('s_' + (cleaned or 'out'))[:32]


def _unique_in_name(candidate: str, seen: set[str], producer_id: str) -> str:
    name = _slug_id(candidate)
    if name not in seen:
        seen.add(name)
        return name
    prefixed = _slug_id(f'{producer_id}_{name}')
    idx = 2
    cur = prefixed
    while cur in seen:
        suffix = f'_{idx}'
        cur = prefixed[:32 - len(suffix)] + suffix
        idx += 1
    seen.add(cur)
    return cur


def _has_tool_compiler(step: dict, capsules: dict) -> str | None:
    for cid in step.get('capsules') or []:
        cap = capsules.get(cid)
        if cap and not cap['builder'] and 'verify_pack' in cap['verifiers']:
            return cid
    return None


def _is_preflight_step(
    step: dict,
    unit_caps: set[str],
    *,
    cap_to_unit: dict[str, str] | None = None,
    preflight: dict[str, dict] | None = None,
    risks: dict[str, str] | None = None,
) -> bool:
    """True only for genuine hardware-portability preflight steps, never invariant-review or seed-prep steps."""
    if step.get('kind') not in {'inspect', 'investigate'}:
        return False
    sid = str(step.get('id') or '').lower()
    if sid.startswith('preflight_'):
        return True
    if any(tok in sid for tok in _NON_PREFLIGHT_STEP_TOKENS):
        return False
    scaps = [c for c in (step.get('capsules') or []) if c in unit_caps]
    if not scaps or not cap_to_unit or not preflight or not risks:
        return False
    matched_units = [cap_to_unit[c] for c in scaps if c in cap_to_unit]
    if not any(u in preflight for u in matched_units):
        return False
    if not any(c in risks for c in scaps):
        return False
    combined = f"{sid.replace('_', ' ')} {step.get('objective') or ''}".lower()
    return any(tok in combined for tok in _PREFLIGHT_HINT_TOKENS)


def _expand_merge_steps(steps: list[dict], ir: dict, units: dict, cap_to_unit: dict[str, str], catalog=None) -> list[dict]:
    """If a single `combine` merge step was declared with option M2/M3, expand it into staged sub-merges."""
    diffs = plan_ir.diff_units(units)
    merge_steps = [s for s in steps if s['kind'] == 'merge']
    if len(diffs) < 2 or len(merge_steps) != 1 or merge_steps[0]['id'] != 'combine':
        return steps
    option = (ir.get('merge') or {}).get('option', 'M1')
    m_opts = merge_options(diffs, interference(unit_components({u: units[u] for u in diffs}, catalog=catalog)))
    stages = (m_opts.get(option) or {}).get('stages') or []
    if len(stages) <= 1:
        return steps

    unit_to_integrate: dict[str, str] = {}
    for s in steps:
        if s['kind'] == 'integrate':
            for cid in s.get('capsules') or []:
                if cid in cap_to_unit and cap_to_unit[cid] in diffs:
                    unit_to_integrate[cap_to_unit[cid]] = s['id']
    if len(unit_to_integrate) < 2 or not (set(diffs) <= set(unit_to_integrate)):
        return steps

    combine_step = merge_steps[0]
    existing_ids = {s['id'] for s in steps}
    integrate_ids = set(unit_to_integrate.values())
    extra_combine_deps = [d for d in (combine_step.get('depends_on') or []) if d not in integrate_ids]
    expanded: list[dict] = []
    for mst in stages:
        mid = mst['id']
        if mid != 'combine' and mid in existing_ids:
            return steps
        deps = [unit_to_integrate.get(m, m) for m in mst['members']]
        is_final = mid == 'combine'
        if is_final:
            for extra in extra_combine_deps:
                if extra not in deps:
                    deps.append(extra)
        expanded.append(dict(
            combine_step if is_final else {},
            id=mid,
            kind='merge',
            objective=combine_step['objective'] if is_final else f'Intermediate staged merge for {", ".join(mst["members"])}.',
            depends_on=deps,
            capsules=list(combine_step.get('capsules') or ['factory.integration_skill', 'factory.source_workbench']),
        ))
    out: list[dict] = []
    for s in steps:
        if s is combine_step:
            out.extend(expanded)
        else:
            out.append(s)
    return out


def _toposort_with_priority(steps: list[dict], priority: list[list[str]], cap_to_unit: dict[str, str], capsules: dict) -> tuple[list[dict], dict[str, list[str]]]:
    unit_exec: dict[str, str] = {}
    for s in steps:
        if s['kind'] in {'integrate', 'build'}:
            for cid in s.get('capsules') or []:
                u = cap_to_unit.get(cid)
                if u and (capsules[cid]['builder'] or _has_tool_compiler(s, capsules)):
                    unit_exec.setdefault(u, s['id'])

    eff_deps = {s['id']: list(s.get('depends_on') or []) for s in steps}
    for before_u, after_u in priority:
        sb, sa = unit_exec.get(before_u), unit_exec.get(after_u)
        if sb and sa and sb != sa and sb not in eff_deps[sa]:
            eff_deps[sa].append(sb)

    by_id = {s['id']: s for s in steps}
    pending = {s['id']: set(eff_deps[s['id']]) for s in steps}
    done, ordered = set(), []
    while pending:
        ready = [s['id'] for s in steps if s['id'] in pending and pending[s['id']] <= done]
        if not ready:
            raise CompileError(['steps + priority contain a dependency cycle: ' + ', '.join(sorted(pending))])
        for sid in ready:
            ordered.append(by_id[sid])
            done.add(sid)
            del pending[sid]
    return ordered, eff_deps


def compile_plan_with_resolution(ir, selection, task_input, catalog=None):
    """(document, plan, derivation, cc_resolution) from Plan IR + task-driven CC resolution + TaskInput."""
    catalog = catalog or plan_catalog.load()
    found = plan_ir.problems(ir, selection, catalog=catalog)
    if found:
        raise CompileError(found)
    if 'unrealizable' in ir:
        raise CompileError([f'unrealizable: {ir["unrealizable"]["why"]}'])
    if 'missing_capabilities' in ir:
        missing = [m.get('part') or '?' for m in (ir.get('missing_capabilities') or [])]
        raise CompileError([f'missing_capabilities: CC Library build required for {missing}'])

    norm_ir, cc_resolution, res_problems = plan_ir.resolve_ir(ir, selection, catalog=catalog)
    if res_problems:
        raise CompileError(res_problems)

    capsules = catalog['capsules']
    units = plan_ir.units_of(norm_ir, selection)
    cap_to_unit = {cid: u for u, spec in units.items() for cid in spec['capsules']}
    unit_caps = set(cap_to_unit)

    raw_steps = _expand_merge_steps(list(norm_ir['steps']), norm_ir, units, cap_to_unit, catalog=catalog)
    ordered_steps, eff_deps = _toposort_with_priority(raw_steps, list(norm_ir.get('priority') or []), cap_to_unit, capsules)
    cc_hints = {step['id']: step.get('cc_hints', []) for step in ordered_steps}

    risks = {r['capsule']: r['detail'] for r in selection['risks']}
    preflight = {p['unit']: p for p in norm_ir.get('preflight', []) if p['add']}
    ec = req.constraints_info(task_input)
    allowed = set(ec['allowed_effects'])
    notes = list(ec['operational_notes'])
    obligations = req.obligations_list(task_input)
    meas = req.measurement_info(task_input)
    open_data = req.open_info(task_input)
    stays = req.stays_info(task_input)
    acted_through = req.acted_through_info(task_input)
    withheld = req.withheld_verdicts(task_input)
    withheld_by_id = {w['id']: w for w in withheld}
    misfit = req.misfit_info(task_input)
    ws_resources = req.workspace_resources_info(task_input)
    engine_meta = req.engine_info(task_input)
    engine_desc_status = engine_meta.get('description_status', '')
    engine_desc_stale = req.is_stale_description_status(engine_desc_status)
    dinfo = req.delivery_info(task_input)
    pinfo = req.pack_info(task_input)
    prov_meta = req.provenance_info(task_input)
    staged_pack_by_id = {p['pack_id']: p for p in pinfo['staged_packs'] if p.get('pack_id')}
    changed_parts_raw, relied_parts_raw, _ = req.scope_parts(task_input)
    pure_build = bool(selection.get('no_code_change')) or req.is_pure_build_or_delivery_task(task_input)
    part_takes_need: dict[str, str] = {}
    part_why_blob: dict[str, str] = {}
    for p in [*changed_parts_raw, *relied_parts_raw, *acted_through['parts']]:
        if not isinstance(p, dict) or not p.get('node_type'):
            continue
        pname = str(p['node_type'])
        part_why_blob[pname] = f"{p.get('why') or ''} {p.get('meaning') or ''}".lower()
        pchange = p.get('change')
        if isinstance(pchange, dict) and pchange.get('takes_from_need'):
            part_takes_need[pname] = str(pchange['takes_from_need'])
    allowed_task_parts = {
        *(str(p.get('node_type')) for p in changed_parts_raw if p.get('node_type')),
        *(str(p.get('node_type')) for p in relied_parts_raw if p.get('node_type')),
        *acted_through['part_names'],
    }
    valid_ob_ids = {str(o['id']) for o in obligations if o.get('id')}
    task_arm_ids = {str(a['id']) for a in meas['arms'] if a.get('id')}
    req_ids_map = req.ids(task_input)

    def _ob_kind(ob: dict) -> str:
        deliv = ob.get('deliverable')
        return str(deliv.get('kind') or '') if isinstance(deliv, dict) else ''

    def _is_pack_ob(ob: dict) -> bool:
        vb = str(ob.get('verifiable_by') or '')
        oid = str(ob.get('id') or '')
        return vb.startswith('weights.') or 'pack' in oid or 'census' in oid

    desc_obs = [o for o in obligations if _ob_kind(o) == 'description']
    source_obs = [
        o for o in obligations
        if _ob_kind(o) == 'source_change'
        or o.get('form') == 'invariant'
        or o.get('judged_by') == 'review'
        or (str((o.get('from') or {}).get('item') or '') in {'OPT-OFF', 'OPT-ON'})
    ]
    build_obs = [
        o for o in obligations
        if _ob_kind(o) == 'build'
        or (o.get('from') or {}).get('requirement') == 'c-mem'
        or 'memory' in str(o['id']).lower()
        or 'smoke' in str(o['id']).lower()
    ]
    eval_obs = [
        o for o in obligations
        if _ob_kind(o) == 'evidence'
        or o.get('form') in {'bound', 'report'}
    ]
    all_req_ids = list(req_ids_map['all_criteria'])
    revision = (selection.get('engine_revision') or '')[:9]
    model_name = (selection.get('subject') or {}).get('model', {}).get('name', 'target model')
    target_profile = (selection.get('target') or {}).get('profile', 'target')
    selected_reasons = {b['capsule']: b['why'] for b in norm_ir['selected_capsules']}
    step_binding_by_id = {b['step_id']: b for b in cc_resolution.get('step_bindings', [])}

    ancestors: dict[str, set[str]] = {}
    for st in ordered_steps:
        p = list(eff_deps[st['id']])
        ancestors[st['id']] = set(p) | {a for dep in p for a in ancestors.get(dep, ())}

    diff_step_ids = {s['id'] for s in ordered_steps if s['kind'] in {'integrate', 'merge', 'tune'}}

    def _step_has_diff_ancestor(step_id: str) -> bool:
        return bool(ancestors.get(step_id, set()) & diff_step_ids)

    def _is_non_engine_prep_build(s: dict) -> bool:
        if s.get('kind') != 'build' or _has_tool_compiler(s, capsules):
            return False
        if _step_has_diff_ancestor(s['id']):
            return False
        s_outs = s.get('outputs') or []
        if any(isinstance(o, dict) and o.get('kind') in {'source_bundle', 'image'} for o in s_outs):
            return False
        sid_low = str(s.get('id') or '').lower()
        obj_low = str(s.get('objective') or '').lower()
        combined = f'{sid_low} {obj_low}'
        prep_tokens = (
            'prepare_model', 'model_file', 'model_input', 'model_asset',
            'safetensor', 'ranking', 'seed_profile', 'calibration',
            'fixture', 'dataset', 'instrument',
        )
        if any(tok in combined for tok in prep_tokens):
            return True
        return 'prepare' in sid_low and 'engine' not in sid_low and 'binary' not in obj_low

    all_engine_build_ids = [
        st['id'] for st in ordered_steps
        if st['kind'] == 'build' and not _has_tool_compiler(st, capsules) and not _is_non_engine_prep_build(st)
    ]

    def _is_reference_build(s: dict) -> bool:
        if s.get('kind') != 'build' or _has_tool_compiler(s, capsules) or _is_non_engine_prep_build(s):
            return False
        if pure_build and len(all_engine_build_ids) <= 1:
            return False
        sid_low = str(s.get('id') or '').lower()
        obj_low = str(s.get('objective') or '').lower()
        if any(tok in sid_low for tok in ('reference', 'baseline', 'stock', 'control', 'unchanged')):
            if pure_build:
                return any(
                    other_id != s['id']
                    and not any(t in other_id.lower() for t in ('reference', 'baseline', 'stock', 'control'))
                    for other_id in all_engine_build_ids
                )
            return not _step_has_diff_ancestor(s['id'])
        if not pure_build and not _step_has_diff_ancestor(s['id']):
            ref_phrases = (
                'stock', 'unchanged', 'unmodified', 'reference arm',
                'reference binary', 'reference engine', 'baseline binary', 'baseline engine',
            )
            return any(tok in obj_low for tok in ref_phrases)
        return False

    candidate_engine_builds = [
        s['id'] for s in ordered_steps
        if s['kind'] == 'build'
        and not _has_tool_compiler(s, capsules)
        and not _is_non_engine_prep_build(s)
        and not _is_reference_build(s)
    ]
    tool_builds = [
        s['id'] for s in ordered_steps
        if s['kind'] == 'build' and _has_tool_compiler(s, capsules)
    ]

    log, nodes, problems = [], [], []

    def derive(node_id, rule, detail):
        log.append(dict(node=node_id, rule=rule, detail=detail))

    derive('cc_resolution', 'task_driven_selection',
           f"mode={cc_resolution['selection_mode']}, resolved={[r['part'] + '->' + r['capsule'] for r in cc_resolution['part_resolutions']]}")
    for opt_gap in (cc_resolution.get('optional_gaps') or []):
        derive(
            'cc_resolution',
            'optional_gap_skipped',
            f"part={opt_gap.get('part')!r}, feature={opt_gap.get('requested_feature')!r} (skipped optional missing CC)",
        )
    step_branches = {
        s['id']: s['branch']
        for s in ordered_steps
        if isinstance(s.get('branch'), str) and s['branch']
    }
    derive('steps', 'autonomous_topology', f'{len(ordered_steps)} steps: ' + ' -> '.join(s['id'] for s in ordered_steps))
    derive(
        'intent_seam',
        'contract_consumption',
        f"stays={len(stays)}, withheld={[w['id'] for w in withheld]}, "
        f"needs={[n.get('id') for n in open_data['needs']]}, "
        f"target_defects={len(open_data['target_defects'])}, "
        f"undecided={[u.get('id') for u in open_data['undecided']]}, "
        f"misfit={[m['id'] for m in misfit]}, "
        f"acted_through={acted_through['part_names']} ({acted_through['status'] or 'clean'}), "
        f"engine_description_status={engine_desc_status or 'unspecified'}",
    )
    if dinfo['declared']:
        derive(
            'delivery',
            'contract_delivery_policy',
            f"mode={dinfo['mode']}, deliveries={dinfo['min_deliveries']}..{dinfo['max_deliveries']}, distinct={dinfo['distinct']}",
        )
    if prov_meta.get('stock_report_ref') or prov_meta.get('shared_stock_policy'):
        ref_lbl = (prov_meta.get('stock_report_ref') or {}).get('ref') or (prov_meta.get('stock_report_ref') or {}).get('digest') or 'none'
        policy_mode = (prov_meta.get('shared_stock_policy') or {}).get('mode') or 'default'
        derive('provenance', 'stock_policy', f"stock_report_ref={ref_lbl}, shared_stock_policy={policy_mode} (Lab Manager owns reuse)")
    if prov_meta.get('parent'):
        p_obj = prov_meta['parent']
        derive(
            'provenance',
            'parent_lineage',
            f"parent_commit={p_obj.get('commit') or 'unset'}, stock_revision={prov_meta.get('stock_revision') or 'unset'}, "
            f"parent_arm={p_obj.get('arm_id') or prov_meta['comparison_policy'].get('parent_arm') or 'unset'}",
        )

    def authority(key, step_key, tools, ws_override=None):
        effects = {'process.exec'}
        workspace = ws_override or WORKSPACE[step_key]
        effects |= {'workspace.read'} if workspace in {'read', 'write'} else set()
        effects |= {'workspace.write'} if workspace == 'write' else set()
        for tool in tools:
            effects.update(plan_catalog.capability(catalog, tool)['changes'])
        if effects - allowed:
            problems.append(f'infeasible_authority: step {key} needs {sorted(effects - allowed)}, '
                            f'which the task does not allow')
        derive(key, 'authority', f'{sorted(effects)} from {tools or "its outputs"}; workspace {workspace}')
        return dict(effects=sorted(effects), workspace=workspace)

    def limits(key, step_key, step_limits=None):
        defaults = dict(DEFAULT_LIMITS[step_key])
        values = dict(defaults)
        for src in (step_limits or {}, (norm_ir.get('limits') or {}).get(key) or {}):
            for field, value in src.items():
                if field in defaults and value > defaults[field]:
                    problems.append(f'limits/{key}/{field}: {value} loosens the default {defaults[field]}; limits may only tighten')
                else:
                    values[field] = value
        tightened = bool(step_limits or (norm_ir.get('limits') or {}).get(key))
        derive(key, 'limits', f'{values} (defaults for {step_key}{", tightened by the plan" if tightened else ""})')
        return values

    resource_gate_notes: dict[str, list[str]] = {}

    def node(key, kind, step_key, objective, predecessors, inputs, outputs, checks, requirement_ids, helpful,
             extra_evidence=(), step_limits=None, step_criteria=None, ws_override=None):
        extra = [_clean_text(c) for c in (list(step_criteria or []) + list((norm_ir.get('criteria') or {}).get(key, []))) if _clean_text(c)]
        gate_notes = [_clean_text(c) for c in resource_gate_notes.get(key, []) if _clean_text(c)]
        if outputs:
            outputs[0]['criteria'] = _pack_criteria(extra, list(outputs[0].get('criteria', [])) + gate_notes)
            for secondary in outputs[1:]:
                secondary['criteria'] = _pack_criteria([], secondary.get('criteria', []))
        evidence = list(dict.fromkeys(EVIDENCE[step_key] + list(extra_evidence)))
        helpful = list(dict.fromkeys(c for c in helpful if c in capsules))
        eligible = [c for c in helpful if capsules[c]['checker'] is not None][:24]
        helpful = list(dict.fromkeys([*cc_hints.get(key, []), *helpful]))
        if not eligible and (capsules.get('factory.source_workbench') or {}).get('checker') is not None:
            eligible = ['factory.source_workbench']
        ccs = {}
        for check in checks:
            tool = check['tool']
            cc, _, name = tool.rpartition('.')
            if name not in (capsules[cc]['checker'] or []):
                problems.append(f'{key}: {tool} has no checker-only declaration and usable checker kit')
                continue
            output = check['output']
            entry = ccs.setdefault(cc, dict(cc=cc, outputs=[], checker=dict(tools=[])))
            if output not in entry['outputs']:
                entry['outputs'].append(output)
            row = dict(tool=tool, outputs=[output], stage=check['stage'])
            for field in ('inputs', 'seal'):
                if field in check:
                    row[field] = check[field]
            entry['checker']['tools'].append(row)
        if not eligible:
            problems.append(f'{key}: no eligible CC with a usable checker kit for scheduler binding')
        entry = dict(
            node_id=key, kind=kind, stage='preliminary', objective=_clip(objective)[:300],
            requirement_ids=sorted(set(requirement_ids))[:40],
            predecessors=list(dict.fromkeys(predecessors)), inputs=inputs[:MAX_NODE_INPUTS], outputs=outputs,
            evidence_obligations=evidence, node_limits=limits(key, step_key, step_limits),
            authority_ceiling=authority(
                key, step_key, sorted({r['tool'] for cc in ccs.values() for r in cc['checker']['tools']}),
                ws_override=ws_override,
            ),
            work=dict(helpful_ccs=helpful[:12], eligible_ccs=eligible),
            ccs=list(ccs.values()), verifier=dict(review=default_node_review(kind, outputs, evidence)), hands_to='',
            slots=[dict(id='bind', at='ccs', kind='ccs',
                        **{'from': 'Choose from work.eligible_ccs using the catalog and prior node evidence.'})],
            briefing=dict(summary=_clip(objective)[:300]),
        )
        if not entry['predecessors']:
            entry.pop('predecessors')
        if not entry['requirement_ids']:
            entry.pop('requirement_ids')
        branch_id = step_branches.get(key)
        if branch_id:
            entry['branch'] = branch_id
            derive(key, 'worktree_branch', f'branch={branch_id} (Option B lock checkout:{branch_id})')
        nodes.append(entry)
        derive(key, 'requirements', f'{entry.get("requirement_ids", [])}')
        return entry

    def _matching_ac(capsule_id, is_pack=False):
        matched = [o for o in obligations if str(o.get('verifiable_by') or '').startswith(capsule_id + '.')]
        if matched:
            return matched
        if is_pack:
            return [o for o in obligations if _is_pack_ob(o)]
        part_hints = _part_keywords(capsule_id)
        core = [o for o in source_obs if not o.get('verifiable_by') and not _is_pack_ob(o)]
        if part_hints:
            focused = [
                o for o in core
                if _ob_kind(o) == 'source_change'
                or o.get('form') == 'invariant'
                or str((o.get('from') or {}).get('part') or '') in part_hints
                or str((o.get('from') or {}).get('item') or '') == 'OPT-ON'
            ]
            if focused:
                return focused
        return core

    def _part_keywords(capsule_id: str) -> set[str]:
        low = capsule_id.lower()
        found_parts: set[str] = set()
        if 'cache' in low or 'residency' in low or 'preload' in low:
            found_parts.update({'residency-policy', 'expert-cache'})
        if 'predictor' in low or 'prefetch' in low or 'streaming' in low:
            found_parts.update({'expert-fetch', 'storage-reader', 'expert-source'})
        if 'event_recorder' in low or 'telemetry' in low or 'recorder' in low:
            found_parts.add('telemetry')
        if 'placement' in low:
            found_parts.add('placement')
        if 'batch_layout' in low:
            found_parts.add('batch-layout')
        if found_parts:
            found_parts.add('configuration')
        return found_parts

    def _step_tokens(text: str) -> set[str]:
        return {
            t for t in re.findall(r'[a-z0-9]+', (text or '').lower())
            if len(t) > 3 and t not in _STEP_STOP_WORDS
        }

    def _has_smoke_step_id(raw_sid: str) -> bool:
        s = str(raw_sid or '').strip().lower()
        if any(bad in s for bad in ('after_smoke', 'post_smoke', 'non_smoke', 'no_smoke', 'beyond_smoke')):
            return False
        return (
            s == 'smoke'
            or s.startswith(('smoke_', 'verify_smoke', 'run_smoke', 'check_smoke', 'test_smoke'))
            or s.endswith('_smoke')
        )

    non_smoke_eval_steps = [
        s['id']
        for s in ordered_steps
        if s.get('kind') in {'measure', 'accept'} and not _has_smoke_step_id(s.get('id', ''))
    ]

    def _is_explicit_smoke_step(step: dict) -> bool:
        """True ONLY for a dedicated pre-evaluation smoke-fixture check step, never a formal arm/metric node."""
        skind = str(step.get('kind') or '')
        if skind not in {'measure', 'inspect', 'investigate'}:
            return False
        sid_low = str(step.get('id') or '').lower()
        if not _has_smoke_step_id(sid_low):
            return False
        if skind == 'measure' and (len(task_arm_ids) >= 2 or bool(meas['observed'])) and not non_smoke_eval_steps:
            return False
        obj_low = str(step.get('objective') or '').lower()
        blob = f'{sid_low.replace("_", " ")} {obj_low}'
        if any(
            p in blob
            for p in (
                'full target workload', 'production acceptance', 'final delivery acceptance',
                'across all arms', 'all arms', 'across arms', 'across reference',
                'after smoke', 'once smoke', 'once the smoke', 'when smoke', 'following smoke',
            )
        ):
            return False
        mentioned_arms = {aid for aid in task_arm_ids if re.search(rf'\b{re.escape(aid.lower())}\b', blob)}
        if len(mentioned_arms) >= 2:
            return False
        blob_toks = _step_tokens(blob)
        for mid in meas['observed']:
            m_low = mid.lower()
            m_bare = m_low.removeprefix('c-')
            if m_low in blob or (len(m_bare) >= 3 and m_bare in blob_toks):
                return False
        return True

    def _is_qualification_step(step: dict) -> bool:
        skind = str(step.get('kind') or '')
        if skind not in {'inspect', 'investigate', 'decide', 'measure'}:
            return False
        blob = f"{step.get('id') or ''} {step.get('objective') or ''}".lower()
        return bool(re.search(r'\bqualif(?:y|ication|ied)\b|\bscreen(?:ing)?\b|\baudit\b', blob))

    task_obj_low = req.objective_text(task_input).lower()

    def _attach_workspace_resources(step: dict, inputs: list[dict]) -> list[dict]:
        if not ws_resources or len(inputs) >= MAX_NODE_INPUTS:
            return inputs
        sid = str(step.get('id') or '')
        skind = str(step.get('kind') or '')
        sneeds = {str(x) for x in (step.get('needs') or []) if str(x).strip()}
        sparts = {str(x) for x in (step.get('parts') or []) if str(x).strip()}
        implied_needs = {part_takes_need[p] for p in sparts if p in part_takes_need}
        part_context = ' '.join(part_why_blob.get(p, '') for p in sparts)
        raw_blob = f"{sid} {step.get('objective') or ''} {' '.join(sneeds)} {part_context}".lower()
        seen_names = {i['name'] for i in inputs}
        seen_from = {i['from'] for i in inputs}
        out = list(inputs)
        smoke_step = _is_explicit_smoke_step(step)
        qual_step = _is_qualification_step(step)
        step_notes = resource_gate_notes.setdefault(sid, [])

        for r in ws_resources:
            rid = r['id']
            ref = f'contract:{rid}'
            if ref in seen_from:
                continue
            rkind = str(r.get('kind') or '')
            rrole = str(r.get('role') or '')
            for_need = str(r.get('satisfies_need') or r.get('for_need') or '')
            qstat = str(r.get('qualification_status') or 'eligible')
            prod_ok = bool(r.get('production_eligible', True))

            matched = (
                rid.lower() in raw_blob
                or bool(for_need and (for_need in sneeds or for_need in implied_needs or for_need.lower() in raw_blob))
                or (rkind == 'document' and skind in {'inspect', 'integrate'} and rid.lower() in task_obj_low)
            )
            if not matched and rkind == 'dataset' and skind in {'measure', 'accept', 'report'}:
                if rrole == 'speed_prompts' and any(w in raw_blob for w in ('speed', 'prompt', 'ttft', 'decode')):
                    matched = True
                elif rrole == 'quality_eval' and any(w in raw_blob for w in ('quality', 'gsm8k', 'ruler', 'eval')):
                    matched = True
                elif rrole == 'calibration_ranking' and any(w in raw_blob for w in ('ranking', 'preload', 'calibration')):
                    matched = True
            if not matched:
                continue

            if rkind == 'code_dir' and r.get('mutable'):
                derive(
                    sid,
                    'workspace_resource_mutable',
                    f"mutable code_dir {rid} (dirty={r.get('dirty', False)}) noted without immutable contract input pin",
                )
                step_notes.append(
                    f"[workspace_code_dir:{rid}] Local mutable workspace snapshot (dirty={r.get('dirty', False)}); not pinned as immutable input."
                )
                continue

            if not prod_ok:
                if qstat in {'smoke_only', 'partial'}:
                    if qstat == 'smoke_only' and smoke_step and rid.lower() in raw_blob:
                        in_name = _unique_in_name(rid, seen_names, 'contract')
                        out.append(dict(name=in_name, **{'from': ref}))
                        seen_from.add(ref)
                        derive(
                            sid,
                            'workspace_resource_bound',
                            f"bound {qstat} dataset {rid} to explicit smoke step {sid} (non-production scope)",
                        )
                        step_notes.append(
                            f"[resource_scope:{rid}] Dataset {rid} is {qstat} (non-production); valid for smoke verification only."
                        )
                    else:
                        derive(
                            sid,
                            'workspace_resource_blocked',
                            f"blocked {qstat} dataset {rid} (need={for_need or 'none'}) from formal {skind} node {sid}",
                        )
                        step_notes.append(
                            f"[resource_gate:{rid}] Blocked {qstat} dataset (need={for_need or 'input'}) from formal {skind} node; requires production-qualified dataset."
                        )
                        continue
                elif qstat == 'needs_qualification':
                    if qual_step:
                        in_name = _unique_in_name(rid, seen_names, 'contract')
                        out.append(dict(name=in_name, **{'from': ref}))
                        seen_from.add(ref)
                        derive(
                            sid,
                            'workspace_resource_bound',
                            f"bound needs_qualification dataset {rid} to qualification step {sid}",
                        )
                        step_notes.append(
                            f"[resource_qualification:{rid}] Qualify dataset {rid} ({for_need or 'input'}) before production measurement or acceptance."
                        )
                    else:
                        derive(
                            sid,
                            'workspace_resource_blocked',
                            f"blocked unqualified dataset {rid} (status=needs_qualification) from {skind} node {sid}",
                        )
                        step_notes.append(
                            f"[resource_gate:{rid}] Dataset {rid} requires qualification (needs_qualification) before binding to {skind}."
                        )
                        continue
                if len(out) >= MAX_NODE_INPUTS:
                    break
                continue

            in_name = _unique_in_name(rid, seen_names, 'contract')
            out.append(dict(name=in_name, **{'from': ref}))
            seen_from.add(ref)
            derive(sid, 'workspace_resource_bound', f"bound {rkind or 'resource'} {rid} (role={rrole or 'default'})")
            if len(out) >= MAX_NODE_INPUTS:
                break
        return out

    def _matched_needs_for_step(step: dict, *, default_kinds: set[str] = frozenset()) -> list[dict]:
        if not open_data['needs']:
            return []
        sneeds = {str(x) for x in (step.get('needs') or []) if str(x).strip()}
        sparts = {str(x) for x in (step.get('parts') or []) if str(x).strip()}
        raw_blob = ' '.join([
            str(step.get('id') or ''),
            str(step.get('objective') or ''),
            *sneeds,
            *sparts,
            *[str(c) for c in (step.get('criteria') or [])],
        ]).lower()
        step_toks = _step_tokens(raw_blob)
        matched_n: list[dict] = []
        for n in open_data['needs']:
            nid = str(n.get('id') or '')
            nkind = str(n.get('need') or '')
            prod_part = str(n.get('produced_by_node_type') or '')
            for_req = str(n.get('for_requirement') or '')
            n_toks = _step_tokens(f"{nid} {n.get('says') or ''} {for_req}")
            if (
                nid in sneeds
                or (nid and nid.lower() in raw_blob)
                or (prod_part and prod_part in sparts)
                or (for_req and for_req.lower() in raw_blob)
                or (nkind in default_kinds and n.get('met') is not True)
                or len(step_toks & n_toks) >= 2
            ):
                matched_n.append(n)
        return matched_n

    def _step_specific_eval_items(step: dict) -> tuple[list[str], list[str], list[str]]:
        """Build distinct, step-targeted ``(priority_criteria, detail_criteria, requirement_ids)``."""
        sid = step['id']
        skind = step['kind']
        sparts = {str(x) for x in (step.get('parts') or []) if str(x).strip()}
        sneeds = {str(x) for x in (step.get('needs') or []) if str(x).strip()}
        raw_text = ' '.join([
            sid.replace('_', ' '),
            str(step.get('objective') or ''),
            str(step.get('feature') or ''),
            *sparts,
            *sneeds,
            *[str(c) for c in (step.get('criteria') or [])],
        ])
        low_text = raw_text.lower()
        step_toks = _step_tokens(raw_text)
        explicit_obs = set(re.findall(r'\bO\d+\b', raw_text))
        mentioned_arms = {aid for aid in task_arm_ids if re.search(rf'\b{re.escape(aid.lower())}\b', low_text)}
        mentioned_metrics = {
            mid for mid in meas['observed']
            if mid.lower() in low_text or mid.lower().removeprefix('c-') in step_toks
        }

        priority_c = [f"[{sid}] ({skind}) {step['objective']}"]
        detail_c: list[str] = []
        req_ids: list[str] = []

        # Match obligations specifically relevant to this step's kind, parts, arms, metrics, and tokens
        scored_obs: list[tuple[int, int, dict]] = []
        for idx, ob in enumerate(obligations):
            oid = str(ob['id'])
            oform = str(ob.get('form') or '')
            okind = _ob_kind(ob)
            opart = str((ob.get('from') or {}).get('part') or '')
            oreq = str((ob.get('from') or {}).get('requirement') or '')
            oarms = {str(a) for a in (ob.get('arms') or [])}
            odeps = {str(d) for d in (ob.get('depends_on') or [])}
            is_withheld = oid in withheld_by_id
            ob_toks = _step_tokens(f"{oid} {ob.get('statement') or ''} {opart} {oreq}")

            score = 0
            if oid in explicit_obs:
                score += 20
            if sparts and opart in sparts:
                score += 6
            if sneeds and (sneeds & odeps):
                score += 6
            if mentioned_metrics and oreq in mentioned_metrics:
                score += 6
            if mentioned_arms and (mentioned_arms & oarms):
                score += 4
            overlap_cnt = len(step_toks & ob_toks)
            score += min(6, overlap_cnt * 2)

            if skind == 'measure':
                if okind == 'evidence' or oform == 'bound':
                    score += 2
                elif oform == 'report':
                    score -= 2
            elif skind == 'accept':
                if oform in {'invariant', 'bound'} or is_withheld:
                    score += 2
            elif skind == 'report':
                if oform == 'report' or (is_withheld and withheld_by_id[oid]['until_then'] == 'report'):
                    score += 4
            elif skind == 'decide':
                if is_withheld:
                    score += 6
            elif skind == 'tune':
                if oform == 'bound':
                    score += 3
            elif skind in {'inspect', 'investigate'}:
                if okind == 'description' or ( 'invariant' in low_text and oform == 'invariant'):
                    score += 4

            min_threshold = 4 if skind in {'inspect', 'investigate', 'decide', 'tune'} else 3
            if score >= min_threshold:
                scored_obs.append((score, -idx, ob))

        scored_obs.sort(reverse=True)
        matched_obs = [ob for _, _, ob in scored_obs]

        # Kind-specific fallback only if zero obligations matched token/part/metric/arm filters
        if not matched_obs and skind in {'measure', 'accept', 'report', 'tune'}:
            if skind == 'report':
                matched_obs = [o for o in obligations if o.get('form') == 'report'] or eval_obs[:4]
            elif skind == 'accept':
                matched_obs = [o for o in obligations if o.get('form') in {'invariant', 'bound'} and _ob_kind(o) == 'evidence'] or eval_obs[:4]
            elif skind == 'measure':
                matched_obs = [o for o in eval_obs if o.get('form') != 'report'] or eval_obs[:4]
            elif skind == 'tune':
                matched_obs = [o for o in obligations if o.get('form') == 'bound'][:4]

        for ob in matched_obs:
            oid = str(ob['id'])
            req_ids.append(oid)
            if oid in withheld_by_id:
                w = withheld_by_id[oid]
                detail_c.append(
                    f"[{oid}] (withheld->{','.join(w['withheld'])}, until_then={w['until_then']}) "
                    f"{w['rule_once_decided'] or ob['statement']}"
                )
            else:
                detail_c.append(f"[{oid}] ({ob.get('form')}) {ob['statement']}")

        # Metrics relevant to this step
        if skind in {'measure', 'accept', 'report'}:
            target_metrics = list(mentioned_metrics) if mentioned_metrics else (
                list(meas['observed'].keys()) if skind in {'measure', 'report'} else []
            )
            for mid in target_metrics:
                if mid in meas['observed']:
                    mspec = meas['observed'][mid]
                    req_ids.append(mid)
                    detail_c.append(
                        f"[{mid}] ({mspec.get('kind')}, {mspec.get('polarity', 'none')}) {mspec.get('quantity')}"
                    )

        # Open needs relevant to this step
        default_need_kinds = {'instrument'} if skind == 'measure' else set()
        for n in _matched_needs_for_step(step, default_kinds=default_need_kinds):
            detail_c.append(f"[{n['id']}] (need:{n.get('need') or 'input'}, met={n.get('met')}) {n.get('says') or n['id']}")

        # Decide steps surface undecided items + withheld gates explicitly
        if skind == 'decide':
            for u in open_data['undecided']:
                uid = str(u.get('id') or 'U-open')
                if uid.lower() in low_text or not explicit_obs:
                    q = u.get('question') or '; '.join(str(s) for s in (u.get('says') or []))
                    detail_c.append(f"[{uid}] (undecided) {q}")
            for w in withheld:
                if w['id'] not in req_ids:
                    req_ids.append(w['id'])
                    detail_c.append(
                        f"[{w['id']}] (withheld->{','.join(w['withheld'])}, until_then={w['until_then']}) "
                        f"{w['rule_once_decided'] or w['statement']}"
                    )

        # Invariant review / boundary inspection steps also surface stays
        if skind in {'inspect', 'investigate', 'accept'} and ('invariant' in low_text or 'stays' in low_text or 'boundary' in low_text):
            for s in stays:
                if not sparts or s['part'] in sparts:
                    detail_c.append(f"[stays:{s['part']}] {s['summary']}")

        return priority_c, detail_c, list(dict.fromkeys(req_ids))

    node_by_id: dict[str, dict] = {}
    diff_units_covered: dict[str, list[str]] = {}
    pairs_map = {frozenset((p['a'], p['b'])): p for p in interference(unit_components(units, catalog))}
    merge_ids = [s['id'] for s in ordered_steps if s['kind'] == 'merge']

    def _pull_inputs(consumer_kind: str, preds: list[str], *, preferred_kinds: tuple[str, ...] | None = None,
                     all_matching: bool = False, skip_ports: set[str] | None = None) -> list[dict]:
        accepted = plan_checks.ACCEPTS[consumer_kind]
        seen: set[str] = set()
        pulled: list[dict] = []
        for pid in preds:
            pnode = node_by_id.get(pid)
            if not pnode:
                continue
            outs = [o for o in pnode.get('outputs', []) if o['kind'] in accepted and o['name'] not in (skip_ports or ())]
            if preferred_kinds:
                ranked = [o for k in preferred_kinds for o in outs if o['kind'] == k]
                outs = ranked or outs
            if not outs:
                continue
            chosen = outs if all_matching else [outs[0]]
            for out in chosen:
                in_name = _unique_in_name(out['name'], seen, pid)
                pulled.append(dict(name=in_name, **{'from': f'{pid}.{out["name"]}'}))
        return pulled

    for step in ordered_steps:
        sid = step['id']
        skind = step['kind']
        preds = list(eff_deps[sid])
        ancestors[sid] = set(preds) | {a for p in preds for a in ancestors.get(p, ())}
        scaps = list(step.get('capsules') or [])
        if pure_build:
            blocked_scaps = [
                c for c in scaps
                if not plan_ir.is_allowed_no_code_change_cc(c, capsules.get(c), step_kind=skind)
            ]
            if blocked_scaps:
                derive(sid, 'pure_build_cc_gate', f'filtered source-changing/disallowed capsules {blocked_scaps} on no-code-change task')
            scaps = [
                c for c in scaps
                if plan_ir.is_allowed_no_code_change_cc(c, capsules.get(c), step_kind=skind)
            ]
        ws_ovr = step.get('workspace')
        s_lim = step.get('limits')
        s_crit = step.get('criteria')
        raw_outs = step.get('outputs')

        derive(sid, 'step', f'kind={skind}, depends_on={preds}, capsules={scaps}')
        if sid in step_binding_by_id:
            sb = step_binding_by_id[sid]
            derive(sid, 'cc_resolution', f"source={sb['resolution_source']}, parts={sb['requested_parts']}, bound={sb['bound_ccs']}")

        if _is_preflight_step(step, unit_caps, cap_to_unit=cap_to_unit, preflight=preflight, risks=risks):
            matched_units = [cap_to_unit[c] for c in scaps if c in cap_to_unit]
            unit_lbl = matched_units[0] if matched_units else sid
            detail = '; '.join(risks[c] for c in scaps if c in risks) or (preflight.get(unit_lbl) or {}).get('why', step['objective'])
            inputs = _attach_workspace_resources(
                step,
                _pull_inputs('inspect', preds) or [dict(name='source', **{'from': 'task:source'})],
            )
            pf_criteria = [
                _clip(step['objective']),
                _clip(f'States whether the capsule method, source anchors and build settings apply to {target_profile} ({detail}), citing the files read.'),
                'Names every target adaptation needed beyond the capsule method, or states that none is needed.',
            ]
            outputs = [dict(name='applicability', kind='evidence', criteria=pf_criteria)]
            if raw_outs:
                outputs = [dict(name=o.get('name') or o.get('port'), kind=o['kind'], criteria=pf_criteria) for o in raw_outs]
            entry = node(
                sid, 'inspect', 'preflight', step['objective'], preds, inputs, outputs,
                [], [],
                scaps + HELPFUL['inspect'], step_limits=s_lim, step_criteria=s_crit, ws_override=ws_ovr,
            )
            if unit_lbl in preflight:
                derive(sid, 'choice', f'preflight added: {preflight[unit_lbl]["why"]}')
            node_by_id[sid] = entry
            continue

        if skind == 'inspect':
            inputs = _attach_workspace_resources(
                step,
                _pull_inputs('inspect', preds) if preds else [dict(name='source', **{'from': 'task:source'})],
            )
            is_root_inspect = (not preds) or sid == 'inspect_engine'
            if is_root_inspect:
                desc_ids = [str(o['id']) for o in desc_obs]
                inspect_priority = [f"[{sid}] {step['objective']}"]
                inspect_detail = [f"[{o['id']}] {o['statement']}" for o in desc_obs] or [
                    f'Names engine revision {revision}, target {target_profile}, and source anchors for {", ".join(sorted(units)) or "scoped parts"}.'
                ]
                if engine_desc_stale:
                    inspect_detail.append(
                        f"[description_status] Engine ontology description is {engine_desc_status}; "
                        f"verify source file anchors, symbols, and call paths directly against pinned commit {revision}."
                    )
                if acted_through['status']:
                    inspect_detail.append(
                        f"[acted_through] {acted_through['status']}; confirm acted-through call boundaries in pinned source."
                    )
                for n in _matched_needs_for_step(step, default_kinds={'description'}):
                    inspect_detail.append(
                        f"[{n['id']}] (need:{n.get('need') or 'description'}, met={n.get('met')}) {n.get('says') or n['id']}"
                    )
                for d in open_data['target_defects']:
                    inspect_detail.append(f"[defect:{d.get('about') or 'target'}] {d.get('says') or d.get('quote') or ''}")
                packed_inspect = _pack_criteria(inspect_priority, inspect_detail)
                outputs = [dict(name='engine_map', kind='evidence', criteria=packed_inspect)]
                if raw_outs:
                    outputs = [dict(name=o.get('name') or o.get('port'), kind=o['kind'], criteria=packed_inspect) for o in raw_outs]
                entry = node(
                    sid, 'inspect', 'inspect', step['objective'], preds, inputs, outputs,
                    [], desc_ids,
                    scaps + HELPFUL['inspect'], step_limits=s_lim, step_criteria=s_crit, ws_override=ws_ovr,
                )
            else:
                p_items, d_items, step_reqs = _step_specific_eval_items(step)
                packed_sec = _pack_criteria(p_items, d_items)
                default_out_name = _slug_id(f'{sid}_notes')
                outputs = [dict(name=default_out_name, kind='evidence', criteria=packed_sec)]
                if raw_outs:
                    outputs = [dict(name=_slug_id(o.get('name') or o.get('port')), kind=o['kind'], criteria=packed_sec) for o in raw_outs]
                entry = node(
                    sid, 'inspect', 'inspect', step['objective'], preds, inputs, outputs,
                    [], step_reqs,
                    scaps + HELPFUL['inspect'], step_limits=s_lim, step_criteria=s_crit, ws_override=ws_ovr,
                )
            node_by_id[sid] = entry
            continue

        if skind == 'integrate':
            diff_caps = [cid for cid in scaps if capsules[cid]['builder']]
            inputs = _attach_workspace_resources(
                step,
                _pull_inputs('integrate', preds, preferred_kinds=('diff', 'evidence')),
            )
            sparts = {str(x) for x in (step.get('parts') or []) if str(x).strip()}
            outputs, checks, req_ids, covered = [], [], [], []
            for idx, cid in enumerate(diff_caps):
                capsule = capsules[cid]
                component = capsule['component']
                is_converter = component.get('change_kind') == 'converter'
                has_pack_v = is_converter and 'verify_pack' in capsule['verifiers']
                name = 'change' if len(diff_caps) == 1 else f'change_{idx + 1}'
                matched_ac = _matching_ac(cid, is_pack=is_converter)
                req_ids.extend(str(c['id']) for c in matched_ac)
                part_hints = sparts | _part_keywords(cid)
                cc_obs_clean = _sanitize_cc_obligations(
                    component.get('correctness_obligations') or [],
                    valid_ob_ids,
                    allowed_task_parts,
                    task_arm_ids,
                )
                int_priority = [
                    f'Implements the {component["name"].replace("_", " ")} as {cid} describes, touching only the files its source map allows.',
                ]
                int_detail = [f"[{c['id']}] {c['statement']}" for c in matched_ac]
                for s in stays:
                    if not part_hints or s['part'] in part_hints or s['part'] == 'boundary':
                        int_detail.append(f"[stays:{s['part']}] {s['summary']}")
                for n in _matched_needs_for_step(step):
                    int_detail.append(f"[{n['id']}] (need:{n.get('need') or 'input'}) {n.get('says') or n['id']}")
                int_detail.extend(cc_obs_clean[:4])
                int_detail.extend(notes)
                outputs.append(dict(name=name, kind='diff', criteria=_pack_criteria(int_priority, int_detail)))
                checks.append(dict(output=name, tool=cid + '.verify',
                                      stage='fixture' if has_pack_v else 'native CC execution'))
                if has_pack_v:
                    pack_name = 'converted_pack' if sum(
                        1 for c in diff_caps
                        if capsules[c]['component'].get('change_kind') == 'converter' and 'verify_pack' in capsules[c]['verifiers']
                    ) == 1 else f'converted_pack_{idx + 1}'
                    pack_detail = [f"[{c['id']}] {c['statement']}" for c in matched_ac] or [
                        f'Converted weight pack passes {cid}.verify_pack and lists per-file sha256 and tensor census.'
                    ]
                    outputs.append(dict(name=pack_name, kind='evidence', criteria=_pack_criteria([], pack_detail)))
                    checks.append(dict(output=pack_name, tool=cid + '.verify_pack',
                                          stage='native CC execution'))
                if cid in cap_to_unit:
                    covered.append(cap_to_unit[cid])
                if cid in selected_reasons:
                    derive(sid, 'selected_capsule', f'{cid}: {selected_reasons[cid]}')
            if not diff_caps:
                outputs = [
                    dict(name=(o.get('name') or o.get('port')) if raw_outs else 'integrated',
                         kind=o['kind'] if raw_outs else 'diff',
                         criteria=[_clip(step['objective'])])
                    for o in (raw_outs or [{}])
                ]
            if (ws_ovr or WORKSPACE[skind]) == 'write':
                diff_outputs = [out for out in outputs if out['kind'] == 'diff']
                if not diff_outputs:
                    # The workbench attests a diff. Other requested outputs keep their own checks.
                    name = _unique_in_name('change', {out['name'] for out in outputs}, sid)
                    diff_outputs = [dict(name=name, kind='diff', criteria=[_clip(step['objective'])])]
                    outputs.extend(diff_outputs)
                checks.extend(
                    dict(output=out['name'], tool=f'{plan_ir.SOURCE_WORKBENCH}.{plan_ir.SOURCE_WORKBENCH_CHECK}',
                         stage='native CC execution')
                    for out in diff_outputs
                )
            diff_units_covered[sid] = sorted(set(covered))
            entry = node(
                sid, 'integrate', 'integrate', step['objective'], preds, inputs, outputs, checks,
                req_ids, scaps + HELPFUL['merge'],
                step_limits=s_lim, step_criteria=s_crit, ws_override=ws_ovr,
            )
            node_by_id[sid] = entry
            continue

        if skind == 'merge':
            inputs = _attach_workspace_resources(
                step,
                _pull_inputs('integrate', preds, preferred_kinds=('diff', 'evidence'), all_matching=True),
            )
            covered = sorted({u for p in preds for u in diff_units_covered.get(p, [])})
            diff_units_covered[sid] = covered
            overlap = []
            for i, a in enumerate(covered):
                for b in covered[i + 1:]:
                    pair = pairs_map.get(frozenset((a, b)))
                    if pair and pair['files']:
                        overlap.append(f'Where {a} and {b} both change {", ".join(pair["files"])}, '
                                       'the merge keeps both behaviours and each switch still works alone.')
            has_downstream_merge = any(
                oid != sid and sid in ancestors.get(oid, ()) for oid in merge_ids
            ) or any(
                other['kind'] == 'merge' and other['id'] != sid and sid in eff_deps.get(other['id'], ())
                for other in ordered_steps
            )
            is_final = not has_downstream_merge
            default_on_requested = bool(
                re.search(r'\b(?:enable[sd]?\s+all\s+\w+\s+by\s+default|default[-\s]?on|opt[-\s]?out)\b', task_obj_low)
                or any(f.get('default_on') for f in prov_meta.get('features', []))
            )
            switch_rule = (
                'Each component keeps its independent opt-out control while default-on behavior remains active when applicable.'
                if default_on_requested
                else 'Each component keeps its own switch and stays off by default; any one can be enabled alone.'
            )
            merge_priority = [
                f'Contains the changes of {", ".join(covered) or "upstream branches"} and nothing else.',
                switch_rule,
            ]
            merge_detail = list(overlap)
            for s in stays:
                merge_detail.append(f"[stays:{s['part']}] {s['summary']}")
            final_obs = [o for o in source_obs if not _is_pack_ob(o)]
            if is_final:
                merge_detail.extend(f"[{o['id']}] {o['statement']}" for o in final_obs)
            merge_reqs = [str(o['id']) for o in final_obs] if is_final else []
            is_matrix_merge = bool(dinfo.get('matrix_wave'))
            merge_helpful = list(HELPFUL['merge'])
            if is_matrix_merge and 'scheduler.select_cdr_wave' not in merge_helpful:
                merge_helpful.append('scheduler.select_cdr_wave')
            entry = node(
                sid, 'integrate', 'merge', step['objective'], preds, inputs,
                [dict(name='combined', kind='diff', criteria=_pack_criteria(merge_priority, merge_detail))],
                [], merge_reqs, scaps + merge_helpful,
                step_limits=s_lim, step_criteria=s_crit, ws_override=ws_ovr,
            )
            briefing_facts = list((entry.get('briefing') or {}).get('facts') or [])
            if 'role=merge' not in briefing_facts:
                briefing_facts.append('role=merge')
            entry.setdefault('briefing', {})['facts'] = briefing_facts
            if (is_matrix_merge
                    and 'scheduler.select_cdr_wave' in (entry.get('work') or {}).get('eligible_ccs', ())
                    and 'select_wave' in ((capsules.get('scheduler.select_cdr_wave') or {}).get('capabilities') or {})):
                entry['work']['capability'] = 'scheduler.select_cdr_wave.select_wave'
                entry['evidence_obligations'] = [
                    ev for ev in entry.get('evidence_obligations', []) if ev != 'semantic_assessment'
                ]
                entry['verifier'] = dict(review=False)
                entry['ccs'] = [dict(cc='scheduler.select_cdr_wave', outputs=['combined'], checker=dict(tools=[]))]
                if 'cdr_wave_selector=scheduler.select_cdr_wave' not in entry['briefing']['facts']:
                    entry['briefing']['facts'].append('cdr_wave_selector=scheduler.select_cdr_wave')
                derive(sid, 'cdr_matrix_merge', 'bound scheduler.select_cdr_wave for host-direct CDR matrix expansion (role=merge)')
            if isinstance(norm_ir.get('merge'), dict):
                derive(sid, 'choice', f'merge option {norm_ir["merge"]["option"]}: {norm_ir["merge"]["why"]}')
            node_by_id[sid] = entry
            continue

        if skind == 'build':
            tool_cid = _has_tool_compiler(step, capsules)
            if tool_cid:
                capsule = capsules[tool_cid]
                matched_ac = _matching_ac(tool_cid, is_pack=True)
                inputs = _attach_workspace_resources(
                    step,
                    _pull_inputs('build', preds, preferred_kinds=('evidence', 'diff', 'source_bundle')),
                )
                outputs, checks = [], []
                if 'verify_recipe' in capsule['verifiers']:
                    outputs.append(dict(name='recipe', kind='evidence',
                                        criteria=['Names source pack digest, per-role target types and imatrix digest.']))
                    checks.append(dict(output='recipe', tool=tool_cid + '.verify_recipe', stage='fixture'))
                pack_priority = [_clip(step['objective'])]
                pack_detail = [f"[{c['id']}] {c['statement']}" for c in matched_ac] + list(notes)
                if not pack_detail:
                    pack_detail = [f'Output pack passes {tool_cid}.verify_pack.']
                packed_pack_criteria = _pack_criteria(pack_priority, pack_detail)
                outputs.append(dict(name='compiled_pack', kind='evidence', criteria=packed_pack_criteria))
                pack_check = dict(output='compiled_pack', tool=tool_cid + '.verify_pack',
                                  stage='native CC execution')
                if (req.input_id(task_input) == 'muse-q2-ttft-v2'
                        and tool_cid == 'weights.build_weight_pack_compiler'
                        and 'weight-pack-compiler' in step.get('parts', [])):
                    # The measurement and delivery nodes require the accepted Q2 compiler manifest.
                    pack_check.update(inputs=dict(target='q2_k', hash=True), seal='manifest')
                checks.append(pack_check)
                is_sole_final_packager = (not candidate_engine_builds) and bool(tool_builds) and sid == tool_builds[-1]
                explicit_ship_out = bool(raw_outs and any(o['kind'] in {'source_bundle', 'image'} for o in raw_outs))
                if is_sole_final_packager or explicit_ship_out:
                    outputs.append(dict(name='sources', kind='source_bundle', criteria=packed_pack_criteria))
                if tool_cid in selected_reasons:
                    derive(sid, 'selected_capsule', f'{tool_cid}: {selected_reasons[tool_cid]}')
                entry = node(
                    sid, 'build', 'build', step['objective'], preds, inputs, outputs, checks,
                    [str(c['id']) for c in matched_ac], scaps + ['engine.precision_lab'],
                    extra_evidence=('mandatory_checks', 'semantic_assessment'),
                    step_limits=s_lim, step_criteria=s_crit, ws_override=ws_ovr,
                )
            elif _is_non_engine_prep_build(step):
                inputs = _attach_workspace_resources(
                    step,
                    _pull_inputs('build', preds, preferred_kinds=('evidence', 'source_bundle', 'diff'))
                    or [dict(name='source', **{'from': 'task:source'})],
                )
                prep_priority = [_clip(step['objective'])]
                prep_detail = [
                    f"[{n['id']}] (need:{n.get('need') or 'input'}, met={n.get('met')}) {n.get('says') or n['id']}"
                    for n in _matched_needs_for_step(step, default_kinds={'input', 'instrument'})
                ]
                packed_prep = _pack_criteria(prep_priority, prep_detail)
                if raw_outs:
                    outputs = [
                        dict(name=_slug_id(o.get('name') or o.get('port')), kind=o['kind'], criteria=packed_prep)
                        for o in raw_outs
                    ]
                else:
                    outputs = [dict(name='prepared_assets', kind='evidence', criteria=packed_prep)]
                entry = node(
                    sid, 'build', 'build', step['objective'], preds, inputs, outputs, [],
                    [], scaps + ['factory.source_workbench', 'factory.lab_manager'],
                    step_limits=s_lim, step_criteria=s_crit, ws_override=ws_ovr,
                )
                derive(sid, 'build_role', 'non_engine_asset_prep (omitted candidate engine build_obs)')
            elif _is_reference_build(step):
                inputs = _attach_workspace_resources(
                    step,
                    _pull_inputs('build', preds, preferred_kinds=('evidence',), skip_ports={'sources', 'image'})
                    or [dict(name='source', **{'from': 'task:source'})],
                )
                ref_priority = [
                    _clip(step['objective']),
                    f'Compiles unmodified stock engine at pinned commit {revision} on {target_profile} with zero candidate diffs applied (source tree proven unchanged).',
                ]
                packed_ref = _pack_criteria(ref_priority, [])
                if raw_outs:
                    outputs = [
                        dict(name=_slug_id(o.get('name') or o.get('port')), kind=o['kind'], criteria=packed_ref)
                        for o in raw_outs
                    ]
                else:
                    outputs = [dict(name='sources', kind='source_bundle', criteria=packed_ref)]
                entry = node(
                    sid, 'build', 'build', step['objective'], preds, inputs, outputs, [],
                    [], scaps + HELPFUL['build'],
                    step_limits=s_lim, step_criteria=s_crit, ws_override=ws_ovr,
                )
                derive(sid, 'build_role', 'stock_reference_baseline (omitted candidate mutation build_obs)')
            elif pure_build:
                inputs = _attach_workspace_resources(
                    step,
                    _pull_inputs('build', preds, preferred_kinds=('evidence',), skip_ports={'sources', 'image'})
                    or [dict(name='source', **{'from': 'task:source'})],
                )
                build_reqs = [str(o['id']) for o in build_obs]
                pure_priority = [
                    _clip(step['objective']),
                    f'Builds runnable engine image for {model_name} from unmodified pinned commit {revision} on {target_profile} with immutable build receipt.',
                ]
                pure_detail = [f"[{o['id']}] {o['statement']}" for o in build_obs]
                packed_pure = _pack_criteria(pure_priority, pure_detail)
                if raw_outs:
                    outputs = [
                        dict(name=_slug_id(o.get('name') or o.get('port')), kind=o['kind'], criteria=packed_pure)
                        for o in raw_outs
                    ]
                else:
                    outputs = [dict(name='image', kind='image', criteria=packed_pure)]
                entry = node(
                    sid, 'build', 'build', step['objective'], preds, inputs, outputs, [],
                    build_reqs, scaps + HELPFUL['build'],
                    step_limits=s_lim, step_criteria=s_crit, ws_override=ws_ovr,
                )
                derive(sid, 'build_role', 'pure_engine_image_build (scope.parts has no changed parts; emits required image)')
            else:
                inputs = _attach_workspace_resources(
                    step,
                    _pull_inputs('build', preds, preferred_kinds=('diff', 'evidence'), all_matching=True,
                                 skip_ports={'sources', 'image'}),
                )
                build_reqs = [str(o['id']) for o in build_obs]
                cand_priority = [
                    _clip(step['objective']),
                    f'One final candidate source bundle for {model_name} against pinned commit {revision} ({target_profile}) incorporating verified upstream changes.',
                ]
                cand_detail = [f"[{o['id']}] {o['statement']}" for o in build_obs]
                packed_cand = _pack_criteria(cand_priority, cand_detail)
                if raw_outs:
                    outputs = [dict(name=o.get('name') or o.get('port'), kind=o['kind'], criteria=packed_cand) for o in raw_outs]
                else:
                    outputs = [
                        dict(name='sources', kind='source_bundle', criteria=packed_cand),
                        dict(name='image', kind='image', required=False,
                             criteria=['Optional: a factory-built image of the final build with its build receipt.']),
                    ]
                entry = node(
                    sid, 'build', 'build', step['objective'], preds, inputs, outputs, [],
                    build_reqs, scaps + HELPFUL['build'],
                    step_limits=s_lim, step_criteria=s_crit, ws_override=ws_ovr,
                )
                derive(sid, 'build_role', 'candidate_engine_packaging')
            node_by_id[sid] = entry
            continue

        if skind == 'deliver':
            # Strictly scope artifact lookup to THIS deliver's upstream branch (never pull sibling branches)
            branch_scope = ancestors.get(sid, set()) | set(preds)
            branch_order = [p for p in node_by_id.keys() if p in branch_scope]
            branch_consumed_diffs = {
                i['from'].partition('.')[0]
                for p in branch_order
                for i in node_by_id[p].get('inputs', [])
                if '.' in str(i.get('from', '')) and not str(i.get('from', '')).startswith(('task:', 'contract:'))
                and any(
                    o['name'] == i['from'].partition('.')[2] and o['kind'] == 'diff'
                    for o in (node_by_id.get(i['from'].partition('.')[0]) or {}).get('outputs', [])
                )
            }

            # Per-branch primary deliverable priority:
            # Tier 5: branch candidate_engine_builds with diff ancestor (packaged_build)
            # Tier 4: branch candidate_engine_builds without diff ancestor (pure_build packaged_build)
            # Tier 3: branch-terminal diff from integrate/merge/tune (source_diff_direct, no build_candidate)
            # Tier 2: branch tool_builds producing source_bundle/image or verified weight-pack evidence
            # Tier 1: other branch producer of source_bundle/image or non-inspect verified evidence
            scored_shippers: list[tuple[int, int, int, str, str, str]] = []
            for idx, p in enumerate(branch_order):
                pnode = node_by_id[p]
                in_preds = 1 if p in preds else 0
                ship_out = next(
                    (o for o in pnode.get('outputs', []) if o['kind'] in {'source_bundle', 'image'} and o.get('required', True)),
                    None,
                )
                if ship_out:
                    if p in candidate_engine_builds and _step_has_diff_ancestor(p):
                        tier = 5
                    elif p in candidate_engine_builds:
                        tier = 4
                    elif p in tool_builds:
                        tier = 2
                    else:
                        tier = 1
                    scored_shippers.append((tier, in_preds, idx, p, ship_out['name'], ship_out['kind']))
                    continue

                diff_out = next(
                    (o for o in pnode.get('outputs', []) if o['kind'] == 'diff' and o.get('required', True)),
                    None,
                )
                if diff_out and p not in branch_consumed_diffs:
                    scored_shippers.append((3, in_preds, idx, p, diff_out['name'], 'diff'))
                    continue

                if p in tool_builds or pnode.get('kind') != 'inspect':
                    verified_ports = {
                        out_name
                        for entry_cc in pnode.get('ccs', [])
                        for row in ((entry_cc.get('checker') or {}).get('tools') or [])
                        for out_name in (row.get('outputs') or [])
                    }
                    pack_out = next(
                        (
                            o for o in pnode.get('outputs', [])
                            if o['kind'] == 'evidence' and o.get('required', True) and o['name'] in verified_ports
                        ),
                        None,
                    )
                    if pack_out:
                        tier = 2 if p in tool_builds else 1
                        scored_shippers.append((tier, in_preds, idx, p, pack_out['name'], 'evidence'))

            if scored_shippers:
                scored_shippers.sort(reverse=True)
                _, _, _, src_node, src_port, src_kind = scored_shippers[0]
                if src_node not in preds:
                    preds.append(src_node)
            else:
                src_node = 'build_candidate'
                src_port = 'image' if pure_build else 'sources'
                src_kind = 'image' if pure_build else 'source_bundle'

            step_arm = str(step.get('arm') or '').strip()
            step_pack_id = str(step.get('pack') or '').strip()
            step_candidate_id = str(step.get('candidate_id') or step_arm or step.get('branch') or sid).strip()
            route_pack = staged_pack_by_id.get(step_pack_id) if step_pack_id else None
            if route_pack is None and step_arm:
                route_pack = next((p for p in pinfo['staged_packs'] if p.get('arm') == step_arm), None)
                if route_pack and not step_pack_id:
                    step_pack_id = route_pack['pack_id']

            if src_kind == 'diff':
                deliver_mode = 'source_diff_direct'
            elif pure_build and (route_pack is not None or pinfo['staged_packs']) and src_kind == 'evidence':
                deliver_mode = 'pack_route_direct'
            else:
                deliver_mode = 'packaged_build'
            derive(sid, 'deliver_mode', f'{deliver_mode} ({src_node}.{src_port}:{src_kind})')
            if step_arm or step_pack_id or step.get('candidate_id'):
                derive(
                    sid,
                    'delivery_route',
                    f'candidate={step_candidate_id}, arm={step_arm or "default"}, pack={step_pack_id or pinfo["pack_id"] or "default"}',
                )

            if src_kind == 'image':
                primary_in_name = 'image'
            elif src_kind == 'source_bundle':
                primary_in_name = 'sources'
            else:
                primary_in_name = src_port
            deliver_inputs: list[dict] = [dict(name=primary_in_name, **{'from': f'{src_node}.{src_port}'})]
            seen_in = {primary_in_name}
            seen_refs = {f'{src_node}.{src_port}'}

            # Retain all distinct deliverable outputs (diff, source_bundle, image, evidence) from deliver's predecessors
            for p in list(preds):
                pnode = node_by_id.get(p)
                if not pnode:
                    continue
                for out in pnode.get('outputs', []):
                    if not out.get('required', True):
                        continue
                    if out['kind'] not in plan_checks.ACCEPTS['deliver']:
                        continue
                    ref = f"{p}.{out['name']}"
                    if ref in seen_refs or len(deliver_inputs) >= MAX_NODE_INPUTS:
                        continue
                    in_name = _unique_in_name(out['name'], seen_in, p)
                    deliver_inputs.append(dict(name=in_name, **{'from': ref}))
                    seen_refs.add(ref)

            # Ensure no unconsumed candidate/tool/weight-pack deliverable within THIS branch_scope is dropped
            branch_consumed_refs = {
                i['from']
                for p in branch_order
                for i in node_by_id[p].get('inputs', [])
            } | seen_refs
            for p in branch_order:
                is_branch_build = p in candidate_engine_builds or p in tool_builds
                if not is_branch_build and deliver_mode != 'source_diff_direct':
                    continue
                pnode = node_by_id.get(p)
                if not pnode or len(deliver_inputs) >= MAX_NODE_INPUTS:
                    continue
                for out in pnode.get('outputs', []):
                    if not out.get('required', True) or out['kind'] not in plan_checks.ACCEPTS['deliver']:
                        continue
                    if not is_branch_build:
                        if out['kind'] != 'evidence' or ('pack' not in out['name'] and 'weight' not in out['name']):
                            continue
                    ref = f"{p}.{out['name']}"
                    if ref in branch_consumed_refs:
                        continue
                    if p not in preds:
                        preds.append(p)
                    in_name = _unique_in_name(out['name'], seen_in, p)
                    deliver_inputs.append(dict(name=in_name, **{'from': ref}))
                    seen_refs.add(ref)
                    branch_consumed_refs.add(ref)
                    if len(deliver_inputs) >= MAX_NODE_INPUTS:
                        break

            # For direct source-diff delivery (no build_candidate), carry branch-local pinned base inspect context
            if deliver_mode == 'source_diff_direct' and len(deliver_inputs) < MAX_NODE_INPUTS:
                for p in branch_order:
                    pnode = node_by_id[p]
                    if pnode.get('kind') != 'inspect':
                        continue
                    emap = next(
                        (o for o in pnode.get('outputs', []) if o['name'] == 'engine_map' and o.get('required', True)),
                        None,
                    )
                    if not emap:
                        continue
                    ref = f'{p}.{emap["name"]}'
                    if ref in seen_refs:
                        break
                    if p not in preds:
                        preds.append(p)
                    in_name = _unique_in_name(emap['name'], seen_in, p)
                    deliver_inputs.append(dict(name=in_name, **{'from': ref}))
                    seen_refs.add(ref)
                    break

            arm_names = [a.get('id') for a in meas['arms'] if a.get('id')]
            comp_pol = prov_meta['comparison_policy']
            stock_arm = comp_pol.get('stock_arm') or ''
            parent_arm = comp_pol.get('parent_arm') or ''
            xquant_ref_arm = comp_pol.get('cross_quant_reference_arm') or ''
            pack_refs = [
                inp['from']
                for inp in deliver_inputs
                if inp['from'] != f'{src_node}.{src_port}'
                and ('pack' in inp['name'] or 'pack' in inp['from'])
            ]
            base_repo = engine_meta.get('repository') or engine_meta.get('name') or 'engine'
            full_rev = str(engine_meta.get('revision') or revision)
            arm_summary_parts = []
            if step_arm:
                arm_summary_parts.append(f'candidate_arm={step_arm}')
            if stock_arm:
                arm_summary_parts.append(f'stock_arm={stock_arm}')
            if parent_arm:
                arm_summary_parts.append(f'parent_arm={parent_arm}')
            if xquant_ref_arm:
                arm_summary_parts.append(f'reference_arm={xquant_ref_arm}')
            arm_clause = f' ({", ".join(arm_summary_parts)})' if arm_summary_parts else ''

            if deliver_mode == 'source_diff_direct':
                pack_id_note = f' pack={pinfo["pack_id"]}' if pinfo['pack_id'] else ''
                pack_note = f' plus weight-pack ref(s) [{", ".join(pack_refs)}]' if pack_refs else ''
                lab_action = 'Lab records local source custody.' if dinfo['source_only'] else 'Lab builds the candidate image.'
                deliver_priority = [
                    _clip(step['objective']),
                    (
                        f'Delivers source diff ({src_node}.{src_port}) against pinned base {base_repo}@{full_rev}'
                        f'{pack_id_note}{pack_note} on {target_profile} across arms [{", ".join(arm_names)}]{arm_clause}; '
                        f'{lab_action}'
                    ),
                ]
            elif deliver_mode == 'pack_route_direct':
                rp_id = (route_pack or {}).get('pack_id') or step_pack_id or pinfo['pack_id'] or model_name
                rp_recipe = (route_pack or {}).get('recipe') or pinfo['quant'] or 'staged'
                rp_sha = (route_pack or {}).get('manifest_sha256') or ''
                ref_pack = pinfo.get('reference_pack') or {}
                ref_label = ref_pack.get('pack_id') or ref_pack.get('recipe') or 'reference'
                deliver_priority = [
                    _clip(step['objective']),
                    (
                        f'Delivers pack route {rp_id} (recipe={rp_recipe}'
                        f'{", manifest=" + rp_sha[:16] if rp_sha else ""}) reusing pinned engine {base_repo}@{full_rev} '
                        f'without source-writing nodes on {target_profile}{arm_clause}; '
                        f'keeps reference pack {ref_label} separate.'
                    ),
                ]
            else:
                deliver_priority = [
                    _clip(step['objective']),
                    f'Delivers verified artifact ({src_node}.{src_port}) against pinned commit {revision} on {target_profile} across arms [{", ".join(arm_names)}]{arm_clause}.',
                ]
            deliver_detail: list[str] = []
            if prov_meta.get('stock_report_ref') or prov_meta.get('shared_stock_policy'):
                sref = prov_meta.get('stock_report_ref') or {}
                spol = prov_meta.get('shared_stock_policy') or {}
                deliver_detail.append(
                    f"[stock_policy] shared_stock_policy={spol.get('mode', 'reuse_compatible_or_measure_once')}, "
                    f"stock_report_ref={sref.get('ref') or sref.get('digest') or 'none'} (Lab Manager owns eligibility/reuse)."
                )
            if prov_meta.get('parent'):
                p_obj = prov_meta['parent']
                deliver_detail.append(
                    f"[parent_provenance] parent_commit={p_obj.get('commit') or 'unset'}, "
                    f"stock_revision={prov_meta.get('stock_revision') or 'unset'}, "
                    f"parent_arm={parent_arm or 'unset'}."
                )
            for item in obligations:
                oid = str(item['id'])
                if oid in withheld_by_id:
                    w = withheld_by_id[oid]
                    deliver_detail.append(
                        f"[{oid}] ({item['form']}, withheld->{','.join(w['withheld'])}, until_then={w['until_then']}) "
                        f"{item['statement']}"
                    )
                else:
                    deliver_detail.append(f"[{oid}] ({item['form']}) {item['statement']}")
            for mid, mspec in meas['observed'].items():
                deliver_detail.append(
                    f"[{mid}] ({mspec.get('kind')}, {mspec.get('polarity', 'none')}) {mspec.get('quantity')}"
                )
            for n in open_data['needs']:
                deliver_detail.append(
                    f"[{n['id']}] (need:{n.get('need') or 'input'}, met={n.get('met')}) {n.get('says') or n['id']}"
                )
            for s in stays:
                deliver_detail.append(f"[stays:{s['part']}] {s['summary']}")
            for d in open_data['target_defects']:
                deliver_detail.append(f"[defect:{d.get('about') or 'target'}] {d.get('says') or d.get('quote') or ''}")
            non_prod_ds = [r for r in ws_resources if r.get('production_eligible') is False]
            if non_prod_ds:
                blocked_tags = ', '.join(f"{r['id']}({r.get('qualification_status')})" for r in non_prod_ds)
                derive(sid, 'workspace_resource_blocked', f'non-production datasets [{blocked_tags}] excluded from delivery acceptance')
                deliver_detail.append(
                    f"[resource_gate] Non-production workspace datasets [{blocked_tags}] cannot satisfy production delivery."
                )

            lab_req_port = 'lab_request'
            if raw_outs:
                custom_lr = next((o for o in raw_outs if isinstance(o, dict) and o.get('kind') == 'lab_request'), None)
                if custom_lr and (custom_lr.get('name') or custom_lr.get('port')):
                    lab_req_port = _slug_id(custom_lr.get('name') or custom_lr.get('port'))
            entry = node(
                sid, 'deliver', 'deliver', step['objective'], preds,
                deliver_inputs,
                [dict(name=lab_req_port, kind='lab_request', criteria=_pack_criteria(deliver_priority, deliver_detail))],
                [], all_req_ids, scaps + HELPFUL['deliver'],
                step_limits=s_lim, step_criteria=s_crit, ws_override=ws_ovr,
            )
            entry['hands_to'] = 'lab_manager'
            node_by_id[sid] = entry
            continue

        # Generic autonomous step kinds: investigate, decide, tune, measure, accept, report
        preferred = ('source_bundle', 'image', 'evidence', 'diff') if skind in {'measure', 'accept', 'report'} else ('evidence', 'diff', 'source_bundle')
        inputs = _attach_workspace_resources(
            step,
            _pull_inputs(skind, preds, preferred_kinds=preferred),
        )
        p_criteria, d_criteria, stage_req_ids = _step_specific_eval_items(step)
        packed_stage_criteria = _pack_criteria(p_criteria, d_criteria)

        verifier_cap = None
        for cid in scaps:
            cap = capsules.get(cid)
            if not cap or not cap.get('verifiers'):
                continue
            checker_names = [name for name in cap['verifiers'] if name in (cap['checker'] or [])]
            if not checker_names:
                continue
            ro_allowed = allowed & {'process.exec', 'workspace.read'}
            for vname in checker_names:
                needed = set(cap['capabilities'][vname]['changes'])
                if needed <= ro_allowed:
                    verifier_cap = f'{cid}.{vname}'
                    break
            if verifier_cap:
                break
            for vname in checker_names:
                needed = set(cap['capabilities'][vname]['changes'])
                if cid in selected_reasons and needed <= allowed:
                    verifier_cap = f'{cid}.{vname}'
                    break
            if verifier_cap:
                break

        default_kind = 'diff' if skind == 'tune' else 'evidence'
        default_name = 'smoke_evidence' if sid == 'verify_smoke' else ('tuned_diff' if skind == 'tune' else _slug_id(f'{sid}_out'))
        outs_spec = raw_outs or [{'name': default_name, 'kind': default_kind}]
        outputs = [
            dict(name=_slug_id(o.get('name') or o.get('port')), kind=o['kind'], criteria=packed_stage_criteria)
            for o in outs_spec
        ]
        checks = []
        if verifier_cap and outputs[0]['kind'] in {'diff', 'evidence'}:
            checks.append(dict(output=outputs[0]['name'], tool=verifier_cap, stage='native CC execution'))

        for cid in scaps:
            if cid in selected_reasons:
                derive(sid, 'selected_capsule', f'{cid}: {selected_reasons[cid]}')
        entry = node(
            sid, skind, skind, step['objective'], preds, inputs, outputs, checks,
            stage_req_ids, scaps + HELPFUL.get(skind, ['factory.source_workbench']),
            step_limits=s_lim, step_criteria=s_crit, ws_override=ws_ovr,
        )
        node_by_id[sid] = entry

    for entry in nodes:
        if entry['kind'] == 'deliver':
            entry['hands_to'] = 'lab_manager'
        else:
            entry['hands_to'] = next((n['node_id'] for n in nodes if entry['node_id'] in n.get('predecessors', [])), '')

    known = {n['node_id']: n for n in nodes}
    for key in set(norm_ir.get('criteria') or {}) | set(norm_ir.get('limits') or {}):
        if key not in known:
            problems.append(f'{key}: no such step; steps are {sorted(known)}')
    if problems:
        raise CompileError(problems)

    document = dict(format='factory.node-contracts/2', nodes=nodes)
    plan = dict(
        format='factory.plan/1',
        planner=PLANNER,
        nodes=[
            dict(node_id=n['node_id'], node_contract=n['node_id'], depends_on=list(n.get('predecessors', [])))
            for n in nodes
        ],
    )
    return document, plan, log, cc_resolution


def compile_plan(ir, selection, task_input, catalog=None):
    """(document, plan, derivation) from autonomous Plan IR + TaskInput."""
    document, plan, log, _ = compile_plan_with_resolution(ir, selection, task_input, catalog=catalog)
    return document, plan, log


def compile_to_tla(ir, selection, task_input, *, max_parallel=None, attempts=None, catalog=None):
    """Compile autonomous Plan IR into self-contained ``graph.tla`` plus intermediates."""
    document, plan, derivation = compile_plan(ir, selection, task_input, catalog=catalog)
    graph_tla = tla_graph.render_graph_tla(
        document, task_input, plan, max_parallel=max_parallel, attempts=attempts,
    )
    return graph_tla, document, plan, derivation


def expand_multi_deliver_ir(ir: dict, delivery_count: int = 4, *, branch_labels: list[str] | None = None) -> dict:
    """Fan out a single-delivery Plan IR into `delivery_count` independent parallel branches.

    Preserves shared upstream read-only steps (e.g. `inspect`), duplicates the mutable
    `integrate`/`tune`/`deliver` tail into disjoint branches `*_v1 .. *_vN` so
    `compile_plan` produces `N` independent `deliver` sinks with `hands_to='lab_manager'`.
    """
    import copy

    count = max(int(delivery_count), 1)
    if count == 1 or not isinstance(ir, dict):
        return copy.deepcopy(ir)
    steps = list(ir.get('steps') or ())
    deliver_steps = [s for s in steps if s.get('kind') == 'deliver']
    if len(deliver_steps) != 1:
        return copy.deepcopy(ir)

    deliv = deliver_steps[0]
    deliv_id = deliv['id']
    # Partition into shared prefix (e.g. inspect/investigate) vs. per-branch mutable + deliver steps
    branch_kinds = {'integrate', 'tune', 'build', 'deliver'}
    shared = [s for s in steps if s.get('kind') not in branch_kinds]
    per_branch = [s for s in steps if s.get('kind') in branch_kinds]
    total_steps = len(shared) + count * len(per_branch)
    if total_steps > plan_ir.MAX_STEPS:
        raise ValueError(
            f'expand_multi_deliver_ir cannot clone {count} branches '
            f'({total_steps} steps > plan_ir.MAX_STEPS={plan_ir.MAX_STEPS}); '
            f'high-cardinality multi-delivery (up to {req.MAX_DELIVERIES}) must use '
            'matrix/CDR wave dispatch (execution_constraints.dimension_shape / '
            'variant_matrix.plan_dimensional_wave) rather than static TaskGraph branch cloning'
        )
    branch_ids = {s['id'] for s in per_branch}
    labels = list(branch_labels or [f'v{i}' for i in range(1, count + 1)])

    new_steps = [copy.deepcopy(s) for s in shared]
    for idx in range(count):
        tag = labels[idx] if idx < len(labels) else f'v{idx + 1}'
        id_map = {old_id: f'{old_id}_{tag}' for old_id in branch_ids}
        for s in per_branch:
            cloned = copy.deepcopy(s)
            cloned['id'] = id_map[s['id']]
            cloned['depends_on'] = [id_map.get(dep, dep) for dep in (s.get('depends_on') or ())]
            if cloned.get('objective'):
                cloned['objective'] = f"[{tag}] {cloned['objective']}"[:300]
            new_steps.append(cloned)

    out = copy.deepcopy(ir)
    out['steps'] = new_steps
    for map_key in ('criteria', 'limits'):
        mapping = out.get(map_key)
        if isinstance(mapping, dict):
            remapped = {}
            for k, v in mapping.items():
                if k in branch_ids:
                    for idx in range(count):
                        tag = labels[idx] if idx < len(labels) else f'v{idx + 1}'
                        remapped[f'{k}_{tag}'] = copy.deepcopy(v)
                else:
                    remapped[k] = copy.deepcopy(v)
            out[map_key] = remapped
    return out


def requested_delivery_count(task_input: dict | None) -> int:
    """Return requested delivery cardinality from top-level `delivery` (#115) or `basis.delivery_count`."""
    if not isinstance(task_input, dict):
        return 1
    delivery = task_input.get('delivery')
    if isinstance(delivery, dict):
        for key in ('max_deliveries', 'min_deliveries'):
            val = delivery.get(key)
            if isinstance(val, int) and not isinstance(val, bool) and val >= 1:
                return val
    basis = task_input.get('basis')
    if isinstance(basis, dict):
        val = basis.get('delivery_count')
        if isinstance(val, int) and not isinstance(val, bool) and val >= 1:
            return val
    return 1

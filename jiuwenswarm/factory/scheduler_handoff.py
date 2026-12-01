"""Stage 3 Bridge — Lossless ``graph.json -> m2-muk-2 Scheduler`` handoff & finalization.

Ingests the Formal TaskGraph Planner's verified ``graph.json`` deliverable (`factory.taskgraph/1`
with embedded ``execution_model`` and 2-pass TLC proof), enforces fail-closed verification gates,
enriches node contracts into ``m2-muk-2`` preliminary contracts (``stage: "preliminary"``,
``briefing``, ``work.eligible_ccs``, ``slots``, mandatory blocking review on unverified outputs),
initializes a real ``Controller`` + SQLite ``Store``, and drives real ``scheduler.next_work``,
``scheduler.finalize_brief``, ``scheduler.issue_turn``, and ``scheduler.finalize`` admission.
"""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
import re
import time
from typing import Any

from . import contract_v2, node_contract, node_finalize, plan_catalog, scheduler, targets, taskgraph
from .controller import Controller

SAFE_TASK_ID = re.compile(r'^[A-Za-z0-9_-]+$')


def sanitize_task_id(raw: str | None, fallback: str = 'scheduled-task') -> str:
    cleaned = re.sub(r'[^A-Za-z0-9_-]+', '-', str(raw or '').strip()).strip('-')
    if not cleaned or not SAFE_TASK_ID.fullmatch(cleaned):
        return fallback
    return cleaned[:120]


def compute_run_id(factory_home: str | Path, task_id: str) -> str:
    """Match ``FactoryHttpService.run_id(path, task_id)`` byte-for-byte."""
    resolved = str(Path(factory_home).expanduser().resolve())
    return hashlib.sha256((resolved + '\0' + task_id).encode('utf-8')).hexdigest()[:24]


def validate_verified_graph(graph: Any) -> dict[str, Any]:
    """Fail closed unless ``graph`` is a static-check-passed and TLC-proven TaskGraph."""
    if not isinstance(graph, dict):
        raise ValueError('Planner graph.json must be a JSON object')
    fmt = graph.get('schema') or graph.get('format')
    if fmt and fmt != 'factory.taskgraph/1':
        raise ValueError(f'Unsupported TaskGraph format {fmt!r}; expected factory.taskgraph/1')
    nodes = graph.get('nodes')
    if not isinstance(nodes, list) or not nodes:
        raise ValueError('Planner graph.json contains no nodes')

    ver = graph.get('verification')
    if not isinstance(ver, dict):
        raise ValueError('Refusing unverified graph.json: missing `verification` block')
    static_ok = (ver.get('static_checks') or {}).get('passed') is True
    if not static_ok:
        raise ValueError('Refusing unverified graph.json: `verification.static_checks.passed` is not true')
    tlc_block = ver.get('tlc')
    if not isinstance(tlc_block, dict) or tlc_block.get('passed') is not True:
        raise ValueError('Refusing unverified graph.json: `verification.tlc.passed` is not true')

    exec_model = graph.get('execution_model')
    if not isinstance(exec_model, dict) or not exec_model.get('proven'):
        raise ValueError('Refusing graph.json without proven TLC `execution_model`')
    return {
        'static_checks': ver['static_checks'],
        'tlc': tlc_block,
        'execution_model': exec_model,
        'planner_run_id': graph.get('planner_run_id'),
        'intent_run_id': graph.get('intent_run_id'),
    }


def _default_helpful_for_kind(kind: str, catalog_ids: set[str]) -> list[str]:
    candidates_by_kind = {
        'inspect': ['factory.engine_inspector', 'factory.source_workbench'],
        'investigate': ['factory.engine_inspector', 'factory.source_workbench'],
        'integrate': ['factory.integration_skill', 'factory.source_workbench'],
        'build': ['factory.builder', 'factory.lab_manager'],
        'measure': ['factory.lab_manager'],
        'accept': ['factory.lab_manager'],
        'report': ['factory.lab_manager'],
        'deliver': ['factory.lab_manager'],
    }
    picked = [c for c in candidates_by_kind.get(kind, ['factory.source_workbench']) if c in catalog_ids]
    if not picked and catalog_ids:
        picked = [sorted(catalog_ids)[0]]
    return picked


def _prepare_preliminary_node(raw_node: dict[str, Any], catalog_ids: set[str]) -> dict[str, Any]:
    """Upgrade one compiled node contract into an ``m2-muk-2`` preliminary contract."""
    node = copy.deepcopy(raw_node)
    nid = str(node['node_id'])
    nkind = str(node['kind'])
    work = dict(node.get('work') or {})
    cap = work.get('capability')
    cap_cc = cap.rsplit('.', 1)[0] if isinstance(cap, str) and '.' in cap else None

    helpful = [c for c in (work.get('helpful_ccs') or []) if isinstance(c, str) and c in catalog_ids]
    if cap_cc and cap_cc in catalog_ids and cap_cc not in helpful:
        helpful.insert(0, cap_cc)
    if not helpful:
        helpful = _default_helpful_for_kind(nkind, catalog_ids)
    work['helpful_ccs'] = helpful[:12]

    eligible = [c for c in (work.get('eligible_ccs') or helpful) if isinstance(c, str) and c in catalog_ids]
    for c in helpful:
        if c not in eligible:
            eligible.append(c)
    work['eligible_ccs'] = eligible[:24]
    work.pop('bound_ccs', None)
    node['work'] = work

    # Enforce m2-muk-2 mandatory decision rules on outputs & verifiers:
    # 1) Every diff output without a capsule verifier MUST have blocking review (True).
    # 2) Every required diff/evidence output with criteria MUST have either a capsule verifier or review: True
    #    so scheduler.obligation_problems passes cleanly at finalization!
    obligations = set(node.get('evidence_obligations') or [])
    out_by_name = {o['name']: o for o in (node.get('outputs') or []) if isinstance(o, dict) and o.get('name')}
    verifiers = []
    for raw_v in (node.get('verifiers') or []):
        v = dict(raw_v)
        out_spec = out_by_name.get(v.get('output'), {})
        okind = out_spec.get('kind')
        has_criteria = bool(out_spec.get('criteria'))
        required_out = out_spec.get('required', True) is not False
        has_cap_verifier = bool(v.get('verifier'))
        if okind == 'diff' and not has_cap_verifier:
            v['review'] = True
        elif required_out and okind in {'diff', 'evidence'} and has_criteria and not has_cap_verifier:
            v['review'] = True
        elif 'semantic_assessment' in obligations and okind in {'diff', 'evidence'} and has_criteria and not v.get('review'):
            v['review'] = True
        verifiers.append(v)
    node['verifiers'] = verifiers

    node['stage'] = 'preliminary'
    if not isinstance(node.get('briefing'), dict) or not node['briefing'].get('summary'):
        node['briefing'] = {
            'summary': f"Planned {nkind} node `{nid}`: {node.get('objective', nid)}",
            'how_to_fill': [
                'Inspect upstream accepted outputs, machine state, and work.eligible_ccs before binding work.bound_ccs.',
                'Keep every preliminary criterion, verifier, and ceiling intact or stricter (never weaker).',
            ],
        }
    if not node.get('slots'):
        node['slots'] = [
            {
                'id': 'bind',
                'at': 'work.bound_ccs',
                'kind': 'ccs',
                'from': 'Bind concrete capsule(s) from work.eligible_ccs based on upstream evidence and target state.',
            },
        ]
    return node


def _reconstruct_from_standalone_graph(
    graph: dict[str, Any],
    catalog_ids: set[str],
    *,
    task_id: str,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Reconstruct ``(contract_doc, plan_doc, task_stub)`` when only standalone ``graph.json`` is supplied."""
    g_nodes = list(graph['nodes'])
    exec_model = graph.get('execution_model') or {}
    limits_map = exec_model.get('limits') or {}
    effects_map = exec_model.get('effects') or {}
    ws_map = exec_model.get('workspace') or {}

    nc_nodes: list[dict[str, Any]] = []
    out_port_by_node: dict[str, tuple[str, str]] = {}

    for gnode in g_nodes:
        nid = str(gnode['node_id'])
        nkind = str(gnode.get('kind') or 'inspect')
        check_outputs = list(((gnode.get('check') or {}).get('outputs')) or [])
        if check_outputs:
            first_out = (str(check_outputs[0]['name']), str(check_outputs[0]['kind']))
        elif nkind == 'deliver':
            first_out = ('lab_request', 'lab_request')
        elif nkind == 'build':
            first_out = ('sources', 'source_bundle')
        elif nkind == 'integrate':
            first_out = ('change', 'diff')
        else:
            first_out = ('report', 'evidence')
        out_port_by_node[nid] = first_out

    for idx, gnode in enumerate(g_nodes):
        nid = str(gnode['node_id'])
        nkind = str(gnode.get('kind') or 'inspect')
        preds = [str(d) for d in (gnode.get('depends_on') or [])]
        inputs = []
        for dep in preds:
            if dep in out_port_by_node:
                pname, _ = out_port_by_node[dep]
                inputs.append({'name': f'from_{dep}'[:32], 'from': f'{dep}.{pname}'})

        check_outputs = list(((gnode.get('check') or {}).get('outputs')) or [])
        outputs = []
        verifiers = []
        if check_outputs:
            for co in check_outputs:
                oname = str(co['name'])
                okind = str(co['kind'])
                out_entry: dict[str, Any] = {'name': oname, 'kind': okind, 'required': co.get('required', True)}
                if co.get('criteria'):
                    out_entry['criteria'] = list(co['criteria'])[:12]
                outputs.append(out_entry)
                v_entry: dict[str, Any] = {'output': oname}
                for vf in ('verifier', 'stage', 'seal', 'inputs'):
                    if co.get(vf):
                        v_entry[vf] = co[vf]
                if co.get('review'):
                    v_entry['review'] = co['review']
                verifiers.append(v_entry)
        else:
            pname, pkind = out_port_by_node[nid]
            outputs.append({'name': pname, 'kind': pkind, 'criteria': [str(gnode.get('title') or nid)[:300]]})
            verifiers.append({'output': pname, **({'review': True} if pkind in {'diff', 'evidence'} else {})})

        downstream = next(
            (str(other['node_id']) for other in g_nodes if nid in (other.get('depends_on') or [])),
            'lab_manager' if nkind == 'deliver' else (str(g_nodes[-1]['node_id']) if idx < len(g_nodes) - 1 else 'lab_manager'),
        )
        lim_val = int(limits_map.get(nid, 2))
        node_limits: dict[str, int] = {'turns': 20, 'time_s': 1800}
        if nkind == 'build':
            node_limits['build_attempts'] = max(1, lim_val)

        ws = str(ws_map.get(nid) or ('write' if nkind == 'integrate' else ('none' if nkind == 'deliver' else 'read')))
        effs = sorted(set(effects_map.get(nid) or (
            ['process.exec', 'workspace.read', 'workspace.write'] if ws == 'write'
            else (['process.exec', 'workspace.read'] if ws == 'read' else ['process.exec'])
        )))

        cap = gnode.get('capability')
        raw_nc: dict[str, Any] = {
            'node_id': nid,
            'kind': nkind,
            'objective': str(gnode.get('title') or f'Execute {nid}')[:300],
            'inputs': inputs,
            'outputs': outputs,
            'evidence_obligations': ['captured_input_and_output', 'invocation_observation'],
            'node_limits': node_limits,
            'authority_ceiling': {'effects': effs, 'workspace': ws},
            'work': {
                'helpful_ccs': _default_helpful_for_kind(nkind, catalog_ids),
                **({'capability': cap} if isinstance(cap, str) and '.' in cap else {}),
            },
            'verifiers': verifiers,
            'hands_to': 'lab_manager' if nkind == 'deliver' else downstream,
        }
        if preds:
            raw_nc['predecessors'] = preds
        nc_nodes.append(_prepare_preliminary_node(raw_nc, catalog_ids))

    contract_doc = {
        'schema': contract_v2.SCHEMA_ID,
        'contract_id': task_id,
        'version': 1,
        'title': f'Scheduled TaskGraph {task_id}',
        'purpose': f'Execute TLC-verified TaskGraph {task_id}.',
        'scope': {'covers': [n['node_id'] for n in nc_nodes], 'excludes': ['Out-of-graph changes.']},
        'target': {'profile': 'spark-gb10', 'requires': {'machine': 'DGX Spark GB10', 'arch': 'arm64', 'cuda': '13', 'sm': '121'}},
        'subject': {
            'engine': {'name': 'llama.cpp', 'source': 'https://github.com/ggml-org/llama.cpp', 'revision': '9048bad8d6e3a0f9f1726e238e451181c7e02613'},
            'model': {'name': 'target-model', 'files': [{'name': 'model.safetensors', 'size': 0, 'sha256': None}]},
        },
        'workload': {'tool': 'bench', 'argv': [], 'requests': [{'id': 'main', 'params': {}}]},
        'arms': [{'id': 'reference', 'role': 'reference', 'summary': 'Stock reference'}, {'id': 'candidate', 'role': 'candidate', 'from': 'reference', 'summary': 'Planned candidate'}],
        'measurement': {'primary': 'c-ttft', 'metrics': {'c-ttft': {'unit': 'ms', 'better': 'lower', 'how': 'TTFT'}}, 'protocol': {'repeats': 1, 'order': 'ABBA'}},
        'correctness': {'equivalence': 'approximate', 'reference': {'arm': 'reference'}, 'checks': [{'id': 'O1', 'does': 'Pass node checks', 'applies_to': ['candidate']}]},
        'acceptance': {'rules': ['All contracted nodes complete and pass verification.']},
        'execution': {'by': 'lab_agent', 'notes': 'Reconstructed from verified graph.json.'},
        'provenance': {'notes': [f'Reconstructed from verified graph.json ({task_id}).']},
        'extensions': {
            node_contract.EXTENSION: {'format': 'factory.node-contracts/1', 'nodes': nc_nodes},
        },
    }
    plan_doc = {
        'format': 'factory.plan/1',
        'planner': str(graph.get('planner') or 'factory.ai_planner'),
        'nodes': [
            {
                'node_id': str(gn['node_id']),
                'node_contract': str(gn.get('node_contract') or gn['node_id']),
                'depends_on': [str(d) for d in (gn.get('depends_on') or [])],
            }
            for gn in g_nodes
        ],
    }
    task_stub = {
        'task_id': task_id,
        'objective': f'Execute TLC-verified TaskGraph {task_id}',
        'allowed_effects': ['workspace.read', 'workspace.write', 'process.exec'],
        'target': 'spark-gb10',
        'budget': {'max_turns': 300, 'wall_clock_s': 21600},
        'component_cc': 'factory.source_workbench',
        'source': {'subpath': 'llama.cpp', 'pre_integration_commit': '9048bad8d6e3a0f9f1726e238e451181c7e02613'},
    }
    return contract_doc, plan_doc, task_stub


def ingest_graph_for_scheduler(
    graph_json_path_or_dict: str | Path | dict[str, Any],
    factory_home: str | Path,
    *,
    mode: str = 'rehearse',
    task_id: str | None = None,
    source_plan_id: str | None = None,
    source_intent_id: str | None = None,
) -> dict[str, Any]:
    """Validate Planner's ``graph.json`` and initialize a real ``m2-muk-2`` Factory Home + SQLite Store."""
    if mode not in {'rehearse', 'live'}:
        raise ValueError(f"Unsupported scheduler mode {mode!r}; expected 'rehearse' or 'live'")

    plan_dir: Path | None = None
    if isinstance(graph_json_path_or_dict, (str, Path)):
        gpath = Path(graph_json_path_or_dict).expanduser().resolve()
        if not gpath.is_file():
            raise ValueError(f'graph.json not found at {gpath}')
        graph = json.loads(gpath.read_text(encoding='utf-8'))
        plan_dir = gpath.parent
    else:
        graph = copy.deepcopy(graph_json_path_or_dict)

    tlc_provenance = validate_verified_graph(graph)
    catalog = plan_catalog.load()
    catalog_ids = set(catalog['capsules'])

    resolved_plan_id = source_plan_id or tlc_provenance.get('planner_run_id') or (plan_dir.name if plan_dir else None)
    resolved_intent_id = source_intent_id or tlc_provenance.get('intent_run_id')
    if plan_dir and not resolved_intent_id and (plan_dir / 'plan-record.json').is_file():
        try:
            prec = json.loads((plan_dir / 'plan-record.json').read_text(encoding='utf-8'))
            resolved_intent_id = prec.get('intent_run_id')
        except ValueError:
            pass

    raw_tid = task_id or graph.get('task_id') or resolved_plan_id or 'scheduled-task'
    clean_tid = sanitize_task_id(raw_tid)

    sibling_contract = (plan_dir / 'contract.json') if plan_dir and (plan_dir / 'contract.json').is_file() else None
    sibling_plan = (plan_dir / 'plan.json') if plan_dir and (plan_dir / 'plan.json').is_file() else None
    sibling_task = (plan_dir / 'task.json') if plan_dir and (plan_dir / 'task.json').is_file() else None

    if sibling_contract and sibling_plan:
        contract_doc = json.loads(sibling_contract.read_text(encoding='utf-8'))
        plan_doc = json.loads(sibling_plan.read_text(encoding='utf-8'))
        task_stub = json.loads(sibling_task.read_text(encoding='utf-8')) if sibling_task else {}
        nc_ext = copy.deepcopy((contract_doc.get('extensions') or {}).get(node_contract.EXTENSION) or {})
        upgraded_nodes = [_prepare_preliminary_node(n, catalog_ids) for n in (nc_ext.get('nodes') or [])]
        contract_doc = dict(
            contract_doc,
            contract_id=clean_tid,
            extensions=dict(
                contract_doc.get('extensions') or {},
                **{node_contract.EXTENSION: {'format': 'factory.node-contracts/1', 'nodes': upgraded_nodes}},
            ),
        )
    else:
        contract_doc, plan_doc, task_stub = _reconstruct_from_standalone_graph(graph, catalog_ids, task_id=clean_tid)

    # Validate upgraded preliminary node contracts strictly against m2-muk-2 node_contract + node_finalize!
    contract_v2.validate(contract_doc)
    nc_doc = node_contract.from_contract(contract_doc)
    nc_problems = node_contract.problems(nc_doc, contract_doc)
    if nc_problems:
        raise ValueError('Upgraded preliminary node contracts failed validation: ' + '; '.join(nc_problems[:10]))
    for n in nc_doc['nodes']:
        pp = node_finalize.preliminary_problems(n)
        if pp:
            raise ValueError(f"Preliminary contract {n['node_id']} failed check: " + '; '.join(pp))

    home = Path(factory_home).expanduser().resolve()
    handoff_dir = home / 'planner_handoff'
    handoff_dir.mkdir(parents=True, exist_ok=True)

    contract_out = handoff_dir / 'contract.json'
    plan_out = handoff_dir / 'plan.json'
    graph_out = handoff_dir / 'graph.json'
    task_out = handoff_dir / 'task.json'

    contract_out.write_text(json.dumps(contract_doc, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    plan_out.write_text(json.dumps(plan_doc, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    graph_out.write_text(json.dumps(graph, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')

    raw_target = task_stub.get('target') or (contract_doc.get('target') or {}).get('profile') or 'spark-gb10'
    if isinstance(raw_target, str) and raw_target not in targets.PROFILES:
        norm_target: str | dict[str, Any] = 'jetson-orin' if 'jetson' in raw_target.lower() else 'spark-gb10'
    else:
        norm_target = raw_target

    allowed_effects = list(task_stub.get('allowed_effects') or ['workspace.read', 'workspace.write', 'process.exec'])
    raw_budget = task_stub.get('budget') or {}
    budget = {
        'max_turns': max(1, int(raw_budget.get('max_turns') or 300)),
        'wall_clock_s': max(1, int(raw_budget.get('wall_clock_s') or 21600)),
    }
    raw_source = task_stub.get('source') or {}
    subpath = str(raw_source.get('subpath') or 'llama.cpp').strip('/') or 'llama.cpp'
    rev = str(raw_source.get('pre_integration_commit') or '9048bad8d6e3a0f9f1726e238e451181c7e02613')

    checkout_dir = (home / 'agent-workspace' / subpath).resolve()
    has_owned_checkout = (checkout_dir / '.git').exists()
    constraints: dict[str, Any] = {
        'owned_checkout_only': True,
        'local_commits': bool(mode == 'live' and has_owned_checkout),
    }
    if mode == 'rehearse':
        constraints['finalize_ahead_of_dependencies'] = True

    first_cc = str(task_stub.get('component_cc') or '').strip()
    if not first_cc or first_cc == 'factory.custom':
        first_cc = next(
            (
                c
                for n in nc_doc['nodes']
                for c in ((n.get('work') or {}).get('eligible_ccs') or [])
                if c in catalog_ids
            ),
            'factory.source_workbench',
        )

    operator_labels: dict[str, str] = {'scheduler_mode': mode}
    if resolved_plan_id:
        operator_labels['source_plan_id'] = str(resolved_plan_id)
    if resolved_intent_id:
        operator_labels['source_intent_id'] = str(resolved_intent_id)

    # Strictly whitelisted keys required by m2-muk-2 Controller.init_task (controller.py:215-218)
    task_envelope = {
        'task_id': clean_tid,
        'objective': str(task_stub.get('objective') or contract_doc.get('purpose') or f'Execute {clean_tid}'),
        'constraints': constraints,
        'allowed_effects': allowed_effects,
        'target': norm_target,
        'budget': budget,
        'contract_id': contract_out.relative_to(home).as_posix(),
        'plan': plan_out.name,
        'initial_run_config': dict(task_stub.get('initial_run_config') or {'env': {}}),
        'component_cc': first_cc,
        'source': {
            'subpath': subpath,
            'pre_integration_commit': rev,
        },
        'operator_labels': operator_labels,
    }
    task_out.write_text(json.dumps(task_envelope, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')

    handoff_meta = {
        'schema': 'factory.scheduler-handoff/1',
        'created_at': time.time(),
        'mode': mode,
        'task_id': clean_tid,
        'source_plan_id': resolved_plan_id,
        'source_intent_id': resolved_intent_id,
        'tlc_provenance': tlc_provenance,
    }
    (handoff_dir / 'metadata.json').write_text(json.dumps(handoff_meta, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')

    ctrl = Controller(home, grants=allowed_effects)
    try:
        seeded_tid = ctrl.init_task(task_out)
        nw = scheduler.next_work(ctrl.store, seeded_tid)
        seeded_graph = taskgraph.plan_get(ctrl.store, seeded_tid)
    finally:
        ctrl.store.close()

    run_id = compute_run_id(home, seeded_tid)
    handoff_meta['run_id'] = run_id
    (handoff_dir / 'metadata.json').write_text(json.dumps(handoff_meta, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')

    return {
        'run_id': run_id,
        'task_id': seeded_tid,
        'factory_home': str(home),
        'mode': mode,
        'source_plan_id': resolved_plan_id,
        'source_intent_id': resolved_intent_id,
        'next_work': nw,
        'graph': seeded_graph,
        'tlc_provenance': tlc_provenance,
    }


def build_final_from_brief(brief: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """Synthesize a concrete, schema-valid ``stage: "final"`` proposal from ``scheduler.finalize_brief``."""
    prelim = copy.deepcopy(brief['preliminary'])
    nid = str(prelim['node_id'])
    work = dict(prelim.get('work') or {})
    eligible = list(work.get('eligible_ccs') or work.get('helpful_ccs') or [])
    known_caps = brief.get('capsules') or {}
    bound_ccs = [c for c in eligible if c in known_caps] or eligible[:2]
    work['bound_ccs'] = bound_ccs[:12]

    final = copy.deepcopy(prelim)
    final['stage'] = 'final'
    final.pop('slots', None)
    final.pop('bounds', None)
    final['work'] = work

    briefing = dict(final.get('briefing') or {})
    facts = list(briefing.get('facts') or [])
    versions_str = ', '.join(
        f"{c}@{known_caps.get(c, {}).get('version', '?')}" for c in bound_ccs
    )
    facts.append(f'Scheduler bound capsules [{versions_str}] against live CC catalog.')
    upstream = brief.get('upstream') or {}
    if upstream:
        facts.append(f'Upstream accepted outputs inspected: {sorted(upstream)}.')
    briefing['facts'] = facts[:24]
    final['briefing'] = briefing

    rationale = (
        f"Finalized preliminary node `{nid}` into concrete execution contract: bound {bound_ccs} "
        f"({versions_str}), preserved all output criteria, verifiers, and authority/limit ceilings."
    )
    return final, rationale


def finalize_node(
    factory_home: str | Path,
    task_id: str,
    *,
    node_id: str | None = None,
    final: dict[str, Any] | None = None,
    rationale: str | None = None,
    preview_only: bool = False,
) -> dict[str, Any]:
    """Run real ``scheduler.finalize_brief`` + ``scheduler.issue_turn`` + ``scheduler.finalize`` on one node."""
    home = Path(factory_home).expanduser().resolve()
    ctrl = Controller(home)
    try:
        nw_before = scheduler.next_work(ctrl.store, task_id)
        target_node = node_id
        if not target_node:
            to_fin = nw_before.get('to_finalize') or []
            if not to_fin:
                raise ValueError('No preliminary nodes are waiting for finalization right now')
            target_node = str(to_fin[0]['node_id'])

        brief = scheduler.finalize_brief(ctrl.store, task_id, target_node)
        dry_dir = home / 'dry-run'
        dry_dir.mkdir(parents=True, exist_ok=True)
        (dry_dir / f'{target_node}.brief.json').write_text(
            json.dumps(brief, indent=2, ensure_ascii=False, default=str) + '\n',
            encoding='utf-8',
        )

        if final is None and rationale is None:
            proposed_final, proposed_rationale = build_final_from_brief(brief)
        else:
            proposed_final = final
            proposed_rationale = rationale if rationale is not None else ''

        if preview_only:
            prev = scheduler.preview_proposal(
                ctrl.store, task_id, target_node, proposed_final, proposed_rationale,
            )
            (dry_dir / f'{target_node}.proposals.json').write_text(
                json.dumps({'mode': 'preview', 'result': prev, 'final': proposed_final}, indent=2, ensure_ascii=False) + '\n',
                encoding='utf-8',
            )
            return {
                **prev,
                'node_id': target_node,
                'preview_only': True,
                'mode': 'preview',
                'brief': brief,
                'preliminary': brief['preliminary'],
                'final': proposed_final,
                'proposal': proposed_final,
                'rationale': proposed_rationale,
                'next_work': scheduler.next_work(ctrl.store, task_id),
            }

        turn = scheduler.issue_turn(ctrl.store, task_id, target_node, attempt=1, deadline_s=300, mode='finalize')
        try:
            verdict = scheduler.finalize(
                ctrl.store,
                task_id,
                target_node,
                proposed_final,
                proposed_rationale,
                by='scheduler-agent',
                turn=turn['token'],
            )
        finally:
            scheduler.close_turn(ctrl.store, task_id, turn['turn_id'], returncode=0)

        finals = [r for r in scheduler.recorded_finals(ctrl.store, task_id) if r['node_id'] == target_node]
        latest_record = finals[-1] if finals else None
        (dry_dir / f'{target_node}.proposals.json').write_text(
            json.dumps(
                {
                    'mode': 'finalize',
                    'turn_id': turn['turn_id'],
                    'verdict': verdict,
                    'record': latest_record,
                },
                indent=2,
                ensure_ascii=False,
                default=str,
            ) + '\n',
            encoding='utf-8',
        )
        admitted_final = latest_record['final'] if latest_record else proposed_final
        return {
            **verdict,
            'node_id': target_node,
            'preview_only': False,
            'turn_id': turn['turn_id'],
            'brief': brief,
            'preliminary': brief['preliminary'],
            'final': admitted_final,
            'proposal': proposed_final,
            'diff': latest_record.get('diff', []) if latest_record else verdict.get('diff', []),
            'edits': latest_record.get('edits') if latest_record else None,
            'bound_ccs': (admitted_final.get('work') or {}).get('bound_ccs', []) if isinstance(admitted_final, dict) else [],
            'cc_versions': latest_record.get('cc_versions', {}) if latest_record else {},
            'rationale': latest_record.get('rationale') if latest_record else proposed_rationale,
            'next_work': scheduler.next_work(ctrl.store, task_id),
        }
    finally:
        ctrl.store.close()

"""Planner -> scheduler hand-off (stage 3): start a factory task from the planner's verified deliverable.

Who owns what:

* The **planner** owns its deliverable, a planning run directory with ``graph.json`` (static checks passed and the
  TLC proof), ``contract.json`` (``factory.contract/2`` with the node contracts), ``plan.json`` (``factory.plan/1``)
  and ``task.json`` (objective, target, source, budget, effects). This module checks it and refuses with every
  problem named. It never writes contract content the planner did not write: no placeholder model, metric,
  target or engine revision.
* The **scheduler** (``scheduler.py``, ``scheduler_agent.py``) turns each preliminary node contract into its final
  one right before the node runs, and may only make it stricter. Every planned node contract is preliminary by
  definition, so a node the planner left without a stage is declared preliminary here and given the one slot the
  scheduler always fills (``work.bound_ccs``); the declaration is recorded in the hand-off metadata.
* ``finalize_node`` runs one scheduler agent turn for a node (Codex; ``runner`` is injectable for tests), admits an
  operator-authored final (recorded ``by='operator'``), or previews a proposal without admitting it. All three go
  through the same never-weaker admission.
"""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
import re
import time
from typing import Any

from . import contract_v2, node_contract, node_finalize, plan_catalog, scheduler, targets
from .controller import Controller

SAFE_TASK_ID = re.compile(r'^[A-Za-z0-9_-]+$')
HANDOFF = 'factory.scheduler-handoff/2'
DELIVERABLE = ('graph.json', 'contract.json', 'plan.json', 'task.json')
TASK_KEYS = ('objective', 'constraints', 'allowed_effects', 'target', 'budget', 'initial_run_config', 'component_cc',
             'source', 'resources', 'operator_labels')


def sanitize_task_id(raw: str | None, fallback: str = 'scheduled-task') -> str:
    cleaned = re.sub(r'[^A-Za-z0-9_-]+', '-', str(raw or '').strip()).strip('-')
    if not cleaned or not SAFE_TASK_ID.fullmatch(cleaned):
        return fallback
    return cleaned[:120]


def compute_run_id(factory_home: str | Path, task_id: str) -> str:
    """Matches ``FactoryHttpService.run_id(path, task_id)`` byte for byte."""
    resolved = str(Path(factory_home).expanduser().resolve())
    return hashlib.sha256((resolved + '\0' + task_id).encode('utf-8')).hexdigest()[:24]


def validate_verified_graph(graph: Any) -> dict[str, Any]:
    """Fail closed unless ``graph`` is a static-check-passed and TLC-proven TaskGraph."""
    if not isinstance(graph, dict):
        raise ValueError('Planner graph.json must be a JSON object')
    fmt = graph.get('schema') or graph.get('format')
    if fmt and fmt != 'factory.taskgraph/1':
        raise ValueError(f'Unsupported TaskGraph format {fmt!r}; expected factory.taskgraph/1')
    if not isinstance(graph.get('nodes'), list) or not graph['nodes']:
        raise ValueError('Planner graph.json contains no nodes')
    ver = graph.get('verification')
    if not isinstance(ver, dict):
        raise ValueError('Refusing unverified graph.json: missing `verification` block')
    if (ver.get('static_checks') or {}).get('passed') is not True:
        raise ValueError('Refusing unverified graph.json: `verification.static_checks.passed` is not true')
    if not isinstance(ver.get('tlc'), dict) or ver['tlc'].get('passed') is not True:
        raise ValueError('Refusing unverified graph.json: `verification.tlc.passed` is not true')
    exec_model = graph.get('execution_model')
    if not isinstance(exec_model, dict) or not exec_model.get('proven'):
        raise ValueError('Refusing graph.json without proven TLC `execution_model`')
    return {'static_checks': ver['static_checks'], 'tlc': ver['tlc'], 'execution_model': exec_model,
            'planner_run_id': graph.get('planner_run_id'), 'intent_run_id': graph.get('intent_run_id')}


def _read(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise ValueError(f'{path.name}: unreadable ({exc})') from None
    if not isinstance(value, dict):
        raise ValueError(f'{path.name}: not a JSON object')
    return value


def _declare_preliminary(contract_doc: dict[str, Any], catalog_ids: set[str]) -> tuple[dict[str, Any], list[str]]:
    """Mark the planner's node contracts preliminary (the scheduler finalizes every planned node) and give each the
    bind slot. Nothing else changes: criteria, verifiers, reviews, ceilings and capsules stay as the planner wrote
    them; a missing judge or capsule is the scheduler's to add (stricter) or the planner's to fix."""
    document = copy.deepcopy(contract_doc)
    nodes = ((document.get('extensions') or {}).get(node_contract.EXTENSION) or {}).get('nodes') or []
    declared = []
    for node in nodes:
        if node.get('stage') in (None, node_finalize.PRELIMINARY):
            if node.get('stage') is None:
                node['stage'] = node_finalize.PRELIMINARY
                declared.append(node['node_id'])
            work = node.setdefault('work', {})
            if not work.get('eligible_ccs'):
                work['eligible_ccs'] = [c for c in work.get('helpful_ccs') or [] if c in catalog_ids]
            slots = node.setdefault('slots', [])
            if not any(slot.get('at') == 'work.bound_ccs' for slot in slots):
                slots.append({'id': 'bind', 'at': 'work.bound_ccs', 'kind': 'ccs',
                              'from': 'work.eligible_ccs, the capsule catalog and what failed before for this node.'})
            node.setdefault('briefing', dict(summary=str(node.get('objective') or node['node_id'])[:300]))
    return document, declared


def deliverable_problems(plan_dir: Path) -> list[str]:
    missing = [name for name in DELIVERABLE if not (plan_dir / name).is_file()]
    return [f'the planning run has no {name}' for name in missing]


def ingest_graph_for_scheduler(graph_json_path: str | Path, factory_home: str | Path, *, mode: str = 'rehearse',
                               task_id: str | None = None, source_plan_id: str | None = None,
                               source_intent_id: str | None = None) -> dict[str, Any]:
    """Check a planning run's deliverable (the directory of ``graph_json_path``) and initialize a factory task in
    ``factory_home``. ``mode`` is ``rehearse`` (finalize ahead of dependencies to preview the graph) or ``live``."""
    if mode not in {'rehearse', 'live'}:
        raise ValueError(f"Unsupported scheduler mode {mode!r}; expected 'rehearse' or 'live'")
    if not isinstance(graph_json_path, (str, Path)):
        validate_verified_graph(graph_json_path)  # an unverified graph is refused for that first
        raise ValueError('Hand over a planning run (its graph.json path): the contract, plan and task travel with the '
                         'graph; a bare graph is not enough to run')
    gpath = Path(graph_json_path).expanduser().resolve()
    plan_dir = gpath.parent
    problems = deliverable_problems(plan_dir)
    if problems:
        raise ValueError('Incomplete planner deliverable: ' + '; '.join(problems))
    graph = _read(gpath)
    provenance = validate_verified_graph(graph)
    contract_doc, plan_doc, task_doc = (_read(plan_dir / name) for name in ('contract.json', 'plan.json', 'task.json'))

    catalog_ids = set(plan_catalog.load()['capsules'])
    clean_tid = sanitize_task_id(task_id or task_doc.get('task_id') or graph.get('task_id') or source_plan_id)
    contract_doc, declared = _declare_preliminary(dict(contract_doc, contract_id=clean_tid), catalog_ids)
    contract_v2.validate(contract_doc)
    nc_doc = node_contract.from_contract(contract_doc)
    found = list(node_contract.problems(nc_doc, contract_doc) if nc_doc else ['contract.json carries no node contracts'])
    for node in (nc_doc or {}).get('nodes', []):
        found += node_finalize.preliminary_problems(node)
    target = task_doc.get('target')
    if isinstance(target, str) and target not in targets.PROFILES:
        found.append(f'task.json target {target!r} is not a known profile ({", ".join(sorted(targets.PROFILES))})')
    source = task_doc.get('source') or {}
    if not source.get('subpath') or not source.get('pre_integration_commit'):
        found.append('task.json names no source (subpath and pre_integration_commit)')
    elif mode == 'live' and not re.fullmatch(r'[0-9a-f]{40}', str(source['pre_integration_commit'])):
        found.append(f'task.json source revision {source["pre_integration_commit"]!r} is not a pinned commit; a live '
                     'run needs the full commit the planner was given')
    if found:
        raise ValueError('The planner deliverable cannot start a factory task: ' + '; '.join(found[:20]))

    home = Path(factory_home).expanduser().resolve()
    handoff = home / 'planner_handoff'
    handoff.mkdir(parents=True, exist_ok=True)
    (handoff / 'contract.json').write_text(json.dumps(contract_doc, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    (handoff / 'plan.json').write_text(json.dumps(plan_doc, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    (handoff / 'graph.json').write_text(json.dumps(graph, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    envelope = {k: copy.deepcopy(task_doc[k]) for k in TASK_KEYS if k in task_doc}
    envelope.update(task_id=clean_tid, contract_id=str((handoff / 'contract.json').resolve()), plan='plan.json')
    constraints = dict(envelope.get('constraints') or {})
    if mode == 'rehearse':
        constraints['finalize_ahead_of_dependencies'] = True
    envelope['constraints'] = constraints
    labels = dict(envelope.get('operator_labels') or {}, scheduler_mode=mode)
    plan_id = source_plan_id or provenance.get('planner_run_id') or plan_dir.name
    intent_id = source_intent_id or provenance.get('intent_run_id')
    labels.update({k: str(v) for k, v in (('source_plan_id', plan_id), ('source_intent_id', intent_id)) if v})
    envelope['operator_labels'] = labels
    (handoff / 'task.json').write_text(json.dumps(envelope, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')

    ctrl = Controller(home, grants=list(envelope.get('allowed_effects') or []))
    try:
        seeded = ctrl.init_task(handoff / 'task.json')
        work = scheduler.next_work(ctrl.store, seeded)
        from .taskgraph import plan_get
        seeded_graph = plan_get(ctrl.store, seeded)
    finally:
        ctrl.store.close()
    run_id = compute_run_id(home, seeded)
    meta = dict(schema=HANDOFF, created_at=time.time(), mode=mode, task_id=seeded, run_id=run_id,
                source_plan_id=plan_id, source_intent_id=intent_id, tlc_provenance=provenance,
                declared_preliminary=declared)
    (handoff / 'metadata.json').write_text(json.dumps(meta, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    return dict(run_id=run_id, task_id=seeded, factory_home=str(home), mode=mode, source_plan_id=plan_id,
                source_intent_id=intent_id, next_work=work, graph=seeded_graph, tlc_provenance=provenance,
                declared_preliminary=declared)


def finalize_node(factory_home: str | Path, task_id: str, *, node_id: str | None = None,
                  final: dict[str, Any] | None = None, rationale: str | None = None, preview_only: bool = False,
                  runner=None) -> dict[str, Any]:
    """Finalize one node: the scheduler agent's turn (no ``final``), an operator-authored ``final`` (recorded
    ``by='operator'``), or with ``preview_only`` a check of ``final`` (default: the draft) without admitting it."""
    home = Path(factory_home).expanduser().resolve()
    ctrl = Controller(home)
    try:
        store = ctrl.store
        waiting = scheduler.next_work(store, task_id).get('to_finalize') or []
        if not node_id:
            if not waiting:
                raise ValueError('No preliminary node is waiting for its final right now')
            node_id = str(waiting[0]['node_id'])
        brief = scheduler.finalize_brief(store, task_id, node_id)
        if preview_only:
            proposal = final if final is not None else node_finalize.draft_final(brief['preliminary'])
            result = scheduler.preview_proposal(store, task_id, node_id, proposal, rationale or 'preview')
            return dict(result, node_id=node_id, preview_only=True, mode='preview', brief=brief,
                        preliminary=brief['preliminary'], proposal=proposal, next_work=scheduler.next_work(store, task_id))
        if final is not None:
            verdict = scheduler.finalize(store, task_id, node_id, final, rationale or '', by='operator')
            mode, turn_id = 'operator', None
        else:
            from .scheduler_agent import run_subprocess, turn_seconds
            run = runner or run_subprocess
            attempt = 1 + sum(o['node_id'] == node_id for o in scheduler.turn_outcomes(store, task_id))
            turn = scheduler.issue_turn(store, task_id, node_id, attempt, deadline_s=turn_seconds(None)[1])
            try:
                code = run(home, task_id, node_id, attempt, turn=turn['token'])
            except Exception:  # noqa: BLE001 - the turn still gets its outcome
                code = 1
            ended = scheduler.close_turn(store, task_id, turn['turn_id'], code)
            verdict = dict(admitted=ended['outcome'] == 'admitted', outcome=ended['outcome'],
                           problems=ended.get('problems') or [])
            mode, turn_id = 'scheduler-agent', turn['turn_id']
        records = [r for r in scheduler.recorded_finals(store, task_id) if r['node_id'] == node_id]
        record = records[-1] if records and verdict.get('admitted') else None
        admitted = (record or {}).get('final')
        return dict(verdict, node_id=node_id, preview_only=False, mode=mode, turn_id=turn_id, brief=brief,
                    preliminary=brief['preliminary'], final=admitted, proposal=final,
                    diff=(record or {}).get('diff', verdict.get('diff', [])), edits=(record or {}).get('edits'),
                    bound_ccs=((admitted or {}).get('work') or {}).get('bound_ccs', []),
                    cc_versions=(record or {}).get('cc_versions', {}), rationale=(record or {}).get('rationale'),
                    by=(record or {}).get('by'), next_work=scheduler.next_work(store, task_id))
    finally:
        ctrl.store.close()

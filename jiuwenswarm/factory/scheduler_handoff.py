"""Planner -> scheduler hand-off (stage 3): start a factory task from the planner's verified deliverable.

Who owns what:

* The **planner** owns its deliverable, a planning run directory with ``graph.json`` (static checks passed and the
  TLC proof), ``contract.json`` (``factory.contract/2`` with the node contracts), ``plan.json`` (``factory.plan/1``)
  and ``task.json`` (objective, target, source, budget, effects). This module checks it and refuses with every
  problem named. It never writes contract content the planner did not write: no placeholder model, metric,
  target or engine revision.
* The **scheduler** (``scheduler.py``, ``scheduler_agent.py``) turns each preliminary node contract into its final
  one right before the node runs, and may only make it stricter. The planner writes every node contract
  preliminary, with its eligible capsules, the bind slot (``ccs``) and one node verifier; a contract that is not preliminary is refused here, never patched.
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

from . import contract_v2, node_contract, node_finalize, scheduler, targets
from .controller import Controller

SAFE_TASK_ID = re.compile(r'^[A-Za-z0-9_-]+$')
HANDOFF = 'factory.scheduler-handoff/2'
DELIVERABLE = ('graph.json', 'contract.json', 'plan.json', 'task.json')
COMMIT = re.compile(r'[0-9a-f]{7,40}')  # a commit hash (short ones are git prefixes); never a moving ref like HEAD


class SchedulerUnavailable(RuntimeError):
    """The scheduler agent cannot run on this machine (no Codex binary or sign-in); every reason is in ``problems``."""

    def __init__(self, problems):
        self.problems = list(problems)
        super().__init__('The scheduler agent is not available: ' + '; '.join(self.problems))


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


def _read(path: Path) -> tuple[dict[str, Any], bytes]:
    try:
        data = path.read_bytes()
        value = json.loads(data)
    except (OSError, ValueError) as exc:
        raise ValueError(f'{path.name}: unreadable ({exc})') from None
    if not isinstance(value, dict):
        raise ValueError(f'{path.name}: not a JSON object')
    return value, data


def _retain_file(path: Path, data: bytes) -> None:
    try:
        with path.open('xb') as output:
            output.write(data)
    except FileExistsError:
        if path.read_bytes() != data:
            raise ValueError(f'This Factory home already has a different planner handoff {path.name}') from None


def _accepted_provenance(plan_dir, provenance, digests, source_plan_id, source_intent_id):
    """Use the planner's acceptance record to bind its graph to the other delivered files."""
    record, data = _read(plan_dir / 'plan-record.json')
    if record.get('format') != 'factory.plan-record/1' or record.get('outcome') != 'accepted':
        raise ValueError('The planning run has no accepted plan-record.json')
    expected = record.get('outputs')
    if not isinstance(expected, dict):
        raise ValueError('The accepted plan record has no output digests')
    for name, sha in digests.items():
        if expected.get(name) != sha:
            raise ValueError(f'{name} digest differs from the accepted plan record')
    plan_id = provenance['planner_run_id']
    intent_id = provenance['intent_run_id']
    if not isinstance(plan_id, str) or not plan_id or (source_plan_id and source_plan_id != plan_id):
        raise ValueError('The planner run ID differs from the accepted graph')
    if intent_id != record.get('intent_run_id') or (source_intent_id and source_intent_id != intent_id):
        raise ValueError('The intent run ID differs from the accepted planner lineage')
    return dict(source_plan_id=plan_id, source_intent_id=intent_id,
                plan_record_sha256=hashlib.sha256(data).hexdigest(), outputs=digests)


def _stage_problems(nc_doc: dict[str, Any] | None) -> list[str]:
    """Every planned node contract is preliminary, as the planner writes it (plan_compile): the scheduler writes each
    final. A planner node in any other stage would skip the scheduler, so it is refused."""
    return [f'{n.get("node_id", "?")}: the planner wrote stage {n.get("stage")!r}; a planned node contract is '
            f'{node_finalize.PRELIMINARY!r} (the scheduler writes the final)'
            for n in (nc_doc or {}).get('nodes', []) if n.get('stage') != node_finalize.PRELIMINARY]


def deliverable_problems(plan_dir: Path) -> list[str]:
    missing = [name for name in DELIVERABLE if not (plan_dir / name).is_file()]
    return [f'the planning run has no {name}' for name in missing]


def parallel_problems(task_doc: dict[str, Any], model: dict[str, Any]) -> list[str]:
    """task.json's parallel bounds (written by the planner from its proof) must be the proof's: the same exclusive
    resources and max_parallel, and no more nodes at once than were proven."""
    parallel = (task_doc.get('constraints') or {}).get('parallel') or {}
    found = []
    if 'exclusive' in parallel and parallel['exclusive'] != model.get('exclusive'):
        found.append('task.json constraints.parallel.exclusive differs from the proven execution model')
    if 'max_parallel' in parallel and parallel['max_parallel'] != model.get('max_parallel'):
        found.append('task.json constraints.parallel.max_parallel differs from the proven execution model')
    proven = model.get('max_parallel')
    if isinstance(parallel.get('max_nodes'), int) and isinstance(proven, int) and parallel['max_nodes'] > proven:
        found.append(f'task.json runs {parallel["max_nodes"]} nodes at once; the proof covers at most {proven}')
    return found


def reprove(nc_doc: dict[str, Any], model: dict[str, Any], directory: Path) -> list[str]:
    """Model-check the node contracts again with TLC (the planner's check) and compare the execution model with
    the one the deliverable claims. A deliverable that was not stored by the planner is trusted only this way."""
    from . import tla_check
    try:
        result = tla_check.check(nc_doc, directory, max_parallel=model.get('max_parallel'),
                                 attempts=model.get('default_attempts'))
    except tla_check.TlaUnavailable as exc:
        return [f'the pasted planning run cannot be proven here ({exc}); start from a stored planning run']
    found = [f'TLC: {p}' for p in result.get('problems') or []]
    if not result.get('passed'):
        found.append('TLC did not prove the pasted node contracts')
    proven = result.get('execution_model') or {}
    if proven.get('exclusive') != model.get('exclusive'):
        found.append('graph.json execution_model.exclusive is not what TLC derives from the contract')
    return found


def write_deliverable(bundle: dict[str, Any], directory: Path) -> Path:
    """Write a deliverable sent as one JSON object (``{graph, contract, plan, task}``) as a planning run directory;
    returns its graph.json path. A bare graph, or a bundle with parts missing, is refused naming what is missing."""
    parts = {name: bundle.get(name.removesuffix('.json')) for name in DELIVERABLE}
    if not isinstance(parts['graph.json'], dict):
        validate_verified_graph(bundle)  # a bare graph: an unverified one is refused for that first
        missing = [name for name in DELIVERABLE if name != 'graph.json']
    else:
        missing = [name for name, doc in parts.items() if not isinstance(doc, dict)]
    if missing:
        raise ValueError('Incomplete planner deliverable: send {"graph", "contract", "plan", "task"} (the planning '
                         "run's four files) or start from the planning run; missing " + ', '.join(missing))
    directory.mkdir(parents=True, exist_ok=True)
    for name, doc in parts.items():
        (directory / name).write_text(json.dumps(doc, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    return directory / 'graph.json'


def ingest_graph_for_scheduler(graph_json_path: str | Path, factory_home: str | Path, *, mode: str = 'rehearse',
                               task_id: str | None = None, source_plan_id: str | None = None,
                               source_intent_id: str | None = None) -> dict[str, Any]:
    """Check a planning run's deliverable (the directory of ``graph_json_path``) and initialize a factory task in
    ``factory_home``. ``mode`` is ``rehearse`` (finalize ahead of dependencies to preview the graph) or ``live``."""
    if mode not in {'rehearse', 'live'}:
        raise ValueError(f"Unsupported scheduler mode {mode!r}; expected 'rehearse' or 'live'")
    uploaded = isinstance(graph_json_path, dict)
    if uploaded:
        if mode != 'rehearse':
            raise ValueError('A pasted planning run starts a rehearsal only; a live run starts from a planning run '
                             'the planner stored')
        graph_json_path = write_deliverable(graph_json_path, Path(factory_home).expanduser().resolve() / 'planner_upload')
    elif not isinstance(graph_json_path, (str, Path)):
        raise ValueError('Hand over a planning run: its graph.json path or its four files as one JSON object')
    gpath = Path(graph_json_path).expanduser().resolve()
    plan_dir = gpath.parent
    problems = deliverable_problems(plan_dir)
    if problems:
        raise ValueError('Incomplete planner deliverable: ' + '; '.join(problems))
    graph, graph_bytes = _read(gpath)
    provenance = validate_verified_graph(graph)
    contract_doc, source_contract_bytes = _read(plan_dir / 'contract.json')
    _, plan_bytes = _read(plan_dir / 'plan.json')
    task_doc, source_task_bytes = _read(plan_dir / 'task.json')

    clean_tid = sanitize_task_id(task_id or task_doc.get('task_id') or graph.get('task_id') or source_plan_id)
    contract_doc = dict(contract_doc, contract_id=clean_tid)
    contract_v2.validate(contract_doc)
    nc_doc = node_contract.from_contract(contract_doc)
    found = list(node_contract.problems(nc_doc, contract_doc) if nc_doc else ['contract.json carries no node contracts'])
    found += _stage_problems(nc_doc)
    for node in (nc_doc or {}).get('nodes', []):
        found += node_finalize.preliminary_problems(node)
    target = task_doc.get('target')
    if isinstance(target, str) and target not in targets.PROFILES:
        found.append(f'task.json target {target!r} is not a known profile ({", ".join(sorted(targets.PROFILES))})')
    source = task_doc.get('source') or {}
    if not source.get('subpath') or not source.get('pre_integration_commit'):
        found.append('task.json names no source (subpath and pre_integration_commit)')
    elif mode == 'live' and not COMMIT.fullmatch(str(source['pre_integration_commit'])):
        found.append(f'task.json source revision {source["pre_integration_commit"]!r} is not a commit; a live run '
                     'needs the commit the planner was given, not a moving ref')
    found += parallel_problems(task_doc, provenance.get('execution_model') or {})
    if found:
        raise ValueError('The planner deliverable cannot start a factory task: ' + '; '.join(found[:20]))

    accepted = None
    if not uploaded and (mode == 'live' or (plan_dir / 'plan-record.json').is_file()):
        bundle_bytes = zip(DELIVERABLE, (graph_bytes, source_contract_bytes, plan_bytes, source_task_bytes))
        digests = {name: hashlib.sha256(data).hexdigest() for name, data in bundle_bytes}
        accepted = _accepted_provenance(plan_dir, provenance, digests, source_plan_id, source_intent_id)
    else:
        found = reprove(nc_doc, provenance['execution_model'], plan_dir / 'tlc')
        if found:
            raise ValueError('The planner deliverable cannot start a factory task: ' + '; '.join(found[:20]))

    home = Path(factory_home).expanduser().resolve()
    handoff = home / 'planner_handoff'
    handoff.mkdir(parents=True, exist_ok=True)
    contract_file = handoff / 'contract.json'
    contract_bytes = (json.dumps(contract_doc, indent=2, ensure_ascii=False) + '\n').encode('utf-8')
    _retain_file(contract_file, contract_bytes)
    _retain_file(handoff / 'plan.json', plan_bytes)
    _retain_file(handoff / 'graph.json', graph_bytes)
    contract_sha256 = hashlib.sha256(contract_bytes).hexdigest()
    envelope = {k: copy.deepcopy(task_doc[k]) for k in TASK_KEYS if k in task_doc}
    envelope.update(task_id=clean_tid, contract_id=contract_file.relative_to(home).as_posix(), plan='plan.json')
    constraints = dict(envelope.get('constraints') or {}, contract_sha256=contract_sha256)
    if mode == 'rehearse':
        constraints['finalize_ahead_of_dependencies'] = True
    envelope['constraints'] = constraints
    labels = dict(envelope.get('operator_labels') or {}, scheduler_mode=mode)
    plan_id = source_plan_id or provenance.get('planner_run_id') or plan_dir.name
    intent_id = source_intent_id or provenance.get('intent_run_id')
    labels.update({k: str(v) for k, v in (('source_plan_id', plan_id), ('source_intent_id', intent_id)) if v})
    envelope['operator_labels'] = labels
    task_file = handoff / 'task.json'
    _retain_file(task_file, (json.dumps(envelope, indent=2, ensure_ascii=False) + '\n').encode('utf-8'))

    run_id = compute_run_id(home, clean_tid)
    ctrl = Controller(home, grants=list(envelope.get('allowed_effects') or []))
    try:
        seeded = ctrl.init_task(handoff / 'task.json')
        from .contract import load_for_task
        from .run_record import retain_contract
        task = ctrl.store.get_task(seeded)
        receipt = retain_contract(ctrl.store, task, load_for_task(task, task['contract_id']), contract_sha256,
                                  planner_handoff=dict(accepted, run_id=run_id) if accepted else None)
        work = scheduler.next_work(ctrl.store, seeded)
        from .taskgraph import plan_get
        seeded_graph = plan_get(ctrl.store, seeded)
    finally:
        ctrl.store.close()
    meta = dict(schema=HANDOFF, created_at=time.time(), mode=mode, task_id=seeded, run_id=run_id,
                source_plan_id=plan_id, source_intent_id=intent_id, tlc_provenance=provenance,
                contract_sha256=contract_sha256)
    if receipt:
        meta['planner_handoff_receipt'] = receipt['obs_id']
    (handoff / 'metadata.json').write_text(json.dumps(meta, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    return dict(run_id=run_id, task_id=seeded, factory_home=str(home), mode=mode, source_plan_id=plan_id,
                source_intent_id=intent_id, next_work=work, graph=seeded_graph, tlc_provenance=provenance,
                **({'planner_handoff_receipt': receipt['obs_id']} if receipt else {}))


def preview_draft(brief: dict[str, Any]) -> dict[str, Any]:
    """Preview a draft from the planner's eligible capsule choices and its declared output ports."""
    final = node_finalize.draft_final(brief['preliminary'])
    if not final['ccs']:
        catalog = brief.get('capsules', {})
        planned = (final.get('work') or {}).get('eligible_ccs', [])
        outputs = [out['name'] for out in final['outputs']]
        final['ccs'] = [dict(cc=cc, outputs=outputs, checker=dict(tools=[]))
                        for cc in planned if cc in catalog and not catalog[cc].get('unavailable')]
    return final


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
            proposal = final if final is not None else preview_draft(brief)
            result = scheduler.preview_proposal(store, task_id, node_id, proposal, rationale or 'preview')
            return dict(result, node_id=node_id, preview_only=True, mode='preview', brief=brief,
                        preliminary=brief['preliminary'], proposal=proposal, next_work=scheduler.next_work(store, task_id))
        if final is not None:
            verdict = scheduler.finalize(store, task_id, node_id, final, rationale or '', by='operator')
            mode, turn_id = 'operator', None
        else:
            from .scheduler_agent import run_subprocess, turn_seconds, unavailable
            if runner is None and (missing := unavailable(home, task_id)):
                raise SchedulerUnavailable(missing)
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
        record = records[-1] if records and verdict.get('admitted') else {}
        admitted = record.get('final')
        pins = {key: record[key] for key in ('planner_handoff_receipt', 'cc_releases') if key in record}
        return dict(verdict, node_id=node_id, preview_only=False, mode=mode, turn_id=turn_id, brief=brief,
                    preliminary=brief['preliminary'], final=admitted, proposal=final if final is not None else admitted,
                    diff=record.get('diff', verdict.get('diff', [])), edits=record.get('edits'),
                    bound_ccs=[entry['cc'] for entry in (admitted or {}).get('ccs', [])],
                    cc_versions=record.get('cc_versions', {}), rationale=record.get('rationale'),
                    by=record.get('by'), next_work=scheduler.next_work(store, task_id), **pins)
    finally:
        ctrl.store.close()

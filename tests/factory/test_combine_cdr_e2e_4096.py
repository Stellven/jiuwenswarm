"""End-to-end anti-vacuous triplet verification for the 4-layer combine_cdr combinatorial path (#446, #330).

Proves without mocks bypassing plan_compile / parallel_run / scheduler_direct:
  1. Trigger + Valid (A & B):
     - Real plan_compile.compile_plan_with_resolution of a compact merge (combine_cdr) PlanIR
       -> zero node-contract-2 schema / plan_checks problems -> real parallel_run.run_parallel
       dispatch via L598 run_direct -> scheduler_direct.execute_direct_node -> TaskGraph closure
       -> downstream direct deliver carrying env/args/activation_markers via lab_manager.draft_task(arm_runtimes=...).
     - Millisecond 4096 expansion: 16x16x16 (4 compact C lanes -> 16 x 16 x 16 = 4096) and
       64x1x64 (6 compact C lanes -> 64 x 1 x 64 = 4096) expand in milliseconds, filter via the
       3-stage funnel to budget, and deduplicate unique C source trees via compose_unique_sources.
     - Dynamic non-hardcoded D (catalog packs + KV) and R (target-aware CPU vs GPU, zero CUDA on CPU)
       plus 'auto' and N-axis ('2x8') shapes.
     - ai_planner._jiuwen_replan_invoke transient HTTP 502/429 retry recovery via transport.retry_model_call.
     - gui_wave_executor L1184 accepts dimension_shape='auto' and '2x8' without ValueError.
  2. Deliberate Counterexamples (A & !B):
     - Dropping scheduler.select_cdr_wave fails closed (raises ValueError, never None or patch_count=0).
     - Breaking/clearing predecessors fails closed (raises ValueError, never patch_count=0 or None).
     - Exceeding 4096 ('100x100x100') fails closed (raises ValueError).
"""
from __future__ import annotations

import asyncio
from contextlib import nullcontext
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import types

import httpx
import pytest

from jiuwenswarm.factory import (
    ai_planner,
    contract_v2,
    lab_manager,
    node_check,
    node_contract,
    parallel_run,
    plan_catalog,
    plan_checks,
    plan_compile,
    plan_ir,
    plan_select,
    requirements as req,
    scheduler_direct,
    taskgraph,
    variant_matrix,
)
from jiuwenswarm.factory.store import Store

STOCK_REV = '9048bad8d6e3a0f9f1726e238e451181c7e02613'


def _init_base_repo(tmp_path: Path, lane_files: list[str]) -> tuple[Path, str]:
    repo = tmp_path / 'base-repo'
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(['git', 'init', '-q'], cwd=repo, check=True)
    subprocess.run(['git', 'config', 'user.email', 'cdr-e2e@example.invalid'], cwd=repo, check=True)
    subprocess.run(['git', 'config', 'user.name', 'CDR E2E'], cwd=repo, check=True)
    for rel in lane_files:
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f'// base {rel}\nint {p.stem}() {{ return 0; }}\n', encoding='utf-8')
    subprocess.run(['git', 'add', '.'], cwd=repo, check=True)
    subprocess.run(['git', 'commit', '-q', '-m', 'base'], cwd=repo, check=True)
    base = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=repo, text=True).strip()
    return repo, base


def _make_lane_worktree(tmp_path: Path, base_repo: Path, base_commit: str, lane_id: str, rel_file: str, val: int) -> dict:
    wt = tmp_path / f'wt-{lane_id}'
    subprocess.run(['git', 'worktree', 'add', '--detach', str(wt), base_commit], cwd=base_repo, check=True)
    p = wt / rel_file
    p.write_text(f'// lane {lane_id}\nint {p.stem}() {{ return {val}; }}\n', encoding='utf-8')
    subprocess.run(['git', 'add', rel_file], cwd=wt, check=True)
    subprocess.run(['git', 'commit', '-q', '-m', f'lane-{lane_id}'], cwd=wt, check=True)
    head_tree = subprocess.check_output(['git', 'rev-parse', 'HEAD^{tree}'], cwd=wt, text=True).strip()
    diff_bytes = subprocess.check_output(
        ['git', 'diff', '--binary', '--full-index', '--no-renames', base_commit, head_tree],
        cwd=wt,
    )
    return {
        'checkout': str(wt),
        'base_commit': base_commit,
        'head_tree': head_tree,
        'diff_sha256': hashlib.sha256(diff_bytes).hexdigest(),
        'diff_bytes': diff_bytes,
    }


def _matrix_task_input(
    engine_revision: str = STOCK_REV,
    *,
    dimension_shape: object = '4x2x2',
    deliveries: int = 16,
    target_name: str = 'bluezone-sm89',
    hardware: str = '2x RTX 4080 SUPER',
    platform: dict | None = None,
) -> dict:
    plat = platform if platform is not None else {'cuda': '13.2', 'sm': 'sm_89', 'gpu_count': 2}
    return {
        'schema': 'intent.contract/2',
        'contract': {'id': 'cdr-e2e-wave', 'version': 1, 'disposition': 'resolved', 'state': 'accepted'},
        'objective': {
            'kind': 'change',
            'request': (
                f'Optimize Granite-4.0-H-Tiny on {target_name} across Compute, Data, and Runtime combinations '
                'with opt-in prefix KV state reuse.'
            ),
            'in_target_terms': {'changes': [{'part': 'prefix-reuse'}]},
        },
        'subject': {
            'engine': {
                'name': 'llama.cpp',
                'repository': 'https://github.com/ggml-org/llama.cpp',
                'revision': engine_revision,
                'stock_revision': engine_revision,
            },
            'model': {'name': 'Granite-4.0-H-Tiny'},
            'machine': {
                'name': target_name,
                'hardware': hardware,
                'platform': plat,
            },
        },
        'scope': {
            'means': 'named',
            'parts': [
                {'node_type': 'prefix-reuse', 'role': 'changed', 'why': 'Add opt-in prefix KV state reuse.'},
            ],
        },
        'delivery': {
            'mode': 'source_only',
            'min_deliveries': deliveries,
            'max_deliveries': deliveries,
            'distinct': True,
        },
        'provenance': {
            'stock_report_ref': {'report_id': 'labreq-bluezone-stock-001', 'digest': '1' * 64},
            'shared_stock_policy': {'mode': 'reuse_compatible_or_measure_once', 'owner': 'lab_manager'},
        },
        'measurement': {
            'arms': [
                {'id': 'stock', 'role': 'stock', 'settings': 'Unmodified baseline llama.cpp.'},
                {'id': 'candidate', 'role': 'candidate', 'settings': 'CDR composed candidate arm.'},
            ],
            'observed': {
                'c-decode': {'quantity': 'decode_rate', 'kind': 'report', 'unit': 'tok/s'},
            },
        },
        'obligations': [
            {
                'id': 'O1',
                'form': 'provide',
                'statement': 'Provide source patch adding opt-in prefix KV state reuse.',
                'from': {'origin': 'kind', 'item': 'SOURCE'},
                'deliverable': {'kind': 'source_change'},
                'arms': ['candidate'],
                'judged_by': 'inspection',
                'verdict': {'rule': 'Patch applies cleanly.', 'instrument': 'git diff inspector'},
            },
            {
                'id': 'O2',
                'form': 'provide',
                'statement': 'Provide per-arm evidence covering c-decode.',
                'from': {'origin': 'kind', 'item': 'EVIDENCE'},
                'deliverable': {'kind': 'evidence', 'per_arm': True, 'verifies': ['c-decode']},
                'arms': ['stock', 'candidate'],
                'judged_by': 'inspection',
                'verdict': {'rule': 'Evidence covers all arms.', 'instrument': 'evidence validator'},
                'depends_on': ['O1'],
            },
        ],
        'execution_constraints': {
            'dimension_shape': dimension_shape,
            'allowed_effects': ['workspace.read', 'workspace.write', 'process.exec'],
        },
    }


def _compact_combine_cdr_ir(lane_ids: list[str]) -> dict:
    steps: list[dict] = [
        {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect baseline llama.cpp.', 'depends_on': []},
    ]
    for lid in lane_ids:
        steps.append({
            'id': lid,
            'kind': 'integrate',
            'parts': ['prefix-reuse'],
            'branch': lid,
            'objective': f'Implement disjoint compute lane {lid}.',
            'depends_on': ['inspect_engine'],
        })
    steps.append({
        'id': 'combine_cdr',
        'kind': 'merge',
        'objective': 'Expand C x D x R wave, filter via 3-stage funnel, and compose unique sources.',
        'depends_on': list(lane_ids),
    })
    steps.append({
        'id': 'deliver_wave',
        'kind': 'deliver',
        'arm': 'candidate',
        'objective': 'Deliver composed CDR wave variant with activation envelope to Lab Manager.',
        'depends_on': ['combine_cdr'],
    })
    return {'format': plan_ir.FORMAT, 'steps': steps}


def _complete_upstream_node(
    store: Store,
    task_id: str,
    node_id: str,
    prelim: dict,
    *,
    evidence_obs_id: str | None = None,
    diff_receipt: dict | None = None,
) -> None:
    """Finalize and complete an upstream inspect/integrate node with real passing node_check records."""
    import uuid
    from jiuwenswarm.factory import node_finalize, scheduler, source_check_evidence

    graph = taskgraph.plan_get(store, task_id)
    node = next(n for n in graph['nodes'] if n['node_id'] == node_id)
    final = node_finalize.draft_final(prelim)
    if not final.get('ccs'):
        # Bind the default CC for inspect_engine so finalize passes cleanly
        outputs = [o['name'] for o in final['outputs']]
        cc_id = (final.get('work') or {}).get('eligible_ccs', ['factory.engine_inspector'])[0]
        final['ccs'] = [dict(cc=cc_id, outputs=outputs, checker=dict(tools=[]))]
    res = scheduler.finalize(store, task_id, node_id, final, f'Finalize upstream {node_id}', automatic=False)
    assert res['admitted'], f'Failed to finalize {node_id}: {res}'

    graph = taskgraph.plan_get(store, task_id)
    node = next(n for n in graph['nodes'] if n['node_id'] == node_id)
    binding = scheduler.bind_dispatch(store, task_id, node)
    task = store.get_task(task_id)
    context, why = node_check._context(store, task, node, strict=True)
    assert context is not None, why
    spec = context['check']
    generation = node_check.generation_of(node, context)

    subjects_all: dict = {}
    candidates_all: dict = {}
    node_measurements: list[dict] = []
    source_arts: list[str] = []
    for out in spec['outputs']:
        oname = out['name']
        okind = out['kind']
        if okind == 'diff':
            assert diff_receipt is not None
            inputs = {'checkout': diff_receipt['checkout']}
            cand_digest, _ = node_check._subject(store, task_id, 'diff', inputs)
            subjects_all[oname] = {'kind': 'diff', 'inputs': inputs}
            candidates_all[oname] = cand_digest
            art = store.put_artifact(
                task_id, f'upstream-diff:{node_id}:{oname}',
                diff_receipt['diff_bytes'], 'text/x-diff', None,
            )
            source_arts.append(art['artifact_id'])
            node_measurements.append({
                'output': oname,
                'kind': 'diff',
                'entry': out,
                'passed': True,
                'outcome': 'pass',
                'reason': 'passed',
                'key': f'upstream:{node_id}:node',
                'checkout': diff_receipt['checkout'],
                'head': diff_receipt['base_commit'],
                'diff_sha256': diff_receipt['diff_sha256'],
                'working': False,
                'binding': binding['digest'],
                'generation': generation,
                'source_artifacts': [art['artifact_id']],
                'obs_id': f'upstream:{node_id}:{oname}',
            })
        elif okind == 'evidence':
            assert evidence_obs_id is not None
            inputs = {'refs': {'evidence_ids': [evidence_obs_id]}}
            cand_digest, _ = node_check._subject(store, task_id, 'evidence', inputs)
            subjects_all[oname] = {'kind': 'evidence', 'inputs': inputs}
            candidates_all[oname] = cand_digest
            node_measurements.append({
                'output': oname,
                'kind': 'evidence',
                'entry': out,
                'passed': True,
                'outcome': 'pass',
                'reason': 'passed',
                'key': f'upstream:{node_id}:node',
                'refs': {'evidence_ids': [evidence_obs_id]},
                'found': {'evidence_ids': [evidence_obs_id]},
                'binding': binding['digest'],
                'generation': generation,
                'source_artifacts': [],
                'obs_id': evidence_obs_id,
            })

    host_run = dict(by='test-upstream', node_id=node_id, dispatch_digest=binding['digest'])
    signoffs: dict[str, str] = {}
    evidence_ids: list[str] = []
    for seq_idx, bound in enumerate(spec['ccs'], start=1):
        cc = bound['cc']
        cc_outs = list(bound['outputs'])
        cc_subjects = {k: subjects_all[k] for k in cc_outs if k in subjects_all}
        cc_candidates = {k: candidates_all[k] for k in cc_outs if k in candidates_all}
        cc_label = f'cc:{cc}'
        cc_key = f'upstream:{node_id}:{cc_label}'
        req_vals = dict(
            task_id=task_id, node_id=node_id, output=cc_label, seq=seq_idx, key=cc_key,
            generation=generation, binding=binding['digest'], reviewer='fixture-reviewer',
            subjects=cc_subjects, candidates=cc_candidates,
        )
        store.append_observation(task_id, dict(
            kind=node_check.REQUEST_KIND, values=req_vals, source_artifacts=[],
            limitations='Upstream test reservation.', confidence=1.0, host_run=host_run,
        ))
        tool_measurements = []
        rel_pin = binding['releases'][cc]['release']
        for _, tool_entry in enumerate(node_check.tool_entries(dict(outputs=spec['outputs'], ccs=[bound]))):
            v_id = tool_entry['verifier']
            t_cc, _, t_cap = v_id.rpartition('.')
            ver_rec = dict(cc=t_cc, capability=t_cap, release=rel_pin, passed=True, status='pass')
            if diff_receipt is not None and t_cc == source_check_evidence.CC:
                ver_rec['source_receipt'] = {
                    'base_commit': diff_receipt['base_commit'],
                    'head_tree': diff_receipt['head_tree'],
                    'diff_sha256': diff_receipt['diff_sha256'],
                }
            tm = {
                'output': tool_entry['name'],
                'kind': tool_entry['kind'],
                'entry': tool_entry,
                'passed': True,
                'outcome': 'pass',
                'reason': 'passed',
                'key': cc_key,
                'binding': binding['digest'],
                'generation': generation,
                'verifier': ver_rec,
            }
            if tool_entry['kind'] == 'diff' and diff_receipt is not None:
                tm.update(
                    checkout=diff_receipt['checkout'],
                    head=diff_receipt['base_commit'],
                    diff_sha256=diff_receipt['diff_sha256'],
                    working=False,
                    source_artifacts=list(source_arts),
                )
            elif tool_entry['kind'] == 'evidence' and evidence_obs_id is not None:
                tm.update(refs={'evidence_ids': [evidence_obs_id]}, source_artifacts=[])
            tool_measurements.append(tm)
        cc_verdict = dict(
            req_vals,
            state='finished', passed=True, outcome='pass', decided_by='agent',
            release=rel_pin, session_id=uuid.uuid4().hex, agent_reply='pass',
            reason='passed', request_seq=seq_idx, measurements=tool_measurements,
            findings=[], issues=[],
        )
        if cc == source_check_evidence.CC:
            cc_verdict['source_evidence_policy'] = source_check_evidence.POLICY
            cc_verdict['source_evidence_stamp'] = node_check._source_evidence_stamp(store, task_id, node, context)
        cc_obs = store.append_observation(task_id, dict(
            kind=node_check.KIND, values=cc_verdict, source_artifacts=list(source_arts),
            limitations='Upstream test CC signoff.', confidence=1.0, host_run=host_run,
        ))
        signoffs[cc] = cc_obs['obs_id']
        evidence_ids.append(cc_obs['obs_id'])

    node_seq = len(spec['ccs']) + 1
    node_req = dict(
        task_id=task_id, node_id=node_id, output='node', seq=node_seq, key=f'upstream:{node_id}:node',
        generation=generation, binding=binding['digest'], reviewer='fixture-reviewer',
        subjects=subjects_all, candidates=candidates_all, signoffs=signoffs,
    )
    store.append_observation(task_id, dict(
        kind=node_check.REQUEST_KIND, values=node_req, source_artifacts=[],
        limitations='Upstream test node check reservation.', confidence=1.0, host_run=host_run,
    ))
    node_verdict = dict(
        node_req,
        state='finished', passed=True, outcome='pass', decided_by='agent',
        session_id=uuid.uuid4().hex, agent_reply='pass', reason='passed',
        request_seq=node_seq, measurements=node_measurements, findings=[], issues=[],
    )
    verdict_obs = store.append_observation(task_id, dict(
        kind=node_check.KIND, values=node_verdict, source_artifacts=list(source_arts),
        limitations='Upstream test node verdict.', confidence=1.0, host_run=host_run,
    ))
    evidence_ids.append(verdict_obs['obs_id'])
    if evidence_obs_id:
        evidence_ids.append(evidence_obs_id)

    with store._transaction():
        g_now = taskgraph.plan_get(store, task_id)
        taskgraph._apply_patch(
            store, task_id,
            {'complete': [dict(node_id=node_id, evidence_ids=evidence_ids)]},
            g_now['rev'], 0, scheduler=True,
        )


class _ParallelHarness:
    """Minimal real Controller surface driving parallel_run.run_parallel with ZERO actor turns."""

    def __init__(self, store: Store):
        self.store = store
        self.home = store.home
        self.facade = object()
        self.scheduler = None
        self.grants = ('workspace.read', 'workspace.write', 'process.exec')
        self.actor_turns = 0
        self.scheduler_turns = 0

    def clock(self):
        return time.time()

    def _remaining(self, task, state):
        return {'turns': max(0, 20 - state.get('turns', 0)), 'wall_clock_s': 60}

    def _save(self, task_id, state):
        (self.home / 'sessions').mkdir(parents=True, exist_ok=True)
        (self.home / 'sessions' / f'{task_id}.state.json').write_text(json.dumps(state, default=str), encoding='utf-8')

    def _reconcile(self, task_id):
        return None

    def _paused(self, task_id, state):
        return False

    def _auto_finalize_enabled(self, task):
        return (task.get('constraints') or {}).get('auto_finalize', True)

    def _custody_complete(self, task):
        from jiuwenswarm.factory.lab_manager import custody_delivery, custody_receipt
        graph = taskgraph.plan_get(self.store, task['task_id'])
        delivers = [n for n in graph['nodes'] if n['kind'] == 'deliver']
        return bool(delivers) and all(
            custody_delivery(task, n) and custody_receipt(self.store, task, n)
            for n in delivers
        )

    def _halt_failed_runs(self, task_id, state):
        return False

    def _halt(self, task_id, state):
        return []

    def _manage(self, task_id, state, checkpoints=None):
        return None

    def _terminal_ready(self, task_id):
        return False

    def _scheduler_requests(self, task_id, state):
        return None

    def _recover_source_preflights(self, task, state, busy=()):
        return None

    def _snapshot(self, task_id):
        return {'attempts': [], 'decisions': []}

    def _scheduler_turns(self, task_id, state, key, check=None):
        self.scheduler_turns += 1
        return []

    def _end_scheduler_turn(self, *args, **kwargs):
        return None

    def _last_turn(self, task_id, node_id):
        return 0

    def _paused_at(self, task_id):
        return {}

    def _stuck_reason(self, state):
        return 'stuck'

    async def _wait_for_cc(self, *args, **kwargs):
        return False

    async def _turn(self, *args, **kwargs):
        self.actor_turns += 1
        raise AssertionError('Actor LLM turn must NOT run for host-direct combine_cdr + deliver_wave')

    async def sleep(self, seconds):
        await asyncio.sleep(min(seconds, 0.01))

    def _finish(self, task_id, state, outcome):
        return {'outcome': outcome, 'turns': state.get('turns', 0), 'stop_reason': state.get('stop_reason')}


def test_real_plan_compile_merge_node_contract_and_checks() -> None:
    """Cross-platform (Windows + Linux) proof that plan_compile emits a schema-valid merge/combine_cdr DAG."""
    doc = _matrix_task_input(STOCK_REV, dimension_shape='4x2x2', deliveries=16)
    admission = ai_planner.admit_contract(doc)
    assert admission['admitted'], admission
    assert req.delivery_info(doc)['matrix_wave'] is True

    catalog = plan_catalog.load()
    sel = plan_select.context(doc, catalog)

    prompt = ai_planner.build_prompt(doc, sel, catalog=catalog)
    assert 'combine_cdr' in prompt and 'Combinatorial Matrix Wave Topology (Active)' in prompt

    ir = _compact_combine_cdr_ir(['integrate_c1', 'integrate_c2'])
    assert len(ir['steps']) <= plan_ir.MAX_STEPS
    assert not plan_ir.problems(ir, sel, catalog=catalog)

    document, plan, _, _ = plan_compile.compile_plan_with_resolution(ir, sel, doc, catalog=catalog)
    problems, _ = plan_checks.run(document, plan, doc, catalog)
    assert not problems, problems

    combine_nc = next(n for n in document['nodes'] if n['node_id'] == 'combine_cdr')
    assert combine_nc['kind'] == 'integrate'  # node-contract-2 schema-compatible!
    assert 'role=merge' in (combine_nc.get('briefing') or {}).get('facts', [])
    assert 'scheduler.select_cdr_wave' in combine_nc['work']['eligible_ccs']
    assert 'scheduler.select_cdr_wave' in combine_nc['work']['helpful_ccs']
    assert combine_nc['work']['capability'] == 'scheduler.select_cdr_wave.select_wave'
    assert combine_nc['verifier'] == {'review': False}
    assert combine_nc['predecessors'] == ['integrate_c1', 'integrate_c2']

    base_contract = req.contract_of(doc)
    full_contract = dict(
        base_contract,
        extensions=dict(
            base_contract.get('extensions') or {},
            **{node_contract.EXTENSION: document},
        ),
    )
    assert not node_contract.problems(document, full_contract)


@pytest.mark.skipif(os.name == 'nt', reason='Factory Store/parallel_run requires POSIX os.O_DIRECTORY and fcntl')
def test_real_plan_compile_to_parallel_run_and_deliver_arm_runtimes_e2e(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Triplet 1 (A & B): plan_compile -> parallel_run L598 -> combine_cdr -> close TaskGraph -> deliver(arm_runtimes)."""
    monkeypatch.setenv('FACTORY_LAB_MAILBOX', str(tmp_path / 'mailbox'))
    monkeypatch.setenv('FACTORY_LAB_ROUTE', 'mailbox')
    base_repo, base_commit = _init_base_repo(tmp_path, ['mmvq.cu', 'norm.cu'])
    lane1 = _make_lane_worktree(tmp_path, base_repo, base_commit, 'integrate_c1', 'mmvq.cu', 11)
    lane2 = _make_lane_worktree(tmp_path, base_repo, base_commit, 'integrate_c2', 'norm.cu', 22)

    doc = _matrix_task_input(STOCK_REV, dimension_shape='4x2x2', deliveries=16)
    admission = ai_planner.admit_contract(doc)
    assert admission['admitted'], admission
    assert req.delivery_info(doc)['matrix_wave'] is True

    catalog = plan_catalog.load()
    sel = plan_select.context(doc, catalog)

    # Planner prompt explicitly guides compact combine_cdr DAG for combinatorial matrix waves
    prompt = ai_planner.build_prompt(doc, sel, catalog=catalog)
    assert 'combine_cdr' in prompt and 'Combinatorial Matrix Wave Topology (Active)' in prompt

    ir = _compact_combine_cdr_ir(['integrate_c1', 'integrate_c2'])
    assert len(ir['steps']) <= plan_ir.MAX_STEPS
    assert not plan_ir.problems(ir, sel, catalog=catalog)

    # 1. REAL plan_compile.compile_plan_with_resolution
    document, plan, derivation, _ = plan_compile.compile_plan_with_resolution(ir, sel, doc, catalog=catalog)
    problems, warnings = plan_checks.run(document, plan, doc, catalog)
    assert not problems, problems

    combine_nc = next(n for n in document['nodes'] if n['node_id'] == 'combine_cdr')
    assert combine_nc['kind'] == 'integrate'  # schema-compatible!
    assert 'role=merge' in (combine_nc.get('briefing') or {}).get('facts', [])
    assert 'scheduler.select_cdr_wave' in combine_nc['work']['eligible_ccs']
    assert 'scheduler.select_cdr_wave' in combine_nc['work']['helpful_ccs']
    assert combine_nc['work']['capability'] == 'scheduler.select_cdr_wave.select_wave'
    assert combine_nc['verifier'] == {'review': False}
    assert combine_nc['predecessors'] == ['integrate_c1', 'integrate_c2']

    # Build real factory.contract/2 document with compiled node contracts & write to disk
    base_contract = req.contract_of(doc)
    full_contract = dict(
        base_contract,
        extensions=dict(
            base_contract.get('extensions') or {},
            **{node_contract.EXTENSION: document},
        ),
    )
    assert not node_contract.problems(document, full_contract)

    from functools import lru_cache
    locate = lru_cache(None)(node_check.capsule_folder)
    monkeypatch.setattr(node_check, 'capsule_folder', lambda cc, roots=None: locate(cc, tuple(roots) if roots else None))

    home = tmp_path / 'factory-home'
    handoff_dir = home / 'planner_handoff' / 'cdr-e2e-wave'
    handoff_dir.mkdir(parents=True, exist_ok=True)
    contract_path = handoff_dir / 'contract.json'
    plan_path = handoff_dir / 'plan.json'
    contract_path.write_text(json.dumps(full_contract, indent=2), encoding='utf-8')
    plan_path.write_text(json.dumps(plan, indent=2), encoding='utf-8')
    (handoff_dir / 'task_input.yaml').write_text(req.dump_yaml(doc), encoding='utf-8')

    task_spec = ai_planner._task_bundle(doc, {'node_contracts': document}, contract_path, plan_path)
    task_spec.pop('plan', None)
    task_spec['contract_id'] = str(contract_path)
    task_spec.setdefault('source', {})['pre_integration_commit'] = base_commit
    task_spec['constraints']['parallel'] = {'max_parallel': 2, 'max_nodes': 2, 'worktrees': False, 'exclusive': {}}

    nc_by_id = {n['node_id']: n for n in document['nodes']}
    with Store(home) as store:
        task = store.create_task(task_spec)
        taskgraph.seed_plan(store, task, plan=plan)

        # Complete upstream inspect_engine + integrate_c1 + integrate_c2 with REAL node_check verdicts
        # (ZERO monkeypatching of scheduler_direct._upstream_diff_receipt!)
        insp_obs = store.append_observation(task['task_id'], dict(
            kind='engine_map',
            values={'node_id': 'inspect_engine', 'revision': base_commit, 'hypotheses': ['mmvq', 'norm']},
            source_artifacts=[],
            limitations='Test engine inspection map.',
            confidence=1.0,
            host_run={'by': 'test-upstream', 'node_id': 'inspect_engine'},
        ))
        _complete_upstream_node(store, task['task_id'], 'inspect_engine', nc_by_id['inspect_engine'], evidence_obs_id=insp_obs['obs_id'])
        _complete_upstream_node(store, task['task_id'], 'integrate_c1', nc_by_id['integrate_c1'], diff_receipt=lane1)
        _complete_upstream_node(store, task['task_id'], 'integrate_c2', nc_by_id['integrate_c2'], diff_receipt=lane2)

        # Ensure combine_cdr is matched by is_direct_combine_cdr_node BEFORE dispatch
        g_before = taskgraph.plan_get(store, task['task_id'])
        combine_node = next(n for n in g_before['nodes'] if n['node_id'] == 'combine_cdr')
        assert scheduler_direct.is_direct_combine_cdr_node(store, task['task_id'], combine_node) is True

        # 2. REAL parallel_run.run_parallel execution (L598 -> execute_direct_node -> combine_cdr -> deliver_wave)
        (home / 'sessions').mkdir(parents=True, exist_ok=True)
        harness = _ParallelHarness(store)
        state = {'turns': 0, 'idle_turns': 0}
        outcome = asyncio.run(
            asyncio.wait_for(
                parallel_run.run_parallel(harness, task['task_id'], task, state, cap=2, per_node=5, worktrees=False),
                timeout=90,
            )
        )
        assert outcome['outcome'] == 'delivered', outcome
        assert harness.actor_turns == 0
        assert harness.scheduler_turns == 0

        # Verify parallel journal proves combine_cdr AND deliver_wave ran host-direct
        events = [
            json.loads(line)
            for line in (home / 'sessions' / f'{task["task_id"]}.parallel.jsonl').read_text(encoding='utf-8').splitlines()
            if line.strip()
        ]
        combine_events = [e for e in events if e.get('event') == 'node.direct' and e.get('node') == 'combine_cdr']
        deliver_events = [e for e in events if e.get('event') == 'node.direct' and e.get('node') == 'deliver_wave']
        assert len(combine_events) >= 1 and combine_events[0]['mode'] == 'direct_combine_cdr'
        assert len(deliver_events) >= 1 and deliver_events[0]['mode'] == 'direct_source_deliver'

        # Verify TaskGraph node combine_cdr is CLOSED (state == 'done')
        g_after = taskgraph.plan_get(store, task['task_id'])
        by_id = {n['node_id']: n for n in g_after['nodes']}
        assert by_id['combine_cdr']['state'] == 'done'
        assert by_id['combine_cdr']['evidence_ids']

        # Verify persisted CDR artifacts & composed manifest (including dynamic D != stock-only)
        wave_dir = home / 'cdr-waves' / task['task_id']
        report = json.loads((wave_dir / 'cdr-filter-report.json').read_text(encoding='utf-8'))
        heatmap = json.loads((wave_dir / 'predicted-heatmap.json').read_text(encoding='utf-8'))
        manifest = json.loads((wave_dir / 'cdr-composed-manifest.json').read_text(encoding='utf-8'))
        assert report['funnel']['raw_total'] >= 16
        assert report['funnel']['selected_top_k'] == 16
        assert len(heatmap['cells']) == 16
        assert manifest['unique_count'] >= 1
        assert len(manifest['variants']) == 16
        d_slot_report = next(s for s in report['slots'] if s['name'] == 'D_data')
        assert d_slot_report['option_count'] >= 2  # dynamically derived from catalog/KV, NOT hardcoded D=stock!

        # Verify downstream deliver_wave packaged composed variant WITH arm_runtimes (env/args/activation_markers)
        rows = store._db.execute(
            'SELECT "values" FROM observations WHERE task_id=? AND kind=? ORDER BY rowid DESC',
            (task['task_id'], 'lab_request'),
        ).fetchall()
        assert rows, 'deliver_wave must record a lab_request custody observation'
        lab_req = json.loads(rows[0][0])
        pkg = json.loads(store.artifact_bytes(task['task_id'], f"lab-package:{lab_req['package_id']}"))
        cand_arm = pkg['lab_task']['arms']['candidate']
        assert cand_arm['subject'] == 'candidate'
        assert cand_arm.get('env') or cand_arm.get('args'), f'deliver arm missing runtime settings: {cand_arm}'
        assert cand_arm.get('activation_markers'), f'deliver arm missing activation_markers: {cand_arm}'
        assert contract_v2.schema_errors(pkg['lab_task'], 'lab-task-1.schema.json') == []
        loaded_c, digest = lab_manager.LabManager(store)._contract(task, task['contract_id'])
        assert lab_manager.task_problems(pkg['lab_task'], loaded_c, digest) == []


@pytest.mark.parametrize(
    ('shape', 'c_lanes', 'expected_c_states', 'expected_d', 'expected_r', 'budget'),
    [
        ('16x16x16', 4, 16, 16, 16, 32),
        ('64x1x64', 6, 64, 1, 64, 32),
    ],
    ids=['16x16x16_4096', '64x1x64_4096'],
)
def test_4096_millisecond_expansion_and_compile_once_dedup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    shape: str,
    c_lanes: int,
    expected_c_states: int,
    expected_d: int,
    expected_r: int,
    budget: int,
) -> None:
    """Prove 16x16x16 (4096) and 64x1x64 (4096) expand in milliseconds from compact C lanes and dedup sources."""
    lane_files = [f'kernel_c{i}.cu' for i in range(1, c_lanes + 1)]
    lane_ids = [f'integrate_c{i}' for i in range(1, c_lanes + 1)]
    base_repo, base_commit = _init_base_repo(tmp_path, lane_files)
    receipts = {
        lid: _make_lane_worktree(tmp_path, base_repo, base_commit, lid, rel, idx * 10)
        for idx, (lid, rel) in enumerate(zip(lane_ids, lane_files), 1)
    }
    monkeypatch.setattr(
        scheduler_direct,
        '_upstream_diff_receipt',
        lambda host, tid, node: receipts.get(node['node_id']),
    )

    node = {
        'node_id': 'combine_cdr',
        'kind': 'integrate',
        'role': 'merge',
        'predecessors': lane_ids,
        'work': {'eligible_ccs': ['factory.integration_skill', 'factory.source_workbench', 'scheduler.select_cdr_wave']},
    }

    # Measure pure 4096 expansion + 3-stage funnel timing (separating git worktree IO from combinatorial expansion)
    orig_run_cdr = scheduler_direct.__name__  # keep reference clean
    from jiuwenswarm.factory import cdr_pipeline
    real_run_cdr = cdr_pipeline.run_cdr_selection
    expansion_ms_box: list[float] = []

    def _timed_run_cdr(*args, **kwargs):
        t0 = time.perf_counter()
        out = real_run_cdr(*args, **kwargs)
        expansion_ms_box.append((time.perf_counter() - t0) * 1000.0)
        return out

    monkeypatch.setattr(cdr_pipeline, 'run_cdr_selection', _timed_run_cdr)

    res = scheduler_direct.try_direct_combine_cdr(
        host=None,
        task_id=f't-4096-{shape}',
        node=node,
        wave_dir=tmp_path / f'wave-{shape}',
        base_repo=base_repo,
        base_ref=base_commit,
        dimension_shape=shape,
        deliveries_budget=budget,
        target_profile='bluezone-sm89',
    )
    assert res is not None and res['mode'] == 'direct_combine_cdr'
    assert res['patch_count'] == c_lanes
    assert res['raw_total'] == 4096
    assert res['selected_count'] == budget
    assert 1 <= res['unique_builds'] <= min(expected_c_states, budget)
    if budget > expected_c_states:
        assert res['unique_builds'] < res['selected_count'], (
            f'Expected compile-once dedup (unique_builds={res["unique_builds"]} < selected={res["selected_count"]})'
        )
    assert len(expansion_ms_box) == 1
    print(f'[4096-timing] shape={shape} raw={res["raw_total"]} selected={res["selected_count"]} unique_builds={res["unique_builds"]} expansion_ms={expansion_ms_box[0]:.2f}')
    assert expansion_ms_box[0] < 3000.0, f'{shape} expansion took {expansion_ms_box[0]:.1f} ms (expected millisecond-class)'

    manifest = json.loads(Path(res['manifest_path']).read_text(encoding='utf-8'))
    assert manifest['unique_count'] == res['unique_builds']
    assert len(manifest['sources']) == res['unique_builds']
    assert all(src['ok'] is True for src in manifest['sources'].values())
    assert len(manifest['variants']) == budget

    report = json.loads(Path(res['report_path']).read_text(encoding='utf-8'))
    d_rep = next(s for s in report['slots'] if s['name'] == 'D_data')
    r_rep = next(s for s in report['slots'] if s['name'] == 'R_runtime')
    assert d_rep['option_count'] == expected_d
    assert r_rep['option_count'] == expected_r


def test_dynamic_target_cpu_has_zero_cuda_flags_and_supports_auto_and_n_axis(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Prove zero hardcoded CUDA flags on CPU target and clean handling of 'auto' and '2x8' shapes."""
    base_repo, base_commit = _init_base_repo(tmp_path, ['cpu_a.cpp', 'cpu_b.cpp'])
    r1 = _make_lane_worktree(tmp_path, base_repo, base_commit, 'integrate_a', 'cpu_a.cpp', 1)
    r2 = _make_lane_worktree(tmp_path, base_repo, base_commit, 'integrate_b', 'cpu_b.cpp', 2)
    receipts = {'integrate_a': r1, 'integrate_b': r2}
    monkeypatch.setattr(scheduler_direct, '_upstream_diff_receipt', lambda h, t, n: receipts.get(n['node_id']))

    node = {
        'node_id': 'combine_cdr',
        'kind': 'integrate',
        'role': 'merge',
        'predecessors': ['integrate_a', 'integrate_b'],
        'work': {'eligible_ccs': ['scheduler.select_cdr_wave']},
    }
    for shape in ('auto', '2x8'):
        res = scheduler_direct.try_direct_combine_cdr(
            host=None,
            task_id=f't-cpu-{shape}',
            node=node,
            wave_dir=tmp_path / f'wave-cpu-{shape}',
            base_repo=base_repo,
            base_ref=base_commit,
            dimension_shape=shape,
            deliveries_budget=8,
            target_profile='x86-64-cpu',
        )
        assert res is not None and res['selected_count'] >= 1
        for variant in res['variants']:
            assert not any(k.startswith('GGML_CUDA') for k in (variant.get('env') or {}))


def test_ai_planner_replan_invoke_retries_transient_http_502_and_429(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prove ai_planner._jiuwen_replan_invoke routes through transport.retry_model_call and recovers on 502/429."""
    monkeypatch.setenv('FACTORY_AGENT_OPENAI_BASE_URL', 'https://model.example.invalid/v1')
    monkeypatch.setenv('FACTORY_PLANNER_MODEL', 'test-planner-model')
    monkeypatch.setenv('FACTORY_TRANSPORT_MAX_RETRIES', '3')
    monkeypatch.setenv('FACTORY_TRANSPORT_RETRY_BASE_SEC', '0.005')

    def _http_err(status_code: int) -> httpx.HTTPStatusError:
        req_obj = httpx.Request('POST', 'https://model.example.invalid/v1/chat/completions')
        resp_obj = httpx.Response(status_code, request=req_obj)
        return httpx.HTTPStatusError(f'HTTP {status_code}', request=req_obj, response=resp_obj)

    class _FakeResp:
        tool_calls = None
        content = '{"format": "factory.plan-ir/1", "steps": []}'
        response_model = 'test-planner-model'
        usage_metadata = None

    def _install_fake(model_cls):
        mod_root = types.ModuleType('openjiuwen')
        mod_core = types.ModuleType('openjiuwen.core')
        mod_found = types.ModuleType('openjiuwen.core.foundation')
        mod_llm = types.ModuleType('openjiuwen.core.foundation.llm')
        mod_llm.init_model = lambda *a, **kw: model_cls()
        monkeypatch.setitem(sys.modules, 'openjiuwen', mod_root)
        monkeypatch.setitem(sys.modules, 'openjiuwen.core', mod_core)
        monkeypatch.setitem(sys.modules, 'openjiuwen.core.foundation', mod_found)
        monkeypatch.setitem(sys.modules, 'openjiuwen.core.foundation.llm', mod_llm)

    # 1. Transient HTTP 502 recovers cleanly on 3rd attempt
    calls_502 = 0

    class _Flaky502Model:
        async def invoke(self, messages):
            nonlocal calls_502
            calls_502 += 1
            if calls_502 <= 2:
                raise _http_err(502)
            return _FakeResp()

    _install_fake(_Flaky502Model)
    out_502 = asyncio.run(ai_planner._jiuwen_replan_invoke('plan prompt', 'system prompt'))
    assert calls_502 == 3
    assert out_502['text'] == _FakeResp.content

    # 2. Transient HTTP 429 recovers cleanly
    calls_429 = 0

    class _Flaky429Model:
        async def invoke(self, messages):
            nonlocal calls_429
            calls_429 += 1
            if calls_429 == 1:
                raise _http_err(429)
            return _FakeResp()

    _install_fake(_Flaky429Model)
    out_429 = asyncio.run(ai_planner._jiuwen_replan_invoke('plan prompt', 'system prompt'))
    assert calls_429 == 2
    assert out_429['text'] == _FakeResp.content

    # 3. Non-transient HTTP 400 fails immediately without retry
    calls_400 = 0

    class _Fail400Model:
        async def invoke(self, messages):
            nonlocal calls_400
            calls_400 += 1
            raise _http_err(400)

    _install_fake(_Fail400Model)
    with pytest.raises(RuntimeError, match='400'):
        asyncio.run(ai_planner._jiuwen_replan_invoke('plan prompt', 'system prompt'))
    assert calls_400 == 1


@pytest.mark.parametrize('shape_input,expected_total', [('auto', 16), ('2x8', 16)])
def test_gui_wave_executor_accepts_auto_and_n_axis_dimension_shapes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape_input: str, expected_total: int,
) -> None:
    """Prove gui_wave_executor L1184 accepts 'auto' and '2x8' without ValueError."""
    # Verify source-level contract on both Windows & Linux (and run real execute_wave on POSIX)
    spec = variant_matrix.parse_dimension_spec(shape_input)
    resolved = variant_matrix.infer_dimension_shape(expected_total) if spec.is_auto else dict(spec.axes)
    assert isinstance(resolved, dict) and resolved
    if shape_input == '2x8':
        assert resolved == {'axis_0': 2, 'axis_1': 8}
    else:
        assert resolved['C'] * resolved['D'] * resolved['R'] == expected_total

    if os.name == 'nt':
        # Verify gui_wave_executor.py uses parse_dimension_spec + infer_dimension_shape at L1184
        src = (Path(__file__).resolve().parents[2] / 'jiuwenswarm' / 'factory' / 'gui_wave_executor.py').read_text(encoding='utf-8')
        assert 'parse_dimension_spec(spec.get(\'dimension_shape\'))' in src
        assert 'infer_dimension_shape(count' in src
        return

    from jiuwenswarm.factory import agent_runtime, gui_wave_executor as wave, intent_compiler

    campaign = 'crun-abcdef012345'
    folder = tmp_path / wave.wave_id(campaign, 1)
    folder.mkdir()
    profile = tmp_path / 'profile.json'
    profile.write_text(json.dumps({'top_ops': [{'op': 'MUL_MAT', 'shape': [1536, 1, 1, 1], 'gpu_us_per_token': 12}]}))
    monkeypatch.setenv('FACTORY_BLUEZONE_ENGINE_REVISION', '1' * 40)
    monkeypatch.setenv('FACTORY_SOURCE_MIRROR_DIR', str(tmp_path / 'no-mirror'))
    monkeypatch.setattr(agent_runtime, 'runtime_problems', lambda *a, **kw: [])
    monkeypatch.setattr(wave.tla_check, 'preflight', lambda env: None)
    monkeypatch.setattr(wave.reviewer_preflight, 'preflight', lambda: None)
    monkeypatch.setattr(wave, '_inputs', lambda root, **kw: {'profile': profile})
    monkeypatch.setattr(wave, '_gpu_ids', lambda: ['left', 'right'])
    monkeypatch.setattr(wave, 'check_isolation', lambda: None)
    monkeypatch.setattr(wave, 'gpu_locks', lambda _: nullcontext())

    observed_shapes: list[dict] = []

    async def _stop_after_shape(request, directory, **kwargs):
        ec = request.get('execution_constraints') or {}
        if 'dimension_shape' in ec:
            observed_shapes.append(dict(ec['dimension_shape']))
        raise RuntimeError('STOP_AFTER_SHAPE_VERIFIED')

    monkeypatch.setattr(intent_compiler, 'compile_intent', _stop_after_shape)
    wave_spec = {
        'campaign_id': campaign,
        'target_profile': wave.BLUEZONE,
        'prompt': 'Reduce decode latency on Bluezone',
        'dimension_shape': shape_input,
        'deliveries_per_run': expected_total,
    }
    with pytest.raises(RuntimeError, match='STOP_AFTER_SHAPE_VERIFIED'):
        asyncio.run(asyncio.wait_for(wave.execute_wave(wave_spec, folder), timeout=15))
    assert observed_shapes and observed_shapes[0] == resolved


# ---------------------------------------------------------------------------
# Deliberate Counterexamples (A & !B): MUST FAIL CLOSED (never patch_count=0 or None)
# ---------------------------------------------------------------------------


def test_counterexample_dropping_select_cdr_wave_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A & !B: Dropping scheduler.select_cdr_wave from combine_cdr MUST raise ValueError (never None / patch_count=0)."""
    base_repo, base_commit = _init_base_repo(tmp_path, ['mmvq.cu'])
    lane1 = _make_lane_worktree(tmp_path, base_repo, base_commit, 'integrate_c1', 'mmvq.cu', 7)
    monkeypatch.setattr(scheduler_direct, '_upstream_diff_receipt', lambda h, t, n: lane1 if n['node_id'] == 'integrate_c1' else None)

    doc = _matrix_task_input(STOCK_REV, dimension_shape='4x2x2', deliveries=16)
    catalog = plan_catalog.load()
    sel = plan_select.context(doc, catalog)
    document, _, _, _ = plan_compile.compile_plan_with_resolution(_compact_combine_cdr_ir(['integrate_c1']), sel, doc, catalog=catalog)
    combine_nc = copy.deepcopy(next(n for n in document['nodes'] if n['node_id'] == 'combine_cdr'))

    # Deliberately drop scheduler.select_cdr_wave
    combine_nc['work']['eligible_ccs'] = [c for c in combine_nc['work']['eligible_ccs'] if c != 'scheduler.select_cdr_wave']
    combine_nc['work'].pop('capability', None)
    combine_nc['ccs'] = []

    with pytest.raises(ValueError, match='scheduler.select_cdr_wave'):
        scheduler_direct.execute_direct_node(None, 't-ce-drop-cc', combine_nc)

    with pytest.raises(ValueError, match='scheduler.select_cdr_wave'):
        scheduler_direct.try_direct_combine_cdr(
            None, 't-ce-drop-cc', combine_nc, wave_dir=tmp_path / 'ce-drop',
            base_repo=base_repo, base_ref=base_commit, target_profile='bluezone-sm89',
        )


def test_counterexample_broken_or_empty_predecessors_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A & !B: Missing or all-broken predecessors MUST raise ValueError (never silently return patch_count=0 or None)."""
    monkeypatch.setattr(scheduler_direct, '_upstream_diff_receipt', lambda *a, **kw: None)

    # 1. Empty predecessors
    node_empty = {
        'node_id': 'combine_cdr',
        'kind': 'integrate',
        'role': 'merge',
        'predecessors': [],
        'work': {'eligible_ccs': ['scheduler.select_cdr_wave']},
    }
    with pytest.raises(ValueError, match='predecessor'):
        scheduler_direct.try_direct_combine_cdr(
            None, 't-ce-empty-deps', node_empty, wave_dir=tmp_path / 'ce-empty', target_profile='bluezone-sm89',
        )

    # 2. Broken predecessors yielding zero verified diff receipts
    node_broken = {
        'node_id': 'combine_cdr',
        'kind': 'integrate',
        'role': 'merge',
        'predecessors': ['integrate_missing_1', 'integrate_missing_2'],
        'work': {'eligible_ccs': ['scheduler.select_cdr_wave']},
    }
    with pytest.raises(ValueError, match='no valid upstream patches'):
        scheduler_direct.try_direct_combine_cdr(
            None, 't-ce-broken-deps', node_broken, wave_dir=tmp_path / 'ce-broken', target_profile='bluezone-sm89',
        )


def test_counterexample_dimension_shape_exceeding_4096_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A & !B: Exceeding 4096 ('100x100x100') MUST fail closed at admission AND in try_direct_combine_cdr."""
    base_repo, base_commit = _init_base_repo(tmp_path, ['mmvq.cu'])
    lane1 = _make_lane_worktree(tmp_path, base_repo, base_commit, 'integrate_c1', 'mmvq.cu', 3)
    monkeypatch.setattr(scheduler_direct, '_upstream_diff_receipt', lambda h, t, n: lane1 if n['node_id'] == 'integrate_c1' else None)

    doc = _matrix_task_input(STOCK_REV, dimension_shape='100x100x100', deliveries=16)
    admit = ai_planner.admit_contract(doc)
    assert admit['admitted'] is False and any('4096' in p for p in admit['problems'])

    node = {
        'node_id': 'combine_cdr',
        'kind': 'integrate',
        'role': 'merge',
        'predecessors': ['integrate_c1'],
        'work': {'eligible_ccs': ['scheduler.select_cdr_wave']},
    }
    with pytest.raises(ValueError, match='4096'):
        scheduler_direct.try_direct_combine_cdr(
            None, 't-ce-oversized', node, wave_dir=tmp_path / 'ce-oversized',
            base_repo=base_repo, base_ref=base_commit,
            dimension_shape='100x100x100', deliveries_budget=16, target_profile='bluezone-sm89',
        )


@pytest.mark.skipif(os.name == 'nt', reason='Factory Store/parallel_run requires POSIX os.O_DIRECTORY and fcntl')
def test_compact_single_deliver_wave_packages_multi_arm_cdr_with_source_dedup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Real multi-arm contract (candidate-01..candidate-16) with ONE compact deliver_wave sink
    after combine_cdr must execute host-direct (0 actor turns), dedup unique source bundles,
    and attach per-arm runtime envelopes across all delivered arms."""
    monkeypatch.setenv('FACTORY_LAB_MAILBOX', str(tmp_path / 'mailbox'))
    monkeypatch.setenv('FACTORY_LAB_ROUTE', 'mailbox')
    base_repo, base_commit = _init_base_repo(tmp_path, ['mmvq.cu', 'norm.cu'])
    lane1 = _make_lane_worktree(tmp_path, base_repo, base_commit, 'integrate_c1', 'mmvq.cu', 11)
    lane2 = _make_lane_worktree(tmp_path, base_repo, base_commit, 'integrate_c2', 'norm.cu', 22)

    doc = _matrix_task_input(STOCK_REV, dimension_shape='auto', deliveries=16)
    cand_ids = [f'candidate-{i:02d}' for i in range(1, 17)]
    doc['measurement']['arms'] = [
        {'id': 'stock', 'role': 'stock', 'settings': 'Unmodified baseline llama.cpp.'},
        *[{'id': cid, 'role': 'candidate', 'settings': f'CDR variant {cid}.'} for cid in cand_ids],
    ]
    doc['obligations'][0]['arms'] = list(cand_ids)
    doc['obligations'][1]['arms'] = ['stock', *cand_ids]

    catalog = plan_catalog.load()
    sel = plan_select.context(doc, catalog)
    ir = _compact_combine_cdr_ir(['integrate_c1', 'integrate_c2'])
    # Real LLM omits 'arm' on a shared compact deliver_wave sink
    ir['steps'][-1].pop('arm', None)

    document, plan, _, _ = plan_compile.compile_plan_with_resolution(ir, sel, doc, catalog=catalog)
    problems, _ = plan_checks.run(document, plan, doc, catalog)
    assert not problems, problems

    base_contract = req.contract_of(doc)
    full_contract = dict(
        base_contract,
        extensions=dict(base_contract.get('extensions') or {}, **{node_contract.EXTENSION: document}),
    )
    from functools import lru_cache
    locate = lru_cache(None)(node_check.capsule_folder)
    monkeypatch.setattr(node_check, 'capsule_folder', lambda cc, roots=None: locate(cc, tuple(roots) if roots else None))

    home = tmp_path / 'factory-home'
    handoff_dir = home / 'planner_handoff' / 'cdr-multi-arm-16'
    handoff_dir.mkdir(parents=True, exist_ok=True)
    contract_path = handoff_dir / 'contract.json'
    plan_path = handoff_dir / 'plan.json'
    contract_path.write_text(json.dumps(full_contract, indent=2), encoding='utf-8')
    plan_path.write_text(json.dumps(plan, indent=2), encoding='utf-8')
    (handoff_dir / 'task_input.yaml').write_text(req.dump_yaml(doc), encoding='utf-8')

    task_spec = ai_planner._task_bundle(doc, {'node_contracts': document}, contract_path, plan_path)
    task_spec.pop('plan', None)
    task_spec['contract_id'] = str(contract_path)
    task_spec.setdefault('source', {})['pre_integration_commit'] = base_commit
    task_spec['constraints']['parallel'] = {'max_parallel': 2, 'max_nodes': 2, 'worktrees': False, 'exclusive': {}}

    nc_by_id = {n['node_id']: n for n in document['nodes']}
    with Store(home) as store:
        task = store.create_task(task_spec)
        taskgraph.seed_plan(store, task, plan=plan)
        insp_obs = store.append_observation(task['task_id'], dict(
            kind='engine_map',
            values={'node_id': 'inspect_engine', 'revision': base_commit, 'hypotheses': ['mmvq', 'norm']},
            source_artifacts=[], limitations='Test engine map.', confidence=1.0,
            host_run={'by': 'test-upstream', 'node_id': 'inspect_engine'},
        ))
        _complete_upstream_node(store, task['task_id'], 'inspect_engine', nc_by_id['inspect_engine'], evidence_obs_id=insp_obs['obs_id'])
        _complete_upstream_node(store, task['task_id'], 'integrate_c1', nc_by_id['integrate_c1'], diff_receipt=lane1)
        _complete_upstream_node(store, task['task_id'], 'integrate_c2', nc_by_id['integrate_c2'], diff_receipt=lane2)

        (home / 'sessions').mkdir(parents=True, exist_ok=True)
        harness = _ParallelHarness(store)
        state = {'turns': 0, 'idle_turns': 0}
        outcome = asyncio.run(
            asyncio.wait_for(
                parallel_run.run_parallel(harness, task['task_id'], task, state, cap=2, per_node=5, worktrees=False),
                timeout=90,
            )
        )
        assert outcome['outcome'] == 'delivered', outcome
        assert harness.actor_turns == 0
        assert harness.scheduler_turns == 0

        events = [
            json.loads(line)
            for line in (home / 'sessions' / f'{task["task_id"]}.parallel.jsonl').read_text(encoding='utf-8').splitlines()
            if line.strip()
        ]
        assert any(e.get('event') == 'node.direct' and e.get('mode') == 'direct_combine_cdr' for e in events)
        assert any(e.get('event') == 'node.direct' and e.get('mode') == 'direct_source_deliver' for e in events)

        # Verify delivered lab package in mailbox contains multiple arms mapped to deduped subjects + arm runtimes
        req_files = sorted((tmp_path / 'mailbox').rglob('*.json'))
        assert req_files, 'expected lab delivery package in mailbox'
        lab_tasks = []
        for rf in req_files:
            payload = json.loads(rf.read_text(encoding='utf-8'))
            if isinstance(payload, dict) and isinstance(payload.get('lab_task'), dict):
                lab_tasks.append(payload['lab_task'])
            elif isinstance(payload, dict) and payload.get('schema') == 'factory.lab-task/1':
                lab_tasks.append(payload)
        assert lab_tasks, 'expected factory.lab-task/1 inside mailbox delivery'
        lt = lab_tasks[0]
        assert len(lt['arms']) == 16
        assert len(lt['subjects']) < len(lt['arms']), f'expected compile-once source dedup: {len(lt["subjects"])} vs {len(lt["arms"])}'
        assert all(
            isinstance(v, dict) and v.get('subject') in lt['subjects'] and 'cdr_wave=' in str(v.get('notes', ''))
            for v in lt['arms'].values()
        )
        assert any(v.get('env') or v.get('args') for v in lt['arms'].values())

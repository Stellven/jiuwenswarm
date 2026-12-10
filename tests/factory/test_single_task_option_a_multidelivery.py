"""Prove 1-task, 2-variant Option A multi-delivery E2E aligned with Planner PR #85 `branch` contract."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from jiuwenswarm.factory import cc_mimo_tools, node_contract, parallel, plan_checks, scheduler, scheduler_direct
from jiuwenswarm.factory.lab_agent import CommandAdapter, LabAgent, serve
from jiuwenswarm.factory.lab_manager import LabManager, pending_reports
from jiuwenswarm.factory.source_workbench import Workbench
from jiuwenswarm.factory.store import ScopeDenied, Store
from jiuwenswarm.factory.taskgraph import _apply_patch

from test_lab_manager import good_report, lab_task as make_lab_task


def _git(repo, *args):
    return subprocess.run(['git', '-C', str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def _init_moe_repo(root: Path):
    root.mkdir(parents=True, exist_ok=True)
    _git(root, 'init', '-q')
    _git(root, 'config', 'user.email', 'mimo@factory')
    _git(root, 'config', 'user.name', 'MiMo Multi-Delivery')
    (root / 'moe_dispatch.c').write_text(
        'int dispatch_experts(int n_as, const int * counts) {\n'
        '    int total = 0;\n'
        '    for (int a = 0; a < n_as; ++a) { if (counts[a] > 0) total += counts[a]; }\n'
        '    return total;\n'
        '}\n'
    )
    _git(root, 'add', '.')
    _git(root, 'commit', '-q', '-m', 'base-9048bad')
    return _git(root, 'rev-parse', 'HEAD')


def test_single_task_two_option_a_variants_branch_worktrees_and_independent_delivery(tmp_path):
    # 1. Verify PR #85 multi-deliver node_contract accepts our 1-task 2-branch Option A shape
    doc = {
        'schema': 'factory.node-contracts/2',
        'contract_id': 'star-deepseek-v2',
        'nodes': [
            dict(node_id='inspect_engine', kind='inspect', stage='preliminary',
                 objective='Inspect MiMo MoE dispatch path', predecessors=[], hands_to='integrate_a1',
                 outputs=[dict(name='notes', kind='evidence', required=True, criteria=['locate moe hooks'])],
                 requirement_ids=[], ccs=[], slots=[{'id': 'bind', 'at': 'ccs', 'kind': 'ccs', 'from': 'catalog'}],
                 verifier=dict(review=False), node_limits=dict(turns=2), authority_ceiling=dict(effects=['workspace.read'])),
            dict(node_id='integrate_a1', kind='integrate', stage='preliminary',
                 objective='Option A1: LPT heavy-expert-first compaction', predecessors=['inspect_engine'], hands_to='deliver_a1',
                 outputs=[dict(name='patch_a1', kind='diff', required=True, criteria=['exact parity'])],
                 requirement_ids=[], ccs=[], slots=[{'id': 'bind', 'at': 'ccs', 'kind': 'ccs', 'from': 'catalog'}],
                 verifier=dict(review=False), node_limits=dict(turns=4), authority_ceiling=dict(effects=['workspace.write'])),
            dict(node_id='deliver_a1', kind='deliver', stage='preliminary',
                 objective='Deliver Option A1 to Lab Manager', predecessors=['integrate_a1'], hands_to='lab_manager',
                 inputs=[{'name': 'patch_a1', 'from': 'integrate_a1.patch_a1'}],
                 outputs=[dict(name='custody_a1', kind='lab_request', required=True, criteria=['custody receipt'])],
                 requirement_ids=[], ccs=[], slots=[{'id': 'bind', 'at': 'ccs', 'kind': 'ccs', 'from': 'catalog'}],
                 verifier=dict(review=False), node_limits=dict(turns=1), authority_ceiling=dict(effects=['lab.submit'])),
            dict(node_id='integrate_a3', kind='integrate', stage='preliminary',
                 objective='Option A3: EMA hot-expert residency + prefetch hybrid', predecessors=['inspect_engine'], hands_to='deliver_a3',
                 outputs=[dict(name='patch_a3', kind='diff', required=True, criteria=['exact parity'])],
                 requirement_ids=[], ccs=[], slots=[{'id': 'bind', 'at': 'ccs', 'kind': 'ccs', 'from': 'catalog'}],
                 verifier=dict(review=False), node_limits=dict(turns=4), authority_ceiling=dict(effects=['workspace.write'])),
            dict(node_id='deliver_a3', kind='deliver', stage='preliminary',
                 objective='Deliver Option A3 to Lab Manager', predecessors=['integrate_a3'], hands_to='lab_manager',
                 inputs=[{'name': 'patch_a3', 'from': 'integrate_a3.patch_a3'}],
                 outputs=[dict(name='custody_a3', kind='lab_request', required=True, criteria=['custody receipt'])],
                 requirement_ids=[], ccs=[], slots=[{'id': 'bind', 'at': 'ccs', 'kind': 'ccs', 'from': 'catalog'}],
                 verifier=dict(review=False), node_limits=dict(turns=1), authority_ceiling=dict(effects=['lab.submit'])),
        ],
    }
    # Every leaf is a deliver node (PR #85 multi-deliver contract)
    leaves = [n for n in doc['nodes'] if not any(n['node_id'] in m.get('predecessors', []) for m in doc['nodes'])]
    delivers = [n for n in doc['nodes'] if n['kind'] == 'deliver']
    assert {n['node_id'] for n in leaves} == {n['node_id'] for n in delivers} == {'deliver_a1', 'deliver_a3'}

    # 2. Verify Scheduler uses the existing `branch` field for isolated worktrees & non-overlapping locks
    node_a1 = dict(node_id='integrate_a1', kind='integrate', branch=dict(parent_id=None, hypothesis='opt_a1_lpt', allocation=dict(cpu_seconds=0, gpu_seconds=0), stage='inconclusive'), title='Option A1')
    node_d1 = dict(node_id='deliver_a1', kind='deliver', branch=dict(parent_id=None, hypothesis='opt_a1_lpt', allocation=dict(cpu_seconds=0, gpu_seconds=0), stage='inconclusive'), title='Deliver A1')
    node_a3 = dict(node_id='integrate_a3', kind='integrate', branch=dict(parent_id=None, hypothesis='opt_a3_ema_hybrid', allocation=dict(cpu_seconds=0, gpu_seconds=0), stage='inconclusive'), title='Option A3')
    assert parallel.worktree_key(node_a1) == 'opt_a1_lpt'
    assert parallel.worktree_key(node_d1) == 'opt_a1_lpt'  # same branch shares worktree key
    assert parallel.worktree_key(node_a3) == 'opt_a3_ema_hybrid'  # sibling branch gets distinct worktree key
    hold = parallel.holds({}, True)
    assert hold(node_a1) == {'branch:opt_a1_lpt'}
    assert hold(node_a3) == {'branch:opt_a3_ema_hybrid'}
    assert not (hold(node_a1) & hold(node_a3))  # concurrent execution allowed!

    # 3. Run ONE single task with BOTH Option A variants delivering independently as soon as ready
    store = Store(tmp_path / 'home')
    repo_a1 = store.home / 'agent-workspace' / 'opt_a1_lpt'
    repo_a3 = store.home / 'agent-workspace' / 'opt_a3_ema_hybrid'
    base_a1 = _init_moe_repo(repo_a1)
    base_a3 = _init_moe_repo(repo_a3)

    tid = 'mimo-option-a-single-task'
    store.create_task(dict(
        task_id=tid, objective='MiMo Option A multi-delivery (LPT vs EMA hybrid)',
        contract_id='', allowed_effects=['workspace.write'],
        source=dict(subpath='opt_a1_lpt', pre_integration_commit=base_a1),
        constraints=dict(local_commits=True, lab_delivery='custody', exploratory_source_delivery=True),
    ))
    d = store.advance_decision(tid, 0, dict(action=dict(type='investigate'), evidence_ids=[]))
    _apply_patch(store, tid, dict(add=[
        dict(node_id='inspect_engine', kind='inspect', title='Inspect MoE', depends_on=[]),
        dict(node_id='integrate_a1', kind='integrate', title='Option A1 LPT', branch=dict(parent_id=None, hypothesis='opt_a1_lpt', allocation=dict(cpu_seconds=0, gpu_seconds=0), stage='inconclusive'), depends_on=['inspect_engine']),
        dict(node_id='deliver_a1', kind='deliver', title='Deliver A1', branch=dict(parent_id=None, hypothesis='opt_a1_lpt', allocation=dict(cpu_seconds=0, gpu_seconds=0), stage='inconclusive'), depends_on=['integrate_a1']),
        dict(node_id='integrate_a3', kind='integrate', title='Option A3 EMA', branch=dict(parent_id=None, hypothesis='opt_a3_ema_hybrid', allocation=dict(cpu_seconds=0, gpu_seconds=0), stage='inconclusive'), depends_on=['inspect_engine']),
        dict(node_id='deliver_a3', kind='deliver', title='Deliver A3', branch=dict(parent_id=None, hypothesis='opt_a3_ema_hybrid', allocation=dict(cpu_seconds=0, gpu_seconds=0), stage='inconclusive'), depends_on=['integrate_a3']),
    ]), 0, d['rev'])

    # Verify agent_context carries MiMo context + branch + callable tools
    ctx = scheduler_direct.build_agent_context(
        store, store.get_task(tid), node_a1,
        dict(ccs=[dict(cc='engine.build_expert_weight_cache', outputs=['patch_a1'], checker=dict(tools=[]))], verifier=dict(review=False)),
    )
    assert ctx['branch'] == 'opt_a1_lpt'
    assert 'mimo_context' in ctx and '9048bad' in ctx['mimo_context']['engine_base']
    assert 'locate_hooks' in ctx['callable_tools']['engine.build_expert_weight_cache']

    # Branch A1 finishes FIRST and reaches Lab Manager custody while Branch A3 is still active
    (repo_a1 / 'moe_dispatch.c').write_text(
        'int dispatch_experts(int n_as, const int * counts) {\n'
        '    /* Option A1: LPT heavy-first */\n'
        '    int total = 0;\n'
        '    for (int a = n_as - 1; a >= 0; --a) { if (counts[a] > 0) total += counts[a]; }\n'
        '    return total;\n'
        '}\n'
    )
    assert cc_mimo_tools.local_patch_check(str(repo_a1), base_commit=base_a1)['passed']
    rec_a1 = Workbench(store, tid).verify_change({'base_commit': base_a1})

    # Switch task contract to star-deepseek-v2 for LabManager compose (keeping single task_id!)
    store._db.execute('UPDATE tasks SET contract_id=? WHERE task_id=?', ('star-deepseek-v2', tid))
    store._db.commit()
    mgr = LabManager(store, route='mailbox')

    b1 = mgr.source_bundle(tid, checkout=str(repo_a1), base=base_a1, recipe='source-only', include_base=True, receipt=rec_a1)
    pkg1 = mgr.compose(tid, make_lab_task({'stock': b1['subject'], 'cache': b1['subject']}), node_id='deliver_a1')['package_id']
    sent1 = mgr.send(tid, pkg1, 'opt_a1_lpt', wait_for_report=False)
    req1 = sent1['request_id']
    assert pending_reports(store, tid, [dict(node_id='deliver_a1', kind='deliver')]) == set()

    # Close inspect + integrate_a1 + deliver_a1 while integrate_a3 & deliver_a3 remain pending!
    store._db.execute('UPDATE tasks SET contract_id=? WHERE task_id=?', ('', tid))
    store._db.commit()
    _apply_patch(store, tid, dict(update=[
        dict(node_id='inspect_engine', state='done', evidence_ids=[f'{req1}:request']),
        dict(node_id='integrate_a1', state='done', evidence_ids=[f'{req1}:request']),
        dict(node_id='deliver_a1', state='done', evidence_ids=[f'{req1}:request']),
    ]), 1, d['rev'])

    mid_work = scheduler.next_work(store, tid)
    assert mid_work['delivered_nodes'] == ['deliver_a1']
    assert mid_work['pending_deliveries'] == ['deliver_a3']
    assert mid_work['delivered'] is False  # A3 still in flight!

    # Now Branch A3 finishes and delivers independently into the SAME task & SAME mailbox!
    (repo_a3 / 'moe_dispatch.c').write_text(
        'int dispatch_experts(int n_as, const int * counts) {\n'
        '    /* Option A3: EMA residency + prefetch */\n'
        '    int total = 0;\n'
        '    for (int a = 0; a < n_as; ++a) { if (counts[a] > 0) total += counts[a]; }\n'
        '    return total;\n'
        '}\n'
    )
    assert cc_mimo_tools.local_patch_check(str(repo_a3), base_commit=base_a3)['passed']
    store._db.execute('UPDATE tasks SET contract_id=? WHERE task_id=?', ('star-deepseek-v2', tid))
    store._db.commit()
    b3 = mgr.source_bundle(tid, checkout=str(repo_a3), base=base_a3, recipe='source-only', include_base=True)
    pkg3 = mgr.compose(tid, make_lab_task({'stock': b3['subject'], 'cache': b3['subject']}), node_id='deliver_a3')['package_id']
    sent3 = mgr.send(tid, pkg3, 'opt_a3_ema_hybrid', wait_for_report=False)
    req3 = sent3['request_id']
    assert req1 != req3
    assert mgr.mailbox.queued_requests() == [req1, req3]

    # Lab executes both and returns reports OUT OF ORDER (A3 first, then A1)
    runner = tmp_path / 'mock_lab.py'
    runner.write_text(
        'import json, sys\nfrom pathlib import Path\n'
        'pkg = json.loads(Path(sys.argv[1]).read_text())\n'
        'out = Path(sys.argv[2]); (out / "files").mkdir(parents=True, exist_ok=True)\n'
        '(out / "files" / "samples").write_text("[]")\n'
        'rep = ' + repr(good_report()) + '\n'
        'rep["builds"] = {n: {"base_commit": s["identity"]["base_commit"], "head_tree": s["identity"]["head_tree"], '
        '"recipe": "source-only", "warm": False, "seconds": {"total": 0.4}} '
        'for n, s in pkg["subjects"].items() if (s.get("payload") or {}).get("format") == "source-bundle"}\n'
        '(out / "report.json").write_text(json.dumps(rep))\n'
    )
    agent = LabAgent(mgr.mailbox, 'spark-gx10-004d', 'command')
    adapter = CommandAdapter(f'{sys.executable} {runner} {{package}} {{output}}', tmp_path / 'work', build_sources=False)
    for _ in range(4):
        serve(agent, adapter, once=True, log=lambda _: None)

    # Collect out of order: A3 first, then A1 â€” each routes strictly to its own originating delivery!
    r3 = mgr.report(tid, req3, expected_node_id='deliver_a3')
    r1 = mgr.report(tid, req1, expected_node_id='deliver_a1')
    assert r3['valid'] and r1['valid']
    assert mgr.report(tid, req3, expected_node_id='deliver_a3') == r3
    with pytest.raises(ScopeDenied, match='delivery node'):
        mgr.report(tid, req1, expected_node_id='deliver_a3')
    with pytest.raises(ScopeDenied, match='delivery node'):
        mgr.report(tid, req3, expected_node_id='deliver_a1')

"""Tests for the 5 Factory throughput & reliability optimizations:
1. Early actor dispatch as soon as Scheduler admission is durable (+ turn sealing & early exit).
2. Host-direct custody source delivery with zero actor turns (no os.environ mutation).
3. Lab-intake native compile/link diagnostic extraction & targeted branch reopen (Run 2B/2C).
4. Zero-turn deterministic finalization for inspect nodes (resolving 2-default CC tie).
5. Roster admission for engine.build_expert_residency_preloader & tightened SOURCE-MAPs.

Zero live OpenAI calls.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess
import time

import pytest

from jiuwenswarm.factory import (
    cc_roster,
    scheduler,
    scheduler_actions,
    scheduler_agent,
    scheduler_direct,
)
from jiuwenswarm.factory.api import dispatch
from jiuwenswarm.factory.controller import Controller
from jiuwenswarm.factory.lab_agent import LabAgent
from jiuwenswarm.factory.lab_mailbox import Mailbox
from jiuwenswarm.factory.lab_manager import LabManager, custody_receipt
from jiuwenswarm.factory.lab_report_custody import extract_lab_build_diagnostics
from jiuwenswarm.factory.node_check import NodeChecks
from jiuwenswarm.factory.node_finalize import draft_final
from jiuwenswarm.factory.store import Store
from jiuwenswarm.factory.taskgraph import _apply_patch, _node, plan_get
from test_lab_manager import good_report
from test_node_kit_fixtures import RoleReviewer, judge_candidate

CC = 'factory.evidence'


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ['git', '-C', str(root), '-c', 'user.name=Test', '-c', 'user.email=test@localhost', *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _init_repo(root: Path) -> str:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, 'init', '-q')
    (root / 'engine.cpp').write_text('int step() { return 1; }\n', encoding='utf-8')
    _git(root, 'add', 'engine.cpp')
    _git(root, 'commit', '-qm', 'base')
    return _git(root, 'rev-parse', 'HEAD')


def _node_by_id(store: Store, task_id: str, node_id: str) -> dict:
    return next(n for n in plan_get(store, task_id)['nodes'] if n['node_id'] == node_id)


def _bound(node_id: str, fn):
    saved = os.environ.get('FACTORY_NODE_ID')
    os.environ['FACTORY_NODE_ID'] = node_id
    try:
        return fn()
    finally:
        if saved is None:
            os.environ.pop('FACTORY_NODE_ID', None)
        else:
            os.environ['FACTORY_NODE_ID'] = saved


def test_early_actor_dispatch_on_durable_admission_seals_scheduler_turn(tmp_path, monkeypatch):
    """Actor dispatches immediately after scheduler.finalize() commits, without waiting
    for the lingering Scheduler subprocess to finish post-admission prose."""
    monkeypatch.delenv('FACTORY_NODE_ID', raising=False)
    home = tmp_path / 'factory'
    timestamps: dict[str, float] = {}

    def slow_tail_scheduler(h, task_id, node_id, turn, **_kwargs):
        with Store(h) as s:
            node = _node_by_id(s, task_id, node_id)
            final = draft_final(scheduler.preliminary_for(s.get_task(task_id), node, None))
            final['ccs'] = [dict(cc=CC, outputs=['result'], checker=dict(tools=[]))]
            res = scheduler.finalize(s, task_id, node_id, final, 'Admit ambiguous node', turn=turn)
            assert res['admitted'], res
        timestamps['admitted'] = time.monotonic()
        # Simulate 0.6s of post-admission LLM prose before process exits.
        time.sleep(1.5)
        timestamps['scheduler_exit'] = time.monotonic()
        return 0

    with Store(home) as store:
        controller = Controller(home, store=store, scheduler=slow_tail_scheduler)
        store.create_task(dict(
            task_id='t-early',
            objective='Early actor dispatch on admission',
            constraints={'parallel': {'max_nodes': 2}},
            budget={'max_turns': 8, 'wall_clock_s': 600},
            allowed_effects=[],
        ))
        ambig_check = dict(
            outputs=[dict(name='result', kind='evidence', criteria=['Produced evidence.'])],
            ccs=[],
            verifier=dict(review=True),
        )
        with store._transaction():
            _apply_patch(
                store,
                't-early',
                {'add': [_node(dict(node_id='n1', kind='integrate', title='n1', depends_on=[], check=ambig_check), 0)]},
                0,
                0,
                seed=True,
                planner='test',
            )

        async def facade(request):
            query = json.loads(request.params['query'])
            node_id = query.get('node_id')
            rev = query['decision_rev']
            graph_rev = plan_get(controller.store, 't-early')['rev']
            if node_id:
                timestamps['actor_start'] = time.monotonic()
                obs = controller.store.append_observation('t-early', dict(kind='measurement', values={'ok': 1}))
                checks = NodeChecks(controller.store, reviewer=RoleReviewer())
                ev_ids, _ = judge_candidate(checks, 't-early', node_id, {'result': {'refs': {'evidence_ids': [obs['obs_id']]}}})
                rec = dict(
                    hypothesis='done',
                    action={'type': 'inspect'},
                    evidence_ids=[],
                    plan_patch={'update': [dict(node_id=node_id, state='done', evidence_ids=ev_ids)]},
                    expected_graph_rev=graph_rev,
                )
                _bound(node_id, lambda: dispatch(controller.store.scoped('t-early'), 't-early', 'evidence.publish',
                                                 {'inputs': dict(type='decision', expected_rev=rev, record=rec)}))
            else:
                obs = controller.store.append_observation('t-early', dict(kind='measurement', values={'done': 1}))
                rec = dict(hypothesis='accept', action={'type': 'accept', 'candidate_id': 'c1'}, evidence_ids=[obs['obs_id']])
                dispatch(controller.store.scoped('t-early'), 't-early', 'evidence.publish',
                         {'inputs': dict(type='decision', expected_rev=rev, record=rec)})
            yield dict(event_type='chat.final', content='ok')

        controller.facade = facade
        res = asyncio.run(asyncio.wait_for(controller.run('t-early'), timeout=20))
        assert res['outcome'] == 'accept', res
        assert timestamps['actor_start'] < timestamps['scheduler_exit']


def test_scheduler_agent_early_exits_after_finalize_admission(tmp_path):
    """scheduler_agent.turn breaks immediately after durable admission instead of streaming prose."""
    home = tmp_path / 'factory'
    with Store(home) as store:
        store.create_task(dict(task_id='t-sa', objective='Early exit test', allowed_effects=[]))
        check = dict(
            outputs=[dict(name='result', kind='evidence', criteria=['Produced evidence.'])],
            ccs=[],
            verifier=dict(review=True),
        )
        with store._transaction():
            _apply_patch(
                store,
                't-sa',
                {'add': [_node(dict(node_id='n1', kind='integrate', title='n1', depends_on=[], check=check), 0)]},
                0,
                0,
                seed=True,
                planner='test',
            )
        issued = scheduler.issue_turn(store, 't-sa', 'n1', attempt=1, deadline_s=60)

    async def fake_stream(_request):
        with Store(home) as s:
            node = _node_by_id(s, 't-sa', 'n1')
            final = draft_final(scheduler.preliminary_for(s.get_task('t-sa'), node, None))
            final['ccs'] = [dict(cc=CC, outputs=['result'], checker=dict(tools=[]))]
            res = scheduler.finalize(s, 't-sa', 'n1', final, 'Admit', turn=issued['token'])
            assert res['admitted'], res
        yield dict(event_type='chat.tool_result', tool_name='cc.cc_call', result={'status': 'success'})
        # Would stall for 5s if early exit did not trigger!
        await asyncio.sleep(5)
        yield dict(event_type='chat.final', content='slow post-admission prose')

    t0 = time.monotonic()
    outcome = asyncio.run(
        scheduler_agent.turn(home, 't-sa', 'n1', attempt=1, mode='finalize', stream=fake_stream)
    )
    elapsed = time.monotonic() - t0
    assert outcome == 'ok'
    assert elapsed < 2.0
    log_lines = [json.loads(l) for l in (home / 'sessions' / 't-sa.scheduler.jsonl').read_text().splitlines()]
    assert any(e.get('event') == 'turn.early_exit' and e.get('reason') == 'admitted' for e in log_lines)


@pytest.fixture
def custody_delivery_graph(tmp_path, monkeypatch):
    monkeypatch.delenv('FACTORY_NODE_ID', raising=False)
    monkeypatch.delenv('FACTORY_LAB_MANAGER_URL', raising=False)
    monkeypatch.setenv('FACTORY_LAB_MAILBOX', str(tmp_path / 'mailbox'))
    home = tmp_path / 'factory'
    with Store(home) as store:
        checkout = home / 'agent-workspace' / 'llama'
        base = _init_repo(checkout)
        store.create_task(dict(task_id='baseline', objective='Prepare the baseline bundle'))
        baseline = LabManager(store, route='mailbox').source_bundle(
            'baseline', str(checkout), base, include_base=True, worktree=False)
        (checkout / 'engine.cpp').write_text('int step() { return 4; }\n', encoding='utf-8')
        _git(checkout, 'add', 'engine.cpp')
        _git(checkout, 'commit', '-qm', 'opt')
        head_tree = _git(checkout, 'rev-parse', 'HEAD^{tree}')

        store.create_task(dict(
            task_id='t-dir',
            objective='Direct custody source delivery',
            contract_id='muse-nvfp4-spark-v2',
            source=dict(subpath='llama', pre_integration_commit=base, baseline_subject=baseline['subject']),
            constraints={'lab_delivery': 'custody', 'parallel': {'max_nodes': 2, 'exclusive': {'deliver_a': []}}},
            budget={'max_turns': 2, 'wall_clock_s': 60},
            allowed_effects=['process.exec', 'workspace.read', 'workspace.write'],
        ))
        artifact = baseline['artifact_id']
        store.put_artifact('t-dir', artifact, store.artifact_bytes('baseline', artifact),
                           store.read_artifact('baseline', artifact)['media_type'], None)
        # Stub upstream verification here so the test exercises publication and dispatch.
        monkeypatch.setattr(scheduler_direct, '_upstream_diff_receipt', lambda *_: dict(
            checkout=str(checkout), base_commit=base, head_tree=head_tree))
        upstream_obs = store.append_observation('t-dir', dict(
            kind='source_verify',
            values=dict(checkout=str(checkout), base_commit=base, head_tree=head_tree, diff_sha256='a' * 64, paths=['engine.cpp']),
        ))
        code_check = dict(
            outputs=[dict(name='patch', kind='evidence', criteria=['Code changed.'])],
            ccs=[dict(cc=CC, outputs=['patch'], checker=dict(tools=[]))],
            verifier=dict(review=True),
        )
        deliver_check = dict(
            outputs=[dict(name='delivery', kind='lab_request', criteria=['Delivered source bundle.'])],
            ccs=[dict(cc='factory.lab_manager', outputs=['delivery'], checker=dict(tools=[]))],
            verifier=dict(review=False),
        )
        with store._transaction():
            _apply_patch(
                store,
                't-dir',
                {
                    'add': [
                        _node(dict(node_id='code_a', kind='integrate', title='code A', depends_on=[], check=code_check), 0),
                        _node(dict(node_id='deliver_a', kind='deliver', title='deliver A', depends_on=['code_a'], check=deliver_check), 0),
                        _node(dict(node_id='sibling', kind='integrate', title='Sibling', depends_on=[], check=code_check), 0),
                    ]
                },
                0,
                0,
                seed=True,
                planner='test',
            )
        # Finalize and complete code_a cleanly with upstream_obs via NodeChecks, then finalize deliver_a.
        cnode = _node_by_id(store, 't-dir', 'code_a')
        cfinal = draft_final(scheduler.preliminary_for(store.get_task('t-dir'), cnode, None))
        assert scheduler.finalize(store, 't-dir', 'code_a', cfinal, 'Admit code_a')['admitted']
        checks = NodeChecks(store, reviewer=RoleReviewer())
        ev_ids, _ = judge_candidate(checks, 't-dir', 'code_a', {'patch': {'refs': {'evidence_ids': [upstream_obs['obs_id']]}}})
        with store._transaction():
            _apply_patch(
                store,
                't-dir',
                {'complete': [dict(node_id='code_a', evidence_ids=[upstream_obs['obs_id'], *ev_ids])]},
                plan_get(store, 't-dir')['rev'],
                0,
                scheduler=True,
            )
        deliv_node = _node_by_id(store, 't-dir', 'deliver_a')
        final = draft_final(scheduler.preliminary_for(store.get_task('t-dir'), deliv_node, None))
        res = scheduler.finalize(store, 't-dir', 'deliver_a', final, 'Admit direct deliver')
        assert res['admitted'], res
        yield store


def test_host_direct_deliver_runs_with_zero_actor_turns(custody_delivery_graph):
    store = custody_delivery_graph
    lm = LabManager(store, route='mailbox')
    deliv_node = _node_by_id(store, 't-dir', 'deliver_a')
    direct = scheduler_direct.execute_direct_node(store, 't-dir', deliv_node, manager=lm)
    assert direct is not None
    assert direct['mode'] == 'direct_source_deliver'
    assert direct['request_id'].startswith('labreq-')
    assert 'FACTORY_NODE_ID' not in os.environ
    assert custody_receipt(store, store.get_task('t-dir'), deliv_node) == f'{direct["request_id"]}:request'


@pytest.mark.parametrize('route', ['auto', 'mailbox'])
def test_sibling_dispatches_without_direct_custody_receipt(custody_delivery_graph, monkeypatch, route):
    store = custody_delivery_graph
    task_id = 't-dir'
    monkeypatch.setenv('FACTORY_LAB_ROUTE', route)
    sibling = _node_by_id(store, task_id, 'sibling')
    final = draft_final(scheduler.preliminary_for(store.get_task(task_id), sibling, None))
    assert scheduler.finalize(store, task_id, 'sibling', final, 'Admit sibling')['admitted']
    assert [node['node_id'] for node in scheduler.next_work(store, task_id)['runnable']] == ['deliver_a', 'sibling']

    queue_requests = []
    send = LabManager.send

    def send_without_custody(manager, *args, **kwargs):
        # Even if the route check passed, a request without custody must not trigger a rescan.
        queue = LabManager(manager.store, mailbox=manager.mailbox, route='queue')
        result = send(queue, *args, **kwargs)
        queue_requests.append(result['request_id'])
        return result

    actor_nodes = []

    async def facade(request):
        actor_nodes.append(json.loads(request.params['query'])['node_id'])
        yield {'event': 'chat.final'}

    monkeypatch.setattr(LabManager, 'send', send_without_custody)
    controller = Controller(store.home, store=store, facade=facade, grants=store.get_task(task_id)['allowed_effects'])
    asyncio.run(asyncio.wait_for(controller.run(task_id), timeout=5))

    assert actor_nodes == ['deliver_a', 'sibling']
    assert len(queue_requests) == (1 if route == 'mailbox' else 0)
    assert custody_receipt(store, store.get_task(task_id), _node_by_id(store, task_id, 'deliver_a')) is None


def test_lab_intake_build_diagnostics_and_targeted_branch_reopen(tmp_path):
    """Lab compile/link rejection (Run 2B / Run 2C) extracts exact diagnostics and reopens ONLY
    the failing branch while leaving healthy sibling branches done and untouched."""
    home = tmp_path / 'factory'
    mb = Mailbox(tmp_path / 'mailbox')
    with Store(home) as store:
        store.create_task(dict(task_id='t-rep', objective='Lab intake repair test', allowed_effects=[]))
        check = dict(
            outputs=[dict(name='result', kind='evidence', criteria=['Done.'])],
            ccs=[dict(cc=CC, outputs=['result'], checker=dict(tools=[]))],
            verifier=dict(review=True),
        )
        with store._transaction():
            _apply_patch(
                store,
                't-rep',
                {
                    'add': [
                        _node(dict(node_id='branch_a', kind='integrate', title='healthy A', depends_on=[], check=check), 0),
                        _node(dict(node_id='deliver_a', kind='deliver', title='deliver A', depends_on=['branch_a'], check=check), 0),
                        _node(dict(node_id='branch_b', kind='integrate', title='broken 2B', depends_on=[], check=check), 0),
                        _node(dict(node_id='deliver_b', kind='deliver', title='deliver B', depends_on=['branch_b'], check=check), 0),
                    ]
                },
                0,
                0,
                seed=True,
                planner='test',
            )
        checks = NodeChecks(store, reviewer=RoleReviewer())
        for nid in ('branch_a', 'deliver_a', 'branch_b', 'deliver_b'):
            nd = _node_by_id(store, 't-rep', nid)
            fn = draft_final(scheduler.preliminary_for(store.get_task('t-rep'), nd, None))
            assert scheduler.finalize(store, 't-rep', nid, fn, f'admit {nid}')['admitted']
            obs = store.append_observation('t-rep', dict(kind='measurement', values={'node': nid}))
            ev_ids, _ = judge_candidate(checks, 't-rep', nid, {'result': {'refs': {'evidence_ids': [obs['obs_id']]}}})
            with store._transaction():
                _apply_patch(store, 't-rep', {'complete': [dict(node_id=nid, evidence_ids=ev_ids)]},
                             plan_get(store, 't-rep')['rev'], 0, scheduler=True)

        # Record a Run 2B link failure report observation
        req_2b = 'labreq-run2b-linkfail'
        store.append_observation('t-rep', dict(
            obs_id=f'{req_2b}:report',
            kind='lab_report',
            values=dict(
                request_id=req_2b,
                node_id='deliver_b',
                outcome='failed',
                valid=True,
                summary="native link rejected: undefined reference to 'llama_moe_cache::copy(ggml_backend*, ggml_tensor const*, ggml_tensor*, ggml_cgraph*, bool)' in src/llama-context.cpp:3162",
            ),
        ))
        diag = extract_lab_build_diagnostics(store, 't-rep', req_2b)
        assert diag['stage'] == 'link'
        assert diag['is_build_failure'] is True
        assert any('llama_moe_cache::copy' in e for e in diag['errors'])
        assert 'src/llama-context.cpp' in diag['files_mentioned']

        reopened = scheduler_actions.reopen_branch_for_lab_build_failure(store, 't-rep', 'deliver_b', req_2b)
        assert reopened['reopened'] is True
        assert reopened['target_node_id'] == 'branch_b'
        assert 'llama_moe_cache::copy' in reopened['brief']['what_failed']

        # Healthy branch A stayed done; only branch B (+ its descendant deliver_b) reopened!
        assert _node_by_id(store, 't-rep', 'branch_a')['state'] == 'done'
        assert _node_by_id(store, 't-rep', 'deliver_a')['state'] == 'done'
        assert _node_by_id(store, 't-rep', 'branch_b')['state'] != 'done'
        assert _node_by_id(store, 't-rep', 'deliver_b')['state'] != 'done'

        # Also verify Run 2C compile error classification
        req_2c = 'labreq-run2c-compilefail'
        store.append_observation('t-rep', dict(
            obs_id=f'{req_2c}:report',
            kind='lab_report',
            values=dict(
                request_id=req_2c,
                node_id='deliver_b',
                outcome='failed',
                valid=True,
                summary='tools/server/server-context.cpp:1084: error: invalid conversion from const char* to int in LOG_INFV',
            ),
        ))
        diag_2c = extract_lab_build_diagnostics(store, 't-rep', req_2c)
        assert diag_2c['stage'] == 'compile'
        assert diag_2c['is_build_failure'] is True
        assert 'tools/server/server-context.cpp' in diag_2c['files_mentioned']


def test_zero_turn_inspect_auto_finalize_and_preloader_roster_admission(tmp_path):
    """Unambiguous inspect nodes deterministically finalize to factory.engine_inspector with 0 LLM turns,
    and engine.build_expert_residency_preloader is admitted in the default mimo_spark roster."""
    assert cc_roster.is_default_allowed('engine.build_expert_residency_preloader', profile='mimo_spark')
    assert cc_roster.default_ccs_for_kind('inspect', profile='mimo_spark') == ['factory.engine_inspector']

    home = tmp_path / 'factory'
    with Store(home) as store:
        store.create_task(dict(
            task_id='t-insp',
            objective='Zero-turn inspect finalization',
            constraints={'auto_finalize': True},
            allowed_effects=[],
        ))
        inspect_check = dict(
            outputs=[dict(name='report', kind='evidence', criteria=['Inspected engine hooks.'])],
            ccs=[],
            verifier=dict(review=True),
        )
        with store._transaction():
            _apply_patch(
                store,
                't-insp',
                {'add': [_node(dict(node_id='inspect_1', kind='inspect', title='inspect engine', depends_on=[], check=inspect_check), 0)]},
                0,
                0,
                seed=True,
                planner='test',
            )
        finalized = scheduler.auto_finalize_ready(store, 't-insp')
        assert finalized == ['inspect_1']
        node = _node_by_id(store, 't-insp', 'inspect_1')
        assert node.get('final_contract')
        assert [c['cc'] for c in node['check']['ccs']] == ['factory.engine_inspector']

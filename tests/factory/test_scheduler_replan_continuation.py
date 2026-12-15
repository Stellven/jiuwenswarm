"""Offline Scheduler authority and Planner admission; synthesis output is a CPU fixture."""
import hashlib
import json
from pathlib import Path

import pytest

from jiuwenswarm.factory import ai_planner, contract, run_pause, scheduler, scheduler_actions, taskgraph
from jiuwenswarm.factory.api import dispatch
from jiuwenswarm.factory.store import Store

from test_node_contracts import write_contract
from test_operator_revise import v1, v2


TASK = 'scheduler-replan-fixture'


@pytest.fixture
def replanning(store, monkeypatch, contract_capsules):
    handoff = store.home / 'planner_handoff'
    handoff.mkdir()
    initial = write_contract(handoff, v1())
    doc = json.loads(Path(initial).read_bytes())
    doc['contract_id'] = TASK
    ai_planner._write(handoff / 'contract.json', doc)
    ai_planner._write(handoff / 'metadata.json', {})
    store.create_task(dict(task_id=TASK, objective='Repair plan decomposition',
                           contract_id='planner_handoff/contract.json', constraints={
                               'contract_sha256': hashlib.sha256((handoff / 'contract.json').read_bytes()).hexdigest(),
                           }))
    taskgraph.seed_plan(store, store.get_task(TASK))
    ev = scheduler.host_record(store, TASK, 'test_evidence', {}, by='controller', module=__name__,
                               limitations='Offline fixture')
    monkeypatch.delenv('FACTORY_REPLANNER', raising=False)
    calls = []

    async def synthesize(task_input, directory, **_):
        assert not store._db.in_transaction
        calls.append(directory)
        directory.mkdir(parents=True)
        revised = dict(doc, extensions={'factory.node-contracts': v2()})
        graph = dict(nodes=[{'node_id': 'image'}], planner_run_id=directory.name,
                     verification=dict(static_checks={'passed': True}, tlc={'passed': True}),
                     execution_model={'proven': ['fixture']})
        outputs = {'contract.json': revised, 'graph.json': graph, 'task.json': {}, 'plan.json': {}}
        for name, value in outputs.items():
            ai_planner._write(directory / name, value)
        ai_planner._write(directory / 'plan-record.json', dict(format='factory.plan-record/1', outcome='accepted',
                          outputs={name: hashlib.sha256((directory / name).read_bytes()).hexdigest()
                                   for name in outputs}))
        return {'state': 'succeeded'}

    monkeypatch.setattr(ai_planner, 'synthesize', synthesize)

    def request():
        turn = scheduler.issue_turn(store, TASK, 'integrate', 1, deadline_s=600)
        monkeypatch.setenv('FACTORY_AGENT_ROLE', 'scheduler')
        monkeypatch.setenv('FACTORY_SCHEDULER_TURN', turn['token'])
        result = dispatch(store.scoped(TASK), TASK, 'scheduler.replan', {'inputs': dict(
            node_id='integrate', reason='Split the image build', evidence_ids=[ev['obs_id']])})['result']
        assert result['admitted'], result
        assert scheduler.close_turn(store, TASK, turn['turn_id'], 0)['outcome'] == 'replan_requested'
        return result['request_id']

    return store, request, calls


def test_verified_authorized_replan_continues_same_task(replanning):
    store, request, calls = replanning
    request_id = request()
    pause = run_pause.current(store, TASK)
    [result] = scheduler_actions.run_replans(store, TASK)
    assert result['outcome'] == 'revised', result
    assert taskgraph.plan_get(store, TASK)['rev'] == result['graph_rev'] == 2
    assert run_pause.current(store, TASK) is None
    resumed = run_pause.records(store, TASK)[-1]
    assert resumed['action'] == 'resume' and resumed['pause'] == pause['obs_id']
    assert result['request_id'] == request_id == resumed['replan_request']
    digest = store.get_task(TASK)['constraints']['contract_sha256']
    assert store.read_artifact(TASK, result['contract_artifact'])['sha256'] == digest
    assert scheduler_actions.run_replans(store, TASK) == [] and len(calls) == 1


@pytest.mark.parametrize('mode', ['local', 'operator_takeover', 'replacement'])
def test_verified_replan_keeps_other_pauses(replanning, mode, monkeypatch):
    store, request, calls = replanning
    if mode == 'local':
        local = run_pause.pause(store, TASK, 'Local stop', by='local')
        request()
    else:
        request()
        original = run_pause.current(store, TASK)
        synthesize = ai_planner.synthesize

        async def replace_pause(*args, **kwargs):
            nonlocal local
            if mode == 'operator_takeover':
                local = run_pause.pause(store, TASK, 'Explicit operator stop')
            else:
                run_pause.resume(store, TASK, 'Replace the original pause')
                local = run_pause.pause(store, TASK, original['reason'], by='scheduler-agent')
            assert local['obs_id'] != original['obs_id']
            return await synthesize(*args, **kwargs)

        local = None
        monkeypatch.setattr(ai_planner, 'synthesize', replace_pause)
    [result] = scheduler_actions.run_replans(store, TASK)
    assert result['outcome'] == 'revised' and len(calls) == 1
    assert run_pause.current(store, TASK) == local
    assert run_pause.describe(local) in (store.home / 'PAUSE.md').read_text()


@pytest.mark.parametrize('mode', ['surface', 'revision', 'typed', 'failed'])
def test_custom_replanner_keeps_authority_and_leaves_pause(replanning, mode, monkeypatch):
    store, request, calls = replanning
    request()
    pause = run_pause.current(store, TASK)
    seen = []

    def custom(*args):
        seen.append(args[-1]['obs_id'])
        if mode == 'surface':
            return {'outcome': 'surfaced'}
        result = ai_planner.replan_for_scheduler(*args, include_proof=True)
        assert type(result) is ai_planner.VerifiedReplan
        if mode == 'typed':
            return result
        return dict(contract_revision=result.contract_revision, outcome='failed' if mode == 'failed' else 'revised')

    monkeypatch.setattr(scheduler_actions, '_replanner', lambda: custom)
    [result] = scheduler_actions.run_replans(store, TASK)
    assert result['outcome'] == {'surface': 'surfaced', 'revision': 'revised', 'typed': 'no_plan', 'failed': 'no_plan'}[mode]
    assert seen == [result['request_id']]
    assert len(calls) == int(mode != 'surface')
    current = run_pause.current(store, TASK)
    if mode in ('typed', 'failed'):
        assert current['supersedes'] == pause['obs_id']
    else:
        assert current['obs_id'] == pause['obs_id']


@pytest.mark.parametrize('mode', ['failed_proof', 'unverified_graph', 'stale_graph', 'stale_task', 'busy_node', 'tampered'])
def test_replan_refusals_leave_run_held(replanning, mode, monkeypatch):
    store, request, calls = replanning
    request()
    before = store.get_task(TASK)
    synthesize = ai_planner.synthesize

    async def alter(task_input, directory, **kwargs):
        status = await synthesize(task_input, directory, **kwargs)
        if mode == 'failed_proof':
            return {'state': 'failed', 'error': 'TLC failed in fixture'}
        if mode == 'unverified_graph':
            graph_path = directory / 'graph.json'
            graph = json.loads(graph_path.read_bytes())
            graph['verification']['tlc']['passed'] = False
            ai_planner._write(graph_path, graph)
        if mode == 'stale_graph':
            with store._transaction():
                taskgraph._apply_patch(store, TASK, {'hold': [dict(node_id='port', reason='Local hold')]},
                                       1, 0, operator=True)
        if mode == 'stale_task':
            path = store.home / 'planner_handoff' / 'revisions' / 'operator-pin.json'
            path.parent.mkdir()
            doc = dict(contract.load_for_task(before, before['contract_id']))
            doc['version'] += 1
            ai_planner._write(path, doc)
            assert taskgraph.operator_revise(store, TASK, 'Operator repin', contract_revision='operator-pin')['applied']
            assert taskgraph.plan_get(store, TASK)['rev'] == 1
        if mode == 'busy_node':
            store.create_attempt(TASK, dict(kind='inspect', idem_key='busy', fingerprint='busy', request={'node_id': 'port'}))
        return status

    monkeypatch.setattr(ai_planner, 'synthesize', alter)
    if mode == 'tampered':
        admit = scheduler_actions._admit_planner_replan

        def tamper(host, task_id, replan, revision_before, result, revision, verified):
            path = host.home / 'planner_handoff' / 'revisions' / f'{revision}.json'
            path.write_bytes(path.read_bytes() + b' ')
            return admit(host, task_id, replan, revision_before, result, revision, verified)

        monkeypatch.setattr(scheduler_actions, '_admit_planner_replan', tamper)
    [result] = scheduler_actions.run_replans(store, TASK)
    assert result['outcome'] == 'error', result
    assert {
        'failed_proof': 'TLC failed in fixture', 'unverified_graph': 'verification.tlc.passed',
        'stale_graph': 'task or graph changed', 'stale_task': 'task or graph changed',
        'busy_node': 'port is running', 'tampered': 'contract changed before admission',
    }[mode] in result['error']
    assert 'contract_artifact' not in result
    assert store.get_task(TASK)['revision'] == before['revision'] + (mode == 'stale_task')
    assert taskgraph.plan_get(store, TASK)['rev'] == 1 + (mode == 'stale_graph')
    assert run_pause.current(store, TASK) and not any(r['action'] == 'resume' for r in run_pause.records(store, TASK))
    assert scheduler_actions.run_replans(store, TASK) == [] and len(calls) == 1


def test_restart_after_admission_before_pause_note_cleanup(replanning, monkeypatch):
    store, request, calls = replanning
    request_id = request()
    cleanup = run_pause.clear_replan_note

    class ControllerInterrupted(BaseException):
        pass

    def interrupt(*_):
        raise ControllerInterrupted

    monkeypatch.setattr(run_pause, 'clear_replan_note', interrupt)
    with pytest.raises(ControllerInterrupted):
        scheduler_actions.run_replans(store, TASK)
    assert (store.home / 'PAUSE.md').is_file()

    monkeypatch.setattr(run_pause, 'clear_replan_note', cleanup)
    with Store(store.home) as restarted:
        assert taskgraph.plan_get(restarted, TASK)['rev'] == 2
        assert run_pause.current(restarted, TASK) is None
        [(_, result, _)] = scheduler_actions._records(restarted, TASK, scheduler_actions.REPLAN_DONE_KIND)
        assert result['request_id'] == request_id and result['outcome'] == 'revised'
        assert restarted.read_artifact(TASK, result['contract_artifact'])['complete']
        assert scheduler_actions.run_replans(restarted, TASK) == [] and len(calls) == 1
        assert not (restarted.home / 'PAUSE.md').exists()


def test_replan_rolls_back_admission_if_release_fails(replanning, monkeypatch):
    store, request, _ = replanning
    request()

    def interrupt(host, task_id, *_):
        assert taskgraph.plan_get(host, task_id)['rev'] == 2
        raise RuntimeError('fault before pause release')

    monkeypatch.setattr(scheduler_actions, '_release_replan_pause', interrupt)
    [result] = scheduler_actions.run_replans(store, TASK)
    assert result['outcome'] == 'error' and 'fault before pause release' in result['error']
    with Store(store.home) as restarted:
        assert taskgraph.plan_get(restarted, TASK)['rev'] == 1
        assert not restarted.get_task(TASK)['constraints'].get('contract_revision')
        assert not restarted._db.execute("SELECT 1 FROM artifacts WHERE artifact_id LIKE 'release-contract:%'").fetchone()
        assert run_pause.current(restarted, TASK)

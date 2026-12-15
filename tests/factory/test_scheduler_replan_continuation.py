"""Offline Scheduler authority and Planner admission with deterministic Planner replies."""
import asyncio
import copy
import hashlib
import json
from pathlib import Path

import pytest

from jiuwenswarm.factory import (
    ai_planner, contract, planner, requirements, run_pause, scheduler, scheduler_actions, scheduler_handoff, taskgraph,
    tla_check,
)
from jiuwenswarm.factory.api import dispatch
from jiuwenswarm.factory.controller import Controller
from jiuwenswarm.factory.store import Store

from test_node_contracts import write_contract
from test_operator_revise import v1, v2


TASK = 'scheduler-replan-fixture'


@pytest.fixture(scope='module')
def native_plan(tmp_path_factory):
    from test_e2e_factory_pipeline import MUSE_CONTRACT, MUSE_DECOUPLED_IR

    try:
        tla_check.tools()
    except tla_check.TlaUnavailable as exc:
        pytest.skip(str(exc))

    async def reply(*_):
        return {'text': json.dumps(MUSE_DECOUPLED_IR)}

    directory = tmp_path_factory.mktemp('native-replan')
    status = asyncio.run(ai_planner.synthesize(requirements.load(MUSE_CONTRACT), directory, invoke=reply))
    assert status['state'] == 'succeeded', status
    return directory / 'graph.json'


@pytest.mark.parametrize('held_sibling', [True, False], ids=['held-sibling', 'matching-with-history'])
def test_native_tlc_replan_binds_admitted_graph(native_plan, tmp_path, monkeypatch, held_sibling):
    from test_e2e_factory_pipeline import MUSE_DECOUPLED_IR

    home = tmp_path / 'factory'
    seeded = scheduler_handoff.ingest_graph_for_scheduler(native_plan, home)
    task_id = seeded['task_id']
    evidence = seeded['planner_handoff_receipt']
    replanned = copy.deepcopy(MUSE_DECOUPLED_IR)
    replanned['steps'].insert(2, dict(id='audit_alignment', kind='investigate', parts=['nvfp4-reader'],
                                     objective='Verify tensor alignment before reader integration.',
                                     depends_on=['inspect_engine']))
    replanned['steps'][3]['depends_on'] = ['audit_alignment']
    calls = []

    async def reply(*_):
        calls.append(True)
        return {'text': json.dumps(replanned)}

    monkeypatch.delenv('FACTORY_REPLANNER', raising=False)
    monkeypatch.setattr(ai_planner, 'REPLANNER_INVOKE', reply)
    with Store(home) as store:
        graph = taskgraph.plan_get(store, task_id)
        patch = {'add': [dict(node_id='manual_investigation', kind='inspect', title='Independent work',
                              depends_on=['inspect_engine'])]}
        if held_sibling:
            patch['update'] = [dict(node_id='integrate_reader', depends_on=['inspect_engine', 'manual_investigation'])]
        else:
            patch['update'] = [dict(node_id='inspect_engine', state='ready')]
        store.advance_decision(task_id, 0, dict(expected_graph_rev=graph['rev'], plan_patch=patch))
        taskgraph.operator_patch(store, task_id, 'hold' if held_sibling else 'retire',
                                 'manual_investigation', 'Independent investigation')
        previous = taskgraph.plan_get(store, task_id)
        task = store.get_task(task_id)
        turn = scheduler.issue_turn(store, task_id, 'inspect_engine', 1, deadline_s=600)
        monkeypatch.setenv('FACTORY_AGENT_ROLE', 'scheduler')
        monkeypatch.setenv('FACTORY_SCHEDULER_TURN', turn['token'])
        request = dispatch(store.scoped(task_id), task_id, 'scheduler.replan', {'inputs': dict(
            node_id='inspect_engine', reason='Split the tensor alignment work', evidence_ids=[evidence])})['result']
        assert request['admitted'], request
        assert scheduler.close_turn(store, task_id, turn['turn_id'], 0)['outcome'] == 'replan_requested'
        pause = run_pause.current(store, task_id)
        before = store.dump(task_id)

        if held_sibling:
            [result] = scheduler_actions.run_replans(store, task_id)
            assert result['outcome'] == 'error' and result['error_code'] == 'replan_graph_mismatch', result
            assert 'manual_investigation' in result['error'] and 'integrate_reader' in result['error']
        else:
            class Interrupted(BaseException):
                pass

            def interrupt(*_):
                raise Interrupted

            with monkeypatch.context() as context:
                context.setattr(run_pause, 'clear_replan_note', interrupt)
                with pytest.raises(Interrupted):
                    scheduler_actions.run_replans(store, task_id)

    [directory] = (home / 'planner_handoff' / 'replans').iterdir()
    proof = json.loads((directory / 'verification.json').read_bytes())
    assert proof['passed'] and proof['tla2tools_sha256']
    assert {run['run'] for run in proof['runs'] if run['passed'] and run['distinct_states']} == {'safety', 'delivery'}
    assert proof['execution_model']['preds']['integrate_reader'] == ['audit_alignment']
    assert 'manual_investigation' not in proof['execution_model']['preds']
    with Store(home) as restarted:
        assert scheduler_actions.run_replans(restarted, task_id) == []
        assert calls == [True]
        [(_, receipt, _)] = scheduler_actions._records(restarted, task_id, scheduler_actions.REPLAN_DONE_KIND)
        assert receipt['request_id'] == request['request_id']
        graph = taskgraph.plan_get(restarted, task_id)
        if held_sibling:
            unchanged = restarted.get_task(task_id)
            assert graph == previous and unchanged['revision'] == task['revision']
            assert unchanged['constraints'] == task['constraints']
            assert run_pause.current(restarted, task_id) == pause == run_pause.records(restarted, task_id)[-1]
            assert receipt['held_pause'] == pause['obs_id']
            assert 'contract_artifact' not in receipt
            after = restarted.dump(task_id)
            assert after['artifacts'] == before['artifacts'] and after['attempts'] == before['attempts']
            assert [row for row in after['observations'] if row['kind'] != scheduler_actions.REPLAN_DONE_KIND] == before['observations']
        else:
            assert receipt['outcome'] == 'revised' and graph['rev'] == previous['rev'] + 1
            by_id = {node['node_id']: node for node in graph['nodes']}
            assert by_id['manual_investigation']['state'] == 'cancelled'
            assert by_id['inspect_engine']['state'] == 'ready'
            assert by_id['integrate_reader']['depends_on'] == ['audit_alignment']
            assert run_pause.current(restarted, task_id) is None
            assert run_pause.records(restarted, task_id)[-1]['pause'] == pause['obs_id']
            pin = restarted.get_task(task_id)['constraints']['contract_sha256']
            assert restarted.read_artifact(task_id, receipt['contract_artifact'])['sha256'] == pin
            assert receipt['verified_graph_sha256'] == hashlib.sha256((directory / 'graph.json').read_bytes()).hexdigest()
            assert not (home / 'PAUSE.md').exists()

    if held_sibling:
        def forbid_turn(*_, **__):
            pytest.fail('The paused controller dispatched work')

        ctrl = Controller(home, facade=forbid_turn, scheduler=forbid_turn, grants=task['allowed_effects'])
        try:
            assert asyncio.run(ctrl.run(task_id))['outcome'] == 'paused'
            assert ctrl._load(task_id)['turns'] == 0 and calls == [True]
        finally:
            ctrl.store.close()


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
        nodes = v2()
        revised = dict(doc, extensions={'factory.node-contracts': nodes})
        plan = planner.contract_plan({}, revised, nodes)
        graph = ai_planner.graph_preview(directory.name, TASK, plan, nodes)
        graph.update(planner_run_id=directory.name,
                     verification=dict(static_checks={'passed': True}, tlc={'passed': True}),
                     execution_model=dict(tla_check.execution_model(nodes), proven=['fixture']))
        outputs = {'contract.json': revised, 'graph.json': graph, 'task.json': {}, 'plan.json': plan}
        for name, value in outputs.items():
            ai_planner._write(directory / name, value)
        ai_planner._write(directory / 'plan-record.json', dict(format='factory.plan-record/1', outcome='accepted',
                          outputs={name: hashlib.sha256((directory / name).read_bytes()).hexdigest()
                                   for name in outputs}))
        return {'state': 'succeeded'}

    monkeypatch.setattr(ai_planner, 'synthesize', synthesize)

    def request(plan_patch=None):
        turn = scheduler.issue_turn(store, TASK, 'integrate', 1, deadline_s=600)
        monkeypatch.setenv('FACTORY_AGENT_ROLE', 'scheduler')
        monkeypatch.setenv('FACTORY_SCHEDULER_TURN', turn['token'])
        inputs = dict(node_id='integrate', reason='Split the image build', evidence_ids=[ev['obs_id']])
        if plan_patch is None:
            result = dispatch(store.scoped(TASK), TASK, 'scheduler.replan', {'inputs': inputs})['result']
        else:
            result = scheduler_actions.request_replan(store.scoped(TASK), TASK, **inputs,
                                                      plan_patch=plan_patch, turn=turn['token'])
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


def test_bounded_replan_keeps_manual_graph_mutation(replanning):
    store, request, calls = replanning
    request(plan_patch={
        'add': [dict(node_id='manual_inspection', kind='inspect', title='Inspect independence', depends_on=['integrate'])],
        'update': [dict(node_id='port', depends_on=['integrate', 'manual_inspection'])],
    })
    [result] = scheduler_actions.run_replans(store, TASK)
    assert result['outcome'] == 'revised' and not calls
    nodes = {node['node_id']: node for node in taskgraph.plan_get(store, TASK)['nodes']}
    assert nodes['port']['depends_on'] == ['integrate', 'manual_inspection']
    assert run_pause.current(store, TASK) is None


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


@pytest.mark.parametrize('mode', [
    'failed_proof', 'unverified_graph', 'stale_graph', 'stale_task', 'busy_node', 'tampered_contract', 'tampered_graph',
    'work_shape', 'parallel_bound',
])
def test_replan_refusals_leave_run_held(replanning, mode, monkeypatch):
    store, request, calls = replanning
    before = store.get_task(TASK)
    if mode == 'work_shape':
        store.advance_decision(TASK, 0, dict(expected_graph_rev=1, plan_patch={'update': [
            dict(node_id='build', resources={'class': 'gpu'}),
        ]}))
    if mode == 'parallel_bound':
        constraints = dict(before['constraints'], parallel={'max_nodes': tla_check.MAX_PARALLEL + 1})
        with store._transaction():
            store._db.execute('UPDATE tasks SET constraints=? WHERE task_id=?', (json.dumps(constraints), TASK))
    graph_rev = taskgraph.plan_get(store, TASK)['rev']
    request()
    pause = run_pause.current(store, TASK)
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
    if mode in {'tampered_contract', 'tampered_graph'}:
        admit = scheduler_actions._admit_planner_replan

        def tamper(host, task_id, replan, revision_before, result, revision, verified):
            path = (verified.replan_dir / 'graph.json' if mode == 'tampered_graph' else
                    host.home / 'planner_handoff' / 'revisions' / f'{revision}.json')
            path.write_bytes(path.read_bytes() + b' ')
            return admit(host, task_id, replan, revision_before, result, revision, verified)

        monkeypatch.setattr(scheduler_actions, '_admit_planner_replan', tamper)
    [result] = scheduler_actions.run_replans(store, TASK)
    assert result['outcome'] == 'error', result
    assert {
        'failed_proof': 'TLC failed in fixture', 'unverified_graph': 'verification.tlc.passed',
        'stale_graph': 'task or graph changed', 'stale_task': 'task or graph changed',
        'busy_node': 'port is running', 'tampered_contract': 'contract changed before admission',
        'tampered_graph': 'sealed Planner graph changed before admission',
        'work_shape': 'build: admitted work differs in resources', 'parallel_bound': 'exceeds the TLC bound',
    }[mode] in result['error']
    assert 'contract_artifact' not in result
    assert store.get_task(TASK)['revision'] == before['revision'] + (mode == 'stale_task')
    assert taskgraph.plan_get(store, TASK)['rev'] == graph_rev + (mode == 'stale_graph')
    assert run_pause.current(store, TASK) and not any(r['action'] == 'resume' for r in run_pause.records(store, TASK))
    if mode in {'tampered_graph', 'work_shape', 'parallel_bound'}:
        assert result['error_code'] == 'replan_graph_mismatch' and run_pause.current(store, TASK) == pause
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

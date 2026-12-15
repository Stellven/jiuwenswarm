"""Scheduler error paths, using local check processes and scripted turns."""
import asyncio
import json
import sys

import pytest

from jiuwenswarm.factory import node_check, node_contract, node_finalize, scheduler, scheduler_actions
from jiuwenswarm.factory.controller import Controller
from jiuwenswarm.factory.scheduler_brief import ccs_root
from jiuwenswarm.factory.taskgraph import operator_patch, plan_get, seed_plan

from test_node_check_binding import ccs, checkout  # noqa: F401
from test_node_contracts import tiny_nodes, write_contract
from test_node_finalize import CC, good_final, planned  # noqa: F401
from test_node_kit_fixtures import RoleReviewer, contract_capsules  # noqa: F401
from test_scheduler_revise import fail, revised_final


@pytest.mark.parametrize(('selector', 'disposition'), [
    (f'cc:{CC}', 'retry'), ('node', 'retry'), ('node', 'missing_packet'), ('node', 'reopened'),
])
def test_interrupted_first_review_recovers_only_after_deadline_and_without_a_worker_lock(
        store, tmp_path, ccs, checkout, monkeypatch, selector, disposition):
    import fcntl
    from types import SimpleNamespace

    document = tiny_nodes()
    first = document['nodes'][0]
    first['stage'] = 'preliminary'
    first['ccs'][0]['checker']['tools'] = []
    task_id, node_id = 'lost-review', first['node_id']
    store.create_task(dict(task_id=task_id, objective='recover review', contract_id=write_contract(tmp_path, document)))
    seed_plan(store, store.get_task(task_id))
    final = scheduler.finalize(store, task_id, node_id, node_finalize.draft_final(first), 'bind the capsule')
    assert final['admitted'], final
    (checkout / 'a.c').write_text('int a = 1;\n')
    candidates = {'change': {'checkout': str(checkout)}}
    checks = node_check.NodeChecks(store, reviewer=RoleReviewer())
    if selector == 'node':
        assert checks.start(task_id, node_id, f'cc:{CC}', candidates=candidates,
                            step_claim='Update the source', background=False)['passed']

    class Interrupted(BaseException):
        pass

    def interrupted(*args, **kwargs):
        raise Interrupted

    monkeypatch.setattr(node_check, '_spawn', interrupted)
    with pytest.raises(Interrupted):
        checks.start(task_id, node_id, selector, candidates=candidates, background=True,
                     step_claim=None if selector == 'node' else 'Update the source')
    graph_node = next(n for n in plan_get(store, task_id)['nodes'] if n['node_id'] == node_id)
    reservation, = node_check.requests_for(store, task_id, graph_node, selector)
    check_id = f'{reservation["key"]}-{reservation["seq"]}'
    work = checks._root() / check_id
    assert (work / 'request.json').is_file()
    assert scheduler_actions.retry_check_errors(store, task_id) == (set(), set())
    assert scheduler_actions.pending_decisions(store, task_id) == {node_id}
    assert not node_check.checks_for(store, task_id, node_id, selector)
    if disposition == 'missing_packet':
        (work / 'request.json').unlink()  # reservation left by an older process without a packet
    elif disposition == 'reopened':
        operator_patch(store, task_id, 'reopen', node_id, 'replace the original dispatch')
        new_final = scheduler.finalize(store, task_id, node_id, node_finalize.draft_final(first), 'bind again')
        assert new_final['admitted'], new_final

    created = store.read(task_id, reservation['obs_id'])['created']
    clock = scheduler_actions.time
    monkeypatch.setattr(scheduler_actions, 'time', SimpleNamespace(time=lambda: created + 3000))
    with (checks._root() / (check_id + '.decision.lock')).open('a') as worker:
        fcntl.flock(worker, fcntl.LOCK_EX)
        assert scheduler_actions.retry_check_errors(store, task_id) == (set(), set())
    launched = []
    monkeypatch.setattr(node_check, '_spawn', lambda argv, **kwargs: launched.append(argv[-1]))
    if disposition == 'reopened':
        assert scheduler_actions.pending_decisions(store, task_id) == set()
        assert scheduler_actions.retry_check_errors(store, task_id) == (set(), set())
        assert not node_check.checks_for(store, task_id, node_id, selector)
        assert not launched
        return
    assert scheduler_actions.retry_check_errors(store, task_id) == ({node_id}, set())
    error, = node_check.checks_for(store, task_id, node_id, selector)
    assert error['outcome'] == 'error' and not error['passed'] and not error.get('agent_reply')
    assert error['request_seq'] == reservation['seq']
    if disposition == 'missing_packet':
        from jiuwenswarm.factory.run_pause import current
        assert error['retry_packet_missing']
        assert not launched
        assert 'reserved packet is unavailable' in current(store, task_id)['reason']
        return
    original, retry = node_check.requests_for(store, task_id, graph_node, selector)
    assert original == reservation
    assert retry['seq'] == original['seq'] + 1
    assert {r['key'] for r in (original, retry)} == {error['key']}
    assert {r['generation']['final'] for r in (original, retry)} == {final['digest']}
    assert retry['packet_sha256'] == original['packet_sha256']
    assert len(launched) == 1
    monkeypatch.setattr(scheduler_actions, 'time', clock)
    assert scheduler_actions.retry_check_errors(store, task_id) == ({node_id}, set())
    retry_packet = json.loads((checks._root() / f'{retry["key"]}-{retry["seq"]}' / 'request.json').read_text())
    assert checks._decide(retry_packet)['passed']
    assert scheduler_actions.retry_check_errors(store, task_id) == (set(), set())
    assert len(launched) == 1


@pytest.mark.parametrize('parallel', [1, 2])
@pytest.mark.parametrize('verdict', ['error', 'pass', 'fail'])
def test_check_errors_retry_the_original_check(store, tmp_path, ccs, checkout, monkeypatch, parallel, verdict):
    document = tiny_nodes()
    first = document['nodes'][0]
    first['stage'] = 'preliminary'
    first['ccs'][0]['checker']['tools'] = []
    task_id, node_id = 'retry', first['node_id']
    store.create_task(dict(task_id=task_id, objective='test check retry', contract_id=write_contract(tmp_path, document),
                           budget=dict(max_turns=4, wall_clock_s=600), constraints={'parallel': {'max_nodes': parallel}}))
    seed_plan(store, store.get_task(task_id))
    operator_patch(store, task_id, 'hold', 'build', 'Test stops at source verification')
    final = node_finalize.draft_final(first)
    digest = scheduler.finalize(store, task_id, node_id, final, 'bind the capsule')['digest']
    (checkout / 'a.c').write_text('int a = 1;\n')
    candidates = {'change': {'checkout': str(checkout)}}
    signed = node_check.NodeChecks(store, reviewer=RoleReviewer()).start(
        task_id, node_id, f'cc:{CC}', candidates=candidates, step_claim='Update the source', background=False)
    assert signed['passed'], signed
    script = tmp_path / 'review.py'
    script.write_text('import sys\nprint("fixture reviewer offline", file=sys.stderr)\nsys.exit(1)\n')
    monkeypatch.setenv('FACTORY_REVIEW_CMD', f'{sys.executable} {script}')
    error = node_check.NodeChecks(store).start(task_id, node_id, 'node', candidates=candidates, background=False)
    assert error['outcome'] == 'error'
    if verdict != 'error':
        outputs = [dict(output='change', status=verdict, evidence='The fixture diff')]
        reply = json.dumps(dict(verdict=verdict, outputs=outputs, issues=[]))
        script.write_text(f'print({reply!r})\n')
    monkeypatch.setattr('jiuwenswarm.factory.controller.configure_agent', lambda *a: None)

    async def worker(request):
        pytest.fail('A recovered passing verdict closes without dispatching a worker')
        yield  # keeps the fixture a stream

    def runner(home, task_id, key, mode='finalize', **kwargs):
        from jiuwenswarm.factory.run_pause import pause
        from jiuwenswarm.factory.store import Store
        with Store(home) as host:
            pause(host, task_id, f'called scheduler in {mode} mode')

    controller = Controller(store=store, facade=worker, scheduler=runner)
    status = asyncio.run(controller.run(task_id))
    records = [c for c in node_check.checks_for(store, task_id, node_id, 'node') if c['state'] == 'finished']
    assert [c['outcome'] for c in records] == (['error'] * 3 if verdict == 'error' else ['error', verdict])
    assert {c['generation']['final'] for c in records} == {digest}
    assert all(c['subjects']['change']['inputs'] == candidates['change'] for c in records)
    assert len({c['key'] for c in records}) == 1
    assert [c['request_seq'] for c in records] == list(range(1, len(records) + 1))
    turns = scheduler.turn_outcomes(store, task_id)
    assert len(turns) == (1 if verdict == 'fail' else 0)
    assert scheduler_actions.attempts_used(store, task_id, node_id) == 1
    assert status['outcome'] == 'paused'
    if verdict == 'fail':
        assert 'called scheduler in revise mode' in status['stop_reason']
    elif verdict == 'pass':
        graph = plan_get(store, task_id)
        assert graph['history'][-1]['patch'] == {'complete': [
            dict(node_id=node_id, evidence_ids=[signed['obs_id'], records[-1]['obs_id']])]}
        assert 'Test stops at source verification' in status['stop_reason']
        assert status['budget_used']['turns'] == 0
    else:
        assert node_id in status['stop_reason'] and 'fixture reviewer offline' in status['stop_reason']
        assert status['budget_used']['turns'] == 0


def test_retried_verifier_uses_the_same_evidence_and_inputs(store, tmp_path, ccs, monkeypatch):
    document = tiny_nodes()
    first = document['nodes'][0]
    first['outputs'][0]['kind'] = 'evidence'
    pack_cc = 'test.pack_thing'
    first.update(stage='preliminary', ccs=[dict(cc=pack_cc, outputs=['change'], checker=dict(tools=[
        dict(tool=f'{pack_cc}.verify', outputs=['change'], stage='native CC execution')]))])
    store.create_task(dict(task_id='ev', objective='verify evidence', contract_id=write_contract(tmp_path, document),
                           budget=dict(max_turns=4, wall_clock_s=300)))
    seed_plan(store, store.get_task('ev'))
    final = node_finalize.draft_final(first)
    assert scheduler.finalize(store, 'ev', 'integrate', final, 'bind evidence reader')['admitted']
    pack = tmp_path / 'pack'
    pack.write_bytes(b'candidate pack')
    inputs = {'pack': str(pack)}
    record = store.append_observation('ev', dict(kind='measurement', values=dict(inputs, node_id='integrate')))
    script = tmp_path / 'check.py'
    script.write_text(
        'import json, sys\n'
        'packet = json.loads(sys.stdin.read().splitlines()[-1])\n'
        'row = dict(rule=packet["rules"], status="pass", evidence="The fixture pack")\n'
        'print(json.dumps(dict(verdict="pass", rules=[row], findings=[])))\n')
    monkeypatch.setenv('FACTORY_REVIEW_CMD', f'{sys.executable} {script}')
    checks = node_check.NodeChecks(store, ccs_roots=[ccs, ccs_root()])

    def unavailable(*args):
        raise OSError('fixture verifier unavailable')

    monkeypatch.setattr(checks, '_call_verifier', unavailable)
    refs = {'evidence_ids': [record['obs_id']]}
    selector = f'cc:{pack_cc}'
    candidates = {'change': dict(refs=refs, verifier_inputs=inputs)}
    result = checks.start('ev', 'integrate', selector, candidates=candidates, step_claim='Capture the pack',
                          background=False)
    assert result['outcome'] == 'error'
    monkeypatch.setattr('jiuwenswarm.factory.controller.configure_agent', lambda *a: None)

    async def worker(request):
        controller.pause('ev', 'worker received evidence')
        yield {'event': 'chat.final'}

    controller = Controller(store=store, facade=worker, scheduler=lambda *args: 0)
    assert 'worker received evidence' in asyncio.run(controller.run('ev'))['stop_reason']
    records = [c for c in node_check.checks_for(store, 'ev', 'integrate', selector) if c['state'] == 'finished']
    assert [c['outcome'] for c in records] == ['error', 'pass']
    assert records[0]['key'] == records[1]['key']
    assert all(c['subjects']['change']['inputs'] == candidates['change'] for c in records)
    first_measure, second_measure = [c['measurements'][0] for c in records]
    assert first_measure['file_digests'] == second_measure['file_digests'] == {str(pack): node_check._sha(pack.read_bytes())}
    assert second_measure['verifier']['cc'] == pack_cc
    assert first_measure['entry']['stage'] == second_measure['verifier']['stage_reached'] == 'native CC execution'
    assert not scheduler.turn_outcomes(store, 'ev')


@pytest.mark.parametrize(('missing_contract', 'broken_plan'), [(True, True), (True, False), (False, True)])
def test_broken_tasks_cannot_dispatch_unnamed_work(store, tmp_path, missing_contract, broken_plan):
    task = dict(task_id='broken', objective='o')
    if missing_contract:
        task['contract_id'] = str(tmp_path / 'absent.json')
    store.create_task(task)
    if broken_plan:
        store.append_observation('broken', dict(kind='taskgraph_patch', values={'corrupt': True}))
    with pytest.raises((ValueError, KeyError), match='broken|rev'):
        with scheduler.admitted(store, 'broken', 'builder.submit', {}):
            pytest.fail('dispatched uncontracted work')


def test_a_dangling_final_pin_stops_scheduling(planned):
    pin = scheduler.finalize(planned, 'pf', 'integrate', good_final(), 'first')['digest']
    planned._db.execute('DROP TRIGGER observations_delete')  # simulate damage to the persisted store
    planned._db.execute('DELETE FROM observations WHERE task_id=? AND kind=?', ('pf', scheduler.FINAL_KIND))
    work = scheduler.next_work(planned, 'pf')
    assert not work['runnable'] and not work['to_finalize']
    assert pin in work['waiting']['integrate']
    with pytest.raises(ValueError, match=f'Node integrate.*pin {pin}'):
        with scheduler.admitted(planned, 'pf', 'builder.submit', {'node_id': 'integrate', 'idem_key': 'k'}):
            pytest.fail('dispatched work with a dangling final pin')
    with pytest.raises(ValueError, match='Node integrate.*no current admitted final'):
        with scheduler.admitted(planned, 'pf', 'node_verifier.start', {'node_id': 'integrate'}):
            pytest.fail('started review with a dangling final pin')


def test_stale_final_pin_cannot_be_revised_using_an_earlier_failure(planned):
    pin = scheduler.finalize(planned, 'pf', 'integrate', good_final(), 'first')['digest']
    check = fail(planned, 'pf')
    assert scheduler_actions.failures(planned, 'pf')[0]['check_id'] == check
    record, = scheduler.recorded_finals(planned, 'pf')
    record['generation'] = 'stale-generation'
    planned._db.execute('DROP TRIGGER observations_update')  # simulate damage to the persisted store
    planned._db.execute('UPDATE observations SET "values"=? WHERE task_id=? AND kind=?',
                        (json.dumps(record), 'pf', scheduler.FINAL_KIND))
    with pytest.raises(scheduler.ContractUnavailable, match=f'Node integrate.*pin {pin}'):
        scheduler_actions.failures(planned, 'pf')
    with pytest.raises(scheduler.ContractUnavailable, match=f'Node integrate.*pin {pin}'):
        scheduler_actions.revise_final(planned, 'pf', 'integrate', revised_final(), 'do not reuse stale final')
    assert not scheduler_actions.revisions(planned, 'pf', 'integrate')


@pytest.mark.parametrize('mode', ['finalize', 'revise'])
@pytest.mark.parametrize('parallel', [1, 2])
def test_runner_crash_is_in_the_turn_and_next_brief(planned, mode, parallel, monkeypatch):
    planned._db.execute('UPDATE tasks SET budget=?, constraints=? WHERE task_id=?',
                        (json.dumps(dict(max_turns=4, wall_clock_s=600)),
                         json.dumps(dict(parallel=dict(max_nodes=parallel))), 'pf'))
    if mode == 'revise':
        scheduler.finalize(planned, 'pf', 'integrate', good_final(), 'first')
        fail(planned, 'pf')
    seen = []

    def runner(home, task_id, key, attempt, **kw):
        from jiuwenswarm.factory.store import Store
        with Store(home) as host:
            if attempt > 1:
                seen.append(scheduler.finalize_brief(host, task_id, key))
                from jiuwenswarm.factory.run_pause import pause
                pause(host, task_id, 'captured next brief')
        raise OSError('scheduler pipe closed')

    monkeypatch.setattr('jiuwenswarm.factory.controller.configure_agent', lambda *a: None)
    controller = Controller(store=planned, facade=object(), scheduler=runner)
    assert asyncio.run(controller.run('pf'))['outcome'] == 'paused'
    ended = scheduler.turn_outcomes(planned, 'pf')[0]
    assert ended['outcome'] == 'transport_error'
    assert 'OSError: scheduler pipe closed' in json.dumps(ended)
    assert 'OSError: scheduler pipe closed' in json.dumps(seen[0])


@pytest.mark.parametrize('budget', [None, [], {'max_turns': 2}, {'wall_clock_s': 20},
                                    {'max_turns': True, 'wall_clock_s': 60}])
def test_malformed_turn_budgets_raise(store, budget):
    c = Controller(store=store)
    assert c._turn_budget({}, {}) is None
    assert c._turn_budget(store.get_task('t'), {}) is None  # store represents absence with {}
    with pytest.raises((ValueError, KeyError, TypeError)):
        c._turn_budget({'budget': budget}, {'turns': 0})


@pytest.mark.parametrize(('mode', 'validator'), [
    ('finalize', 'document'), ('revise', 'document'),
    ('finalize', 'comparison'), ('revise', 'comparison'), ('revise', 'prior-final comparison'),
])
def test_validator_crash_closes_the_turn_as_host_error(planned, monkeypatch, validator, mode):
    check = None
    if mode == 'revise':
        scheduler.finalize(planned, 'pf', 'integrate', good_final(), 'first')
        check = fail(planned, 'pf')
    turn = scheduler.issue_turn(planned, 'pf', 'integrate', 1, deadline_s=600, mode=mode, check_id=check)
    original = node_contract.problems
    compare = node_finalize._compare

    def crash(*args, **kwargs):
        raise RuntimeError('validator crashed')

    def document_check(doc, *args, **kwargs):
        if doc['nodes'][0].get('stage') == 'final':
            return crash()
        return original(doc, *args, **kwargs)

    def compare_prior_final(base, *args, **kwargs):
        if 'slots' not in base:  # the prior final has already filled the preliminary slots
            return crash()
        return compare(base, *args, **kwargs)

    action, final = (scheduler.finalize, good_final()) if mode == 'finalize' else (
        scheduler_actions.revise_final, revised_final())
    with monkeypatch.context() as patch:
        if validator == 'document':
            patch.setattr(node_contract, 'problems', document_check)
        elif validator == 'prior-final comparison':
            patch.setattr(node_finalize, '_compare', compare_prior_final)
        else:
            patch.setattr(node_finalize, '_compare', crash)
        result = action(planned, 'pf', 'integrate', final, 'changed', turn=turn['token'])
    assert not action(planned, 'pf', 'integrate', final, 'try again', turn=turn['token'])['admitted']
    ended = scheduler.close_turn(planned, 'pf', turn['turn_id'], 0)
    assert result['outcome'] == ended['outcome'] == 'host_error'
    assert not result['admitted'] and 'RuntimeError: validator crashed' in json.dumps(ended)
    from jiuwenswarm.factory.run_pause import current
    assert 'RuntimeError: validator crashed' in current(planned, 'pf')['reason']

"""Host retry recovery for a node verifier bound to changing capsule sign-offs."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from threading import Barrier
from time import time

import pytest

from jiuwenswarm.factory import contract, contract_v2, node_check, run_pause, run_record, scheduler, taskgraph
from jiuwenswarm.factory import scheduler_actions as actions
from jiuwenswarm.factory.controller import Controller
from jiuwenswarm.factory.store import Store

from test_node_check import git
from test_node_contracts import write_contract
from test_node_finalize import CC, good_final, preliminary_nodes
from test_node_kit_fixtures import RoleReviewer, contract_capsules
from test_scheduler_revise import node

pytestmark = pytest.mark.usefixtures('contract_capsules')

TASK = 'rv'
NODE = 'integrate'
CAPSULE = f'cc:{CC}'


class Inconclusive(RoleReviewer):
    def __call__(self, prompt, *, role, workspace):
        if role == 'node_verifier':
            return json.dumps(dict(verdict='cant_tell', outputs=[
                dict(output='change', status='cant_tell', evidence='No conclusion')],
                issues=[]))
        return super().__call__(prompt, role=role, workspace=workspace)


def prepare(store, tmp_path, cap=1):
    store.create_task(dict(task_id=TASK, objective='inspect', contract_id=write_contract(tmp_path, preliminary_nodes()),
                           budget={'max_turns': 3, 'wall_clock_s': 180}, constraints={'parallel': {'max_nodes': cap}}))
    taskgraph.seed_plan(store, store.get_task(TASK))
    store.advance_decision(TASK, 0, {'hypothesis': 'inspect'})
    assert scheduler.finalize(store, TASK, NODE, good_final(), 'first final')['admitted']
    for sibling in ('build', 'deliver'):
        taskgraph.operator_patch(store, TASK, 'hold', sibling, 'scope to verifier')
    checkout = tmp_path / 'checkout'
    checkout.mkdir()
    git(checkout, 'init', '-q')
    git(checkout, 'commit', '--allow-empty', '-qm', 'base')
    (checkout / 'change.c').write_text('int gate_off(void) { return 1; }\n')
    return checkout, {'change': {'checkout': str(checkout)}}


def signoff(checks, candidates, *, claim='checked candidate'):
    result = checks.start(TASK, NODE, CAPSULE, candidates=candidates, step_claim=claim, background=False)
    assert result['passed'], result
    return result


def request(checks, candidates, *, background=False):
    return checks.start(TASK, NODE, 'node', candidates=candidates, background=background)


def history(store):
    return node_check.requests_for(store, TASK, node(store), 'node')


def close(store, *results):
    graph = taskgraph.plan_get(store, TASK)
    return taskgraph.plan_patch(store, TASK, {'update': [dict(node_id=NODE, state='done',
                                evidence_ids=[row['obs_id'] for row in results])]},
                                graph['rev'], store.get_task(TASK)['current_decision_rev'])


def concurrent_ticks(store):
    barrier = Barrier(2)

    def tick():
        with Store(store.home) as host:
            barrier.wait(timeout=10)
            actions.retry_check_errors(host, TASK)

    with ThreadPoolExecutor(2) as workers:
        list(workers.map(lambda _: tick(), range(2)))


@pytest.mark.parametrize('cap', [1, 2], ids=['serial', 'parallel'])
def test_controller_dispatches_fresh_verifier_after_signoff_replaced(store, tmp_path, monkeypatch, cap):
    checkout, candidates = prepare(store, tmp_path, cap)
    inconclusive = node_check.NodeChecks(store, reviewer=Inconclusive())
    signoff(inconclusive, candidates)
    error = request(inconclusive, candidates)
    assert error['outcome'] == 'error' and 'cant_tell' in error['reason'] and error.get('error_kind') == 'missing_input'
    (checkout / 'change.c').write_text('int gate_off(void) { return 2; }\n')
    checks = node_check.NodeChecks(store, reviewer=RoleReviewer())
    current = signoff(checks, candidates)
    with pytest.raises(ValueError, match='current passing node verdict'):
        close(store, current, error)

    def unexpected_retry(*args, **kwargs):
        pytest.fail('controller tried to spawn the stale verifier')

    monkeypatch.setattr(node_check, '_spawn', unexpected_retry)

    async def actor(request_event):
        assert json.loads(request_event.params['query'])['node_id'] == NODE
        assert len(history(store)) == 1
        fresh = request(checks, candidates)
        assert fresh['passed'] and fresh['signoffs'] == {CC: current['obs_id']}
        close(store, current, fresh)
        yield {'event': 'chat.final'}

    controller = Controller(store=store, scheduler=lambda *args: pytest.fail('unexpected scheduler turn'), facade=actor)
    asyncio.run(controller.run(TASK))
    assert node(store)['state'] == 'done'
    assert not run_pause.current(store, TASK)
    assert [row['seq'] for row in history(store)] == [1, 2]


class TransientNodeError(RoleReviewer):
    def __call__(self, prompt, *, role='node_verifier', workspace=None):
        if role == 'node_verifier':
            raise node_check.TransientTransportError('temporary transport reset')
        return super().__call__(prompt, role=role, workspace=workspace)


def test_restarted_host_skips_inflight_retry_after_signoff_changes(store, tmp_path, monkeypatch):
    _, candidates = prepare(store, tmp_path)
    checks = node_check.NodeChecks(store, reviewer=TransientNodeError())
    first = signoff(checks, candidates)
    error = request(checks, candidates)
    assert error['outcome'] == 'error'
    spawns = []
    monkeypatch.setattr(node_check, '_spawn', lambda argv, **kwargs: spawns.append(Path(argv[-1])))

    concurrent_ticks(store)
    [work] = spawns
    [initial, retry] = history(store)
    assert initial['key'] == retry['key']
    assert retry['signoffs'] == {CC: first['obs_id']}
    assert actions.pending_decisions(store, TASK) == {NODE}

    # Same candidate bytes, different passing judgment. Expire the in-flight reservation
    # to exercise restart reconciliation before its old worker eventually reports.
    current = signoff(checks, candidates, claim='checked again with new evidence')
    assert current['obs_id'] != first['obs_id']
    with monkeypatch.context() as elapsed:
        now = time()
        elapsed.setattr(actions.time, 'time', lambda: now + 3600)
        with Store(store.home) as restarted:
            assert actions.retry_check_errors(restarted, TASK) == (set(), set())
    with Store(store.home) as restarted:
        assert actions.retry_check_errors(restarted, TASK) == (set(), set())
        assert actions.pending_decisions(restarted, TASK) == set()
        passing = node_check.NodeChecks(restarted, reviewer=RoleReviewer())
        assert passing.status(TASK, NODE)['running'] == {}
        fresh = request(passing, candidates)
        assert fresh['passed'] and fresh['request_seq'] == 3
        late = passing._decide(json.loads((work / 'request.json').read_text()))
        assert late['outcome'] == 'superseded' and not late['passed']
        assert actions.latest_failure(restarted, TASK, node(restarted)) is None
        with pytest.raises(ValueError, match='cite .* to close this node'):
            close(restarted, current, late)
        close(restarted, current, fresh)
        task = restarted.get_task(TASK)
        doc = contract.load_for_task(task, task['contract_id'])
        run_record.retain_contract(restarted, task, doc, contract_v2.file_sha256(doc.path))
        export = run_record.run_record(restarted, TASK)
        record = next(n for n in export['nodes'] if n['node_id'] == NODE)
        assert {v['obs_id']: v['verdict'] for v in record['node_verdicts']}[late['obs_id']] == 'superseded'
    assert len(spawns) == 1 and not run_pause.current(store, TASK)


def test_superseded_passing_verdict_cannot_close_node(store, tmp_path):
    _, candidates = prepare(store, tmp_path)
    checks = node_check.NodeChecks(store, reviewer=RoleReviewer())
    signoff(checks, candidates)
    old = request(checks, candidates)
    assert old['passed'] and request(checks, candidates)['cached']
    current = signoff(checks, candidates, claim='new judgment for the same candidate')
    with pytest.raises(ValueError, match='current passing node verdict'):
        close(store, current, old)
    fresh = request(checks, candidates)
    assert fresh['passed'] and fresh['signoffs'] == {CC: current['obs_id']}
    close(store, current, fresh)


@pytest.mark.parametrize('infra', ['missing', 'recovers', 'interrupted'])
def test_same_evidence_retries_remain_bounded(store, tmp_path, monkeypatch, infra):
    _, candidates = prepare(store, tmp_path)
    checks = node_check.NodeChecks(store, reviewer=TransientNodeError())
    part = signoff(checks, candidates)
    assert request(checks, candidates)['outcome'] == 'error'
    work = []
    monkeypatch.setattr(node_check, '_spawn', lambda argv, **kwargs: work.append(Path(argv[-1])))
    monkeypatch.setattr(node_check, 'default_reviewer', lambda: None if infra == 'missing' else RoleReviewer())
    assert actions.retry_check_errors(store, TASK) == ({NODE}, set())
    if infra == 'interrupted':
        with monkeypatch.context() as elapsed:
            now = time()
            elapsed.setattr(actions.time, 'time', lambda: now + 3600)
            concurrent_ticks(store)
        assert len(work) == 2
        with Store(store.home) as restarted:
            lost = node_check.NodeChecks(restarted)._decide(json.loads((work[0] / 'request.json').read_text()))
        assert lost['outcome'] == 'error' and 'before its deadline' in lost['reason']
    with Store(store.home) as restarted:
        result = node_check.NodeChecks(restarted)._decide(json.loads((work[-1] / 'request.json').read_text()))
    assert result['passed'] == (infra != 'missing')
    if infra == 'missing':
        assert 'No reviewer configured' in result['reason']
        assert result.get('error_kind') == 'stable_defect'
    reservations = history(store)
    assert len({r['key'] for r in reservations}) == 1
    assert all(r['signoffs'] == {CC: part['obs_id']} for r in reservations)
    if infra != 'missing':
        assert actions.retry_check_errors(store, TASK) == (set(), set())
        close(store, part, result)
    else:
        actions.retry_check_errors(store, TASK)
        assert len(reservations) == len(history(store)) == 2  # SC-04: missing reviewer is stable_defect, halts without extra retry
        assert 'still errored after 2 retries' in run_pause.current(store, TASK)['reason']


def test_transport_repair_preserves_check_evidence_and_restarts_the_fresh_retry_budget(store, tmp_path, monkeypatch):
    _, candidates = prepare(store, tmp_path)
    reviewer = TransientNodeError()
    checks = node_check.NodeChecks(store, reviewer=reviewer)
    passing = signoff(checks, candidates)
    failures = [request(checks, candidates)]
    workers = []
    monkeypatch.setattr(node_check, '_spawn', lambda argv, **kwargs: workers.append(Path(argv[-1])))
    monkeypatch.setattr(node_check, 'default_reviewer', lambda: reviewer)
    for _ in range(actions.ERROR_RETRIES):
        actions.retry_check_errors(store, TASK)
        with Store(store.home) as worker:
            failures.append(node_check.NodeChecks(worker)._decide(json.loads((workers[-1] / 'request.json').read_text())))
    assert all(row['error_kind'] == 'transient_transport' for row in failures)
    actions.retry_check_errors(store, TASK)
    first = run_pause.current(store, TASK)
    receipt_id = 'recovery-' + 'a' * 64
    previous_release = run_pause.resume(store, TASK, f'Cockpit recovery {receipt_id}', expected=first)

    actions.retry_check_errors(store, TASK)
    fresh_pause = run_pause.current(store, TASK)
    assert fresh_pause['obs_id'] != first['obs_id'] and fresh_pause['reason'] == first['reason']
    assert len(history(store)) == 3

    def repair_for(check):
        return run_pause.TransportRepair(receipt_id, first['obs_id'], previous_release['obs_id'], check['obs_id'])

    with pytest.raises(ValueError, match='exact exhausted transient'):
        run_pause.resume(store, TASK, expected=fresh_pause, verify=lambda: None, repair=repair_for(failures[0]))
    with pytest.raises(ValueError, match='exact authorized operator'):
        run_pause.resume(store, TASK, expected=fresh_pause, repair=repair_for(failures[-1]))
    assert run_pause.current(store, TASK) == fresh_pause

    repair = repair_for(failures[-1])
    release = run_pause.resume(store, TASK, expected=fresh_pause, verify=lambda: None, repair=repair)
    assert release['transport_repair']['check_id'] == failures[-1]['obs_id']
    assert release['pause'] == fresh_pause['obs_id']
    with pytest.raises(ValueError, match='pause changed'):
        run_pause.resume(store, TASK, expected=fresh_pause, verify=lambda: None, repair=repair)

    with Store(store.home) as restarted:
        assert actions.retry_check_errors(restarted, TASK) == (set(), set())
        assert not run_pause.current(restarted, TASK) and len(workers) == actions.ERROR_RETRIES
        assert node_check.NodeChecks(restarted).status(TASK, NODE)['done_blocked_by']
        with pytest.raises(ValueError, match='cannot be done.*temporary transport reset'):
            close(restarted, passing, failures[-1])

        fresh = request(node_check.NodeChecks(restarted, reviewer=reviewer), candidates)
        assert fresh['key'] == failures[-1]['key'] and fresh['obs_id'] != failures[-1]['obs_id']
        actions.retry_check_errors(restarted, TASK)
        assert not run_pause.current(restarted, TASK) and len(workers) == actions.ERROR_RETRIES + 1
        assert [row['seq'] for row in history(restarted)] == [1, 2, 3, 4, 5]
        reviewed = node_check.NodeChecks(restarted, reviewer=RoleReviewer())._decide(
            json.loads((workers[-1] / 'request.json').read_text()))
        assert reviewed['passed'] and reviewed['request_seq'] == 5
        close(restarted, passing, reviewed)
        assert node(restarted)['state'] == 'done'

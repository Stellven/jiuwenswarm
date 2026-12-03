"""Parallel task-graph execution (parallel.py, parallel_run.py): several ready nodes in flight at once.

Scripted in-process worker streams and fake scheduler runners only; no model calls, no GPU.
"""
import asyncio
import json
import os
from pathlib import Path
import subprocess
from threading import Event

import pytest

from jiuwenswarm.factory import parallel, run_pause, scheduler, scheduler_actions
from jiuwenswarm.factory.api import dispatch
from jiuwenswarm.factory.controller import Controller
from jiuwenswarm.factory.node_check import NodeChecks
from jiuwenswarm.factory.node_finalize import draft_final
from jiuwenswarm.factory.store import ScopeDenied, StaleRevision, Store
from jiuwenswarm.factory.taskgraph import _apply_patch, _node, plan_get
from test_node_kit_fixtures import RoleReviewer, judge_candidate

CC = 'factory.evidence'

ENV = ('FACTORY_HOME', 'FACTORY_TASK_ID', 'FACTORY_WORKSPACE', 'DOCKER_CMD_PREFIX', 'PYTHONPATH', 'PATH', 'CCV2_PYTHON',
       'FACTORY_PYTHON', 'JIUWENSWARM_DATA_DIR', 'JIUWENSWARM_AGENT_SDK', 'JIUWENSWARM_CODEX_AGENT',
       'JIUWENSWARM_CODEX_AGENT_MCP', 'JIUWENSWARM_CODEX_AGENT_CWD', 'JIUWENSWARM_SKIP_DOTENV', 'FACTORY_NODE_ID',
       'FACTORY_TURN')


@pytest.fixture
def home(tmp_path, monkeypatch):
    for key in ENV:
        monkeypatch.setenv(key, os.environ.get(key, ''))
    monkeypatch.delenv('FACTORY_NODE_ID')
    return tmp_path / 'factory'


def make(controller, nodes, parallel_cfg, max_turns=20, source=None, *, output='evidence', scheduler_cfg=None):
    controller.store.create_task(dict(task_id='p', objective='parallel graph',
                                      constraints={'parallel': parallel_cfg, 'scheduler': scheduler_cfg or {}},
                                      budget={'max_turns': max_turns, 'wall_clock_s': 600}, allowed_effects=[],
                                      **({'source': source} if source else {})))
    host = controller.store
    with host._transaction():
        check = dict(outputs=[dict(name='result', kind=output, criteria=['The node produced its result.'])],
                     ccs=[], verifier=dict(review=True))
        _apply_patch(host, 'p', {'add': [_node(dict(node_id=k, kind='integrate', title=k, depends_on=d, check=check), 0)
                                         for k, d in nodes]}, 0, 0, seed=True, planner='test')
    controller.scheduler = finalize_runner


def graph_node(store, task_id, node_id):
    return next(n for n in plan_get(store, task_id)['nodes'] if n['node_id'] == node_id)


def admit_final(store, task_id, node_id, turn=None):
    node = graph_node(store, task_id, node_id)
    final = draft_final(scheduler.preliminary_for(store.get_task(task_id), node, None))
    final['ccs'] = [dict(cc=CC, outputs=['result'], checker=dict(tools=[]))]
    result = scheduler.finalize(store, task_id, node_id, final, 'Bind the fixture evidence capsule', turn=turn)
    assert result['admitted'], result


def finalize_runner(home, task_id, node_id, turn):
    with Store(home) as store:
        admit_final(store, task_id, node_id, turn)
    return 0


def run(controller):
    return asyncio.run(asyncio.wait_for(controller.run('p'), timeout=30))


def events(controller):
    path = controller.home / 'sessions' / 'p.parallel.jsonl'
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def bound(node, call):
    """Run one capability call as the worker bound to ``node`` (in process: the env is set around the call)."""
    saved = os.environ.get('FACTORY_NODE_ID')
    os.environ['FACTORY_NODE_ID'] = node
    try:
        return call()
    finally:
        if saved is None:
            os.environ.pop('FACTORY_NODE_ID', None)
        else:
            os.environ['FACTORY_NODE_ID'] = saved


def publish(controller, node, expected_rev, graph_rev, action='inspect', state='done', evidence=()):
    record = dict(hypothesis=f'{node} work', action={'type': action}, evidence_ids=list(evidence))
    if node:
        change = dict(node_id=node, state=state)
        if state == 'done':
            obs = controller.store.append_observation('p', dict(kind='measurement', values={'node_id': node}))
            checks = NodeChecks(controller.store, reviewer=RoleReviewer())
            change['evidence_ids'], _ = judge_candidate(
                checks, 'p', node, {'result': {'refs': {'evidence_ids': [obs['obs_id']]}}})
        record.update(plan_patch={'update': [change]}, expected_graph_rev=graph_rev)
    return dispatch(controller.store.scoped('p'), 'p', 'evidence.publish',
                    {'inputs': dict(type='decision', expected_rev=expected_rev, record=record)})


def finishing_facade(controller, delay=0.2, log=None):
    """Each node turn reads the revisions, works ``delay`` seconds, then marks its node done on what it read (so the
    second of two overlapping nodes is stale and is rebased by the host). The task turn ends the run."""
    async def facade(request):
        query = json.loads(request.params['query'])
        node = query.get('node_id')
        if log is not None:
            log.append((node, request.session_id))
        rev, graph_rev = query['decision_rev'], plan_get(controller.store, 'p')['rev']
        await asyncio.sleep(delay)
        if node:
            bound(node, lambda: publish(controller, node, rev, graph_rev))
        else:
            obs = controller.store.append_observation('p', dict(kind='measurement', values={'ok': 1}))
            publish(controller, None, controller.store.get_task('p')['current_decision_rev'], None,
                    action='report_inconclusive', evidence=[obs['obs_id']])
        yield {'event': 'chat.final'}
    return facade


def overlapping(evs, first, second):
    start = {e['node']: e['t'] for e in evs if e['event'] == 'node.start'}
    end = {e['node']: e['t'] for e in evs if e['event'] == 'node.end'}
    return start[first] < end[second] and start[second] < end[first]


def max_concurrent(evs):
    live, peak = 0, 0
    for e in evs:
        if e['event'] == 'node.start':
            live += 1
            peak = max(peak, live)
        elif e['event'] == 'node.end':
            live -= 1
    return peak


def test_independent_nodes_run_concurrently_and_join_after(home):
    controller = Controller(home)
    make(controller, [('a', []), ('b', []), ('c', ['a', 'b'])], {'max_nodes': 2})
    admit_final(controller.store, 'p', 'a')
    admit_final(controller.store, 'p', 'b')
    sessions = []
    controller.facade = finishing_facade(controller, log=sessions)
    result = run(controller)
    assert result['outcome'] == 'report_inconclusive'
    evs = events(controller)
    assert overlapping(evs, 'a', 'b')  # both in flight at once
    start_c = next(e['t'] for e in evs if e['event'] == 'node.start' and e['node'] == 'c')
    assert start_c >= max(e['t'] for e in evs if e['event'] == 'node.end' and e['node'] in {'a', 'b'})
    assert {n['node_id']: n['state'] for n in plan_get(controller.store, 'p')['nodes']} == dict(a='done', b='done', c='done')
    # one session per node; the second of a/b published on a stale revision and was rebased by the host
    assert {s for n, s in sessions if n} == {'p-a-g1', 'p-b-g1', 'p-c-g1'}
    assert controller.store.get_task('p')['current_decision_rev'] == 4


def test_max_nodes_cap_is_honoured(home):
    controller = Controller(home)
    make(controller, [('a', []), ('b', []), ('c', []), ('d', [])], {'max_nodes': 2})
    for node in ('a', 'b', 'c', 'd'):
        admit_final(controller.store, 'p', node)
    controller.facade = finishing_facade(controller, delay=0.1)
    assert run(controller)['outcome'] == 'report_inconclusive'
    assert max_concurrent(events(controller)) == 2


def test_pending_review_retry_does_not_block_an_independent_worker(home, monkeypatch):
    from jiuwenswarm.factory import scheduler_actions

    controller = Controller(home)
    make(controller, [('a', []), ('b', [])], {'max_nodes': 2})
    for node in ('a', 'b'):
        admit_final(controller.store, 'p', node)
    controller.facade = finishing_facade(controller)
    polls = 0

    def wait_for_retry(store, task_id, busy):
        nonlocal polls
        polls += 1
        assert polls <= 8, 'Independent work did not progress while a review retried'
        done = {n['node_id'] for n in plan_get(store, task_id)['nodes'] if n['state'] == 'done'}
        return (set() if 'b' in done else {'a'}), set()

    monkeypatch.setattr(scheduler_actions, 'retry_check_errors', wait_for_retry)
    assert run(controller)['outcome'] == 'report_inconclusive'
    assert [e['node'] for e in events(controller) if e['event'] == 'node.start'] == ['b', 'a']


def test_default_max_nodes_one_keeps_the_serial_loop(home, monkeypatch):
    import jiuwenswarm.factory.parallel_run as run_module
    monkeypatch.setattr(run_module, 'run_parallel', lambda *a, **k: pytest.fail('parallel loop used'))
    controller = Controller(home)
    make(controller, [('a', [])], {})
    assert parallel.settings(controller.store.get_task('p')) == (1, None, False)

    async def facade(request):
        obs = controller.store.append_observation('p', dict(kind='measurement', values={'ok': 1}))
        publish(controller, None, controller.store.get_task('p')['current_decision_rev'], None,
                action='report_inconclusive', evidence=[obs['obs_id']])
        yield {'event': 'chat.final'}
    controller.facade = facade
    assert run(controller)['outcome'] == 'report_inconclusive'
    assert not events(controller)


def test_a_worker_cannot_act_for_another_node(home):
    controller = Controller(home)
    make(controller, [('a', []), ('b', [])], {'max_nodes': 2})
    scoped = controller.store.scoped('p')
    rev = controller.store.get_task('p')['current_decision_rev']
    with pytest.raises(ScopeDenied, match='bound to node a'):
        bound('a', lambda: publish(controller, 'b', rev, plan_get(controller.store, 'p')['rev'], state='running'))
    controller.store.advance_decision('p', rev, {'hypothesis': 'h'})
    with pytest.raises(ScopeDenied, match='cannot change b'):
        bound('a', lambda: dispatch(scoped, 'p', 'evidence.plan_patch', {'inputs': dict(
            patch={'update': [dict(node_id='b', state='running')]}, expected_graph_rev=1, decision_rev=1)}))
    for capability in ('node_check.start', 'builder.submit', 'capped_runner.start'):
        with pytest.raises(ScopeDenied, match='cannot submit work for node b'):
            bound('a', lambda: dispatch(scoped, 'p', capability, {'inputs': {'node_id': 'b'}}))
    with pytest.raises(ScopeDenied, match='must name it'):
        bound('a', lambda: dispatch(scoped, 'p', 'builder.submit', {'inputs': {'request': {}, 'idem_key': 'k'}}))
    # its own node is fine
    admit_final(controller.store, 'p', 'a')
    graph_rev = plan_get(controller.store, 'p')['rev']
    assert bound('a', lambda: dispatch(scoped, 'p', 'evidence.plan_patch', {'inputs': dict(
        patch={'update': [dict(node_id='a', state='running')]}, expected_graph_rev=graph_rev,
        decision_rev=1)}))['plan']['rev'] == graph_rev + 1


def test_stale_writes_are_rebased_unless_the_node_changed(home):
    controller = Controller(home)
    make(controller, [('a', []), ('b', [])], {'max_nodes': 2})
    store, scoped = controller.store, controller.store.scoped('p')
    store.advance_decision('p', 0, {'hypothesis': 'h'})
    for node in ('a', 'b'):
        admit_final(store, 'p', node)
    graph_rev = plan_get(store, 'p')['rev']
    # b moves the graph and the decision on; a's write on the old revisions is rebased
    bound('b', lambda: publish(controller, 'b', 1, graph_rev, state='running'))
    assert bound('a', lambda: publish(controller, 'a', 1, graph_rev, state='running'))['rev'] == 3
    bound('b', lambda: publish(controller, 'b', 3, graph_rev + 2, state='proposed'))
    assert bound('a', lambda: dispatch(scoped, 'p', 'evidence.plan_patch', {'inputs': dict(
        patch={'update': [dict(node_id='a', evidence_ids=[])]}, expected_graph_rev=graph_rev + 2,
        decision_rev=3)}))['plan']['rev'] == graph_rev + 4
    # an operator hold of a after the revision a saw: no rebase, the worker must read the plan again
    from jiuwenswarm.factory.taskgraph import operator_patch
    operator_patch(store, 'p', 'hold', 'a', 'operator look')
    with pytest.raises(StaleRevision, match='changed node a'):
        bound('a', lambda: publish(controller, 'a', 4, graph_rev + 4, state='running'))
    # without a node binding nothing is retried (the serial worker sees the conflict as before)
    with pytest.raises(StaleRevision):
        publish(controller, 'b', 1, graph_rev, state='running')


def test_per_node_turn_budget(home):
    controller = Controller(home)
    make(controller, [('a', []), ('b', [])], {'max_nodes': 2, 'node_max_turns': 1})

    async def idle(request):  # works nothing: each node uses its one turn
        yield {'event': 'chat.final'}
    controller.facade = idle
    result = run(controller)
    assert result['outcome'] == 'partial' and 'used its 1 node turns' in result['stop_reason']
    assert sorted(e['node'] for e in events(controller) if e['event'] == 'node.start') == ['a', 'b']


def test_pause_stops_new_dispatch_while_in_flight_nodes_finish(home):
    controller = Controller(home)
    make(controller, [('a', []), ('b', []), ('c', [])], {'max_nodes': 2})
    for node in ('a', 'b', 'c'):
        admit_final(controller.store, 'p', node)
    finished = []

    async def facade(request):
        node = json.loads(request.params['query']).get('node_id')
        if node == 'a':
            run_pause.pause(controller.store, 'p', 'operator wants a look')
        await asyncio.sleep(0.2)
        finished.append(node)
        yield {'event': 'chat.final'}
    controller.facade = facade
    result = run(controller)
    assert result['outcome'] == 'paused' and result['paused']
    assert sorted(finished) == ['a', 'b']  # both in-flight turns ran to their end; c never started
    assert 'c' not in {e['node'] for e in events(controller) if e['event'] == 'node.start'}


def test_failed_node_gets_a_revise_turn_while_its_sibling_keeps_running(home):
    controller = Controller(home)
    make(controller, [('a', []), ('b', [])], {'max_nodes': 2})
    store = controller.store
    store.advance_decision('p', 0, {'hypothesis': 'h'})
    for key in ('a', 'b'):
        admit_final(store, 'p', key)

    class RejectNode(RoleReviewer):
        def __call__(self, prompt, *, role, workspace):
            if role == 'checker':
                return super().__call__(prompt, role=role, workspace=workspace)
            return json.dumps(dict(verdict='fail', issues=[], outputs=[
                dict(output='result', status='fail', evidence='The result needs its source.')]))

    obs = store.append_observation('p', dict(kind='measurement', values={'node_id': 'a'}))
    candidates = {'result': {'refs': {'evidence_ids': [obs['obs_id']]}}}
    checks = NodeChecks(store, reviewer=RejectNode())
    assert checks.start('p', 'a', 'cc:' + CC, candidates=candidates, step_claim='Recorded result',
                        background=False)['passed']
    failed = checks.start('p', 'a', 'node', candidates=candidates, background=False)
    assert failed['outcome'] == 'fail', failed
    revised = []

    revising, sibling_started = Event(), Event()

    def runner(home, task_id, node_id, turn, mode, check_id):
        revising.set()
        assert sibling_started.wait(10)
        revised.append((node_id, mode, check_id))
        with Store(home) as own:
            final, _ = scheduler.effective_contract(own, task_id, graph_node(own, task_id, node_id), None)
            final['outputs'][0]['criteria'].append('Cite the result source.')
            result = scheduler_actions.revise_final(own, task_id, node_id, final, 'Require the result source',
                                                    turn=turn)
            assert result['admitted'], result
        return 0

    async def worker(request):
        if json.loads(request.params['query']).get('node_id') == 'b':
            assert await asyncio.to_thread(revising.wait, 10)
            sibling_started.set()
        async for event in finish(request):
            yield event

    finish = finishing_facade(controller, delay=0.1)
    controller.scheduler = runner
    controller.facade = worker
    assert run(controller)['outcome'] == 'report_inconclusive'
    assert revised == [('a', 'revise', failed['obs_id'])]
    assert scheduler.turn_outcomes(store, 'p', 'a')[-1]['outcome'] == 'revised'
    evs = events(controller)
    sched_start = next(e['t'] for e in evs if e['event'] == 'scheduler.start')
    sched_end = next(e['t'] for e in evs if e['event'] == 'scheduler.end')
    b = [e['t'] for e in evs if e.get('node') == 'b' and e['event'] in {'node.start', 'node.end'}]
    assert sched_start < b[1] and b[0] < sched_end  # b's turn overlapped a's scheduler revise


def test_successful_finalize_without_a_final_stops_after_one_turn(home, monkeypatch):
    calls = []
    close_turn = scheduler.close_turn

    def claim_success(*args, **kwargs):
        return dict(close_turn(*args, **kwargs), outcome='revised')

    monkeypatch.setattr(scheduler, 'close_turn', claim_success)

    def runner(home, task_id, node_id, attempt, turn):
        calls.append((node_id, attempt))
        return 0

    async def worker(request):
        pytest.fail('the worker must never be dispatched without an admitted final')
        yield {}

    controller = Controller(home, facade=worker)
    make(controller, [('a', [])], {'max_nodes': 2})
    controller.scheduler = runner
    result = run(controller)
    assert result['outcome'] == 'paused'
    assert 'scheduler finished successfully without recording a final' in result['stop_reason']
    assert calls == [('a', 1)]
    turn, = scheduler.turn_outcomes(controller.store, 'p', 'a')
    assert (turn['outcome'], turn['returncode']) == ('missing_final', 0)
    (_, give_up, _), = scheduler._host_records(controller.store, 'p', 'scheduler_gave_up')
    assert give_up['last_turn_record'] == turn['obs_id'] and give_up['reason'] == turn['reason']
    assert graph_node(controller.store, 'p', 'a').get('final_contract') is None


def _repo(path):
    path.mkdir(parents=True)
    git = lambda *a: subprocess.run(['git', '-C', str(path), *a], check=True, capture_output=True, text=True)
    git('init', '-q')
    (path / 'one.txt').write_text('one\n')
    (path / 'two.txt').write_text('two\n')
    git('add', '-A')
    git('-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-q', '-m', 'base')
    return git('rev-parse', 'HEAD').stdout.strip()


def test_partial_stall_recovers_each_unsubmitted_worktree_digest_once(home):
    controller = Controller(home)
    owned = home / 'agent-workspace' / 'src'
    base = _repo(owned)
    make(controller, [('a', [])], {'max_nodes': 2, 'worktrees': True, 'node_max_turns': 8},
         source={'subpath': 'src', 'pre_integration_commit': base}, output='diff')
    turns = []

    async def actor(request):
        query = json.loads(request.params['query'])
        checkout = Path(query['checkout'])
        if not turns:
            (checkout / 'one.txt').write_text('retained candidate\n')
        turns.append((request.session_id, query['node'], checkout))
        yield {'event': 'chat.final'}

    controller.facade = actor
    first = run(controller)
    assert first['outcome'] == 'partial' and 'stalled:' in first['stop_reason']
    first_count = len(turns)
    assert sum(bool(node.get('retained_handoff')) for _, node, _ in turns) == 1
    session, handoff, checkout = turns[-1]
    assert session != turns[-2][0]
    assert handoff['retained_handoff']['digest']
    assert 'first required check' in handoff['retained_handoff']['action']
    assert all(node['final_contract'] == handoff['final_contract'] and path == checkout
               for _, node, path in turns)
    assert (checkout / 'one.txt').read_text() == 'retained candidate\n'

    # A process restart or staging the same bytes cannot spend another recovery turn.
    subprocess.run(['git', '-C', str(checkout), 'add', 'one.txt'], check=True)
    assert run(controller)['outcome'] == 'partial'
    assert len(turns) == first_count
    (checkout / 'one.txt').write_text('corrected candidate\n')
    restarting = Controller(home, facade=actor)
    assert run(restarting)['outcome'] == 'partial'
    assert len(turns) == first_count + 1
    assert turns[-1][0] != session
    assert turns[-1][1]['retained_handoff']['digest'] != handoff['retained_handoff']['digest']
    assert turns[-1][1]['generation'] == handoff['generation']
    assert turns[-1][2] == checkout
    assert (checkout / 'one.txt').read_text() == 'corrected candidate\n'
    assert run(restarting)['outcome'] == 'partial' and len(turns) == first_count + 1


def test_retained_work_does_not_override_node_turn_ceiling(home):
    controller = Controller(home)
    owned = home / 'agent-workspace' / 'src'
    base = _repo(owned)
    make(controller, [('a', [])], {'max_nodes': 2, 'worktrees': True, 'node_max_turns': 3},
         source={'subpath': 'src', 'pre_integration_commit': base}, output='diff')
    turns = []

    async def actor(request):
        query = json.loads(request.params['query'])
        checkout = Path(query['checkout'])
        (checkout / 'one.txt').write_text('retained candidate\n')
        turns.append(query['node'])
        yield {'event': 'chat.final'}

    controller.facade = actor
    end = run(controller)
    assert end['outcome'] == 'partial' and 'used its 3 node turns' in end['stop_reason']
    assert run(controller)['outcome'] == 'partial'
    assert len(turns) == 3
    assert not any(node.get('retained_handoff') for node in turns)


def test_submitted_current_work_is_not_redispatched_as_a_retained_handoff(home):
    from jiuwenswarm.factory.controller import STALL_TURNS
    from jiuwenswarm.factory.parallel_run import _retained_handoff

    controller = Controller(home)
    owned = home / 'agent-workspace' / 'src'
    base = _repo(owned)
    make(controller, [('a', [])], {'max_nodes': 2, 'worktrees': True},
         source={'subpath': 'src', 'pre_integration_commit': base}, output='diff')
    host = controller.store
    admit_final(host, 'p', 'a')
    checkout, _ = parallel.node_worktree(host, 'p', 'a', owned, base)
    (checkout / 'one.txt').write_text('retained candidate\n')
    graph = plan_get(host, 'p')['nodes']
    item, = scheduler.next_work(host, 'p')['runnable']
    info = dict(final=[item['final_contract'], item['generation']], idle=STALL_TURNS)
    assert _retained_handoff(host, host.get_task('p'), graph[0], graph, item, info)
    checker = NodeChecks(host, reviewer=RoleReviewer())
    receipt = checker.start('p', 'a', 'cc:' + CC, candidates={'result': {'checkout': str(checkout)}},
                            step_claim='Check the retained source change', background=False)
    assert receipt['passed'], receipt
    assert _retained_handoff(host, host.get_task('p'), graph[0], graph, item, info) is None


def _diff(base_text, new_text, name):
    import difflib
    lines = difflib.unified_diff(base_text.splitlines(True), new_text.splitlines(True), f'a/{name}', f'b/{name}')
    return (f'diff --git a/{name} b/{name}\n' + ''.join(lines)).encode()


def accept_diff(store, node, checkout, diff_path=None):
    candidate = {'checkout': str(checkout)}
    if diff_path is not None:
        candidate['diff_path'] = str(diff_path)
    evidence, _ = judge_candidate(NodeChecks(store, reviewer=RoleReviewer()), 'p', node, {'result': candidate})
    rev = store.get_task('p')['current_decision_rev']
    store.advance_decision('p', rev, dict(hypothesis='accept', evidence_ids=evidence,
                                          plan_patch={'update': [dict(node_id=node, state='done', evidence_ids=evidence)]},
                                          expected_graph_rev=plan_get(store, 'p')['rev']))


def _accept(store, node, data):
    admit_final(store, 'p', node)
    checkout = store.home / 'agent-workspace' / store.get_task('p')['source']['subpath']
    path = store.home / f'{node}.diff'
    path.write_bytes(data)
    accept_diff(store, node, checkout, path)


@pytest.mark.parametrize('destination', ['pristine', 'wrong_base', 'dirty'])
def test_revision_carries_only_the_retained_patch_to_a_compatible_pristine_worktree(home, destination):
    from copy import deepcopy

    class RejectNode(RoleReviewer):
        def __call__(self, prompt, *, role, workspace):
            reply = json.loads(super().__call__(prompt, role=role, workspace=workspace))
            if role == 'node_verifier':
                reply.update(verdict='fail', issues=[dict(what='Finish the candidate', severity='blocker',
                                                        evidence='result', likely_cause='work')])
            return json.dumps(reply)

    controller = Controller(home)
    owned = home / 'agent-workspace' / 'src'
    base = _repo(owned)
    make(controller, [('a', [])], {'max_nodes': 2, 'worktrees': True},
         source={'subpath': 'src', 'pre_integration_commit': base}, output='diff')
    store = controller.store
    admit_final(store, 'p', 'a')
    before, _ = parallel.node_worktree(store, 'p', 'a', owned, base)
    (before / 'one.txt').write_text('retained candidate\n')
    candidate = {'result': {'checkout': str(before)}}
    checks = NodeChecks(store, reviewer=RejectNode())
    part = checks.start('p', 'a', 'cc:' + CC, candidates=candidate, step_claim='First draft', background=False)
    assert part['passed'], part
    failed = checks.start('p', 'a', 'node', candidates=candidate, background=False)
    assert failed['outcome'] == 'fail', failed

    node = graph_node(store, 'p', 'a')
    selected, _ = scheduler.effective_contract(store, 'p', node, None)
    final = deepcopy(selected)
    final['outputs'][0]['criteria'].append('Complete the draft before submitting it.')
    revised = scheduler_actions.revise_final(store, 'p', 'a', final, 'Complete the draft')
    assert revised['admitted'], revised
    assert checks.status('p', 'a')['node_verdict'] is None

    if destination == 'wrong_base':
        (owned / 'two.txt').write_text('different base\n')
        parallel._git(owned, 'add', 'two.txt')
        parallel._git(owned, '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'other base')
        base = parallel._git(owned, 'rev-parse', 'HEAD').stdout.strip()
    elif destination == 'dirty':
        _, stamp = parallel.merge_plan(store, 'p', 'a', base)
        path = parallel._candidate_path(parallel.worktree_root(home), 'p', graph_node(store, 'p', 'a'), stamp, False)
        parallel._git(owned, 'worktree', 'add', '--detach', str(path), base)
        (path / 'two.txt').write_text('new actor work\n')

    path, error = parallel.node_worktree(store, 'p', 'a', owned, base)
    assert error is None and path != before
    assert (before / 'one.txt').read_text() == 'retained candidate\n'
    records = scheduler._host_records(store, 'p', parallel.CARRY_KIND)
    if destination != 'pristine':
        assert (path / 'one.txt').read_text() == 'one\n' and records == []
        expected = 'different base\n' if destination == 'wrong_base' else 'new actor work\n'
        assert (path / 'two.txt').read_text() == expected
        return
    assert (path / 'one.txt').read_text() == 'retained candidate\n'
    _, carried, _ = records[0]
    assert carried['failed_check'] == failed['obs_id']
    assert carried['diff_sha256'] == part['checked_diffs']['result']['diff_sha256']
    assert checks.status('p', 'a')['node_verdict'] is None
    (path / 'one.txt').write_text('one\n')
    assert parallel.node_worktree(store, 'p', 'a', owned, base) == (path, None)
    assert (path / 'one.txt').read_text() == 'one\n'
    (path / 'one.txt').write_text('retained candidate\n')
    updated = {'result': {'checkout': str(path)}}
    current_checks = NodeChecks(store, reviewer=RoleReviewer())
    evidence, verdict = judge_candidate(current_checks, 'p', 'a', updated)
    assert part['obs_id'] not in evidence and failed['obs_id'] not in evidence
    assert verdict['generation'] != failed['generation'] and verdict['candidates'] == failed['candidates']


@pytest.mark.parametrize('conflict', [False, True])
def test_join_node_merges_accepted_predecessor_diffs(home, tmp_path, conflict):
    controller = Controller(home)
    checkout = home / 'agent-workspace' / 'src'
    base = _repo(checkout)
    make(controller, [('a', []), ('b', []), ('join', ['a', 'b'])], {'max_nodes': 2, 'worktrees': True},
         source={'subpath': 'src', 'pre_integration_commit': base}, output='diff')
    store = controller.store
    _accept(store, 'a', _diff('one\n', 'one from a\n', 'one.txt'))
    _accept(store, 'b', _diff('one\n', 'one from b\n', 'one.txt') if conflict else _diff('two\n', 'two from b\n', 'two.txt'))
    path, failure = parallel.node_worktree(store, 'p', 'join', checkout, base, home / 'node-worktrees')
    if not conflict:
        assert failure is None
        assert (path / 'one.txt').read_text() == 'one from a\n' and (path / 'two.txt').read_text() == 'two from b\n'
        assert not subprocess.run(['git', '-C', str(path), 'status', '--porcelain'], capture_output=True, text=True).stdout
        return
    assert path is None
    assert failure['outcome'] == 'conflict' and failure['node_id'] == 'join'
    assert [a['node_id'] for a in failure['applied']] == ['a'] and failure['failed']['node_id'] == 'b'
    assert 'does not apply' in failure['failed']['problem'] and failure['failed']['diff_sha256']
    assert parallel.merge_failures(store, 'p', 'join')[0]['obs_id'] == failure['obs_id']


def test_join_conflict_stops_the_join_without_a_turn(home, tmp_path):
    controller = Controller(home)
    checkout = home / 'agent-workspace' / 'src'
    base = _repo(checkout)
    make(controller, [('a', []), ('b', []), ('join', ['a', 'b'])], {'max_nodes': 2, 'worktrees': True},
         source={'subpath': 'src', 'pre_integration_commit': base}, output='diff')
    _accept(controller.store, 'a', _diff('one\n', 'one from a\n', 'one.txt'))
    _accept(controller.store, 'b', _diff('one\n', 'one from b\n', 'one.txt'))

    async def facade(request):
        pytest.fail('the join must not get a worker turn on a conflicting merge')
        yield {}
    turns = []

    def runner(home, task_id, node_id, attempt=1, turn=None, mode='finalize', check_id=None):
        turns.append((node_id, mode, check_id))  # the scheduler sees the conflict and does nothing about it
        return 0
    controller.facade, controller.scheduler = facade, runner
    admit_final(controller.store, 'p', 'join')
    result = run(controller)
    assert result['outcome'] == 'partial' and 'merge conflict' in result['stop_reason']
    conflict = parallel.merge_failures(controller.store, 'p', 'join')[0]['obs_id']
    assert turns and set(turns) == {('join', 'revise', conflict)}


def test_runnable_worker_order_fair_across_resume(tmp_path):
    from jiuwenswarm.factory.parallel_run import _last_node_starts, _oldest_ready_first

    sessions = tmp_path / 'sessions'
    sessions.mkdir()
    (sessions / 't.parallel.jsonl').write_text(
        '{"event":"node.start","node":"first","turn":2}\n'
        '{"event":"node.start","node":"second","turn":3}\n'
        '{"event":"node.start","node":"first","turn":5}\n'
        '{"event":"node.end","node":"first","turn":5}\n'
        '{"event":"scheduler.start","node":"unserved"}\n'
        '{"event":"node.start",',
        encoding='utf-8',
    )
    starts = _last_node_starts(tmp_path, 't')
    runnable = [dict(node_id=node) for node in ('first', 'second', 'unserved')]
    assert [item['node_id'] for item in _oldest_ready_first(runnable, starts)] == ['unserved', 'second', 'first']
    starts['unserved'] = 6
    assert [item['node_id'] for item in _oldest_ready_first(runnable, starts)] == ['second', 'first', 'unserved']

"""Parallel task-graph execution (parallel.py, parallel_run.py): several ready nodes in flight at once.

Scripted in-process worker streams and fake scheduler runners only; no model calls, no GPU.
"""
import asyncio
import json
import os
import subprocess
import time

import pytest

from jiuwenswarm.factory import parallel, run_pause, scheduler, scheduler_actions
from jiuwenswarm.factory.api import dispatch
from jiuwenswarm.factory.controller import Controller
from jiuwenswarm.factory.store import ScopeDenied, StaleRevision
from jiuwenswarm.factory.taskgraph import _apply_patch, _node, plan_get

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


def make(controller, nodes, parallel_cfg, max_turns=20, source=None):
    controller.store.create_task(dict(task_id='p', objective='parallel graph', constraints={'parallel': parallel_cfg},
                                      budget={'max_turns': max_turns, 'wall_clock_s': 600}, allowed_effects=[],
                                      **({'source': source} if source else {})))
    host = controller.store
    with host._transaction():
        _apply_patch(host, 'p', {'add': [_node(dict(node_id=k, kind='integrate', title=k, depends_on=d), 0)
                                         for k, d in nodes]}, 0, 0, seed=True, planner='test')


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
            change['evidence_ids'] = [controller.store.append_observation(
                'p', dict(kind='measurement', values={'node_id': node}))['obs_id']]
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
    sessions = []
    controller.facade = finishing_facade(controller, log=sessions)
    result = asyncio.run(controller.run('p'))
    assert result['outcome'] == 'report_inconclusive'
    evs = events(controller)
    assert overlapping(evs, 'a', 'b')  # both in flight at once
    start_c = next(e['t'] for e in evs if e['event'] == 'node.start' and e['node'] == 'c')
    assert start_c >= max(e['t'] for e in evs if e['event'] == 'node.end' and e['node'] in {'a', 'b'})
    assert {n['node_id']: n['state'] for n in plan_get(controller.store, 'p')['nodes']} == dict(a='done', b='done', c='done')
    # one session per node; the second of a/b published on a stale revision and was rebased by the host
    assert {s for n, s in sessions if n} == {'p-a-g0', 'p-b-g0', 'p-c-g0'}
    assert controller.store.get_task('p')['current_decision_rev'] == 4


def test_max_nodes_cap_is_honoured(home):
    controller = Controller(home)
    make(controller, [('a', []), ('b', []), ('c', []), ('d', [])], {'max_nodes': 2})
    controller.facade = finishing_facade(controller, delay=0.1)
    assert asyncio.run(controller.run('p'))['outcome'] == 'report_inconclusive'
    assert max_concurrent(events(controller)) == 2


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
    assert asyncio.run(controller.run('p'))['outcome'] == 'report_inconclusive'
    assert not events(controller)


def test_a_worker_cannot_act_for_another_node(home):
    controller = Controller(home)
    make(controller, [('a', []), ('b', [])], {'max_nodes': 2})
    scoped = controller.store.scoped('p')
    rev = controller.store.get_task('p')['current_decision_rev']
    with pytest.raises(ScopeDenied, match='bound to node a'):
        bound('a', lambda: publish(controller, 'b', rev, plan_get(controller.store, 'p')['rev']))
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
    assert bound('a', lambda: dispatch(scoped, 'p', 'evidence.plan_patch', {'inputs': dict(
        patch={'update': [dict(node_id='a', state='running')]}, expected_graph_rev=1, decision_rev=1)}))['plan']['rev'] == 2


def test_stale_writes_are_rebased_unless_the_node_changed(home):
    controller = Controller(home)
    make(controller, [('a', []), ('b', [])], {'max_nodes': 2})
    store, scoped = controller.store, controller.store.scoped('p')
    store.advance_decision('p', 0, {'hypothesis': 'h'})
    # b moves the graph and the decision on; a's write on the old revisions is rebased
    bound('b', lambda: publish(controller, 'b', 1, 1, state='running'))
    assert bound('a', lambda: publish(controller, 'a', 1, 1, state='running'))['rev'] == 3  # graph rev 3
    bound('b', lambda: publish(controller, 'b', 3, 3, state='proposed'))  # graph rev 4
    assert bound('a', lambda: dispatch(scoped, 'p', 'evidence.plan_patch', {'inputs': dict(
        patch={'update': [dict(node_id='a', evidence_ids=[])]}, expected_graph_rev=3, decision_rev=3)}))['plan']['rev'] == 5
    # an operator hold of a after the revision a saw: no rebase, the worker must read the plan again
    from jiuwenswarm.factory.taskgraph import operator_patch
    operator_patch(store, 'p', 'hold', 'a', 'operator look')
    with pytest.raises(StaleRevision, match='changed node a'):
        bound('a', lambda: publish(controller, 'a', 4, 5, state='running'))
    # without a node binding nothing is retried (the serial worker sees the conflict as before)
    with pytest.raises(StaleRevision):
        publish(controller, 'b', 1, 1, state='running')


def test_per_node_turn_budget(home):
    controller = Controller(home)
    make(controller, [('a', []), ('b', [])], {'max_nodes': 2, 'node_max_turns': 1})

    async def idle(request):  # works nothing: each node uses its one turn
        yield {'event': 'chat.final'}
    controller.facade = idle
    result = asyncio.run(controller.run('p'))
    assert result['outcome'] == 'partial' and 'used its 1 node turns' in result['stop_reason']
    assert sorted(e['node'] for e in events(controller) if e['event'] == 'node.start') == ['a', 'b']


def test_pause_stops_new_dispatch_while_in_flight_nodes_finish(home):
    controller = Controller(home)
    make(controller, [('a', []), ('b', []), ('c', [])], {'max_nodes': 2})
    finished = []

    async def facade(request):
        node = json.loads(request.params['query']).get('node_id')
        if node == 'a':
            run_pause.pause(controller.store, 'p', 'operator wants a look')
        await asyncio.sleep(0.2)
        finished.append(node)
        yield {'event': 'chat.final'}
    controller.facade = facade
    result = asyncio.run(controller.run('p'))
    assert result['outcome'] == 'paused' and result['paused']
    assert sorted(finished) == ['a', 'b']  # both in-flight turns ran to their end; c never started
    assert 'c' not in {e['node'] for e in events(controller) if e['event'] == 'node.start'}


def test_failed_node_gets_a_revise_turn_while_its_sibling_keeps_running(home, monkeypatch):
    controller = Controller(home)
    make(controller, [('a', []), ('b', [])], {'max_nodes': 2})
    store = controller.store
    store.advance_decision('p', 0, {'hypothesis': 'h'})
    from jiuwenswarm.factory.taskgraph import plan_patch
    plan_patch(store, 'p', {'update': [dict(node_id='a', state='failed', reason='check failed')]}, 1, 1)
    revised = []
    monkeypatch.setattr(scheduler_actions, 'failures', lambda host, task_id: [] if revised else [
        dict(node_id='a', check_id='chk-a', attempts=1, max_attempts=3)])
    monkeypatch.setattr(scheduler, 'issue_turn', lambda *a, **k: dict(token='tok', turn_id='turn'))
    monkeypatch.setattr(scheduler, 'close_turn', lambda *a, **k: dict(outcome='revised'))

    def runner(home, task_id, node_id, attempt=1, turn=None, timeout=None, mode='finalize', check_id=None):
        time.sleep(0.3)  # the scheduler agent subprocess
        revised.append((node_id, mode, check_id))
        return 0
    controller.scheduler = runner
    controller.facade = finishing_facade(controller, delay=0.1)
    asyncio.run(controller.run('p'))
    assert revised == [('a', 'revise', 'chk-a')]
    evs = events(controller)
    sched_start = next(e['t'] for e in evs if e['event'] == 'scheduler.start')
    sched_end = next(e['t'] for e in evs if e['event'] == 'scheduler.end')
    b = [e['t'] for e in evs if e.get('node') == 'b' and e['event'] in {'node.start', 'node.end'}]
    assert sched_start < b[1] and b[0] < sched_end  # b's turn overlapped a's scheduler revise


def _repo(path):
    path.mkdir(parents=True)
    git = lambda *a: subprocess.run(['git', '-C', str(path), *a], check=True, capture_output=True, text=True)
    git('init', '-q')
    (path / 'one.txt').write_text('one\n')
    (path / 'two.txt').write_text('two\n')
    git('add', '-A')
    git('-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-q', '-m', 'base')
    return git('rev-parse', 'HEAD').stdout.strip()


def _diff(base_text, new_text, name):
    import difflib
    lines = difflib.unified_diff(base_text.splitlines(True), new_text.splitlines(True), f'a/{name}', f'b/{name}')
    return (f'diff --git a/{name} b/{name}\n' + ''.join(lines)).encode()


def _accept(store, node, data):
    import hashlib
    artifact = store.put_artifact('p', f'diff-{node}', data, 'text/x-diff', None)
    check = store.append_observation('p', dict(kind='node_check', source_artifacts=[artifact['artifact_id']],
                                               host_run=dict(by='test'), values=dict(
        node_id=node, output='change', kind='diff', state='finished', passed=True,
        diff_sha256=hashlib.sha256(data).hexdigest())))
    rev = store.get_task('p')['current_decision_rev']
    store.advance_decision('p', rev, dict(hypothesis='accept', evidence_ids=[check['obs_id']],
                                          plan_patch={'update': [dict(node_id=node, state='done',
                                                                       evidence_ids=[check['obs_id']])]},
                                          expected_graph_rev=plan_get(store, 'p')['rev']))


@pytest.mark.parametrize('conflict', [False, True])
def test_join_node_merges_accepted_predecessor_diffs(home, tmp_path, conflict):
    controller = Controller(home)
    checkout = home / 'agent-workspace' / 'src'
    base = _repo(checkout)
    make(controller, [('a', []), ('b', []), ('join', ['a', 'b'])], {'max_nodes': 2, 'worktrees': True},
         source={'subpath': 'src', 'pre_integration_commit': base})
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
         source={'subpath': 'src', 'pre_integration_commit': base})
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
    result = asyncio.run(controller.run('p'))
    assert result['outcome'] == 'partial' and 'merge conflict' in result['stop_reason']
    conflict = parallel.merge_failures(controller.store, 'p', 'join')[0]['obs_id']
    assert turns and set(turns) == {('join', 'revise', conflict)}

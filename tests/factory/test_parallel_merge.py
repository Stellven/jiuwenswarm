"""Parallel execution with per-node worktrees, end to end through the controller: a merge conflict at a join reaches
the scheduler, which reopens a predecessor with a brief; the join then merges, the done nodes' diffs are integrated
and the task's worktrees are removed. Operator notes reach the node they target. Fake runners only; no model calls."""
import asyncio
import hashlib
import json
import subprocess

import pytest

from jiuwenswarm.factory import parallel, scheduler, scheduler_actions
from jiuwenswarm.factory.controller import Controller
from jiuwenswarm.factory.node_check import working_diff
from jiuwenswarm.factory.store import Store
from jiuwenswarm.factory.taskgraph import plan_get

from test_parallel_dag import _repo, events, home, make  # noqa: F401 - the home fixture


def accept_worktree(store, node, checkout):
    """What an accepted node check of the worker's change records: the working diff archived by digest."""
    data = working_diff(checkout)
    artifact = store.put_artifact('p', f'diff-{node}-{hashlib.sha256(data).hexdigest()[:12]}', data, 'text/x-diff', None)
    check = store.append_observation('p', dict(kind='node_check', source_artifacts=[artifact['artifact_id']],
                                               host_run=dict(by='test'), values=dict(
        node_id=node, output='change', kind='diff', state='finished', passed=True, checkout=str(checkout),
        diff_sha256=hashlib.sha256(data).hexdigest())))
    rev = store.get_task('p')['current_decision_rev']
    store.advance_decision('p', rev, dict(hypothesis=f'{node} done', evidence_ids=[check['obs_id']],
                                          plan_patch={'update': [dict(node_id=node, state='done',
                                                                       evidence_ids=[check['obs_id']])]},
                                          expected_graph_rev=plan_get(store, 'p')['rev']))


def end_run(store):
    obs = store.append_observation('p', dict(kind='measurement', values={'ok': 1}))
    store.advance_decision('p', store.get_task('p')['current_decision_rev'],
                           dict(hypothesis='end', action={'type': 'report_inconclusive'}, evidence_ids=[obs['obs_id']]))


def git(path, *args):
    return subprocess.run(['git', '-C', str(path), *args], capture_output=True, text=True, check=True).stdout


def test_merge_conflict_reaches_the_scheduler_which_reopens_a_predecessor(home):
    controller = Controller(home)
    checkout = home / 'agent-workspace' / 'src'
    base = _repo(checkout)
    make(controller, [('a', []), ('b', []), ('join', ['a', 'b'])], {'max_nodes': 2, 'worktrees': True},
         source={'subpath': 'src', 'pre_integration_commit': base})
    store = controller.store
    seen = []

    async def worker(request):
        query = json.loads(request.params['query'])
        node, path = query.get('node_id'), query.get('checkout')
        seen.append((node, query.get('worker_brief')))
        await asyncio.sleep(0.05)
        if node == 'a':
            from pathlib import Path
            Path(path, 'one.txt').write_text('one from a\n')
            accept_worktree(store, 'a', path)
        elif node == 'b':
            from pathlib import Path
            git(path, 'checkout', '--', '.')
            if query.get('worker_brief'):  # the scheduler's brief: leave one.txt to a, change two.txt
                Path(path, 'two.txt').write_text('two from b\n')
            else:
                Path(path, 'one.txt').write_text('one from b\n')
            accept_worktree(store, 'b', path)
        elif node == 'join':
            from pathlib import Path
            assert Path(path, 'one.txt').read_text() == 'one from a\n' and Path(path, 'two.txt').read_text() == 'two from b\n'
            Path(path, 'three.txt').write_text('joined\n')
            accept_worktree(store, 'join', path)
        else:
            end_run(store)
        yield {'event': 'chat.final'}

    turns = []

    def fake_scheduler(home_dir, task_id, node_id, attempt=1, turn=None, mode='finalize', check_id=None):
        """The scheduler agent's revise turn, in its own process in production: its own store connection."""
        own = Store(home_dir)
        try:
            candidates = scheduler_actions.failures(own, task_id)
            turns.append((node_id, mode, check_id, [c.get('kind') for c in candidates]))
            conflict = parallel.merge_failures(own, task_id, node_id)[-1]
            assert conflict['obs_id'] == check_id and conflict['failed']['node_id'] == 'b'
            assert 'does not apply' in conflict['failed']['problem']
            refused = scheduler_actions.reopen_for_merge(own, task_id, node_id, 'join', 'not a predecessor',
                                                         dict(what_failed='x', what_to_change='y',
                                                              evidence_ids=[check_id]), turn=turn)
            assert not refused['admitted']
            result = scheduler_actions.reopen_for_merge(
                own, task_id, node_id, 'b', 'a and b both rewrote one.txt; b owns two.txt',
                dict(what_failed='b\'s diff of one.txt conflicts with a\'s at the join',
                     what_to_change='leave one.txt to a; make the change in two.txt', evidence_ids=[check_id]),
                turn=turn)
            assert result['admitted'], result
            return 0
        finally:
            own.close()

    controller.scheduler = fake_scheduler
    controller.facade = worker
    result = asyncio.run(controller.run('p'))
    assert result['outcome'] == 'report_inconclusive', result
    assert turns == [('join', 'revise', turns[0][2], ['merge'])]
    assert [o['outcome'] for o in scheduler.turn_outcomes(store, 'p', 'join')] == ['revised']
    # b ran twice; its second turn carried the scheduler's brief
    b_turns = [brief for node, brief in seen if node == 'b']
    assert len(b_turns) == 2 and b_turns[0] is None and b_turns[1]['what_to_change'].startswith('leave one.txt')
    assert b_turns[1]['merge_conflict'] == turns[0][2] and b_turns[1]['join'] == 'join'
    assert {n['node_id']: n['state'] for n in plan_get(store, 'p')['nodes']} == dict(a='done', b='done', join='done')
    merged = [r for r in parallel.merge_records(store, 'p', 'join') if r['outcome'] == 'merged']
    assert len(merged) == 1 and [x['node_id'] for x in merged[0]['applied']] == ['a', 'b']
    # the task's integrated result: every done node's accepted diff on the base, one commit and one diff by digest
    integrated = parallel.integration(store, 'p')
    assert [x['node_id'] for x in integrated['applied']] == ['a', 'b', 'join'] and integrated['failed'] is None
    assert git(checkout, 'rev-parse', 'refs/factory/p/integrated').strip() == integrated['commit']
    assert git(checkout, 'show', f'{integrated["commit"]}:one.txt') == 'one from a\n'
    assert git(checkout, 'show', f'{integrated["commit"]}:three.txt') == 'joined\n'
    # worktrees removed at the end of the task and pruned from the owned checkout; each was registered
    assert not [p for p in (home / 'node-worktrees' / 'p').iterdir()]
    assert git(checkout, 'worktree', 'list', '--porcelain').count('worktree ') == 1
    registry = [json.loads(line) for line in (home / 'cleanup' / 'registry.jsonl').read_text().splitlines()]
    assert {r['node_id'] for r in registry} >= {'a', 'b', 'join'} and all(r['kind'] == 'worktree' for r in registry)
    assert any(e['event'] == 'worktrees.removed' and e['paths'] for e in events(controller))


def test_reopen_is_bounded_by_the_attempt_cap(home):
    controller = Controller(home)
    checkout = home / 'agent-workspace' / 'src'
    base = _repo(checkout)
    controller.store.create_task(dict(task_id='p', objective='o', budget={'max_turns': 5, 'wall_clock_s': 60},
                                      constraints={'parallel': {'max_nodes': 2, 'worktrees': True},
                                                   'scheduler': {'max_node_attempts': 1}},
                                      allowed_effects=[], source={'subpath': 'src', 'pre_integration_commit': base}))
    from jiuwenswarm.factory.taskgraph import _apply_patch, _node
    store = controller.store
    with store._transaction():
        _apply_patch(store, 'p', {'add': [_node(dict(node_id=k, kind='integrate', title=k, depends_on=d), 0)
                                          for k, d in [('a', []), ('b', []), ('join', ['a', 'b'])]]}, 0, 0, seed=True,
                     planner='test')
    for node, text in (('a', 'one from a\n'), ('b', 'one from b\n')):
        path, _ = parallel.node_worktree(store, 'p', node, checkout, base)
        (path / 'one.txt').write_text(text)
        accept_worktree(store, node, path)
    _, failure = parallel.node_worktree(store, 'p', 'join', checkout, base)
    item = scheduler_actions.failures(store, 'p')[0]
    assert item['kind'] == 'merge' and item['check_id'] == failure['obs_id'] and item['attempts'] == 1
    turn = scheduler.issue_turn(store, 'p', 'join', 1, deadline_s=60, mode='revise', check_id=failure['obs_id'])
    result = scheduler_actions.reopen_for_merge(store, 'p', 'join', 'b', 'why', dict(
        what_failed='conflict', what_to_change='change', evidence_ids=[failure['obs_id']]), turn=turn['token'])
    assert not result['admitted'] and result['outcome'] == 'owner_decision_needed'
    # the worktrees of done nodes are removable; the conflicting join has none
    removed = parallel.remove_node_worktrees(store, 'p')
    assert sorted(p.split('/')[-1].split('\\')[-1].rsplit('-', 1)[0] for p in removed) == ['a', 'b']
    assert parallel.remove_node_worktrees(store, 'p') == []  # already gone: fine
    assert parallel.accepted_diffs(store, 'p', next(n for n in plan_get(store, 'p')['nodes'] if n['node_id'] == 'a'))[0][3]


def test_running_node_worktree_is_never_removed(home):
    controller = Controller(home)
    checkout = home / 'agent-workspace' / 'src'
    base = _repo(checkout)
    make(controller, [('a', [])], {'max_nodes': 2, 'worktrees': True},
         source={'subpath': 'src', 'pre_integration_commit': base})
    store = controller.store
    path, _ = parallel.node_worktree(store, 'p', 'a', checkout, base)
    store.advance_decision('p', 0, dict(hypothesis='run', plan_patch={'update': [dict(node_id='a', state='running')]},
                                        expected_graph_rev=plan_get(store, 'p')['rev']))
    assert parallel.remove_node_worktrees(store, 'p', all_idle=True) == [] and path.exists()


def test_reopened_node_gets_a_fresh_worktree(home):
    controller = Controller(home)
    checkout = home / 'agent-workspace' / 'src'
    base = _repo(checkout)
    make(controller, [('a', [])], {'max_nodes': 2, 'worktrees': True},
         source={'subpath': 'src', 'pre_integration_commit': base})
    store = controller.store
    first, _ = parallel.node_worktree(store, 'p', 'a', checkout, base)
    (first / 'stale.txt').write_text('superseded work', encoding='utf-8')
    assert parallel.node_worktree(store, 'p', 'a', checkout, base)[0] == first  # same generation: same worktree
    controller.operator('p', 'reopen', 'a', 'start over')
    second, failure = parallel.node_worktree(store, 'p', 'a', checkout, base)
    assert failure is None and second != first and not (second / 'stale.txt').exists()
    assert second.name.rsplit('-', 1)[0] == 'a'  # cleanup still maps the folder to its node


def test_operator_notes_reach_the_node_they_target(home):
    controller = Controller(home)
    make(controller, [('a', []), ('b', [])], {'max_nodes': 2})
    controller.add_note('p', 'only for b', node_id='b')
    controller.add_note('p', 'for anyone')
    with pytest.raises(ValueError, match='Unknown plan node'):
        controller.add_note('p', 'nobody', node_id='zz')
    got = {}

    async def worker(request):
        query = json.loads(request.params['query'])
        node = query.get('node_id')
        got.setdefault(node, []).extend(query.get('operator_notes', []))
        await asyncio.sleep(0.05)
        if node:
            obs = controller.store.append_observation('p', dict(kind='measurement', values={'node_id': node}))
            rev = controller.store.get_task('p')['current_decision_rev']
            controller.store.advance_decision('p', rev, dict(
                hypothesis='done', plan_patch={'update': [dict(node_id=node, state='done', evidence_ids=[obs['obs_id']])]},
                expected_graph_rev=plan_get(controller.store, 'p')['rev']))
        else:
            end_run(controller.store)
        yield {'event': 'chat.final'}
    controller.facade = worker
    assert asyncio.run(controller.run('p'))['outcome'] == 'report_inconclusive'
    assert got['b'].count('only for b') == 1 and 'only for b' not in got.get('a', [])
    assert sum(notes.count('for anyone') for notes in got.values()) == 1  # one turn delivers an untargeted note


@pytest.mark.parametrize('exclusive, peak', [(None, 1), ({'a': ['checkout'], 'b': ['checkout']}, 1),
                                             ({'a': [], 'b': ['checkout']}, 2)])
def test_nodes_that_write_one_shared_checkout_never_run_at_once(home, exclusive, peak):
    """Without per-node worktrees the nodes share one checkout: a node holding it (the proof's exclusive map, or
    every node when there is no map) waits for the other; a read-only node runs alongside."""
    from test_parallel_dag import finishing_facade, max_concurrent
    controller = Controller(home)
    base = _repo(home / 'agent-workspace' / 'src')
    make(controller, [('a', []), ('b', [])], dict(max_nodes=2, **({'exclusive': exclusive} if exclusive else {})),
         source={'subpath': 'src', 'pre_integration_commit': base})
    controller.facade = finishing_facade(controller, delay=0.1)
    assert asyncio.run(controller.run('p'))['outcome'] == 'report_inconclusive'
    assert max_concurrent(events(controller)) == peak


def test_a_node_holds_the_checkout_from_its_start_until_it_is_done(home):
    """A node that takes several turns keeps the shared checkout between them: another writer waits until it is done,
    not just until its first turn ends."""
    from test_parallel_dag import bound, publish
    controller = Controller(home)
    base = _repo(home / 'agent-workspace' / 'src')
    make(controller, [('a', []), ('b', [])], dict(max_nodes=2), source={'subpath': 'src', 'pre_integration_commit': base})
    turns, log = {}, []

    async def facade(request):
        query = json.loads(request.params['query'])
        node = query.get('node_id')
        rev, graph_rev = query['decision_rev'], plan_get(controller.store, 'p')['rev']
        if node:
            turns[node] = turns.get(node, 0) + 1
            log.append((node, turns[node]))
            await asyncio.sleep(0.05)
            state = 'running' if turns[node] == 1 else 'done'  # each node needs two turns
            bound(node, lambda: publish(controller, node, rev, graph_rev, state=state))
        else:
            end_run(controller.store)
        yield {'event': 'chat.final'}
    controller.facade = facade
    assert asyncio.run(controller.run('p'))['outcome'] == 'report_inconclusive'
    first = log[0][0]
    assert log[:2] == [(first, 1), (first, 2)], log  # the other node started only after the first was done


def test_holds_takes_the_checkout_only_where_one_is_shared():
    task = dict(source={'subpath': 'src'}, constraints={'parallel': {'exclusive': {'a': ['checkout', 'builder']}}})
    a, b, build = dict(node_id='a'), dict(node_id='b', kind='inspect'), dict(node_id='c', kind='build')
    shared, own = parallel.holds(task, worktrees=False), parallel.holds(task, worktrees=True)
    assert shared(a) == {'checkout', 'builder'} and shared(b) == {'checkout'} and shared(build) == {'checkout', 'builder'}
    assert own(a) == {'builder'} and own(b) == set() and own(build) == {'builder'}
    assert parallel.holds(dict(task, source=None), worktrees=False)(b) == set()
    with pytest.raises(ValueError, match='exclusive'):
        parallel.holds(dict(constraints={'parallel': {'exclusive': {'a': 'checkout'}}}), worktrees=False)


def test_max_nodes_never_exceeds_what_the_proof_covers():
    with pytest.raises(ValueError, match='exceeds the proven max_parallel 2'):
        parallel.settings(dict(constraints={'parallel': {'max_nodes': 3, 'max_parallel': 2}}))
    assert parallel.settings(dict(constraints={'parallel': {'max_nodes': 2, 'max_parallel': 2}}))[0] == 2


def test_a_join_that_resolved_a_conflict_is_integrated_without_replaying_it(home):
    """The join's worker resolved b's conflicting diff on top of a's: below the join and in the task's integrated
    result, b's diff is replaced by the join's, never replayed on top of it."""
    from test_parallel_dag import _accept, _diff
    controller = Controller(home)
    checkout = home / 'agent-workspace' / 'src'
    base = _repo(checkout)
    make(controller, [('a', []), ('b', []), ('join', ['a', 'b']), ('after', ['join'])],
         {'max_nodes': 2, 'worktrees': True}, source={'subpath': 'src', 'pre_integration_commit': base})
    store = controller.store
    a, b = _diff('one\n', 'one from a\n', 'one.txt'), _diff('one\n', 'one from b\n', 'one.txt')
    _accept(store, 'a', a)
    _accept(store, 'b', b)
    # What node_worktree records for a join whose revised final resolves the conflict: a applied, b left unmerged.
    b_sha = hashlib.sha256(b).hexdigest()
    scheduler.host_record(store, 'p', parallel.MERGE_KIND, dict(
        node_id='join', outcome='merged', base=base, stamp='s', commit=base, applied=[dict(node_id='a')],
        unmerged=[dict(node_id='b', diff_sha256=b_sha, problem='does not apply')], resolving='obs-x'),
        by='controller', module='test', limitations='test')
    _accept(store, 'join', _diff('one from a\n', 'one from a and b\n', 'one.txt'))
    plan, _ = parallel.merge_plan(store, 'p', 'after', base)
    assert [p['node_id'] for p in plan] == ['a', 'join']
    path, failure = parallel.node_worktree(store, 'p', 'after', checkout, base, home / 'node-worktrees')
    assert failure is None and (path / 'one.txt').read_text() == 'one from a and b\n'
    parallel.integrate(store, 'p', checkout, base, home / 'node-worktrees')
    result = parallel.integration(store, 'p')  # only a result with a commit: the integration did not fail
    assert result and [x['node_id'] for x in result['applied']] == ['a', 'join']
    assert git(checkout, 'show', f'{result["commit"]}:one.txt') == 'one from a and b\n'

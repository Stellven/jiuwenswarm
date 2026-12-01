"""The controller loop for parallel task-graph execution (constraints.parallel.max_nodes > 1; see parallel.py).

An asyncio supervisor over the same guarantees as the serial loop in controller.py:

* every ready node (``scheduler.next_work`` runnable) gets its own worker session ``{task}-{node}-g{gen}`` bound to
  it (FACTORY_NODE_ID), up to ``max_nodes`` at once; a node with a queued or running job of its own waits for it,
  a task-level job (one that names no node) holds all dispatch as before;
* scheduler finalize and revise turns run per node and concurrently with the worker turns of other nodes (the
  scheduler runner is a subprocess, called off the event loop); turn tokens, outcomes and tries are as in the
  serial loop, so never-weaker finals, the admitted-final requirement and frozen dispatch bindings are unchanged;
* turns count against the task budget (``budget.max_turns``) and, per node, against
  ``constraints.parallel.node_max_turns``; a node whose STALL_TURNS consecutive turns changed nothing on it
  (``parallel.node_signature``) gets no more turns;
* an operator pause, a halt or a step checkpoint stops new dispatch; turns in flight finish, then the run stops;
* when no node can run and the run is not finished, one task-level turn (the serial message) lets the agent
  publish the task decision.
"""
from __future__ import annotations

import asyncio
import json

TASK_SESSION = '@task'


def _event(c, task_id, **values):
    with (c.home / 'sessions' / f'{task_id}.parallel.jsonl').open('a', encoding='utf-8') as out:
        out.write(json.dumps(dict(t=c.clock(), **values)) + '\n')


def node_notes(c, task_id, state, node_id):
    """The operator notes a node turn delivers: those for this node and those for no node in particular."""
    from .operator_notes import pending
    return [n for n in pending(c.home, task_id, state) if n.get('node_id') in (None, node_id)]


def node_message(c, task, state, item, checkout, first, notes=()):
    """The worker brief of one node turn: this node only."""
    from pathlib import Path
    task_id = task['task_id']
    current = c.store.get_task(task_id)
    from .taskgraph import plan_get
    message = dict(task_id=task_id, node_id=item['node_id'], decision_rev=current['current_decision_rev'],
                   graph_rev=plan_get(c.store, task_id)['rev'], evidence_cursor=current['evidence_cursor'],
                   node=item, remaining_budget=c._remaining(task, state),
                   parallel=('This session is bound to graph node ' + item['node_id'] + '. Other nodes run in other '
                             'sessions at the same time: work, check and publish for this node only (every call that '
                             'names another node is refused). A stale decision or plan revision is retried by the '
                             'host unless your node changed meanwhile; then read the plan again.'))
    if checkout:
        message['checkout'] = str(checkout)
        message['parallel'] += (' Your checkout is ' + str(checkout) + ': it holds the source base with the accepted '
                                'changes of every done predecessor committed; check your change there.')
    if 'worker_brief' not in item:  # a reopen for a merge conflict reaches nodes without a node contract too
        from .scheduler_actions import worker_brief_for
        from .taskgraph import plan_get as graph
        node = next((n for n in graph(c.store, task_id)['nodes'] if n['node_id'] == item['node_id']), None)
        said = worker_brief_for(c.store, task_id, node) if node else None
        if said:
            message['worker_brief'] = said
    unmerged = Path(str(checkout) + '.unmerged') if checkout else None
    if unmerged is not None and unmerged.is_dir():
        message['unmerged_diffs'] = sorted(str(p) for p in unmerged.iterdir())
        message['parallel'] += (' The scheduler revised this node after the diffs of its predecessors conflicted: the diffs '
                                'listed in unmerged_diffs did not apply; combine them into your change by hand.')
    if notes:
        message['operator_notes'] = [n['text'] for n in notes]
    if first:
        message.update(objective=task['objective'], operator_labels=task.get('operator_labels', {}),
                       resources=task.get('resources', {}),
                       instructions=Path(__file__).with_name('AGENT.md').read_text())
    return json.dumps(message, ensure_ascii=False, default=str)


async def _worker_turn(c, task_id, node_id, query, turn, session_id, checkout):
    """One worker turn: in process when a stream is injected (tests), else a node-bound worker subprocess."""
    if c.facade is not None:
        return await c._turn(task_id, query, turn, session_id)
    import sys
    payload = json.dumps(dict(home=str(c.home), task_id=task_id, node_id=node_id, query=query, turn=turn,
                              session_id=session_id, grants=c.grants, cwd=str(checkout) if checkout else None))
    process = await asyncio.create_subprocess_exec(sys.executable, '-m', 'jiuwenswarm.factory.node_worker',
                                                   stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
    try:
        out, _ = await process.communicate(payload.encode())
    except asyncio.CancelledError:
        process.kill()
        raise
    try:
        return json.loads(out.decode().strip().splitlines()[-1]).get('error')
    except (ValueError, IndexError):
        return 'NEW_SESSION_REQUIRED' if process.returncode else None


async def run_parallel(c, task_id, task, state, cap, per_node, worktrees):
    from . import scheduler as sched
    from . import scheduler_actions as actions
    from .controller import ACTIVE, STALL_TURNS, SESSION_ERRORS, SCHEDULER_TRIES, SCHEDULER_MIN_TURN_S, _call_runner
    from .operator_notes import pending
    from .taskgraph import plan_get
    from .parallel import holds, integrate, node_signature, node_attempts_active, node_worktree, remove_node_worktrees
    from .run_pause import current
    host = c.store
    nodes = state.setdefault('nodes', {})
    stuck = state.setdefault('parallel_stuck', {})
    merge_failed = state.setdefault('merge_failed', {})
    inflight = {}  # ('node'|'finalize'|'revise'|'task', node) -> asyncio.Task
    hold = holds(task, worktrees)  # resources a node holds from its start until it is done (the proven model)
    runner = c.scheduler
    if runner is None:
        from .scheduler_agent import run_subprocess as runner
    from .scheduler_agent import turn_seconds

    async def scheduler_turn(key, attempt, budget, **mode):
        turn = sched.issue_turn(host, task_id, key, attempt, deadline_s=turn_seconds(budget)[1], **mode)
        _event(c, task_id, event='scheduler.start', node=key, mode=mode.get('mode', 'finalize'))
        try:
            code = await asyncio.to_thread(_call_runner, runner, c.home, task_id, key, attempt=attempt,
                                           turn=turn['token'], timeout=budget, **mode)
        except Exception:  # noqa: BLE001 - the turn still gets its outcome
            code = 1
        _event(c, task_id, event='scheduler.end', node=key)
        return sched.close_turn(host, task_id, turn['turn_id'], code)

    def to_finalize(key):
        return any(i['node_id'] == key for i in sched.next_work(host, task_id).get('to_finalize', []))

    async def finalize(key):
        tries, outcomes = state.setdefault('finalize_tries', {}), state.setdefault('scheduler_outcomes', {})
        while tries.get(key, 0) < SCHEDULER_TRIES:
            if current(host, task_id):
                return
            if not to_finalize(key):  # reconciled: finalized by an earlier turn
                tries.pop(key, None)
                return
            budget = c._turn_budget(task, state)
            if budget is not None and budget < SCHEDULER_MIN_TURN_S:
                outcomes[key] = 'timeout'
                stuck[key] = 'timeout'
                return
            tries[key] = tries.get(key, 0) + 1
            c._save(task_id, state)
            ended = await scheduler_turn(key, tries[key], budget)
            outcomes[key] = ended['outcome']
            if not to_finalize(key):
                tries.pop(key, None)
                return
            if ended['outcome'] in ('owner_decision_needed', 'unavailable') or current(host, task_id):
                break
        if to_finalize(key) and not current(host, task_id):
            stuck[key] = outcomes.get(key, 'no outcome')

    async def revise(item):
        key, check = item['node_id'], item['check_id']
        tries, outcomes = state.setdefault('revise_tries', {}), state.setdefault('scheduler_outcomes', {})
        tag = f'{key}:{check}'
        while tries.get(tag, 0) < SCHEDULER_TRIES:
            if current(host, task_id) or not any(f['check_id'] == check for f in actions.failures(host, task_id)):
                return
            budget = c._turn_budget(task, state)
            if budget is not None and budget < SCHEDULER_MIN_TURN_S:
                outcomes[key] = 'timeout'
                return
            tries[tag] = tries.get(tag, 0) + 1
            c._save(task_id, state)
            ended = await scheduler_turn(key, tries[tag], budget, mode='revise', check_id=check)
            outcomes[key] = ended['outcome']
            c._scheduler_requests(task_id)
            if ended['outcome'] in {'revised', 'cc_requested', 'replan_requested', 'owner_decision_needed', 'unavailable'}:
                return

    async def node_turn(item, remaining):
        key = item['node_id']
        info = nodes.setdefault(key, dict(turns=0, idle=0, gen=0))
        checkout = None
        if worktrees:
            source = task['source']
            owned = c.home / 'agent-workspace' / source['subpath']
            checkout, failure = node_worktree(host, task_id, key, owned, source['pre_integration_commit'],
                                              c.home / 'node-worktrees')
            if failure:
                merge_failed[key] = dict(graph_rev=sched.next_work(host, task_id)['graph_rev'], record=failure['obs_id'])
                _event(c, task_id, event='merge.conflict', node=key, record=failure['obs_id'])
                c._save(task_id, state)
                return
        first = info['turns'] == 0 or info.pop('needs_context', False)
        info['turns'] += 1
        state['turns'] += 1
        turn = state['turns']
        notes = node_notes(c, task_id, state, key)  # claimed now so a sibling turn does not get them too
        state['operator_notes_delivered'] = sorted(set(state.get('operator_notes_delivered', []))
                                                   | {n['note_id'] for n in notes})
        c._save(task_id, state)
        before = node_signature(host, task_id, key)
        query = node_message(c, task, state, item, checkout, first, notes)
        _event(c, task_id, event='node.start', node=key, turn=turn)
        try:
            error = await asyncio.wait_for(_worker_turn(c, task_id, key, query, turn, f'{task_id}-{key}-g{info["gen"]}',
                                                        checkout), timeout=max(1, remaining))
        except asyncio.TimeoutError:
            error = 'RUNTIME_TIMEOUT'
        _event(c, task_id, event='node.end', node=key, turn=turn)
        if error in SESSION_ERRORS:
            info['gen'] += 1
            info['needs_context'] = True
        progressed = node_signature(host, task_id, key) != before or node_attempts_active(host, task_id, key, ACTIVE)
        info['idle'] = 0 if progressed else info['idle'] + 1
        c._save(task_id, state)

    async def task_turn(remaining):
        info = nodes.setdefault(TASK_SESSION, dict(turns=0, idle=0, gen=0))
        query = c._message(task, state)
        before = host.get_task(task_id)['current_decision_rev']
        state['turns'] += 1
        info['turns'] += 1
        state['missing_decision'], state['pending_turn_rev'] = True, before
        c._save(task_id, state)
        _event(c, task_id, event='task.start', turn=state['turns'])
        try:
            error = await asyncio.wait_for(c._turn(task_id, query, state['turns'], f'{task_id}-task-g{info["gen"]}')
                                           if c.facade is not None else
                                           _worker_turn(c, task_id, None, query, state['turns'],
                                                        f'{task_id}-task-g{info["gen"]}', None), timeout=max(1, remaining))
        except asyncio.TimeoutError:
            error = 'RUNTIME_TIMEOUT'
        _event(c, task_id, event='task.end', turn=state['turns'])
        if error in SESSION_ERRORS:
            info['gen'] += 1
            state['needs_context'] = True
        state['operator_notes_delivered'] = sorted(set(state.get('operator_notes_delivered', [])) | set(state.pop('pending_operator_note_ids', [])))
        state['missing_decision'] = host.get_task(task_id)['current_decision_rev'] == before
        state.pop('pending_turn_rev', None)
        started = any(a['state'] in ACTIVE for a in c._snapshot(task_id)['attempts'])
        state['idle_turns'] = state.get('idle_turns', 0) + 1 if state['missing_decision'] and not started else 0
        c._save(task_id, state)

    async def drain(timeout):
        done, _ = await asyncio.wait(set(inflight.values()), timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        for key, running in list(inflight.items()):
            if running in done:
                del inflight[key]
                running.result()  # a controller bug surfaces, as in the serial loop

    managed = set()

    def manage_nodes(reasons):
        """One run-manager turn per stuck or blocked node as soon as it stops (siblings keep running)."""
        fresh = [dict(checkpoint=f'{kind}:{n}:{c._last_turn(task_id, n)}', kind='reject', node_id=n, reason=why)
                 for n, (kind, why) in reasons.items()]
        fresh = [cp for cp in fresh if cp['checkpoint'] not in managed]
        if fresh:
            managed.update(cp['checkpoint'] for cp in fresh)
            c._manage(task_id, state, fresh)

    def finish(outcome):
        """End the run: integrate the done nodes' accepted diffs and remove the task's node worktrees (a paused run
        keeps the worktrees of nodes that may run again)."""
        if worktrees and task.get('source'):
            try:
                if outcome != 'paused':
                    source = task['source']
                    state['integration'] = (integrate(host, task_id, c.home / 'agent-workspace' / source['subpath'],
                                                      source['pre_integration_commit']) or {}).get('obs_id')
                removed = remove_node_worktrees(host, task_id, all_idle=outcome != 'paused')
                _event(c, task_id, event='worktrees.removed', paths=removed)
            except Exception as exc:  # noqa: BLE001 - cleanup never changes the run's outcome
                _event(c, task_id, event='worktrees.cleanup_failed', error=f'{type(exc).__name__}: {exc}'[:500])
        return c._finish(task_id, state, outcome)

    async def cancel_all():
        for running in inflight.values():
            running.cancel()
        await asyncio.gather(*inflight.values(), return_exceptions=True)
        inflight.clear()

    try:
        while True:
            c._scheduler_requests(task_id)
            remaining = c._remaining(task, state)
            if remaining['wall_clock_s'] <= 0:
                await cancel_all()
                return finish('partial')
            c._reconcile(task_id)
            stop = None
            if c._paused(task_id, state):
                stop = 'paused'
            elif not any(kind in {'finalize', 'revise'} for kind, _ in inflight):
                halted = c._halt(task_id, state)
                c._manage(task_id, state)
                if halted:
                    state['stop_reason'] = ('paused at a ' + halted[0]['reason'] if halted[0].get('step') else
                                            'halted for an operator: ' + '; '.join(h['reason'] for h in halted) + ' (HALT.md)')
                    stop = 'paused'
            if stop:  # no new dispatch; what is in flight finishes its current turn
                if inflight:
                    await drain(min(15, remaining['wall_clock_s']))
                    continue
                return finish(stop)
            if not inflight and c._terminal_ready(task_id) and not (state.get('operator_notes') or pending(c.home, task_id, state)):
                latest = max(c._snapshot(task_id)['decisions'], key=lambda d: d['rev'])
                c.store.validate_evidence(task_id, latest['evidence_ids'], task.get('constraints', {}).get('read_tasks', []))
                return finish(latest['action']['type'])
            sched.reconcile_turns(host, task_id, running={node for kind, node in inflight if kind in {'finalize', 'revise'}})
            work = sched.next_work(host, task_id)
            busy = {node for _, node in inflight}
            for item in work.get('to_finalize', []):
                key = item['node_id']
                if key not in busy and key not in stuck:
                    inflight[('finalize', key)] = asyncio.create_task(finalize(key))
                    busy.add(key)
            try:
                failed = actions.failures(host, task_id)
            except ValueError:
                failed = []
            for item in failed:
                if item['node_id'] not in busy and item['attempts'] < item['max_attempts'] and \
                        state.get('revise_tries', {}).get(f"{item['node_id']}:{item['check_id']}", 0) < SCHEDULER_TRIES:
                    inflight[('revise', item['node_id'])] = asyncio.create_task(revise(item))
                    busy.add(item['node_id'])
            task_jobs = any(a['state'] in ACTIVE and not (a.get('request') or {}).get('node_id')
                            for a in c._snapshot(task_id)['attempts'])
            workers = sum(kind == 'node' for kind, _ in inflight)
            # A node holds its resources while its turn runs, while it is running between turns and while it has
            # jobs in flight (a build outlives the turn that started it).
            graph_nodes = {n['node_id']: n for n in plan_get(host, task_id)['nodes']}
            occupied = {node for kind, node in inflight if kind == 'node'} | {
                key for key, n in graph_nodes.items()
                if n.get('state') == 'running' or node_attempts_active(host, task_id, key, ACTIVE)}
            held = {r: key for key in occupied if key in graph_nodes for r in hold(graph_nodes[key])}
            blocked = {}
            for item in work['runnable']:
                key = item['node_id']
                info = nodes.get(key, {})
                if key in busy:
                    continue
                if key in merge_failed and merge_failed[key]['graph_rev'] == work['graph_rev']:
                    blocked[key] = 'merge conflict: record ' + merge_failed[key]['record']
                elif info.get('idle', 0) >= STALL_TURNS:
                    blocked[key] = f'stalled: {STALL_TURNS} consecutive turns changed nothing on it'
                elif per_node is not None and info.get('turns', 0) >= per_node:
                    blocked[key] = f'used its {per_node} node turns'
                elif node_attempts_active(host, task_id, key, ACTIVE) or task_jobs:
                    continue
                elif remaining['turns'] <= 0 or workers >= cap:
                    continue
                elif any(held.get(r, key) != key for r in hold(graph_nodes.get(key, item))):
                    continue  # another running node holds its checkout or the builder; it waits for it
                else:
                    workers += 1
                    held.update({r: key for r in hold(graph_nodes.get(key, item))})
                    remaining['turns'] -= 1
                    inflight[('node', key)] = asyncio.create_task(node_turn(item, remaining['wall_clock_s']))
                    busy.add(key)
            if stuck or blocked:
                manage_nodes({**{k: ('blocked', v) for k, v in blocked.items()},
                              **{k: ('stuck', v) for k, v in stuck.items()}})
            if inflight:
                await drain(min(15, remaining['wall_clock_s']))
                continue
            # Nothing in flight and nothing dispatched.
            if stuck:
                state['stop_reason'] = ('paused: the scheduler could not finalize the node contract of '
                                        + ', '.join(f'{n} ({why})' for n, why in stuck.items())
                                        + ' (see the scheduler_turn_outcome and node_contract_refusal records)')
                return finish('paused')
            if any(a['state'] in ACTIVE for a in c._snapshot(task_id)['attempts']):
                await c.sleep(min(15, remaining['wall_clock_s']))
                c._save(task_id, state)
                continue
            if blocked and not work['delivered']:
                state['stop_reason'] = 'no node can run: ' + '; '.join(f'{k} ({v})' for k, v in blocked.items())
                return finish('partial')
            paused = c._paused_at(task_id)
            if paused:
                state['stop_reason'] = 'paused at ' + '; '.join(f'{k} ({v})' for k, v in paused.items())
                return finish('paused')
            if remaining['turns'] <= 0:
                return finish('partial')
            if state.get('idle_turns', 0) >= STALL_TURNS:
                state['stop_reason'] = f'stalled: {STALL_TURNS} consecutive turns without a decision or job'
                return finish('partial')
            inflight[('task', TASK_SESSION)] = asyncio.create_task(task_turn(remaining['wall_clock_s']))
            await drain(None)
    finally:
        await cancel_all()

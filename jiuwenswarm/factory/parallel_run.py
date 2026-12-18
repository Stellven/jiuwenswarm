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

from .run_pause import unworked_turns

TASK_SESSION = '@task'
ACTOR_INSTRUCTIONS = """# Factory node actor

Work on the node and final contract in this turn's message. Use the bound actor kits
to read capsule materials and call capabilities. Work within the assigned workspace.

Publish decisions and cite evidence with the Factory evidence capsule. Read the task
and graph for source inputs, dependencies, and decision and graph revisions. Keep
source changes scoped to this node. Start long jobs with the node ID and end the
turn while the jobs or checks run. Use status and recorded results on the next turn.

Submit a candidate to each bound capsule check, using selector cc:<capsule ID>, the
node ID, a step claim, and candidates keyed by the capsule's contracted outputs.
Use a checkout for a diff and refs for recorded evidence. Apply capsule repair
findings to the candidate and repeat the affected capsule checks.

After all capsule sign-offs pass for the current candidate, submit all contracted
output candidates together for selector node. The node verifier reports its
verdict to the scheduler. A failed verdict ends this attempt. With a passing
verdict, publish a graph update that cites it and every passing capsule sign-off,
along with any linked job attempts and evidence required by the node.

For a delivery node, use its bound lab capsule to compose and send the package
under the node ID. Keep its package and lab report evidence separate from the
decision to accept the results."""


def _event(c, task_id, **values):
    with (c.home / 'sessions' / f'{task_id}.parallel.jsonl').open('a', encoding='utf-8') as out:
        out.write(json.dumps(dict(t=c.clock(), **values)) + '\n')


def _last_node_starts(home, task_id):
    """Restore worker dispatch ordering from the existing task journal on resume."""
    starts = {}
    path = home / 'sessions' / f'{task_id}.parallel.jsonl'
    if path.exists():
        with path.open(encoding='utf-8') as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue  # An interrupted append does not change recorded starts.
                if row.get('event') == 'node.start' and isinstance(row.get('turn'), int):
                    starts[row['node']] = row['turn']
    return starts


def _oldest_ready_first(items, starts):
    """Give unserved nodes a slot first, then those waiting longest for another turn."""
    return sorted(items, key=lambda item: starts.get(item['node_id'], 0))


def node_notes(c, task_id, state, node_id):
    """The operator notes a node turn delivers: those for this node and those for no node in particular."""
    from .operator_notes import pending
    return [n for n in pending(c.home, task_id, state) if n.get('node_id') in (None, node_id)]


def _retained_handoff(host, task, node, graph_nodes, item, info):
    """Offer one handoff per changed candidate and final while the checker has no submission."""
    from .controller import STALL_TURNS
    from .node_check import current_checks, requests_for
    from .parallel import retained_work_digest

    identity = [item['final_contract'], item.get('generation')]
    if info.get('final') != identity or info.get('idle', 0) < STALL_TURNS:
        return None
    generation = item['generation']
    selectors = ['node'] + ['cc:' + row['cc'] for row in (node.get('check') or {}).get('ccs', [])]
    task_id = task['task_id']
    if any(request['generation'] == generation for selector in selectors
           for request in requests_for(host, task_id, node, selector)):
        return None
    if any(row.get('generation') == generation for row in current_checks(host, task_id, node, None)):
        return None
    digest = retained_work_digest(host, task_id, task, node, graph_nodes)
    return digest if digest and digest not in info.get('handoff_digests', ()) else None


def resumable_retained_work(controller, task, state):
    """Allow a previously partial run to reconsider unsubmitted retained work once."""
    from .controller import ACTIVE
    from .parallel import node_attempts_active, settings
    from .scheduler import next_work
    from .taskgraph import plan_get

    cap, per_node, worktrees = settings(task)
    if cap <= 1 or not worktrees:
        return False
    remaining = controller._remaining(task, state)
    if remaining['turns'] <= 0 or remaining['wall_clock_s'] <= 0:
        return False
    host, task_id = controller.store, task['task_id']
    graph = plan_get(host, task_id)['nodes']
    by_id = {node['node_id']: node for node in graph}
    for item in next_work(host, task_id)['runnable']:
        key = item['node_id']
        info = state.get('nodes', {}).get(key, {})
        if (key not in state.get('parallel_stuck', {}) and not node_attempts_active(host, task_id, key, ACTIVE)
                and (per_node is None or info.get('turns', 0) - len(unworked_turns(host, task_id, key)) < per_node)
                and _retained_handoff(host, task, by_id[key], graph, item, info)):
            return True
    return False


def node_message(c, task, state, item, checkout, first, notes=()):
    """The worker brief of one node turn: this node only."""
    from pathlib import Path
    from .lab_manager import custody_delivery
    task_id = task['task_id']
    from .scheduler import actor_kits, bind_dispatch
    from .taskgraph import plan_get
    graph = plan_get(c.store, task_id)
    node = next(n for n in graph['nodes'] if n['node_id'] == item['node_id'])
    binding = bind_dispatch(c.store, task_id, node)
    item = dict(item, actor_kits=actor_kits(c.store, binding))
    current = c.store.get_task(task_id)
    message = dict(task_id=task_id, node_id=item['node_id'], decision_rev=current['current_decision_rev'],
                   graph_rev=graph['rev'], evidence_cursor=current['evidence_cursor'],
                   node=item, remaining_budget=c._remaining(task, state),
                   scope=('Work, submit candidates, and publish for this node only. Re-read the plan when '
                          'the host reports a stale revision.'))
    if checkout:
        message['checkout'] = str(checkout)
    message['closure'] = ('Submit candidates for each bound capsule check and act on any repair findings. Then '
                          'submit every output candidate together to the one node verifier. Cite its passing '
                          'verdict and all current passing sign-offs in the decision that closes this node.')
    if review := item.get('node_verification'):
        message['closure'] = {
            'ready': ('The retained candidate has current passing capsule sign-offs. For that candidate, use '
                      'node.node_verification.call for factory.node_check.start after supplying any missing_candidates. '
                      'If you change the candidate, request new sign-offs for the affected outputs.'),
            'running': ('The node verifier is reviewing the signed candidate. Use node.node_verification.call '
                        'to check its status.'),
            'passed': 'Cite the passing verdict and sign-off IDs from node.node_verification in the done patch.',
        }[review['state']]
    unmerged = Path(str(checkout) + '.unmerged') if checkout else None
    if unmerged is not None and unmerged.is_dir():
        message['unmerged_diffs'] = sorted(str(p) for p in unmerged.iterdir())
        message['scope'] += (' The listed predecessor diffs did not apply. Reconcile them in this checkout '
                             'under the revised node contract.')
    if notes:
        message['operator_notes'] = [n['text'] for n in notes]
    try:
        from .scheduler_direct import build_agent_context
        from .final_binding import require_final
        _final = require_final(c.store, task_id, node['node_id'], purpose='agent context')['final'] if node.get('final_contract') else None
        message['agent_context'] = build_agent_context(c.store, task, node, _final)
    except Exception:
        pass
    if custody_delivery(task, node):
        from .lab_compiled_delivery import predecessor_attempts
        if attempts := predecessor_attempts(c.store, task_id, node['node_id']):
            message['compiled_build_attempts'] = attempts
            message['closure'] = ('Compose one retained Builder archive through Lab Manager using its v2 task pins. '
                                  'Send with a stable key and cite the custody evidence once blob transfer succeeds.')
        else:
            message['closure'] = ('Package the predecessor source diff and its pinned base with the Lab build recipe. '
                                  'Compose and send through the bound Lab Manager with a stable idempotency key. '
                                  'End the turn after confirmed publication. Scheduler closes from the custody '
                                  'receipt and the background collector ingests results.')
    if first:
        message.update(objective=task['objective'], operator_labels=task.get('operator_labels', {}),
                       resources=task.get('resources', {}),
                       instructions=message['closure'] if custody_delivery(task, node) else ACTOR_INSTRUCTIONS)
    return json.dumps(message, ensure_ascii=False, default=str)


async def _worker_turn(c, task_id, node_id, query, turn, session_id, checkout):
    """One worker turn: in process when a stream is injected (tests), else a node-bound worker subprocess."""
    if c.facade is not None:
        return await c._turn(task_id, query, turn, session_id, node_id=node_id)
    import sys
    payload = json.dumps(dict(home=str(c.home), task_id=task_id, node_id=node_id, query=query, turn=turn,
                              session_id=session_id, grants=c.grants, cwd=str(checkout) if checkout else None))
    process = await asyncio.create_subprocess_exec(sys.executable, '-m', 'jiuwenswarm.factory.node_worker',
                                                   stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
    try:
        out, _ = await process.communicate(payload.encode())
    except asyncio.CancelledError:
        if process.returncode is None:
            process.kill()
        await process.wait()
        raise
    try:
        return json.loads(out.decode().strip().splitlines()[-1]).get('error')
    except (ValueError, IndexError):
        return 'NEW_SESSION_REQUIRED'


async def serial_node_turn(c, task, state, item, timeout):
    """Dispatch one actor turn with the same profile and repair reservation used in parallel."""
    from .controller import SESSION_ERRORS
    from .parallel import node_signature
    from .scheduler_actions import record_fix_turn

    task_id, key = task['task_id'], item['node_id']
    info = state.setdefault('nodes', {}).setdefault(key, dict(turns=0, gen=0))
    identity = [item['final_contract'], item.get('generation')]
    resumed = state.pop('needs_context', False)
    if info.get('final') != identity or resumed:
        info.update(final=identity, gen=info['gen'] + 1, needs_context=True)
    notes = node_notes(c, task_id, state, key)
    checkout = c.home / 'agent-workspace' / task['source']['subpath'] if task.get('source', {}).get('subpath') else None
    fresh = info.pop('needs_context', False)
    message = json.loads(node_message(c, task, state, item, checkout, fresh, notes))
    observations = []
    if fresh and info['turns']:
        observations.append('This is a NEW agent session. Recover progress from the contract and evidence.')
    if info.get('missing_decision'):
        observations.append('Previous turn ended without publishing a new decision revision.')
    if observations:
        message['host_observation'] = ' '.join(observations)
    legacy_notes = state.get('operator_notes', [])
    if legacy_notes:
        message['operator_notes'] = legacy_notes + message.get('operator_notes', [])
    query = json.dumps(message, ensure_ascii=False)
    decision_rev = message['decision_rev']
    repairs = item.get('capsule_repairs', {})
    preflight = repairs.get('host_preflight') or repairs.get('scheduler_exhaustion')
    if preflight and not c._reserve_source_preflight(task, state, item):
        return
    info['turns'] += 1
    state['turns'] += 1
    turn = state['turns']
    c._save(task_id, state)
    if not preflight:
        record_fix_turn(c.store, task_id, item, turn)
    before = node_signature(c.store, task_id, key)
    try:
        session = f'{task_id}-{key}-g{info["gen"]}'
        worker = _worker_turn(c, task_id, key, query, turn, session, checkout)
        error = await c._await_turn(task_id, worker, max(1, timeout))
    except asyncio.TimeoutError:
        error = 'RUNTIME_TIMEOUT'
    if error == 'ACTOR_UNAVAILABLE':
        return
    info['missing_decision'] = c.store.get_task(task_id)['current_decision_rev'] == decision_rev
    if legacy_notes:
        state.pop('operator_notes', None)
    if error in SESSION_ERRORS:
        info['gen'] += 1
        info['needs_context'] = True
        info['turn_failed_streak'] = info.get('turn_failed_streak', 0) + 1
    else:
        info['turn_failed_streak'] = 0
    state['operator_notes_delivered'] = sorted(set(state.get('operator_notes_delivered', []))
                                               | {n['note_id'] for n in notes})
    if error in SESSION_ERRORS and info['missing_decision'] and info['turn_failed_streak'] >= 2:
        state['idle_turns'] = state.get('idle_turns', 0) + 1
    else:
        state['idle_turns'] = 0 if item.get('capsule_repairs') or node_signature(c.store, task_id, key) != before else state.get('idle_turns', 0) + 1
    c._save(task_id, state)


async def run_parallel(c, task_id, task, state, cap, per_node, worktrees):
    from . import scheduler as sched
    from . import scheduler_actions as actions
    from .controller import ACTIVE, STALL_TURNS, SESSION_ERRORS
    from .operator_notes import pending
    from .taskgraph import plan_get
    from .parallel import holds, integrate, node_signature, node_attempts_active, node_worktree, remove_node_worktrees
    from .run_pause import current
    host = c.store
    nodes = state.setdefault('nodes', {})
    last_node_starts = _last_node_starts(c.home, task_id)
    stuck = state.setdefault('parallel_stuck', {})
    merge_failed = state.setdefault('merge_failed', {})
    inflight = {}  # ('node'|'direct'|'finalize'|'revise'|'task', node) -> asyncio.Task
    direct_dispatches = {}
    direct_fallbacks = {}
    hold = holds(task, worktrees)  # resources a node holds from its start until it is done (the proven model)
    runner = c.scheduler

    async def scheduler_node(key, check=None):
        for turn_id, kwargs in c._scheduler_turns(task_id, state, key, check):
            _event(c, task_id, event='scheduler.start', node=key, mode=kwargs.get('mode', 'finalize'))
            if runner is None:
                from .scheduler_agent import async_subprocess
                try:
                    code, error = await async_subprocess(c.home, task_id, key, **kwargs), None
                except OSError as exc:
                    code, error = None, str(exc)
            else:
                code, error = await asyncio.to_thread(c._scheduler_runner_result, runner, task_id, key, **kwargs)
            _event(c, task_id, event='scheduler.end', node=key)
            c._end_scheduler_turn(task_id, state, key, turn_id, code, error)
        c._save(task_id, state)

    async def node_turn(item, remaining, handoff=None):
        key = item['node_id']
        info = nodes.setdefault(key, dict(turns=0, idle=0, gen=0))
        checkout = None
        if worktrees:
            source = task['source']
            owned = c.home / 'agent-workspace' / source['subpath']
            checkout, failure = node_worktree(host, task_id, key, owned, source['pre_integration_commit'])
            if failure:
                merge_failed[key] = dict(graph_rev=sched.next_work(host, task_id)['graph_rev'], record=failure['obs_id'])
                _event(c, task_id, event='merge.conflict', node=key, record=failure['obs_id'])
                c._save(task_id, state)
                return
        identity = (item['final_contract'], item.get('generation'))
        fresh = info.get('final') != list(identity)
        if fresh:
            info.update(final=list(identity), gen=info['gen'] + 1, idle=0, handoff_digests=[])
        if handoff:
            info['gen'] += 1
            info['needs_context'] = True
            info.setdefault('handoff_digests', []).append(handoff)
            item = dict(item, retained_handoff=dict(
                digest=handoff, reason='The current checkout has unsubmitted work under this final.',
                action=('Inspect the retained changes. Submit the existing candidate to its first required check '
                        'when it meets the node contract. If incomplete, make the smallest correction needed for '
                        'that handoff. Keep the current scope and report concrete blockers.')))
        repairs = item.get('capsule_repairs', {})
        preflight = repairs.get('host_preflight') or repairs.get('scheduler_exhaustion')
        if preflight and not c._reserve_source_preflight(task, state, item):
            return
        first = fresh or info['turns'] == 0 or info.pop('needs_context', False)
        info['turns'] += 1
        state['turns'] += 1
        turn = state['turns']
        notes = node_notes(c, task_id, state, key)  # claimed now so a sibling turn does not get them too
        previous_notes = set(state.get('operator_notes_delivered', []))
        claimed_notes = {n['note_id'] for n in notes} - previous_notes
        state['operator_notes_delivered'] = sorted(previous_notes | claimed_notes)
        c._save(task_id, state)
        before = node_signature(host, task_id, key)
        query = node_message(c, task, state, item, checkout, first, notes)
        if not preflight:
            actions.record_fix_turn(host, task_id, item, turn)
        _event(c, task_id, event='node.start', node=key, turn=turn, **({'retained_handoff': handoff} if handoff else {}))
        last_node_starts[key] = turn
        try:
            error = await asyncio.wait_for(_worker_turn(c, task_id, key, query, turn, f'{task_id}-{key}-g{info["gen"]}',
                                                        checkout), timeout=max(1, remaining))
        except asyncio.TimeoutError:
            error = 'RUNTIME_TIMEOUT'
        _event(c, task_id, event='node.end', node=key, turn=turn)
        if error == 'ACTOR_UNAVAILABLE':
            info['gen'] += 1
            info['needs_context'] = True
            state['operator_notes_delivered'] = sorted(set(state['operator_notes_delivered']) - claimed_notes)
            c._save(task_id, state)
            return
        if error in SESSION_ERRORS:
            info['gen'] += 1
            info['needs_context'] = True
        progressed = node_signature(host, task_id, key) != before or node_attempts_active(host, task_id, key, ACTIVE)
        info['idle'] = 0 if progressed or item.get('capsule_repairs') else info['idle'] + 1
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
        if error == 'ACTOR_UNAVAILABLE':
            return
        if error in SESSION_ERRORS:
            info['gen'] += 1
            state['needs_context'] = True
        state['operator_notes_delivered'] = sorted(set(state.get('operator_notes_delivered', [])) | set(state.pop('pending_operator_note_ids', [])))
        state['missing_decision'] = host.get_task(task_id)['current_decision_rev'] == before
        state.pop('pending_turn_rev', None)
        started = any(a['state'] in ACTIVE for a in c._snapshot(task_id)['attempts'])
        state['idle_turns'] = state.get('idle_turns', 0) + 1 if state['missing_decision'] and not started else 0
        c._save(task_id, state)

    def run_direct(node):
        from .scheduler_direct import execute_direct_node
        from .store import Store

        with Store(host.home) as worker_store:
            return execute_direct_node(worker_store, task_id, node)

    async def drain(timeout):
        done, _ = await asyncio.wait(set(inflight.values()), timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        for key, running in list(inflight.items()):
            if running in done:
                del inflight[key]
                result = running.result()  # a controller bug surfaces, as in the serial loop
                kind, node_id = key
                if kind == 'direct':
                    dispatch = direct_dispatches.pop(node_id)
                    if result:
                        state['idle_turns'] = 0
                        _event(c, task_id, event='node.direct', node=node_id, mode=result.get('mode'))
                        c._save(task_id, state)
                    else:
                        direct_fallbacks[node_id] = dispatch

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
        """Integrate accepted diffs and retain unfinished worktrees for resumable outcomes."""
        if worktrees and task.get('source'):
            try:
                if outcome != 'paused':
                    source = task['source']
                    state['integration'] = (integrate(host, task_id, c.home / 'agent-workspace' / source['subpath'],
                                                      source['pre_integration_commit']) or {}).get('obs_id')
                removed = remove_node_worktrees(host, task_id, all_idle=outcome not in {
                    'paused', 'partial', 'report_inconclusive', 'stop_missing_prerequisite',
                })
                _event(c, task_id, event='worktrees.removed', paths=removed)
            except Exception as exc:  # noqa: BLE001 - cleanup never changes the run's outcome
                _event(c, task_id, event='worktrees.cleanup_failed', error=f'{type(exc).__name__}: {exc}'[:500])
        return c._finish(task_id, state, outcome)

    async def cancel_all():
        for (kind, _), running in inflight.items():
            if kind != 'direct':
                running.cancel()  # Direct writes finish before we release controller ownership.
        await asyncio.gather(*inflight.values(), return_exceptions=True)
        inflight.clear()

    try:
        while True:
            if actions.run_end(host, task_id):
                await cancel_all()
                sched.reconcile_turns(host, task_id)
                return c._scheduler_end(task_id, state)
            if not inflight:
                c._scheduler_requests(task_id, state)
            remaining = c._remaining(task, state)
            if remaining['wall_clock_s'] <= 0:
                await cancel_all()
                c._recover_source_preflights(task, state)
                return finish('paused' if c._paused(task_id, state) else 'partial')
            c._reconcile(task_id)
            if c._paused(task_id, state):
                if inflight:
                    await drain(min(15, remaining['wall_clock_s']))
                    continue
                return finish('paused')
            if not inflight and c._custody_complete(task):
                return finish('delivered')
            sched.reconcile_turns(host, task_id, running={node for kind, node in inflight if kind in {'finalize', 'revise'}})
            if current(host, task_id):
                continue  # reconciling an interrupted turn can expose a host validation error
            if c._halt_failed_runs(task_id, state):
                while inflight:
                    remaining = c._remaining(task, state)['wall_clock_s']
                    if remaining <= 0:
                        await cancel_all()
                        break
                    await drain(min(15, remaining))
                return finish('paused')
            _pre_nodes = {n['node_id']: n for n in plan_get(host, task_id)['nodes']}
            admitted_finalize = set()
            for kind, key in list(inflight):
                if kind == 'finalize' and _pre_nodes.get(key, {}).get('final_contract'):
                    sched.seal_admitted_turn(host, task_id, key)
                    admitted_finalize.add(key)
            busy = {key for kind, key in inflight if not (kind == 'finalize' and key in admitted_finalize)}
            if TASK_SESSION not in busy and actions.complete_verified_node(
                    host, task_id, busy=busy, stepped=state.get('stepped', ())):
                state['idle_turns'] = 0
                continue
            checking, failed_retries = actions.retry_check_errors(host, task_id, busy)
            if current(host, task_id):
                continue  # Recovery may have recorded a task-wide infrastructure pause.
            busy.update(checking)
            actions.close_failed_attempts(host, task_id, busy)
            c._recover_source_preflights(task, state, busy)
            if current(host, task_id):
                continue
            failures = actions.failures(host, task_id)
            for item in failures:
                key = item['node_id']
                if key in busy or key in stuck:
                    continue
                if item['check_id'] in failed_retries or item['attempts'] >= item['max_attempts']:
                    # Reconcile recovered checks and record exhausted attempts before evaluating generic halts.
                    inflight['revise', key] = asyncio.create_task(scheduler_node(key, item['check_id']))
                    busy.add(key)
            if not checking and not any(kind in {'finalize', 'revise'} for kind, _ in inflight):
                halted = c._halt(task_id, state)
                c._manage(task_id, state)
                if halted:
                    state['stop_reason'] = ('paused at a ' + halted[0]['reason'] if halted[0].get('step') else
                                            'halted for an operator: ' + '; '.join(h['reason'] for h in halted) + ' (HALT.md)')
                    if inflight:
                        await drain(min(15, remaining['wall_clock_s']))
                        continue
                    return finish('paused')
            if not inflight and not checking and c._terminal_ready(task_id) and not (
                    state.get('operator_notes') or pending(c.home, task_id, state)):
                latest = max(c._snapshot(task_id)['decisions'], key=lambda d: d['rev'])
                c.store.validate_evidence(task_id, latest['evidence_ids'], task.get('constraints', {}).get('read_tasks', []))
                return finish(latest['action']['type'])
            work = sched.next_work(host, task_id)
            if c._auto_finalize_enabled(task) and sched.auto_finalize_ready(
                    host, task_id, busy=busy, stuck=stuck, work=work):
                state['idle_turns'] = 0
                work = sched.next_work(host, task_id)
            for item in work.get('to_finalize', []):
                key = item['node_id']
                if key not in busy and key not in stuck and ('finalize', key) not in inflight:
                    inflight[('finalize', key)] = asyncio.create_task(scheduler_node(key))
                    busy.add(key)
            for item in failures:
                key = item['node_id']
                if key not in busy and key not in stuck:
                    inflight['revise', key] = asyncio.create_task(scheduler_node(key, item['check_id']))
                    busy.add(key)
            task_jobs = any(a['state'] in ACTIVE and not (a.get('request') or {}).get('node_id')
                            for a in c._snapshot(task_id)['attempts'])
            workers = sum(kind in {'node', 'direct'} for kind, _ in inflight)
            # A node holds its resources while its turn runs, while it is running between turns and while it has
            # jobs in flight (a build outlives the turn that started it).
            graph_nodes = {n['node_id']: n for n in plan_get(host, task_id)['nodes']}
            occupied = {node for kind, node in inflight if kind in {'node', 'direct'}} | {
                key for key, n in graph_nodes.items()
                if n.get('state') == 'running' or node_attempts_active(host, task_id, key, ACTIVE)}
            held = {r: key for key in occupied if key in graph_nodes for r in hold(graph_nodes[key])}
            pending_checks = actions.pending_decisions(host, task_id, busy)
            from .lab_manager import pending_reports
            pending_lab = pending_reports(host, task_id, work['runnable'])
            blocked = {}
            graph_rows = list(graph_nodes.values())
            for item in _oldest_ready_first(work['runnable'], last_node_starts):
                key = item['node_id']
                info = nodes.get(key, {})
                handoff = None
                if key in busy or key in pending_checks or key in pending_lab:
                    continue
                if key in merge_failed and merge_failed[key]['graph_rev'] == work['graph_rev']:
                    blocked[key] = 'merge conflict: record ' + merge_failed[key]['record']
                elif key in stuck:
                    continue
                elif per_node is not None and info.get('turns', 0) - len(unworked_turns(host, task_id, key)) >= per_node:
                    blocked[key] = f'used its {per_node} node turns'
                elif (info.get('final') == [item['final_contract'], item.get('generation')]
                      and info.get('idle', 0) >= STALL_TURNS
                      and not (worktrees and (handoff := _retained_handoff(
                          host, task, graph_nodes[key], graph_rows, item, info)))):
                    blocked[key] = f'stalled: {STALL_TURNS} consecutive turns changed nothing on it'
                elif node_attempts_active(host, task_id, key, ACTIVE) or task_jobs:
                    continue
                elif remaining['turns'] <= 0 or workers >= cap:
                    continue
                elif any(held.get(r, key) != key for r in hold(graph_nodes.get(key, item))):
                    continue  # another running node holds its checkout or the builder; it waits for it
                else:
                    workers += 1
                    held.update({r: key for r in hold(graph_nodes[key])})
                    busy.add(key)
                    dispatch = (item['final_contract'], item.get('generation'))
                    from .scheduler_direct import is_direct_combine_cdr_node
                    if ((graph_nodes[key]['kind'] in {'inspect', 'deliver'}
                         or is_direct_combine_cdr_node(host, task_id, graph_nodes[key]))
                            and direct_fallbacks.get(key) != dispatch
                            and not any(item.get('capsule_repairs', {}).get(kind)
                                        for kind in ('scheduler_exhaustion', 'host_preflight'))):
                        direct_dispatches[key] = dispatch
                        inflight['direct', key] = asyncio.create_task(asyncio.to_thread(run_direct, graph_nodes[key]))
                        continue
                    direct_fallbacks.pop(key, None)
                    remaining['turns'] -= 1
                    inflight['node', key] = asyncio.create_task(node_turn(item, remaining['wall_clock_s'], handoff))
            if stuck or blocked:
                manage_nodes({**{k: ('blocked', v) for k, v in blocked.items()},
                              **{k: ('stuck', v) for k, v in stuck.items()}})
            if inflight:
                has_open_finalize = any(
                    kind == 'finalize' and key not in admitted_finalize for kind, key in inflight
                )
                wait_cap = 0.25 if has_open_finalize else 15
                await drain(min(wait_cap, remaining['wall_clock_s']))
                continue
            # Nothing in flight and nothing dispatched.
            if checking or pending_checks:
                await c.sleep(min(1, remaining['wall_clock_s']))
                continue
            if pending_lab:
                await c.sleep(min(5, remaining['wall_clock_s']))
                continue
            if any(a['state'] in ACTIVE for a in c._snapshot(task_id)['attempts']):
                await c.sleep(min(1, remaining['wall_clock_s']))
                c._save(task_id, state)
                continue
            if await c._wait_for_cc(task_id, state, remaining['wall_clock_s'], work):
                continue
            if blocked and not work['delivered']:
                state['stop_reason'] = 'no node can run: ' + '; '.join(f'{k} ({v})' for k, v in blocked.items())
                return finish('partial')
            if stuck:
                state['stop_reason'] = c._stuck_reason(state)
                return finish('paused')
            paused = c._paused_at(task_id)
            if paused:
                state['stop_reason'] = 'paused at ' + '; '.join(f'{k} ({v})' for k, v in paused.items())
                return finish('paused')
            if remaining['turns'] <= 0:
                return finish('partial')
            if state.get('idle_turns', 0) >= STALL_TURNS:
                state['stop_reason'] = f'stalled: {STALL_TURNS} consecutive turns without a decision or job'
                return finish('partial')
            if any(f['node_id'] not in stuck for f in actions.failures(host, task_id, include_running=True)) and (
                    host.get_task(task_id).get('current_decision_rev', 0) > 0):
                continue  # A background review settled after this iteration's Scheduler scan.
            inflight[('task', TASK_SESSION)] = asyncio.create_task(task_turn(remaining['wall_clock_s']))
            await drain(None)
    finally:
        await cancel_all()

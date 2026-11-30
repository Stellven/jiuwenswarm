"""What the scheduler agent may do after a node's check fails: revise the node's final, ask for a capsule, replan.

When a node's verifier fails an output (or a blocking reviewer does), the controller runs the scheduler agent for
that node again (a ``revise`` turn, scheduler_agent.py) with the failure in its brief: the failed checks and their
evidence, the diff, the capsule verifier output, the node's earlier finals and revisions, its attempts and the fix
notes so far. The agent may then, each action checked by control code here and recorded with ``by``:

* ``revise`` (``revise_final``): admit revision n+1 of the node's final contract for the next attempt: a more
  specific method, another or an added capsule, more guidance or criteria. It is checked against the node's
  PRELIMINARY contract exactly like a first final (never weaker; weakening goes to the planner) and must differ from
  every earlier final of the node contract. The node restarts (earlier attempts and checks stay recorded and stop
  counting), the new final is pinned, and its dispatch binding is frozen at the next dispatch. A structured
  ``worker_brief`` (what failed, evidence ids, what to change, capsule method sections to follow) reaches the worker
  in ``next_work`` on its next turn. Bounded: ``constraints.scheduler.max_node_attempts`` (default 3) finals per
  node attempt chain; after that the node stays failed and the halt policy stops the run for the operator.
* ``cc_request`` (``request_cc``): ask for a capsule fix, a revised capsule or a new one. The request is recorded
  (kind fix|revise|new, the target capsule and version or the needed capability, evidence, why), the node is held
  "awaiting CC", and the request goes to the CC factory seam: ``FACTORY_CC_FACTORY`` names a command that receives
  the request JSON on stdin. Without one the request is written to FACTORY_HOME/CC_REQUESTS.md for the operator.
  ``poll_cc_requests`` (the controller, every loop) releases and restarts the node when a new release of the target
  capsule appears (its content digest changed) or, for a new capsule, when the catalog gains one; an operator
  release resolves it too.
* ``replan`` (``request_replan``): the plan is wrong (repeated failures a node-level change cannot fix, a wrong
  decomposition, a missing node). The request is recorded and the run pauses. ``run_replans`` (the controller) then
  calls the replanning seam ``FACTORY_REPLANNER=module:function`` as ``function(task, contract, node_contracts,
  request)``; it returns ``{"contract_revision": "<checked-in revision name>"}`` (new preliminary node contracts)
  and the factory applies it with the operator revise machinery (``taskgraph.operator_revise``: one atomic graph
  revision; done nodes whose contracts survive are kept). Without a replanner the request is written to
  FACTORY_HOME/REPLAN.md. The run stays paused until the operator resumes it.

* ``reopen`` (``reopen_for_merge``, parallel execution with worktrees): the accepted diffs of a join's predecessors
  did not combine (a ``node_merge`` conflict record, parallel.py). The open conflict is a revise candidate of the
  join (``failures``, kind merge). The scheduler may reopen one predecessor named in the conflict with a structured
  ``worker_brief`` (what conflicts, what to change): the predecessor and its descendants go back to proposed, the
  predecessor is finalized again as usual and the brief reaches its worker; once its new diff is accepted the join
  merges again. It may instead ``revise`` the join's final (the join then runs with the diffs that apply and the
  conflicting ones handed to its worker), request a capsule or a replan. Bounded like a revision: the join's
  revisions plus its merge reopens count against ``max_node_attempts``.

The scheduler never passes a check, changes a verifier, its inputs or the gate, or excuses a failure: none of these
actions touches a node check, a verifier's pinned inputs (beyond what never-weaker admits) or an attempt record.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import subprocess
import time

MODULE = 'jiuwenswarm.factory.scheduler_actions'
REVISION_KIND = 'node_final_revision'
CC_REQUEST_KIND, CC_RESOLVED_KIND = 'cc_request', 'cc_request_resolved'
REPLAN_KIND, REPLAN_DONE_KIND = 'replan_request', 'replan_result'
MERGE_REOPEN_KIND = 'merge_reopen'
DEFAULT_MAX_ATTEMPTS = 3
CC_KINDS = ('fix', 'revise', 'new')
AWAITING_CC = 'awaiting CC: '
TEXT_MAX = 4000
BRIEF_FIELDS = {'what_failed', 'what_to_change', 'evidence_ids', 'cc_sections'}


def _host(store):
    return getattr(store, '_store', store)


def host_record(host, task_id, kind, values, **how):
    from .scheduler import host_record as record
    return record(host, task_id, kind, values, **how)


def _records(host, task_id, kind):
    from .scheduler import _host_records
    return _host_records(host, task_id, kind)


def max_attempts(task):
    value = ((task.get('constraints') or {}).get('scheduler') or {}).get('max_node_attempts', DEFAULT_MAX_ATTEMPTS)
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 1 else DEFAULT_MAX_ATTEMPTS


def revisions(host, task_id, node_id):
    """The node's final revisions after failed checks, oldest first."""
    return [dict(v, obs_id=o) for o, v, _ in _records(host, task_id, REVISION_KIND) if v.get('node_id') == node_id]


def attempts_used(host, task_id, node_id):
    """Final contracts this node has run under in its revision chain: the first final plus each revision."""
    return 1 + len(revisions(host, task_id, node_id))


def latest_failure(host, task_id, node):
    """The failed check that decides the node now: per output, the latest finished check of the node's current
    generation; the most recent of those that failed (a failing verifier or a blocking reviewer), else None."""
    from .node_check import current_checks
    latest = {}
    for index, check in enumerate(current_checks(host, task_id, node, None)):  # oldest first
        if check.get('state') == 'finished':
            latest[check.get('output', 'change')] = (index, check)
    failed = [item for item in latest.values() if not item[1].get('passed')]
    return max(failed, key=lambda item: item[0])[1] if failed else None


def _active(host, task_id, node_id):
    rows = host._db.execute("SELECT request FROM attempts WHERE task_id=? AND state IN ('queued', 'running')", (task_id,))
    return any(json.loads(r or '{}').get('node_id') == node_id for (r,) in rows)


def merge_reopens(host, task_id, node_id):
    """Predecessor reopens the scheduler made for this join's merge conflicts, oldest first."""
    return [dict(v, obs_id=o) for o, v, _ in _records(host, task_id, MERGE_REOPEN_KIND) if v.get('node_id') == node_id]


def _used(host, task_id, node_id):
    """A node's attempt chain: its finals (first plus revisions) and the predecessor reopens made for it."""
    return attempts_used(host, task_id, node_id) + len(merge_reopens(host, task_id, node_id))


def failures(store, task_id):
    """Revise candidates: finalized live nodes whose latest current check failed, with no job running for them, and
    nodes whose predecessor diffs conflict at the merge (kind merge; check_id is the node_merge record)."""
    from .parallel import open_conflict
    from .scheduler import _contracts, _graph, is_finalized
    host = _host(store)
    task = host.get_task(task_id)
    contracts = _contracts(host, task)
    out = []
    for node in _graph(host, task_id)['nodes']:
        conflict = open_conflict(host, task_id, node['node_id'], node)
        if conflict is not None and not _active(host, task_id, node['node_id']):
            out.append(dict(node_id=node['node_id'], check_id=conflict['obs_id'], output='merge', kind='merge',
                            attempts=_used(host, task_id, node['node_id']), max_attempts=max_attempts(task)))
            continue
        if node['state'] in {'done', 'cancelled', 'superseded', 'running'} or node.get('hold') \
                or not is_finalized(contracts, node):
            continue
        failed = latest_failure(host, task_id, node)
        if failed is None or _active(host, task_id, node['node_id']):
            continue
        out.append(dict(node_id=node['node_id'], check_id=failed['obs_id'], output=failed.get('output', 'change'),
                        attempts=attempts_used(host, task_id, node['node_id']), max_attempts=max_attempts(task)))
    return out


def worker_brief_for(host, task_id, node):
    """The scheduler's brief for the worker on this node's current final (from its latest revision) or on its current
    generation (a reopen for a merge conflict at a join after it), or None."""
    for obs_id, values, _ in reversed(_records(host, task_id, MERGE_REOPEN_KIND)):
        if values.get('predecessor') == node['node_id'] and node.get('checks_after') \
                and values.get('generation') == node.get('checks_after'):
            return dict(values['worker_brief'], merge_conflict=values['conflict'], join=values['node_id'], record=obs_id)
    for item in reversed(revisions(host, task_id, node['node_id'])):
        if item.get('digest') == node.get('final_contract'):
            return dict(item.get('worker_brief') or {}, revision=item.get('revision'), failed_check=item.get('failed_check'),
                        record=item['obs_id']) if item.get('worker_brief') else None
    return None


def _evidence_problems(host, task_id, ids, label):
    if not isinstance(ids, list) or not ids or len(ids) > 32 or not all(isinstance(i, str) and i for i in ids):
        return [f'{label}: evidence_ids lists 1 to 32 record ids of this task']
    found = []
    for record_id in ids:
        try:
            host.read(task_id, record_id)
        except Exception:  # noqa: BLE001 - not a record of this task
            found.append(f'{label}: no record {record_id} in this task')
    return found


def _text(value):
    return isinstance(value, str) and value.strip() and len(value) <= TEXT_MAX


def worker_brief_problems(host, task_id, brief):
    if brief is None:
        return []
    if not isinstance(brief, dict) or set(brief) - BRIEF_FIELDS:
        return ['worker_brief has what_failed, what_to_change, evidence_ids and cc_sections only']
    found = [] if _text(brief.get('what_failed')) and _text(brief.get('what_to_change')) else \
        [f'worker_brief: what_failed and what_to_change are text of 1 to {TEXT_MAX} characters']
    found += _evidence_problems(host, task_id, brief.get('evidence_ids'), 'worker_brief')
    sections = brief.get('cc_sections', [])
    if not isinstance(sections, list) or not all(isinstance(s, dict) and set(s) <= {'cc', 'path', 'section'}
                                                 and isinstance(s.get('cc'), str) for s in sections):
        found.append('worker_brief: cc_sections lists {cc, path?, section?} items')
    else:
        from .scheduler import catalog
        known = catalog()
        found += [f'worker_brief: unknown capsule {s["cc"]}' for s in sections if s['cc'] not in known]
    return found


def _turn_state(host, task, task_id, node, graph, prelim, turn):
    from .node_finalize import digest
    from .scheduler import _owner_problems, turn_problems
    owner = _owner_problems(host, task, task_id, node)
    stale = turn_problems(host, task_id, turn, node, digest(prelim) if prelim else None, graph['rev']) \
        if turn is not None else []
    return owner, stale


def _context(host, task_id, node_id):
    from .scheduler import _contracts, _graph, contract_node_named
    task = host.get_task(task_id)
    graph = _graph(host, task_id)
    node = next((n for n in graph['nodes'] if n['node_id'] == node_id), None)
    if node is None:
        raise ValueError('Unknown plan node: ' + str(node_id))
    contracts = _contracts(host, task)
    return task, graph, node, contracts, contract_node_named(contracts, node.get('node_contract'))


# -- revise --------------------------------------------------------------------------------------------------

def revise_final(store, task_id, node_id, final, rationale, worker_brief=None, by='scheduler-agent', *, turn=None):
    """Admit or refuse revision n+1 of a node's final contract after a failed check (see the module doc)."""
    from .node_contract import check_spec
    from .node_finalize import EDITS_FORMAT, diff, digest, edits, is_preliminary, shape_problems
    from .scheduler import FINAL_KIND, _refuse, _resolve, catalog, proposal_problems, recorded_finals
    from .taskgraph import _apply_patch
    if hasattr(store, '_check'):
        store._check(task_id, write=True)
    host = _host(store)
    with host._transaction():
        task, graph, node, contracts, prelim = _context(host, task_id, node_id)
        if not is_preliminary(prelim):
            raise ValueError(f'Node {node_id} has no preliminary node contract')
        if not node.get('final_contract'):
            raise ValueError(f'Node {node_id} has no final contract to revise; propose its first final')
        failed = latest_failure(host, task_id, node)
        if failed is None:
            from .parallel import open_conflict
            failed = open_conflict(host, task_id, node_id, node)  # a join whose predecessor diffs conflict
        if failed is None:
            raise ValueError(f'Node {node_id} has no failed check or merge conflict to revise after')
        if node['state'] in {'done', 'cancelled', 'superseded', 'running'} or _active(host, task_id, node_id):
            raise ValueError(f'Node {node_id} is {node["state"]} or has a job running; a revision follows a finished attempt')
        owner, stale = _turn_state(host, task, task_id, node, graph, prelim, turn)
        used, cap = attempts_used(host, task_id, node_id), max_attempts(task)
        final_digest = digest(final) if isinstance(final, dict) else None
        inputs, versions = {}, {}
        if owner or _used(host, task_id, node_id) >= cap:
            found, outcome = owner + stale + ([f'node {node_id} has used its {cap} attempts '
                                               '(constraints.scheduler.max_node_attempts); the operator or the '
                                               'planner decides'] if _used(host, task_id, node_id) >= cap else []), \
                'owner_decision_needed'
        elif stale:
            found, outcome = stale, 'stale'
        else:
            found = shape_problems(final)
            if not _text(rationale):
                found.append('A revised final contract needs a rationale')
            found += worker_brief_problems(host, task_id, worker_brief)
            outcome = 'malformed' if found else 'refused'
            if not found:
                from .contract import load_for_task
                known = catalog()
                found = proposal_problems(load_for_task(task, task['contract_id']), contracts, prelim, final, known, task)
                inputs = _resolve(host, task, prelim, graph['nodes'], node)
                versions = {cc: known.get(cc, {}).get('version') for cc in (final.get('work') or {}).get('bound_ccs') or []}
        repeat_key = digest(dict(final=final_digest, inputs=inputs, ccs=versions, source=task.get('source')))
        earlier = [r for r in recorded_finals(host, task_id) if r['node_contract'] == node['node_contract']]
        if not found and (final_digest == node['final_contract'] or any(r['repeat_key'] == repeat_key for r in earlier)):
            found = ['the revised final repeats a final that already ran for this node contract; something must change '
                     '(the method, a capsule, the guidance or the criteria)']
        now = time.time()
        turn_id = turn.split('.')[0] if isinstance(turn, str) else None
        if found:
            _refuse(host, task_id, node, dict(by=by, problems=found, outcome=outcome, proposal_digest=final_digest,
                                              rationale=rationale if isinstance(rationale, str) else None,
                                              turn_id=turn_id, mode='revise', failed_check=failed['obs_id']), now)
            return dict(admitted=False, node_id=node_id, problems=found, outcome=outcome)
        previous = next((r for r in reversed(earlier) if r['node_id'] == node_id and r['digest'] == node['final_contract']), None)
        revision = used + 1
        reason = (f'scheduler revision {revision} of the final contract after failed check {failed["obs_id"]} '
                  f'(by {by}): {rationale.strip()[:300]}')
        reopened = _apply_patch(host, task_id, {'reopen': [dict(node_id=node_id, reason=reason,
                                                                since=f'{task_id}:plan:{graph["rev"] + 1}')]},
                                graph['rev'], 0, operator=True)
        node_after = next(n for n in reopened['nodes'] if n['node_id'] == node_id)
        record = dict(node_id=node_id, node_contract=node['node_contract'], digest=final_digest,
                      preliminary_digest=digest(prelim), final=final, diff=diff(prelim, final),
                      edits=dict(format=EDITS_FORMAT, ops=edits(prelim, final)), rationale=rationale, by=by,
                      inputs=inputs, cc_versions=versions, repeat_key=repeat_key, turn_id=turn_id,
                      generation=node_after.get('checks_after'), revision=revision,
                      previous_digest=node['final_contract'], failed_check=failed['obs_id'], created=now)
        host._insert('observations', dict(
            obs_id=f'{task_id}:final:{node_id}:{len(earlier) + 1}:{final_digest[:12]}', task_id=task_id,
            source_artifacts=[], kind=FINAL_KIND, values=record, error={}, host_run={}, confidence=None,
            limitations='Admitted revised final node contract; it starts no work and accepts no output.', created=now))
        view = _apply_patch(host, task_id, {'finalize': [dict(node_id=node_id, digest=final_digest,
                                                                check=check_spec(final))]},
                            reopened['rev'], 0, scheduler=True)
        host_record(host, task_id, REVISION_KIND, dict(
            node_id=node_id, revision=revision, previous_digest=node['final_contract'], digest=final_digest,
            failed_check=failed['obs_id'], reason=rationale, worker_brief=worker_brief, by=by, turn_id=turn_id,
            generation=node_after.get('checks_after'),
            edits_from_previous=dict(format=EDITS_FORMAT, ops=edits(previous['final'], final) if previous else []),
            at=now), by=by, module=MODULE,
            limitations='A revision of the node final after a failed check; the failed check and attempts stay.')
    return dict(admitted=True, outcome='revised', node_id=node_id, revision=revision, digest=final_digest,
                previous_digest=node['final_contract'], graph_rev=view['rev'])


# -- merge conflicts at a join -------------------------------------------------------------------------------

def reopen_for_merge(store, task_id, node_id, predecessor, rationale, worker_brief, by='scheduler-agent', *, turn=None):
    """Reopen ``predecessor`` of the join ``node_id`` whose merge conflicts, with a brief for its worker (see the
    module doc). Refused unless the join has an open merge conflict naming the predecessor's diff, the predecessor
    is done, not held and has no job running, the turn is current for the join and the join has attempts left."""
    from .parallel import open_conflict
    from .scheduler import _refuse
    from .taskgraph import _apply_patch
    if hasattr(store, '_check'):
        store._check(task_id, write=True)
    host = _host(store)
    with host._transaction():
        task, graph, node, contracts, prelim = _context(host, task_id, node_id)
        owner, stale = _turn_state(host, task, task_id, node, graph, prelim, turn)
        conflict = open_conflict(host, task_id, node_id, node)
        used, cap = _used(host, task_id, node_id), max_attempts(task)
        found, outcome = [], 'malformed'
        if owner or used >= cap:
            found, outcome = owner + stale + ([f'node {node_id} has used its {cap} attempts '
                                               '(constraints.scheduler.max_node_attempts); the operator or the '
                                               'planner decides'] if used >= cap else []), 'owner_decision_needed'
        elif stale:
            found, outcome = stale, 'stale'
        else:
            if conflict is None:
                found.append(f'node {node_id} has no open merge conflict')
                named = set()
            else:
                named = {item.get('node_id') for item in [*(conflict.get('applied') or []), conflict.get('failed') or {},
                                                          *(conflict.get('remaining') or [])]}
            pred = next((n for n in graph['nodes'] if n['node_id'] == predecessor), None)
            if pred is None or (conflict is not None and predecessor not in named):
                found.append(f'{predecessor} is not a predecessor whose diff the merge of {node_id} combined')
            elif pred['state'] != 'done' or pred.get('hold') or _active(host, task_id, predecessor):
                found.append(f'{predecessor} is {pred["state"]}, held or has a job running; only a done predecessor '
                             'is reopened')
            if not _text(rationale):
                found.append('A reopen needs a rationale')
            if worker_brief is None:
                found.append("A reopen carries a worker_brief for the predecessor's worker")
            found += worker_brief_problems(host, task_id, worker_brief)
        now = time.time()
        turn_id = turn.split('.')[0] if isinstance(turn, str) else None
        if found:
            _refuse(host, task_id, dict(node, node_contract=node.get('node_contract')), dict(
                by=by, problems=found, outcome=outcome, mode='reopen',
                                              rationale=rationale if isinstance(rationale, str) else None,
                                              turn_id=turn_id, failed_check=(conflict or {}).get('obs_id')), now)
            return dict(admitted=False, node_id=node_id, problems=found, outcome=outcome)
        reason = (f'scheduler reopen for the merge conflict {conflict["obs_id"]} at {node_id} (by {by}): '
                  f'{rationale.strip()[:300]}')
        view = _apply_patch(host, task_id, {'reopen': [dict(node_id=predecessor, reason=reason,
                                                            since=f'{task_id}:plan:{graph["rev"] + 1}')]},
                            graph['rev'], 0, operator=True)
        after = next(n for n in view['nodes'] if n['node_id'] == predecessor)
        row = host_record(host, task_id, MERGE_REOPEN_KIND, dict(
            node_id=node_id, predecessor=predecessor, conflict=conflict['obs_id'], reason=rationale,
            worker_brief=worker_brief, by=by, turn_id=turn_id, generation=after.get('checks_after'),
            attempt=used + 1, at=now), by=by, module=MODULE,
            limitations='A predecessor reopened after a merge conflict at a join; its earlier accepted diff stays recorded.')
    return dict(admitted=True, outcome='revised', node_id=node_id, predecessor=predecessor, record=row['obs_id'],
                graph_rev=view['rev'])


# -- capsule requests ----------------------------------------------------------------------------------------

def _release(cc_id):
    from .final_binding import release_digest
    from .scheduler import catalog
    from .scheduler_brief import ccs_root
    entry = catalog().get(cc_id)
    if not entry:
        return None, None
    return entry.get('version'), release_digest(ccs_root() / entry['folder'])


def request_cc(store, task_id, node_id, request, by='scheduler-agent', *, turn=None):
    """Record a capsule fix/revise/new request, hold the node awaiting it and hand it to the CC factory seam."""
    from .scheduler import _refuse, catalog
    from .taskgraph import _apply_patch
    if hasattr(store, '_check'):
        store._check(task_id, write=True)
    host = _host(store)
    with host._transaction():
        task, graph, node, contracts, prelim = _context(host, task_id, node_id)
        owner, stale = _turn_state(host, task, task_id, node, graph, prelim, turn)
        found = []
        if not isinstance(request, dict) or set(request) - {'kind', 'target', 'capability', 'evidence_ids', 'why'}:
            found.append('a cc_request has kind, target, capability, evidence_ids and why')
            request = request if isinstance(request, dict) else {}
        kind, target = request.get('kind'), request.get('target')
        if kind not in CC_KINDS:
            found.append('kind is one of ' + ', '.join(CC_KINDS))
        known = catalog()
        if kind in ('fix', 'revise'):
            if not isinstance(target, dict) or target.get('cc') not in known or set(target) - {'cc', 'version'}:
                found.append('a fix or revise names a target {cc, version?} from the capsule catalog')
        elif kind == 'new' and not _text(request.get('capability')):
            found.append('a new capsule request describes the capability it needs')
        if not _text(request.get('why')):
            found.append('say why the capsule is needed')
        found += _evidence_problems(host, task_id, request.get('evidence_ids'), 'cc_request')
        if node['state'] in {'done', 'cancelled', 'superseded'}:
            found.append(f'node {node_id} is {node["state"]}')
        problems = owner + stale + found
        now = time.time()
        if problems:
            _refuse(host, task_id, node, dict(by=by, problems=problems, mode='cc_request',
                                              outcome='owner_decision_needed' if owner else 'stale' if stale else 'malformed',
                                              turn_id=turn.split('.')[0] if isinstance(turn, str) else None), now)
            return dict(admitted=False, node_id=node_id, problems=problems)
        version, release = _release(target['cc']) if kind in ('fix', 'revise') else (None, None)
        row = host_record(host, task_id, CC_REQUEST_KIND, dict(
            node_id=node_id, kind=kind, target=target, capability=request.get('capability'),
            evidence_ids=request['evidence_ids'], why=request['why'], by=by, at=now,
            target_version=version, target_release=release, catalog=sorted(known),
            turn_id=turn.split('.')[0] if isinstance(turn, str) else None), by=by, module=MODULE,
            limitations='A request for a capsule fix, revision or new capsule; the node waits for it.')
        if not node.get('hold'):
            _apply_patch(host, task_id, {'hold': [dict(node_id=node_id, reason=AWAITING_CC + row['obs_id'])]},
                         graph['rev'], 0, operator=True)
    sent = _send_to_cc_factory(host, task_id, dict(row, request_id=row['obs_id']))
    return dict(admitted=True, outcome='cc_requested', node_id=node_id, request_id=row['obs_id'], sent=sent)


def _send_to_cc_factory(host, task_id, request):
    command = os.environ.get('FACTORY_CC_FACTORY', '').strip()
    if not command:
        path = Path(host.home, 'CC_REQUESTS.md')
        head = [] if path.exists() else ['# Capsule requests (no CC factory configured: FACTORY_CC_FACTORY)', '']
        with path.open('a', encoding='utf-8') as out:
            out.write('\n'.join(head + [
                f"- **{task_id}/{request['node_id']}** {request['kind']} "
                f"{(request.get('target') or {}).get('cc') or request.get('capability')}: {request['why']} "
                f"(request {request['request_id']}; evidence {', '.join(request['evidence_ids'])})"]) + '\n')
        return dict(to='operator', file=str(path))
    try:
        done = subprocess.run(shlex.split(command), input=json.dumps(dict(request, task_id=task_id)), text=True,
                              capture_output=True, timeout=60)
        result = dict(to='cc_factory', returncode=done.returncode, stdout=done.stdout[-2000:], stderr=done.stderr[-1000:])
    except (OSError, subprocess.TimeoutExpired) as exc:
        result = dict(to='cc_factory', error=f'{type(exc).__name__}: {exc}'[:500])
    host.append_observation(task_id, dict(kind='cc_request_dispatch', values=dict(result, request_id=request['request_id']),
                                          host_run=dict(by='controller', module='jiuwenswarm.factory.scheduler_actions'),
                                          limitations='What the CC factory seam returned for a capsule request.'))
    return result


def open_cc_requests(store, task_id):
    host = _host(store)
    resolved = {v.get('request_id') for _, v, _ in _records(host, task_id, CC_RESOLVED_KIND)}
    return [dict(v, obs_id=o) for o, v, _ in _records(host, task_id, CC_REQUEST_KIND) if o not in resolved]


def poll_cc_requests(store, task_id):
    """Resolve capsule requests: a new release of the target (or a new catalog capsule) releases and restarts the
    node so the scheduler finalizes it again with the new capsule; an operator release resolves it as well."""
    from .scheduler import _graph, catalog
    from .taskgraph import _apply_patch
    host = _host(store)
    done = []
    for request in open_cc_requests(host, task_id):
        node = next((n for n in _graph(host, task_id)['nodes'] if n['node_id'] == request['node_id']), None)
        waiting = node is not None and node.get('hold') == AWAITING_CC + request['obs_id']
        how = None
        if not waiting:
            how = 'released by the operator' if node is not None else 'node removed'
        elif request['kind'] in ('fix', 'revise'):
            version, release = _release(request['target']['cc'])
            if release is not None and (release != request.get('target_release') or version != request.get('target_version')):
                how = f'new release of {request["target"]["cc"]} ({version})'
        else:
            added = sorted(set(catalog()) - set(request.get('catalog') or []))
            if added:
                how = 'new capsule(s) in the catalog: ' + ', '.join(added)
        if how is None:
            continue
        with host._transaction():
            if waiting:
                rev = _graph(host, task_id)['rev']
                view = _apply_patch(host, task_id, {'release': [dict(node_id=node['node_id'], reason=how)]}, rev, 0,
                                    operator=True)
                if node['state'] not in {'done', 'cancelled', 'superseded', 'running'}:
                    _apply_patch(host, task_id, {'reopen': [dict(node_id=node['node_id'], reason='capsule request resolved: ' + how,
                                                                 since=f'{task_id}:plan:{view["rev"] + 1}')]},
                                 view['rev'], 0, operator=True)
            row = host_record(host, task_id, CC_RESOLVED_KIND, dict(
                request_id=request['obs_id'], node_id=request['node_id'], how=how, at=time.time()),
                by='controller', module=MODULE,
                limitations='A capsule request was resolved; the node is finalized again before it runs.')
        done.append(row)
    return done


# -- replan --------------------------------------------------------------------------------------------------

def request_replan(store, task_id, node_id, reason, evidence_ids, by='scheduler-agent', *, turn=None):
    """Record a replan request and pause the run; the controller then calls the replanning seam (run_replans)."""
    from .run_pause import pause
    from .scheduler import _refuse
    if hasattr(store, '_check'):
        store._check(task_id, write=True)
    host = _host(store)
    with host._transaction():
        task, graph, node, contracts, prelim = _context(host, task_id, node_id)
        _, stale = _turn_state(host, task, task_id, node, graph, prelim, turn)  # a paused run may still be replanned
        found = stale + ([] if _text(reason) else ['say why the plan is wrong']) + \
            _evidence_problems(host, task_id, evidence_ids, 'replan')
        now = time.time()
        if found:
            _refuse(host, task_id, node, dict(by=by, problems=found, mode='replan', outcome='stale' if stale else 'malformed',
                                              turn_id=turn.split('.')[0] if isinstance(turn, str) else None), now)
            return dict(admitted=False, problems=found)
        row = host_record(host, task_id, REPLAN_KIND, dict(
            node_id=node_id, reason=reason, evidence_ids=evidence_ids, by=by, at=now, graph_rev=graph['rev'],
            turn_id=turn.split('.')[0] if isinstance(turn, str) else None), by=by, module=MODULE,
            limitations='The scheduler asked the planner for a new plan; the run is paused.')
    pause(host, task_id, 'replan requested by the scheduler: ' + reason.strip()[:300], by=by)
    return dict(admitted=True, outcome='replan_requested', request_id=row['obs_id'])


def open_replans(store, task_id):
    host = _host(store)
    handled = {v.get('request_id') for _, v, _ in _records(host, task_id, REPLAN_DONE_KIND)}
    return [dict(v, obs_id=o) for o, v, _ in _records(host, task_id, REPLAN_KIND) if o not in handled]


def _replanner():
    import importlib
    spec = os.environ.get('FACTORY_REPLANNER', '').strip()
    if not spec:
        return None
    module, _, name = spec.partition(':')
    if not module or not name:
        raise ValueError('FACTORY_REPLANNER must be module:function')
    return getattr(importlib.import_module(module), name)


def run_replans(store, task_id):
    """Hand each open replan request to the planner seam once; apply a returned contract revision atomically."""
    from .contract import load_for_task
    from .node_contract import for_task
    from .taskgraph import operator_revise
    host = _host(store)
    results = []
    for request in open_replans(host, task_id):
        result = dict(request_id=request['obs_id'], at=time.time())
        try:
            planner = _replanner()
            if planner is None:
                path = Path(host.home, 'REPLAN.md')
                path.write_text(f'# Replan requested: {task_id}\n\n{request["reason"]}\n\nEvidence: '
                                f'{", ".join(request["evidence_ids"])}\n\nNo replanner is configured '
                                '(FACTORY_REPLANNER). Write a contract revision, then: jiuwenswarm-factory revise '
                                f'{task_id} "<reason>" --contract-revision <name>, and resume.\n', encoding='utf-8')
                result.update(outcome='surfaced', file=str(path))
            else:
                task = host.get_task(task_id)
                answer = planner(task, load_for_task(task, task['contract_id']), for_task(task), request)
                revision = (answer or {}).get('contract_revision') if isinstance(answer, dict) else None
                if not isinstance(revision, str) or not revision:
                    result.update(outcome='no_plan', answer=str(answer)[:500])
                else:
                    graph = operator_revise(host, task_id, 'replan: ' + request['reason'][:300],
                                            contract_revision=revision)
                    result.update(outcome='revised', contract_revision=revision,
                                  graph_rev=(graph or {}).get('rev') if isinstance(graph, dict) else None)
        except Exception as exc:  # noqa: BLE001 - a failed replan is recorded once; the run stays paused
            result.update(outcome='error', error=f'{type(exc).__name__}: {exc}'[:500])
        host.append_observation(task_id, dict(kind=REPLAN_DONE_KIND, values=result,
                                              host_run=dict(by='controller', module='jiuwenswarm.factory.scheduler_actions'),
                                              limitations='What the planner seam did with a replan request.'))
        results.append(result)
    return results

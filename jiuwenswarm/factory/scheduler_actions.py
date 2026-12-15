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
  (kind fix|revise|new, the target capsule id and needed change, evidence, why), the node is held
  "awaiting CC", and the request goes to the CC factory seam: ``FACTORY_CC_FACTORY`` names a command that receives
  the request JSON on stdin. Without one the request is written to FACTORY_HOME/CC_REQUESTS.md for the operator.
  ``poll_cc_requests`` (the controller, every loop) releases and restarts the node when a new release of the target
  capsule appears (its content digest changed) or, for a new capsule, when that exact id appears. Missing dispatch or an expired deadline pauses the run.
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

The scheduler records its choice of work for the next attempt. Host admission retains the task's checks and
checker floors, and closure requires passing judgments on the new binding.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
import shlex
import subprocess
import time

MODULE = 'jiuwenswarm.factory.scheduler_actions'
REVISION_KIND = 'node_final_revision'
CC_REQUEST_KIND, CC_RESOLVED_KIND = 'cc_request', 'cc_request_resolved'
REPLAN_KIND, REPLAN_DONE_KIND = 'replan_request', 'replan_result'
MERGE_REOPEN_KIND = 'merge_reopen'
END_KIND = 'scheduler_end_run'
FIX_TURN_KIND = 'capsule_fix_turn'
PREFLIGHT_REPAIR_KIND = 'actor_preflight_repair'
DEFAULT_FIX_TURNS = 8
DEFAULT_MAX_ATTEMPTS = 3
ERROR_RETRIES = 2
CC_REQUEST_DEADLINE_S = 6 * 60 * 60
CC_KINDS = ('fix', 'revise', 'new')
AWAITING_CC = 'awaiting CC: '
TEXT_MAX = 4000
BRIEF_FIELDS = {'what_failed', 'what_to_change', 'evidence_ids', 'cc_sections'}
DECISION_PACKET_FIELDS = ('format', 'task_id', 'node_id', 'output', 'subjects', 'candidates', 'generation',
                          'binding', 'reviewer', 'step_claim', 'signoffs', 'catalog_roots', 'key', 'request_seq')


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
    if type(value) is not int or value < 1:
        raise ValueError('constraints.scheduler.max_node_attempts must be a positive integer')
    return value


def revisions(host, task_id, node_id):
    """The node's final revisions after failed checks, oldest first."""
    return [dict(v, obs_id=o) for o, v, _ in _records(host, task_id, REVISION_KIND) if v.get('node_id') == node_id]


def attempts_used(host, task_id, node_id, *, revising=False):
    """Charge each admitted generation and each predecessor reopen made for this join.

    A join running its contract as declared has one initial attempt without a scheduler final.
    """
    from .scheduler import recorded_finals
    count = sum(r['node_id'] == node_id for r in recorded_finals(host, task_id))
    return max(count, int(revising)) + len(merge_reopens(host, task_id, node_id))


def fix_progress(host, task_id, node, final):
    from .node_check import part_failures
    from .run_pause import unworked_turns
    from .scheduler import attempt_generation

    generation = attempt_generation(host, task_id, node)
    unworked = unworked_turns(host, task_id, node['node_id'])
    used = sum(v['turn'] not in unworked and v['node_id'] == node['node_id'] and v['generation'] == generation
               and v['final_digest'] == node.get('final_contract')
               for _, v, _ in _records(host, task_id, FIX_TURN_KIND))
    limit = final.get('node_limits', {}).get('fix_turns', DEFAULT_FIX_TURNS)
    preflight = current_source_preflight(host, task_id, node)
    repair = _source_repair_finding(host, task_id, node, preflight)
    if repair and used < limit:
        return dict(used=used, limit=limit, findings=[repair],
                    **{repair.get('authorization_type', 'scheduler_exhaustion'): True})
    return dict(used=used, limit=limit, findings=[] if preflight else part_failures(host, task_id, node))


def _preflight_repairs(host, task_id, node_id):
    return [dict(v, obs_id=o) for o, v, _ in _records(host, task_id, PREFLIGHT_REPAIR_KIND)
            if v['node_id'] == node_id]


def _source_repair_finding(host, task_id, node, source):
    from .scheduler import turn_outcomes

    if not _is_source_preflight(source):
        return None
    repairs = [row.get('actor_repair') for row in (*_preflight_repairs(host, task_id, node['node_id']),
                                                  *turn_outcomes(host, task_id, node['node_id']))]
    for repair in reversed(repairs):
        if (repair and repair['obs_id'] == source['obs_id'] and repair['binding'] == source['binding']
                and repair['final_digest'] == node.get('final_contract')):
            if not any(v['node_id'] == node['node_id']
                       and source['obs_id'] in v['signoffs'] for _, v, _ in _records(host, task_id, FIX_TURN_KIND)):
                return repair
            return None
    return None


def _is_source_preflight(source):
    from .source_check_evidence import CC, POLICY

    return bool(source and source.get('output') == 'cc:' + CC and source.get('decided_by') == 'host'
                and source['outcome'] == 'error' and source.get('error_kind') == 'missing_input'
                and source.get('evidence_diagnostic') == 'source_evidence_unresolved'
                and source.get('source_evidence_policy') == POLICY and source.get('agent_reply') is None
                and not source.get('source_checker_prompt'))


def _source_repair_proof(host, task_id, node, source):
    from . import final_binding, source_check_evidence as policy
    from .node_check import _subject
    from .scheduler import attempt_generation
    from .store import FactoryError

    key = node['node_id']
    binding = final_binding.frozen_binding(host, task_id, key)
    if (not binding or source['binding'] != binding['digest']
            or source['generation'] != attempt_generation(host, task_id, node)):
        raise ValueError('the check is outside the current frozen dispatch')
    final_binding.require_binding_current(host, task_id, key, binding)
    final = final_binding.require_final(host, task_id, key, purpose='Actor evidence repair')['final']
    for name, subject in source['subjects'].items():
        inputs = subject['inputs']
        if subject['kind'] == 'evidence' and ('source_claims' in inputs or 'source_claims' in (inputs.get('refs') or {})):
            continue  # Archived rejections can contain this now-disallowed placement. Never reuse the candidate.
        if _subject(host, task_id, subject['kind'], inputs)[0] != source['candidates'][name]:
            raise ValueError('the rejected candidate changed after reservation')
    audit = source.get('source_checker_audit') or {}
    aid = audit.get('artifact_id')
    if not aid or aid not in source.get('source_artifacts', ()):
        raise ValueError('the check has no linked Source Workbench audit')
    try:
        data = host.artifact_bytes(task_id, aid)
    except FactoryError as exc:
        raise ValueError('the linked Source Workbench audit is unavailable or damaged') from exc
    from hashlib import sha256
    if audit.get('sha256') != sha256(data).hexdigest() or audit.get('size') != len(data):
        raise ValueError('the linked Source Workbench audit differs from the check')
    document = json.loads(data)
    reservation = {field: source[field] for field in ('key', 'request_seq', 'binding', 'candidates')}
    reservation.update(task_id=task_id, node_id=key)
    if (not isinstance(document, dict) or document.get('format') != policy.FORMAT or document.get('reservation') != reservation
            or document.get('reviewing_release') != binding['releases'][policy.CC]['release']
            or not document.get('problems')):
        raise ValueError('the linked Source Workbench audit does not prove this coverage miss')
    reason = ('The host could not authenticate the submitted source evidence. Use the check and audit to locate '
              'the gaps, then submit corrected evidence with native receipts under the current final.')
    repair = dict(obs_id=source['obs_id'], binding=binding['digest'], final_digest=node['final_contract'],
                  output=source['output'], error_kind=source['error_kind'],
                  evidence_diagnostic=source['evidence_diagnostic'], evidence_ids=[source['obs_id'], aid],
                  reason=reason, findings=[dict(severity='blocker', what=reason, evidence=aid)])
    return repair, binding, final


def _ready_for_source_repair(host, task_id, graph, node, check_id):
    from .taskgraph import _apply_patch

    if node['state'] == 'failed':
        _apply_patch(host, task_id, {'repair': [dict(node_id=node['node_id'], evidence_ids=[check_id])]},
                     graph['rev'], 0, scheduler=True)


def current_source_preflight(host, task_id, node):
    """Read the latest reservation and host result without re-admitting its rejected candidate input."""
    from .node_check import decisive, requests_for
    from .scheduler import attempt_generation
    from .source_check_evidence import CC

    label = 'cc:' + CC
    if not any(cc['cc'] == CC for cc in (node.get('check') or {}).get('ccs', ())):
        return None
    requests = requests_for(host, task_id, node, label)
    if not requests:
        return None
    request = requests[-1]
    if request['generation'] != attempt_generation(host, task_id, node):
        return None
    source, _ = decisive(host, task_id, node, label)
    if (_is_source_preflight(source) and source.get('task_id') == task_id
            and all(source.get(key) == request.get(key)
                    for key in ('generation', 'binding', 'candidates', 'subjects'))):
        return source
    return None


def _require_unreviewed_preflight(host, task_id, node, source):
    from .node_check import current_checks, decisive, requests_for

    for old in current_checks(host, task_id, node, source['output']):
        if (old['obs_id'] != source['obs_id'] and old.get('state') == 'finished'
                and old.get('generation') == source['generation'] and old.get('binding') == source['binding']
                and old.get('candidates') == source['candidates'] and old['outcome'] in {'error', 'fail'}
                and (old.get('agent_reply') is not None or old.get('decided_by') == 'reviewer'
                     or old.get('source_checker_prompt'))):
            raise ValueError('the same candidate already has a submitted review failure')
    labels = ['cc:' + cc['cc'] for cc in node['check']['ccs']] + ['node']
    for label in labels:
        if label == source['output']:
            continue
        requests = requests_for(host, task_id, node, label)
        if not requests or requests[-1]['generation'] != source['generation']:
            continue
        result, _ = decisive(host, task_id, node, label)
        if not result or result.get('state') != 'finished' or result['outcome'] not in ('pass', 'superseded', 'fail', 'error'):
            raise ValueError('a separate review is pending or needs its existing disposition')
        if set(source['candidates']) & set(requests[-1].get('candidates', {})) and any(
                digest != source['candidates'][name] for name, digest in requests[-1]['candidates'].items()
                if name in source['candidates']):
            from .node_check import REQUEST_KIND

            for obs_id, request, _ in reversed(_records(host, task_id, REQUEST_KIND)):
                if (request['node_id'] == node['node_id'] and request['output'] == source['output']
                        and request['seq'] == source['request_seq']):
                    break
                if obs_id == requests[-1]['obs_id']:
                    raise ValueError('a newer reservation replaced this candidate')
            else:
                raise ValueError('the Source Workbench reservation is unavailable')


def prepare_iteration_repair(host, task_id, issued, blocked_reason):
    """Authorize one Actor evidence repair on the current final and dispatch after a real Scheduler turn."""
    from .parallel import node_attempts_active
    from .scheduler import _graph, _owner_problems, brief_view, turn_outcomes
    from .store import FactoryError
    from .taskgraph import _check_dispatch_nodes

    check_id = issued.get('check_id')
    key = issued['node_id']
    if not check_id or run_end(host, task_id):
        return None
    graph = _graph(host, task_id)
    nodes = {n['node_id']: n for n in graph['nodes']}
    node = nodes.get(key)
    if (not node or node['state'] not in {'failed', 'ready', 'proposed'} or not node.get('final_contract')
            or brief_view(graph, key) != issued.get('brief_sha256')
            or node_attempts_active(host, task_id, key, {'queued', 'running', 'cancel_requested', 'unknown'})):
        return None
    try:
        if _owner_problems(host, host.get_task(task_id), task_id, node):
            return None
        _check_dispatch_nodes(host, task_id, key, {**nodes, key: dict(node, state='ready')})
        failure = latest_failure(host, task_id, node)
        source = current_source_preflight(host, task_id, node)
        if not _is_source_preflight(source) or not failure or failure['obs_id'] != check_id or source['obs_id'] != check_id:
            return None
        _require_unreviewed_preflight(host, task_id, node, source)
        repair, binding, final = _source_repair_proof(host, task_id, node, source)
        if blocked_reason(node, binding, final):
            return None
    except (FactoryError, ValueError):
        return None
    if any((row.get('actor_repair') or {}).get('binding') == binding['digest']
           for row in (*turn_outcomes(host, task_id, key), *_preflight_repairs(host, task_id, key))):
        return None
    progress = fix_progress(host, task_id, node, final)
    if progress['used'] >= progress['limit']:
        return None
    _ready_for_source_repair(host, task_id, graph, node, check_id)
    return repair


def recover_source_preflights(host, task_id, blocked_reason, *, busy=()):
    """Admit a current unreviewed source candidate for one Actor correction, or hold for an operator."""
    from . import run_pause
    from .parallel import node_attempts_active
    from .scheduler import _graph, _owner_problems, _record_iteration_hold, _turns, exhausted_turn, turn_outcomes
    from .source_check_evidence import CC
    from .store import FactoryError
    from .taskgraph import _check_dispatch_nodes

    paused = None
    with host._transaction():
        if run_pause.current(host, task_id) or run_end(host, task_id):
            return
        task = host.get_task(task_id)
        graph = _graph(host, task_id)
        nodes = {node['node_id']: node for node in graph['nodes']}
        turns = _turns(host, task_id).values()
        for key, node in nodes.items():
            if (key in busy or node.get('hold') or not node.get('final_contract')
                    or node['state'] not in {'proposed', 'ready', 'running', 'failed'}
                    or not any(cc['cc'] == CC for cc in (node.get('check') or {}).get('ccs', ()))
                    or node_attempts_active(host, task_id, key, {'queued', 'running', 'cancel_requested', 'unknown'})):
                continue
            source = current_source_preflight(host, task_id, node)
            if not source:
                continue
            check_id = source['obs_id']
            related = [(issued, ended) for issued, _, ended in turns
                       if issued['node_id'] == key and issued.get('check_id') == check_id]
            if any(ended is None for _, ended in related):
                continue
            exhausted = exhausted_turn(host, task_id, key, check_id)
            if exhausted and not exhausted.get('actor_repair'):
                paused = _record_iteration_hold(host, task_id, exhausted)
                break
            records = [row for row in _preflight_repairs(host, task_id, key)
                       if row['actor_repair']['binding'] == source['binding']]
            try:
                _require_unreviewed_preflight(host, task_id, node, source)
                if any(ended['outcome'] in {'owner_decision_needed', 'host_error'}
                       for _, ended in related):
                    raise ValueError('the existing Scheduler outcome requires operator action')
                if problems := _owner_problems(host, task, task_id, node):
                    raise ValueError('; '.join(problems))
                _check_dispatch_nodes(host, task_id, key, {**nodes, key: dict(node, state='ready')})
                repair, binding, final = _source_repair_proof(host, task_id, node, source)
                progress = fix_progress(host, task_id, node, final)
                if not exhausted and any((row.get('actor_repair') or {}).get('binding') == binding['digest']
                                         for row in turn_outcomes(host, task_id, key)):
                    raise ValueError('a previous Scheduler outcome already authorized a correction for this dispatch')
                if (records or exhausted) and not _source_repair_finding(host, task_id, node, source):
                    raise ValueError('the one Actor correction for this dispatch was already authorized and is spent or superseded')
                if progress['used'] >= progress['limit']:
                    raise ValueError(f"the Actor fix-turn budget is exhausted ({progress['used']}/{progress['limit']})")
                if reason := blocked_reason(node, binding, final):
                    raise ValueError(reason)
            except (FactoryError, ValueError) as exc:
                if exhausted:
                    paused = _record_iteration_hold(host, task_id, exhausted)
                else:
                    paused = run_pause._record(host, task_id, dict(
                        action='pause', by='controller', at=time.time(), cancel_jobs=False,
                        failure_classification='source_preflight_blocked', check_id=check_id,
                        reason=f'Source evidence preflight on {key} ({check_id}): {exc}. '
                               'Inspect the linked audit and resolve the blocker before resuming.'))
                break
            if records or exhausted or node['state'] == 'running':
                continue
            _ready_for_source_repair(host, task_id, graph, node, check_id)
            repair['authorization_type'] = 'host_preflight'
            host_record(host, task_id, PREFLIGHT_REPAIR_KIND, dict(
                node_id=key, check_id=check_id, generation=source['generation'], actor_repair=repair),
                by='controller', module=MODULE, source_artifacts=[repair['evidence_ids'][1]],
                limitations='One Actor evidence correction on the current frozen dispatch before reviewer submission.')
            graph = _graph(host, task_id)
            nodes.update((row['node_id'], row) for row in graph['nodes'])
    if paused:
        run_pause._write(host, task_id, paused)


def record_fix_turn(host, task_id, item, turn, *, preflight_blocked=None):
    repair = item.get('capsule_repairs')
    if not repair:
        return
    node_id = item['node_id']
    from .scheduler import _graph, attempt_generation
    with host._transaction():
        nodes = {n['node_id']: n for n in _graph(host, task_id)['nodes']}
        node = nodes[node_id]
        authority = {}
        if repair.get('host_preflight') or repair.get('scheduler_exhaustion'):
            from .parallel import node_attempts_active
            from .run_pause import current
            from .scheduler import _owner_problems, turn_outcomes
            from .store import FactoryError
            from .taskgraph import _check_dispatch_nodes

            if (preflight_blocked is None or current(host, task_id) or run_end(host, task_id)
                    or _owner_problems(host, host.get_task(task_id), task_id, node)
                    or node_attempts_active(host, task_id, node_id, {'queued', 'running', 'cancel_requested', 'unknown'})):
                return False
            try:
                _check_dispatch_nodes(host, task_id, node_id, nodes)
                source = current_source_preflight(host, task_id, node)
                current_finding = _source_repair_finding(host, task_id, node, source)
                if not current_finding or repair['findings'] != [current_finding]:
                    return False
                _require_unreviewed_preflight(host, task_id, node, source)
                _, binding, final = _source_repair_proof(host, task_id, node, source)
                if preflight_blocked(node, binding, final):
                    return False
                progress = fix_progress(host, task_id, node, final)
                if progress != repair or progress['used'] >= progress['limit']:
                    return False
                authorizations = (_preflight_repairs(host, task_id, node_id) if repair.get('host_preflight')
                                  else turn_outcomes(host, task_id, node_id))
                authorization = next(row for row in authorizations if row.get('actor_repair') == current_finding)
                authority = dict(preflight_authorization=authorization['obs_id'], binding=binding['digest'])
            except (FactoryError, ValueError):
                return False
        if attempt_generation(host, task_id, node) != item['generation']:
            raise ValueError(f'Node {node_id} changed before the capsule fix turn could start')
        if any(v['turn'] == turn and v['node_id'] == node_id for _, v, _ in _records(host, task_id, FIX_TURN_KIND)):
            return
        host_record(host, task_id, FIX_TURN_KIND, dict(node_id=node_id, turn=turn,
                    generation=item['generation'], final_digest=item['final_contract'],
                    signoffs=[f['obs_id'] for f in repair['findings']], used=repair['used'] + 1,
                    limit=repair['limit'], **authority), by='controller', module=MODULE,
                    limitations='A bounded actor repair turn was dispatched for these capsule findings.')
        return True


def latest_failure(host, task_id, node):
    """A failing verdict, exhausted inconclusive review or exhausted actor repair budget."""
    from .node_check import decisive, node_verdict, requests_for, review_inconclusive, signoffs
    from .scheduler import attempt_generation, effective_contract, _contracts, _graph

    if not node.get('final_contract'):
        return None
    if source := current_source_preflight(host, task_id, node):
        if _source_repair_finding(host, task_id, node, source):
            return None
        return dict(source, reason='Source evidence preflight failed: ' + source['reason'])
    task = host.get_task(task_id)
    final, _ = effective_contract(host, task_id, node, _contracts(host, task), task)
    verdict = None
    requests = requests_for(host, task_id, node, 'node')
    if requests:
        if 'candidates' in requests[-1]:
            verdict = node_verdict(host, task_id, node)
        else:
            verdict, _ = decisive(host, task_id, node, 'node')
        if (verdict and verdict['outcome'] == 'fail'
                and verdict['generation'] == attempt_generation(host, task_id, node)):
            return verdict
    parts = signoffs(host, task_id, node)
    reviews = {'cc:' + cc: part for cc, part in parts.items() if review_inconclusive(part)}
    if verdict and review_inconclusive(verdict):
        reviews['node'] = verdict
    if reviews:
        # An inconclusive or missing-input review is a stable verdict: it goes to the actor or scheduler at once.
        for review in reviews.values():
            if review_inconclusive(review) or review.get('error_kind') == 'missing_input':
                return dict(review, reason='Review was inconclusive: ' + review['reason'])
    import hashlib

    from .store import encoded
    generation = attempt_generation(host, task_id, node)
    binding = hashlib.sha256(encoded(generation).encode()).hexdigest()
    from .builder import latest_native_submission

    task_build = latest_native_submission(host, task_id, node['node_id'], binding)
    if task_build and task_build['state'] == 'failed':
        from .store import NotFound

        try:
            result = host.read(task_id, task_build['attempt_id'] + ':build-result')
        except NotFound:
            result = None
        if result and result['values'].get('failure_stage') == 'compile':
            diagnostic = result.get('error') or {}
            error = diagnostic.get('summary') or next(
                (line.strip() for line in diagnostic.get('detail', '').splitlines() if 'error:' in line), '')
            reason = 'Compiler failed on the current candidate.'
            return dict(result, output='compile', generation=generation,
                        reason=reason + (f' {error[:440]}' if error else ' See retained compiler diagnostics.'))
    repair = fix_progress(host, task_id, node, final)
    if repair['findings'] and repair['used'] >= repair['limit']:
        # A pending new sign-off must be allowed to report before the budget decides.
        from .node_check import NodeChecks
        if NodeChecks(host).status(task_id, node['node_id'])['running']:
            return None
        first = repair['findings'][0]
        return dict(first, reason=f'Capsule fix turns exhausted ({repair["used"]}/{repair["limit"]}): '
                    + first['reason'], repair=repair)
    return None


def pending_decisions(host, task_id, busy=()):
    from .node_check import decisive, node_request_superseded, requests_for
    from .scheduler import _graph, attempt_generation
    pending = set()
    busy = set(busy)
    graph = _graph(host, task_id)
    for node in graph['nodes']:
        key = node['node_id']
        if key in busy or not node.get('final_contract') or node.get('hold') or node['state'] in {'done', 'failed', 'cancelled', 'superseded'}:
            continue
        generation = attempt_generation(host, task_id, node, graph)
        labels = ['cc:' + c['cc'] for c in (node.get('check') or {}).get('ccs', [])] + ['node']
        for label in labels:
            records = requests_for(host, task_id, node, label)
            if (records and records[-1]['generation'] == generation
                    and decisive(host, task_id, node, label)[0] is None
                    and not node_request_superseded(host, task_id, node, records[-1])):
                pending.add(key)
                break
    return pending


def close_failed_attempts(host, task_id, busy=()):
    """Move completed failed actor work out of running state before the scheduler can reopen it."""
    from .scheduler import _graph
    from .taskgraph import _apply_patch

    with host._transaction():
        graph = _graph(host, task_id)
        decision = host.get_task(task_id)['current_decision_rev']
        if not decision:
            return
        updates = []
        for node in graph['nodes']:
            key = node['node_id']
            if key in busy or node['state'] in {'done', 'failed', 'cancelled', 'superseded'} or node.get('hold') or _active(host, task_id, key):
                continue
            failed = latest_failure(host, task_id, node)
            if failed:
                updates.append(dict(node_id=key, state='failed', reason=failed['reason'], evidence_ids=[failed['obs_id']]))
        if updates:
            _apply_patch(host, task_id, {'update': updates}, graph['rev'], decision)


def complete_verified_node(host, task_id, *, busy=(), stepped=()):
    """Publish one current, already verified node without spending another actor turn."""
    from .halt_policy import policy
    from .lab_manager import custody_receipt
    from .loop import owned_attempts
    from .node_check import ClosureBlocked, _decision_state
    from .parallel import holds, settings
    from .run_pause import current
    from .scheduler import _graph
    from .store import ScopeDenied
    from .taskgraph import _apply_patch, dispatch_precondition

    with host._transaction():
        if current(host, task_id) or run_end(host, task_id):
            return None
        graph = _graph(host, task_id)
        nodes = {node['node_id']: node for node in graph['nodes']}
        task = host.get_task(task_id)
        halt = policy(task)
        active = {(job.get('request') or {}).get('node_id') if job['task_id'] == task_id else None
                  for job in owned_attempts(host, task_id) if job['state'] in {'queued', 'running', 'unknown'}}
        if None in active:
            return None
        hold = holds(task, settings(task)[2])
        occupied = set(busy) | active | {key for key, node in nodes.items() if node['state'] == 'running'}
        resources = {key: hold(nodes[key]) for key in occupied if key in nodes}
        for key, node in nodes.items():
            if (node['state'] not in {'proposed', 'ready', 'running'} or not node.get('final_contract')
                    or node.get('hold') or key in busy or key in active
                    or ((halt['step'] or key in (halt.get('step_nodes') or ())) and key not in stepped)
                    or any(nodes[dep]['state'] != 'done' for dep in node['depends_on'])):
                continue
            if any(key != owner and hold(node) & held for owner, held in resources.items()):
                continue
            try:
                dispatch_precondition(host, task_id, key)
                receipt = custody_receipt(host, task, node)
            except (ValueError, ScopeDenied):
                continue
            if receipt:
                evidence_ids = [receipt]
            else:
                if current_source_preflight(host, task_id, node):
                    continue
                parts, verdict, running = _decision_state(host, task_id, node)
                if running or not verdict or not verdict['passed']:
                    continue
                if any(m.get('fresh_verdict') for part in parts.values() for m in part['measurements']):
                    continue
                evidence_ids = [part['obs_id'] for part in parts.values()] + [verdict['obs_id']]
            try:
                _apply_patch(host, task_id, {'complete': [dict(node_id=key, evidence_ids=evidence_ids)]},
                             graph['rev'], 0, scheduler=True)
            except ClosureBlocked:
                continue  # Current checks can still fail a closure-time condition, such as a replaced lab request.
            try:
                from .scheduler import record_node_reuse
                record_node_reuse(host, task_id, key, 'succeeded', evidence_ids[-1],
                                  metadata={'evidence_ids': evidence_ids})
            except Exception:
                pass
            return key
    return None


def run_end(store, task_id):
    records = _records(_host(store), task_id, END_KIND)
    if records:
        obs_id, values, _ = records[-1]
        return dict(values, obs_id=obs_id)
    return None


def require_running(store, task_id):
    if ended := run_end(store, task_id):
        raise ValueError('Run ended by scheduler: ' + ended['reason'])


def end_run(store, task_id, node_id, reason, evidence_ids, by='scheduler-agent', *, turn=None):
    """Stop the run with the current failure and cited evidence in the durable run history."""
    from .parallel import open_conflict
    if hasattr(store, '_check'):
        store._check(task_id, write=True)
    host = _host(store)
    with host._transaction():
        require_running(host, task_id)
        task, graph, node, _, prelim = _context(host, task_id, node_id)
        owner, stale = _turn_state(host, task, task_id, node, graph, prelim, turn)
        failed = latest_failure(host, task_id, node) or open_conflict(host, task_id, node_id, node)
        problems = owner + stale + _evidence_problems(host, task_id, evidence_ids, 'end_run')
        if not _text(reason):
            problems.append('say why the node cannot be completed')
        if not failed or node['state'] in {'done', 'cancelled', 'superseded'} or _active(host, task_id, node_id):
            problems.append('end_run requires a current failed node attempt')
        if problems:
            return dict(admitted=False, problems=problems)
        record = host_record(host, task_id, END_KIND, dict(node_id=node_id, reason=reason,
                             evidence_ids=list(dict.fromkeys([failed['obs_id'], *evidence_ids])),
                             failed_check=failed['obs_id'], by=by, graph_rev=graph['rev'],
                             turn_id=turn.split('.')[0] if turn else None, at=time.time()), by=by, module=MODULE,
                             limitations='The scheduler ended execution before delivery.')
    return dict(admitted=True, outcome='ended', record=record['obs_id'])


def _decision_retry_packet(check):
    """Retain the originally reserved evidence selection across retries."""
    packet = {field: check[field] for field in DECISION_PACKET_FIELDS}
    if 'runtime_probe_ids' in check:
        packet['runtime_probe_ids'] = check['runtime_probe_ids']
    return packet


def _retry_decision(host, task_id, node, check):
    """Retry the same capsule sign-off or node-verdict packet under its host reservation."""
    from .node_check import NodeChecks, _spawn
    import sys
    checks = NodeChecks(host)
    output = check['output']
    if not re.fullmatch(r'[0-9a-f]{64}', check['key']):
        raise ValueError(f'Invalid decision key in {check["obs_id"]}')
    request = _decision_retry_packet(check)
    seq = checks._request(task_id, node['node_id'], output, request)
    if seq is None:
        return False
    work = checks._root() / f'{request["key"]}-{seq}'
    try:
        with (work / 'worker.log').open('ab') as log:
            _spawn([sys.executable, '-m', NodeChecks.__module__, 'decision', str(work)],
                   stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
                   env=dict(os.environ, FACTORY_HOME=str(host.home), FACTORY_TASK_ID=task_id))
    except OSError as exc:
        checks._record(task_id, node['node_id'], dict(request, request_seq=seq, state='finished', outcome='error', passed=False,
                       reason=f'Could not launch retry: {exc}', issues=[], findings=[], measurements=[]), [])
    return True


def _lost_review(host, task_id, request, previous):
    """Record a review transport error after the deadline if no worker holds its lock."""
    import fcntl
    from .node_check import FORMAT, NodeChecks, _packet_digest, decisive, node_request_superseded, requests_for
    from .scheduler import _graph, attempt_generation
    deadline = float(os.environ.get('FACTORY_REVIEW_TIMEOUT', 600)) * 2 + 900
    if time.time() - host._get('observations', task_id, request['obs_id'])['created'] < deadline:
        return None
    if not re.fullmatch(r'[0-9a-f]{64}', request['key'] or ''):
        raise ValueError(f'Invalid decision key in {request["obs_id"]}')
    checks = NodeChecks(host)
    name = f'{request["key"]}-{request["seq"]}'
    checks._root().mkdir(exist_ok=True)
    with (checks._root() / (name + '.decision.lock')).open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        with host._transaction():
            graph = _graph(host, task_id)
            node = next(n for n in graph['nodes'] if n['node_id'] == request['node_id'])
            history = requests_for(host, task_id, node, request['output'])
            if (not history or history[-1]['obs_id'] != request['obs_id']
                    or request['generation'] != attempt_generation(host, task_id, node, graph)
                    or node['state'] in {'done', 'cancelled', 'superseded'} or node.get('hold')
                    or node_request_superseded(host, task_id, node, request)):
                return None
            finished, _ = decisive(host, task_id, node, request['output'])
            if finished:
                return finished
            try:
                packet = json.loads((checks._root() / name / 'request.json').read_text(encoding='utf-8'))
            except (OSError, ValueError):
                packet = None
            if packet is None and previous is not None:
                packet = _decision_retry_packet(previous)
            recoverable = (isinstance(packet, dict) and all(field in packet for field in DECISION_PACKET_FIELDS)
                           and _packet_digest(packet) == request['packet_sha256'])
            if not recoverable:
                packet = dict(format=FORMAT, task_id=task_id, node_id=node['node_id'], output=request['output'],
                              key=request['key'], generation=request['generation'], binding=request['binding'],
                              subjects=request.get('subjects', {}), candidates=request['candidates'],
                              signoffs=request.get('signoffs', {}))
            details = ({'retry_packet_missing': True, 'error_kind': 'stable_defect'} if not recoverable
                   else {'error_kind': 'transient_transport'})
            return checks._record(task_id, node['node_id'], dict(packet, request_seq=request['seq'],
                                  state='finished', outcome='error', passed=False, issues=[], findings=[],
                                  measurements=[], **details,
                                  reason=('Review worker did not report before its deadline' if recoverable else
                                          'Review worker did not report and its reserved packet is unavailable')), [])


def _error_retries(host, task_id, node, graph, *, recover=True):
    """Match finished results to their generation and request before counting consecutive errors."""
    from .node_check import current_checks, node_request_superseded, requests_for
    from .scheduler import attempt_generation
    checks = [row for row in current_checks(host, task_id, node, None) if 'subjects' in row]
    errors = [c for c in checks if c.get('outcome') == 'error']
    if not errors and not recover:
        return
    generation = attempt_generation(host, task_id, node, graph)
    stale = {v['check_id'] for _, v, _ in _records(host, task_id, 'scheduler_check_stale')}
    outputs = {c['output'] for c in errors}
    if recover:
        outputs.update('cc:' + c['cc'] for c in (node.get('check') or {}).get('ccs', ()))
        outputs.add('node')
    for output in sorted(outputs):
        # Late workers can record results after a reopen. Their requests precede the
        # reopen marker, so consult the node's entire request history to identify them.
        history = requests_for(host, task_id, {'node_id': node['node_id']}, output)
        by_seq = {r['seq']: r for r in history}
        finished = {}
        for c in checks:
            if c.get('output') != output or c['state'] != 'finished':
                continue
            if 'request_seq' not in c and c.get('outcome') != 'error':
                continue  # a verdict from before numbered requests
            request = by_seq.get(c.get('request_seq'))
            if request is None or request['key'] != c['key'] or request['generation'] != c['generation']:
                raise ValueError(f'Check {c["obs_id"]} has no matching check request for its generation and sequence')
            if request['generation'] == generation:
                finished[request['seq']] = c
            elif recover and c.get('outcome') == 'error' and c['obs_id'] not in stale:
                host_record(host, task_id, 'scheduler_check_stale', dict(node_id=node['node_id'], check_id=c['obs_id'],
                            generation=request['generation'], request_seq=request['seq']), by='scheduler', module=MODULE,
                            limitations='Late error from a superseded final generation.')
        requests = [r for r in history if r['generation'] == generation and 'candidates' in r]
        if not requests:
            continue
        latest = requests[-1]
        result = finished.get(latest['seq'])
        if _is_source_preflight(result):
            continue  # The Controller handles a rejected candidate at the Actor action boundary.
        if (result and result.get('outcome') == 'superseded') or node_request_superseded(host, task_id, node, latest):
            continue
        prior_errors = []
        for req in reversed(requests[:-1]):
            previous = finished.get(req['seq'])
            if req['key'] != latest['key'] or not previous or previous.get('outcome') != 'error':
                break
            prior_errors.append(previous)
        if recover and not result:
            result = _lost_review(host, task_id, latest, prior_errors[0] if prior_errors else None)
        if (prior_errors or (result and result.get('outcome') == 'error')) and not (
                result and (result['passed'] or result.get('outcome') == 'superseded')):
            yield latest, result, len(prior_errors)


def retry_check_errors(host, task_id, busy=()):
    """Advance host check retries. Return waiting nodes and newly decisive failure IDs for revise.

    Request numbers, the original key and the final generation keep retries bounded across restarts.
    A late result for a superseded request cannot start another retry or exhaust the current check.
    """
    from .node_check import review_inconclusive
    from .scheduler import _graph
    waiting, failed = set(), set()
    graph = _graph(host, task_id)
    for node in graph['nodes']:
        key = node['node_id']
        if not node.get('final_contract') or node.get('hold') or node['state'] in {'done', 'cancelled', 'superseded'}:
            continue
        for request, result, prior_errors in _error_retries(host, task_id, node, graph):
            if result and result.get('outcome') != 'error':
                failed.add(result['obs_id'])
                continue
            if not result or key in busy or _active(host, task_id, key):
                waiting.add(key)
                continue
            kind = result.get('error_kind')
            if review_inconclusive(result) or kind == 'missing_input':
                failed.add(result['obs_id'])  # a stable verdict: revise at once, zero retries
                continue
            if result.get('retry_packet_missing') or kind == 'stable_defect':
                if _pause_check_error(host, task_id, key, request, result):
                    return waiting | {key}, failed
                continue
            if prior_errors >= ERROR_RETRIES:  # transient transport errors stay bounded
                if _pause_check_error(host, task_id, key, request, result):
                    return waiting | {key}, failed
                continue
            if result['key'] != request['key']:
                raise ValueError(f'Check {result["obs_id"]} does not match request {request["seq"]}')
            if _retry_decision(host, task_id, node, result):
                waiting.add(key)
    return waiting, failed


def _pause_check_error(host, task_id, node_id, request, result):
    from .node_check import decisive, node_request_superseded, requests_for
    from .run_pause import pause
    from .scheduler import _graph, attempt_generation

    def still_current():
        graph = _graph(host, task_id)
        node = next((n for n in graph['nodes'] if n['node_id'] == node_id), None)
        if (not node or not node.get('final_contract') or node.get('hold')
                or node['state'] in {'done', 'cancelled', 'superseded'}
                or request['generation'] != attempt_generation(host, task_id, node, graph)):
            return False
        history = requests_for(host, task_id, node, request['output'])
        finished, _ = decisive(host, task_id, node, request['output'])
        return (history and history[-1]['obs_id'] == request['obs_id']
                and finished and finished['obs_id'] == result['obs_id']
                and not _active(host, task_id, node_id)
                and not node_request_superseded(host, task_id, node, request))

    reason = ('could not recover' if result.get('retry_packet_missing') else f'still errored after {ERROR_RETRIES} retries')
    return pause(host, task_id, f'Check {node_id}.{request["output"]} {reason}: ' + result['reason'],
                 by='scheduler', condition=still_current)


def _active(host, task_id, node_id):
    rows = host._db.execute("SELECT request FROM attempts WHERE task_id=? AND state IN ('queued', 'running')", (task_id,))
    return any(json.loads(r or '{}').get('node_id') == node_id for (r,) in rows)


def merge_reopens(host, task_id, node_id):
    """Predecessor reopens the scheduler made for this join's merge conflicts, oldest first."""
    return [dict(v, obs_id=o) for o, v, _ in _records(host, task_id, MERGE_REOPEN_KIND) if v.get('node_id') == node_id]


def failures(store, task_id, *, include_running=False):
    """Revise candidates: finalized live nodes whose latest current check failed, with no job running for them, and
    nodes whose predecessor diffs conflict at the merge (kind merge; check_id is the node_merge record).

    Actor arbitration includes a failed node still in running state before it is ready for a revise turn.
    """
    from .parallel import open_conflict
    from .scheduler import _contracts, _graph, is_finalized
    host = _host(store)
    if run_end(host, task_id):
        return []
    task = host.get_task(task_id)
    contracts = _contracts(host, task)
    out = []
    for node in _graph(host, task_id)['nodes']:
        conflict = open_conflict(host, task_id, node['node_id'], node)
        if conflict is not None and not _active(host, task_id, node['node_id']):
            out.append(dict(node_id=node['node_id'], check_id=conflict['obs_id'], output='merge', kind='merge',
                            attempts=attempts_used(host, task_id, node['node_id'], revising=True),
                            max_attempts=max_attempts(task)))
            continue
        if (node['state'] in {'done', 'cancelled', 'superseded'} or node.get('hold')
                or (node['state'] == 'running' and not include_running) or not is_finalized(contracts, node)):
            continue
        failed = latest_failure(host, task_id, node)
        if failed is None or _active(host, task_id, node['node_id']):
            continue
        out.append(dict(node_id=node['node_id'], check_id=failed['obs_id'], output=failed.get('output', 'change'),
                        attempts=attempts_used(host, task_id, node['node_id']), max_attempts=max_attempts(task)))
    return out


def repair_turn_after(host, task_id, decision_id):
    """A repair turn supersedes an earlier terminal decision about its node or failed check."""
    from .scheduler import TURN_KIND

    return host._db.execute('''SELECT 1 FROM evidence AS turn
        JOIN evidence AS decision ON decision.task_id=turn.task_id AND decision.cursor < turn.cursor
        WHERE turn.task_id=? AND decision.id=? AND decision.type='decision' AND turn.kind=?
          AND json_extract(turn.record, '$.host_run.by')='controller'
          AND json_extract(turn.record, '$.values.mode')='revise'
          AND (json_extract(decision.record, '$.action.node_id')=json_extract(turn.record, '$.values.node_id')
               OR EXISTS (SELECT 1 FROM json_each(decision.record, '$.evidence_ids') AS cited
                          WHERE cited.value=json_extract(turn.record, '$.values.check_id')))
        LIMIT 1''', (task_id, decision_id, TURN_KIND)).fetchone() is not None


def worker_brief_for(host, task_id, node):
    """The repair context for the node's current revision or conflict reopen."""
    from .node_check import KIND as CHECK_KIND, _actor_result
    from .store import NotFound

    for obs_id, values, _ in reversed(_records(host, task_id, MERGE_REOPEN_KIND)):
        if values.get('predecessor') == node['node_id'] and node.get('checks_after') \
                and values.get('generation') == node.get('checks_after'):
            return dict(values['worker_brief'], merge_conflict=values['conflict'], join=values['node_id'], record=obs_id)
    for item in reversed(revisions(host, task_id, node['node_id'])):
        if item.get('digest') != node.get('final_contract') or (
                item.get('generation') and item['generation'] != node.get('checks_after')):
            continue
        failed_id = item['failed_check']
        brief = dict(item.get('worker_brief') or {}, revision=item['revision'], failed_check=failed_id, record=item['obs_id'])
        brief.setdefault('evidence_ids', [failed_id])
        brief.setdefault('what_to_change', item['reason'])
        try:
            record = host.read(task_id, failed_id)
        except NotFound:
            return brief
        if record.get('kind') == CHECK_KIND and record['values'].get('node_id') == node['node_id']:
            check = record['values']
            brief.setdefault('what_failed', check.get('reason'))
            previous = _actor_result(dict(check, obs_id=failed_id))
            if check.get('candidates'):
                previous['candidate_digests'] = check['candidates']
            brief['previous_failure'] = previous
        return brief
    return None


def _evidence_problems(host, task_id, ids, label):
    if not isinstance(ids, list) or not ids or len(ids) > 32 or not all(isinstance(i, str) and i for i in ids):
        return [f'{label}: evidence_ids lists 1 to 32 record ids of this task']
    from .store import NotFound
    found = []
    for record_id in ids:
        try:
            host.read(task_id, record_id)
        except NotFound:
            found.append(f'{label}: no record {record_id} in this task')
    return found


def _text(value):
    return isinstance(value, str) and value.strip() and len(value) <= TEXT_MAX


def worker_brief_problems(host, task_id, brief, *, selected=None):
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
        from .cc_roles import actor_kit
        for section in sections:
            try:
                kit = actor_kit(section['cc'], selected if section['cc'] in (selected or {}) else None)
            except ValueError as exc:
                found.append(f'worker_brief: {exc}')
                continue
            path = section.get('path')
            if path and path not in kit['materials'] and not any(
                    material.endswith('/' + path) for material in kit['materials'].values()):
                found.append(f'worker_brief: {path} is not an actor material of {section["cc"]}')
    return found


def _turn_state(host, task, task_id, node, graph, prelim, turn):
    from .node_finalize import digest
    from .scheduler import _owner_problems, _turns, turn_problems
    require_running(host, task_id)
    owner = _owner_problems(host, task, task_id, node)
    stale = turn_problems(host, task_id, turn, node, digest(prelim) if prelim else None, graph) \
        if turn is not None else []
    if turn and not stale:
        issued = _turns(host, task_id)[turn.split('.')[0]][0]
        if issued['mode'] == 'revise':
            from .parallel import open_conflict
            failure = latest_failure(host, task_id, node) or open_conflict(host, task_id, node['node_id'], node)
            if failure is None or failure['obs_id'] != issued['check_id']:
                stale.append('The deciding failure changed since this scheduler turn started')
    return owner, stale


def _context(host, task_id, node_id):
    from .scheduler import _contracts, _graph, preliminary_for
    task = host.get_task(task_id)
    graph = _graph(host, task_id)
    node = next((n for n in graph['nodes'] if n['node_id'] == node_id), None)
    if node is None:
        raise ValueError('Unknown plan node: ' + str(node_id))
    contracts = _contracts(host, task)
    return task, graph, node, contracts, preliminary_for(task, node, contracts)


# -- revise --------------------------------------------------------------------------------------------------

def revise_final(store, task_id, node_id, final, rationale, worker_brief=None, by='scheduler-agent', *, turn=None):
    """Admit or refuse revision n+1 of a node's final contract after a failed check (see the module doc)."""
    from .node_contract import check_spec
    from .node_finalize import EDITS_FORMAT, check_revision, diff, digest, edits
    from .scheduler import (FINAL_KIND, _refuse, _attempt_identity, _repeated, assess_proposal,
                            planner_binding_advice, recorded_finals)
    from .taskgraph import _apply_patch
    if hasattr(store, '_check'):
        store._check(task_id, write=True)
    host = _host(store)
    with host._transaction():
        task, graph, node, contracts, prelim = _context(host, task_id, node_id)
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
        identity = {}
        if owner or used >= cap:
            found, outcome = owner + stale + ([f'node {node_id} has used its {cap} attempts '
                                               '(constraints.scheduler.max_node_attempts); the operator or the '
                                               'planner decides'] if used >= cap else []), \
                'owner_decision_needed'
        elif stale:
            found, outcome = stale, 'stale'
        else:
            if isinstance(rationale, str) and len(rationale) > TEXT_MAX:
                found, outcome = [f'A revision rationale exceeds {TEXT_MAX} characters'], 'malformed'
            else:
                found, outcome, known = assess_proposal(host, task, contracts, prelim, final, rationale, worker_brief, node_id=node_id)
            if not found:
                identity = _attempt_identity(host, task, graph, node, prelim, final, known)
        name = node.get('node_contract') or node_id
        earlier = [r for r in recorded_finals(host, task_id) if r['node_contract'] == name]
        previous = next(r for r in reversed(earlier) if r['node_id'] == node_id and r['digest'] == node['final_contract'])
        if not found:
            try:
                found = check_revision(prelim, previous['final'], final, known_ccs=set(known),
                                       planner_advice=planner_binding_advice(host, task, prelim))
            except Exception as exc:  # match the host-error handling of the preliminary comparison
                found, outcome = [f'{type(exc).__name__}: {exc}'], 'host_error'
            else:
                outcome = 'refused'
        if not found and (final_digest == node['final_contract'] or _repeated(host, task_id, earlier, identity)):
            found = ['the revised final repeats a final that already ran for this node contract; something must change '
                     '(the method, a capsule, the guidance or the criteria)']
        now = time.time()
        turn_id = turn.split('.')[0] if isinstance(turn, str) else None
        if found:
            _refuse(host, task_id, node, dict(by=by, problems=found, outcome=outcome, proposal_digest=final_digest,
                                              rationale=rationale if isinstance(rationale, str) else None,
                                              turn_id=turn_id, mode='revise', failed_check=failed['obs_id']), now)
            return dict(admitted=False, node_id=node_id, problems=found, outcome=outcome)
        revision = used + 1
        reason = (f'scheduler revision {revision} of the final contract after failed check {failed["obs_id"]} '
                  f'(by {by}): {rationale.strip()[:300]}')
        reopened = _apply_patch(host, task_id, {'reopen': [dict(node_id=node_id, reason=reason,
                                                                since=f'{task_id}:plan:{graph["rev"] + 1}')]},
                                graph['rev'], 0, operator=True)
        node_after = next(n for n in reopened['nodes'] if n['node_id'] == node_id)
        record = dict(node_id=node_id, node_contract=node.get('node_contract') or node_id, digest=final_digest,
                      preliminary_digest=digest(prelim), final=final, diff=diff(prelim, final),
                      edits=dict(format=EDITS_FORMAT, ops=edits(prelim, final)), rationale=rationale, by=by,
                      **identity, turn_id=turn_id,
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
        used, cap = attempts_used(host, task_id, node_id, revising=True), max_attempts(task)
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

def _repair_target(host, task, graph, node, contracts, cc_id, known, selected):
    from .final_binding import release_digest, require_for_node
    from .scheduler_brief import ccs_root

    if node.get('final_contract'):
        final = require_for_node(host, task, node, purpose='requesting a capsule repair',
                                 graph=graph, document=contracts)
        proposal = host.read(task['task_id'], final['record_id'])['values']
        release = proposal.get('cc_releases', {}).get(cc_id)
        if release:
            return proposal['cc_versions'][cc_id], release
    if cc_id in selected:
        pin = selected[cc_id]
        return pin['version'], pin['release']
    entry = known.get(cc_id)
    if not entry:
        return None, None
    return entry.get('version'), entry.get('release') or release_digest(ccs_root() / entry['folder'])


def request_profile_gap(store, task_id, node_id, evidence_id, op_type, *, turn=None):
    """Submit an enrolled measured gap through ordinary capsule-request admission."""
    from . import profile_gaps
    config = profile_gaps.controls(store.get_task(task_id))
    if config is None or op_type not in config['targets']:
        return dict(admitted=False, problems=['Profile gap target is not enrolled'])
    request = profile_gaps.request_packet(config['targets'][op_type], evidence_id, op_type)
    return request_cc(store, task_id, node_id, request, turn=turn)


def request_cc(store, task_id, node_id, request, by='scheduler-agent', *, turn=None):
    """Record a capsule fix/revise/new request, hold the node awaiting it and hand it to the CC factory seam."""
    from jiuwenswarm.ccv2.ccv2 import ID
    from . import cc_factory, cc_proposal_intake, profile_gaps, rsi_cc_requests
    from .scheduler import _authenticated_turn, _refuse, catalog
    from .taskgraph import _apply_patch
    if hasattr(store, '_check'):
        store._check(task_id, write=True)
    host = _host(store)
    with host._transaction():
        task, graph, node, contracts, prelim = _context(host, task_id, node_id)
        found = []
        if not isinstance(request, dict) or set(request) - {'kind', 'target', 'capability', 'evidence_ids', 'why'}:
            found.append('a cc_request has kind, target, capability, evidence_ids and why')
            request = request if isinstance(request, dict) else {}
        kind, target = request.get('kind'), request.get('target')
        if kind not in CC_KINDS:
            found.append('kind is one of ' + ', '.join(CC_KINDS))
        cc = target.get('cc') if isinstance(target, dict) else None
        if not isinstance(cc, str) or not ID.fullmatch(cc):
            found.append('a capsule request names its target capsule id in target.cc')
        elif kind in ('fix', 'revise') and set(target) - {'cc', 'version'}:
            found.append('a fix or revise names a target {cc, version?} from the capsule catalog')
        elif kind == 'new' and set(target) != {'cc'}:
            found.append('a new capsule request names a target {cc} absent from the catalog')
        if kind == 'new' and not _text(request.get('capability')):
            found.append('a new capsule request describes the capability it needs')
        if not _text(request.get('why')):
            found.append('say why the capsule is needed')
        found += _evidence_problems(host, task_id, request.get('evidence_ids'), 'cc_request')
        proposal = None
        if not found:
            try:
                proposal = rsi_cc_requests.matching_proposal(host, task_id, node_id, request)
            except ValueError as exc:
                found.append(str(exc))
        if proposal:
            previous = next(((ref, row) for ref, row, _ in _records(host, task_id, CC_REQUEST_KIND)
                             if row.get('rsi_proposal_id') == proposal['proposal_id']), None)
            if previous:
                # Returning the existing receipt requires a real token for the same node.
                # Its own admitted hold changed the brief, so freshness is only required for a new action.
                issued = _authenticated_turn(host, task_id, turn) if turn is not None else None
                if turn is None or (issued and issued[0]['node_id'] == node_id):
                    ref, admitted = previous
                    immutable = ('kind', 'target', 'capability', 'evidence_ids', 'why')
                    if all(request.get(key) == admitted.get(key) for key in immutable):
                        return dict(admitted=True, outcome='cc_requested', node_id=node_id,
                                    request_id=ref, reused=True)
                    found.append('RSI proposal replay conflicts with the admitted request')
            if node.get('hold'):
                found.append('The node already has an active hold')
        gap = None
        config = profile_gaps.controls(task) if kind == 'new' and not found and not proposal else None
        if config and cc in config['targets'].values():
            evidence = request['evidence_ids']
            if len(evidence) == 1:
                gap = next((row for row in profile_gaps.nominations(host, task_id, config, evidence[0])
                            if row['request'] == request), None)
            if gap is None:
                return dict(admitted=False, problems=['Request does not match an enrolled measured profile gap'])
            issued = _authenticated_turn(host, task_id, turn) if turn is not None else None
            if turn is not None and (not issued or issued[0]['node_id'] != node_id):
                return dict(admitted=False, problems=['Profile gap requires an authenticated Scheduler turn'])
            if decision := profile_gaps.lock_attempt(host, task_id, node_id, config, gap):
                return decision
            if node.get('hold'):
                found.append('The node already has an active hold')
        known = catalog(store=host, task_id=task_id)
        selected = selected_capsules(host, task_id, node_id)
        available = known.keys() | selected.keys()
        if isinstance(cc, str):
            if kind in ('fix', 'revise') and cc not in available and not (proposal and proposal['mode'] == 'direct'):
                found.append('a fix or revise names a target {cc, version?} from the capsule catalog')
            elif kind == 'new' and cc in available:
                found.append('a new capsule request names a target {cc} absent from the catalog')
        owner, stale = _turn_state(host, task, task_id, node, graph, prelim, turn)
        if node['state'] in {'done', 'cancelled', 'superseded'}:
            found.append(f'node {node_id} is {node["state"]}')
        version, release = None, None
        if not owner and not stale and not found and kind in ('fix', 'revise'):
            version, release = _repair_target(host, task, graph, node, contracts, cc, known, selected)
            roi = proposal and proposal['mode'] == 'direct' and (
                host.read(task_id, proposal['finding_id'])['kind'] == rsi_cc_requests.ROI_ROUTE)
            if proposal and proposal['mode'] == 'direct' and (not release or roi):
                from jiuwenswarm.ccv2.ccv2 import Host
                from . import cc_exact_patch
                try:
                    cc_exact_patch.profile_for(host, task_id, proposal)
                    parent, _ = Host(host.home / 'ccstore').release(proposal['parent_release'])
                    if parent['id'] != cc or (release and node.get('final_contract') and
                            release != proposal['parent_release']):
                        raise ValueError('Enrolled parent differs from the current repair binding')
                    version, release = parent['version'], proposal['parent_release']
                except (ValueError, OSError) as exc:
                    found.append(f'Cannot resolve the enrolled direct parent: {exc}')
            elif not release:
                raise ValueError(f'Cannot record the current release digest of capsule {cc}')
            if proposal and proposal.get('parent_release') and proposal['parent_release'] != release:
                found.append('RSI proposal parent differs from the current capsule release')
        problems = owner + stale + found
        now = time.time()
        if problems:
            _refuse(host, task_id, node, dict(by=by, problems=problems, mode='cc_request',
                                              outcome='owner_decision_needed' if owner else 'stale' if stale else 'malformed',
                                              turn_id=turn.split('.')[0] if isinstance(turn, str) else None), now)
            return dict(admitted=False, node_id=node_id, problems=problems)
        row = host_record(host, task_id, CC_REQUEST_KIND, dict(
            node_id=node_id, kind=kind, target=target, capability=request.get('capability'),
            evidence_ids=request['evidence_ids'], why=request['why'], by=by, at=now,
            target_version=version, target_release=release, deadline=now + CC_REQUEST_DEADLINE_S,
            **({'rsi_proposal_id': proposal['proposal_id']} if proposal else {}),
            **({'profile_gap': {key: gap[key] for key in (
                'profile_bindings', 'intake_sha256', 'parent_source_digest', 'profile_sha256')}} if gap else {}),
            turn_id=turn.split('.')[0] if isinstance(turn, str) else None), by=by, module=MODULE,
            limitations='A request for a capsule fix, revision or new capsule; the node waits for it.')
        if not node.get('hold'):
            _apply_patch(host, task_id, {'hold': [dict(node_id=node_id, reason=AWAITING_CC + row['obs_id'])]},
                         graph['rev'], 0, operator=True)
        if gap:
            gap.pop('request')
            host_record(host, task_id, profile_gaps.KIND, dict(gap, request_id=row['obs_id'], node_id=node_id),
                        by='scheduler', module=MODULE, limitations='Measured profile gap linked to the existing capsule request.')
            sent = dict(to='cc_factory', target='cc_factory', request_id=row['obs_id'], node_id=node_id,
                        capsule=cc, queued=True, deadline=min(row['deadline'],
                                                             now + cc_factory.launch_budget(host, task_id)))
            host_record(host, task_id, 'cc_request_dispatch', sent, by='controller', module=MODULE,
                        limitations='The profile gap awaits the existing Factory qualification worker.')
            return dict(admitted=True, outcome='cc_requested', node_id=node_id, request_id=row['obs_id'], sent=sent)
        if proposal:
            # Commit the queue item together with the hold, including provider/operator deliveries.
            direct = proposal['mode'] == 'direct'
            sent = dict(to='cc_factory', target='cc_factory', request_id=row['obs_id'], node_id=node_id,
                        capsule=cc, queued=True, deadline=row['deadline'])
            if direct or (not os.environ.get('FACTORY_CC_FACTORY', '').strip() and
                          (cc_factory.request_intake(host, task_id, cc) or cc_proposal_intake.enabled(host, task_id, row))):
                seconds = cc_factory.patch_launch_budget(host, task_id) if direct else cc_factory.launch_budget(host, task_id)
                sent['deadline'] = min(row['deadline'], now + seconds)
            else:
                sent['forward_pending'] = True
            host_record(host, task_id, 'cc_request_dispatch', sent, by='controller', module=MODULE,
                        limitations='The admitted RSI proposal awaits Factory dispatch for this request.')
            return dict(admitted=True, outcome='cc_requested', node_id=node_id, request_id=row['obs_id'], sent=sent)
    sent = _send_to_cc_factory(host, task_id, dict(row, request_id=row['obs_id']))
    return dict(admitted=True, outcome='cc_requested', node_id=node_id, request_id=row['obs_id'], sent=sent)


def _send_to_cc_factory(host, task_id, request):
    from . import cc_factory
    command = os.environ.get('FACTORY_CC_FACTORY', '').strip()
    cc, request_id = request['target']['cc'], request['request_id']
    target = 'cc_factory' if command else 'operator'
    result = dict(to=target, target=target, request_id=request_id, node_id=request['node_id'], capsule=cc)
    reason = None
    try:
        if command:
            done = subprocess.run(shlex.split(command), input=json.dumps(dict(request, task_id=task_id)), text=True,
                                  capture_output=True, timeout=60)
            result.update(returncode=done.returncode, stdout=done.stdout[-2000:], stderr=done.stderr[-1000:])
            if done.returncode:
                reason = f'capsule factory exited {done.returncode}: {result["stderr"] or result["stdout"]}'
        elif cc_factory.request_intake(host, task_id, cc):
            deadline = min(request['deadline'], time.time() + cc_factory.launch_budget(host, task_id))
            result.update(to='cc_factory', target='cc_factory', queued=True, deadline=deadline)
        else:
            path = Path(host.home, 'CC_REQUESTS.md')
            head = [] if path.exists() else ['# Capsule requests (no CC factory configured: FACTORY_CC_FACTORY)', '']
            marker = f"(request {request_id}; evidence {', '.join(request['evidence_ids'])})"
            if not (request.get('rsi_proposal_id') and path.exists() and marker in path.read_text(encoding='utf-8')):
                with path.open('a', encoding='utf-8') as out:
                    out.write('\n'.join(head + [
                        f"- **{task_id}/{request['node_id']}** {request['kind']} {cc}: {request['why']} "
                        f"{marker}"]) + '\n')
            result['file'] = str(path)
            reason = f'awaiting capsule {cc}'
    except Exception as exc:  # preserve dispatch failures, including command parsing and operator file errors
        result['error'] = f'{type(exc).__name__}: {exc}'[:500]
        reason = f'capsule request dispatch failed: {result["error"]}'
    if reason:
        result['stop_reason'] = f'{reason} (request {request_id}, capsule {cc})'
    host_record(host, task_id, 'cc_request_dispatch', result, by='controller', module=MODULE,
                limitations='Dispatch of the capsule request to the configured factory or the operator.')
    if reason:
        _pause_request(host, task_id, result['stop_reason'])
    return result


def open_cc_requests(store, task_id):
    host = _host(store)
    resolved = {v.get('request_id') for _, v, _ in _records(host, task_id, CC_RESOLVED_KIND)}
    return [dict(v, obs_id=o) for o, v, _ in _records(host, task_id, CC_REQUEST_KIND) if o not in resolved]


def _forward_rsi_request(host, task_id, request):
    """Claim a pending delivery. A dropped acknowledgement retries the same provider request ID."""
    request_id = request['obs_id']
    with host._transaction():
        last = next((v for _, v, _ in reversed(_records(host, task_id, 'cc_request_dispatch'))
                     if v['request_id'] == request_id), {})
        now = time.time()
        if not last.get('forward_pending') or last.get('forward_until', 0) > now:
            return
        if not any(row['obs_id'] == request_id for row in open_cc_requests(host, task_id)):
            return
        host_record(host, task_id, 'cc_request_dispatch', dict(last, forward_until=now + 65),
                    by='controller', module=MODULE, limitations='A controller owns this bounded provider handoff.')
    _send_to_cc_factory(host, task_id, dict(request, request_id=request_id))


def pending_cc_wait(store, task_id):
    """Return the deadline and reason for live CC work without extending the request."""
    from . import cc_factory

    host = _host(store)
    now = time.time()
    dispatches = {v['request_id']: v for _, v, _ in _records(host, task_id, 'cc_request_dispatch')}
    for request in open_cc_requests(host, task_id):
        request_id = request['obs_id']
        deadline = request.get('deadline', request['at'] + CC_REQUEST_DEADLINE_S)
        if cc_factory.result(host, task_id, request_id=request_id):
            return f'Awaiting scheduler reconciliation for capsule request {request_id}', now
        wait = cc_factory.pending_rsi_wait(host, task_id, request_id)
        if wait:
            return f'Awaiting RSI for capsule request {request_id}', wait['deadline']
        job = cc_factory.pending_job(host, task_id, request_id)
        if job:
            return f'Awaiting CC Factory job {job["job_id"]}', job['deadline']
        dispatch = dispatches.get(request_id) or {}
        if not job and dispatch.get('queued'):
            return f'Awaiting CC Factory launch for request {request_id}', dispatch.get('deadline', deadline)
    return None


def cancel_cc_request(host, task_id, request_id, reason, *, by='operator'):
    """Release only this request's hold, preserving the final and its checks."""
    from .scheduler import _graph
    from .taskgraph import _apply_patch
    if not _text(reason):
        raise ValueError('Say why the capsule request is being cancelled')
    with host._transaction():
        request = next((r for r in open_cc_requests(host, task_id) if r['obs_id'] == request_id), None)
        if request is None:
            if by == 'controller':
                return None
            raise ValueError(f'No open capsule request {request_id} in task {task_id}')
        graph = _graph(host, task_id)
        node = next(n for n in graph['nodes'] if n['node_id'] == request['node_id'])
        if node.get('hold') == AWAITING_CC + request_id and node['state'] not in {'cancelled', 'superseded'}:
            _apply_patch(host, task_id, {'release': [dict(node_id=node['node_id'], reason=reason)]},
                         graph['rev'], 0, operator=True)
        return host_record(host, task_id, CC_RESOLVED_KIND, dict(request_id=request_id, node_id=node['node_id'],
                           how='cancelled', reason=reason, by=by, at=time.time()), by=by, module=MODULE,
                           limitations='The capsule request closed without selection.')


def _pause_request(host, task_id, reason):
    from . import run_pause
    paused = run_pause.pause(host, task_id, reason, by='scheduler')
    if reason not in paused['reason']:
        # A replan pauses immediately, before its result is known. Update the reason without lifting the pause.
        record = run_pause._record(host, task_id, dict(action='pause', reason=paused['reason'] + '\n' + reason,
                                                       by='scheduler', supersedes=paused['obs_id'], at=time.time(),
                                                       cancel_jobs=paused['cancel_jobs']))
        run_pause._write(host, task_id, record)


def poll_cc_requests(store, task_id):
    """Resolve only the named capsule, then release and restart a node still held for this request."""
    from . import cc_factory
    from .scheduler import _graph
    from .cc_selection import resolve
    from .taskgraph import _apply_patch
    host = _host(store)
    done = []
    for request in open_cc_requests(host, task_id):
        request_id = request['obs_id']
        cc = (request.get('target') or {}).get('cc')
        if not cc:  # historical capability-only requests cannot be matched safely
            _pause_request(host, task_id, f'Capsule request {request_id} has no target capsule id')
            continue
        deadline = request.get('deadline', request['at'] + CC_REQUEST_DEADLINE_S)
        try:
            snapshot = cc_factory.reconcile_request(host, task_id, request_id)
            registered_at = snapshot['registered_at']
            selected = resolve(host, task_id, request_id) if registered_at is not None else None
        except ValueError as exc:
            _pause_request(host, task_id, f'Capsule request {request_id} has an invalid selection: {exc}')
            continue
        wait = snapshot['wait']
        if not selected and wait and wait['status'] == 'pending':
            continue
        how = f'qualified release of {cc} ({selected["version"]})' if selected else None
        expired = snapshot['at'] >= deadline if registered_at is None else registered_at > deadline
        if request.get('profile_gap') and not selected and (expired or snapshot['terminal']):
            terminal = snapshot['terminal']
            reason = 'Profile gap qualification ' + (terminal['outcome'] if terminal else 'expired')
            if closed := cancel_cc_request(host, task_id, request_id, reason, by='controller'):
                done.append(closed)
            continue
        if expired:
            reason = f'Capsule request {request_id} for {cc} reached its deadline'
            already_expired = any(v['request_id'] == request_id for _, v, _ in _records(host, task_id, 'cc_request_expired'))
            if not already_expired:
                host_record(host, task_id, 'cc_request_expired', dict(request_id=request_id, node_id=request['node_id'],
                            capsule=cc, deadline=deadline), by='controller', module=MODULE,
                            limitations='The capsule request outlived its deadline.')
            _pause_request(host, task_id, reason)
            continue
        if how is None:
            dispatch = next((v for _, v, _ in reversed(_records(host, task_id, 'cc_request_dispatch'))
                             if v['request_id'] == request_id), None)
            terminal = snapshot['terminal']
            if terminal:
                _pause_request(host, task_id, f'CC Factory {terminal["outcome"]} for request {request_id} '
                               f'(result {terminal["obs_id"]})')
                continue
            if dispatch and dispatch.get('forward_pending'):
                _forward_rsi_request(host, task_id, request)
                continue
            if dispatch and dispatch.get('queued') and not snapshot['job']:
                try:
                    # RSI can consume a valid launch window by design. Its expiry
                    # may still leave time inside the enclosing request.
                    if not wait and snapshot['at'] >= dispatch.get('deadline', deadline):
                        raise ValueError('bounded launch window expired')
                    from .rsi_cc_requests import patch_proposal
                    if patch_proposal(host, task_id, request):
                        cc_factory.launch_patch_request(host, task_id, request_id)
                    elif entry := cc_factory.request_intake(host, task_id, cc):
                        cc_factory.launch_request(host, task_id, request_id, entry)
                    else:
                        cc_factory.launch_proposal_request(host, task_id, request_id)
                except (ValueError, TypeError, OSError) as exc:
                    reason = f'CC Factory intake error for request {request_id}: {exc}'
                    if request.get('profile_gap'):
                        if closed := cancel_cc_request(host, task_id, request_id, reason, by='controller'):
                            done.append(closed)
                        continue
                    host_record(host, task_id, 'cc_request_dispatch', dict(dispatch, queued=False,
                                stop_reason=reason), by='controller', module=MODULE,
                                limitations='Built-in CC Factory launch failed before qualification.')
                    _pause_request(host, task_id, reason)
                continue
            if dispatch and dispatch.get('stop_reason'):
                _pause_request(host, task_id, dispatch['stop_reason'])
            continue
        with host._transaction():
            if not any(r['obs_id'] == request_id for r in open_cc_requests(host, task_id)):
                continue
            graph = _graph(host, task_id)
            node = next((n for n in graph['nodes'] if n['node_id'] == request['node_id']), None)
            if node and node.get('hold') == AWAITING_CC + request_id:
                rev = graph['rev']
                view = _apply_patch(host, task_id, {'release': [dict(node_id=node['node_id'], reason=how)]}, rev, 0,
                                    operator=True)
                if node['state'] not in {'done', 'cancelled', 'superseded', 'running'}:
                    _apply_patch(host, task_id, {'reopen': [dict(node_id=node['node_id'], reason='capsule request resolved: ' + how,
                                                                 since=f'{task_id}:plan:{view["rev"] + 1}')]},
                                 view['rev'], 0, operator=True)
            selection = {k: selected[k] for k in ('cc', 'version', 'release', 'folder', 'capabilities', 'registration')}
            if image := selected.get('qualification', {}).get('native_runner_image'):
                selection['native_runner_image'] = image
            row = host_record(host, task_id, CC_RESOLVED_KIND, dict(
                request_id=request['obs_id'], node_id=request['node_id'], how=how, at=time.time(),
                selected=selection),
                by='controller', module=MODULE,
                limitations='A capsule request was resolved; the node is finalized again before it runs.')
        done.append(row)
    return done


def selected_capsules(host, task_id, node_id, *, bound_releases=None):
    """Return selectable releases, or historical qualifications for the given frozen release digests."""
    from .cc_factory import quarantined_releases

    selected = {}
    for _, record, _ in _records(host, task_id, CC_RESOLVED_KIND):
        if record['node_id'] == node_id and 'selected' in record:
            pin = record['selected']
            cc = pin['cc']
            if bound_releases is None or bound_releases.get(cc) == pin['release']:
                selected[cc] = pin
    if bound_releases is not None:
        return selected
    quarantined = quarantined_releases(host, task_id) if selected else set()
    return {cc: pin for cc, pin in selected.items() if pin['release'] not in quarantined}


def planner_capsule_advice(host, task_id, node_id):
    """Return advisory facts for this node's checked registrations, without catalog promotion."""
    from jiuwenswarm.ccv2.ccv2 import Host
    from .cc_selection import resolve

    advice = []
    for cc, pin in sorted(selected_capsules(host, task_id, node_id).items()):
        registration = pin['registration']
        request_id = registration.removeprefix('cc-registration:')
        if request_id == registration:
            raise ValueError(f'Invalid capsule registration for {cc}')
        request = host.read(task_id, request_id)
        selected = resolve(host, task_id, request_id)
        if (request['values'].get('node_id') != node_id or not selected
                or any(selected.get(key) != pin.get(key)
                       for key in ('cc', 'version', 'release', 'capabilities', 'registration'))):
            raise ValueError(f'Capsule registration does not match the requested node: {cc}')
        declaration, _ = Host(host.home / 'ccstore').release(pin['release'])
        proof = selected['qualification']
        advice.append(dict(
            cc=cc, version=pin['version'], release=pin['release'], request_id=request_id,
            registration=registration, node_id=node_id,
            capabilities=pin['capabilities'],
            operations={name: declaration['capabilities'][name]['does'][:300] for name in pin['capabilities']},
            qualification={key: proof[key] for key in ('claim_scope', 'verification_ids', 'runtime_qualified',
                                                       'scientific_benefit')},
        ))
    return advice


# -- replan --------------------------------------------------------------------------------------------------

def request_replan(store, task_id, node_id, reason, evidence_ids, by='scheduler-agent', *, turn=None, plan_patch=None):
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
        if plan_patch is not None:
            try:
                _replan_changes(host, task_id, graph, plan_patch, reason)
            except ValueError as exc:
                found.append(str(exc))
        now = time.time()
        if found:
            _refuse(host, task_id, node, dict(by=by, problems=found, mode='replan', outcome='stale' if stale else 'malformed',
                                              turn_id=turn.split('.')[0] if isinstance(turn, str) else None), now)
            return dict(admitted=False, problems=found)
        row = host_record(host, task_id, REPLAN_KIND, dict(
            node_id=node_id, reason=reason, evidence_ids=evidence_ids, by=by, at=now, graph_rev=graph['rev'],
            plan_patch=plan_patch, turn_id=turn.split('.')[0] if isinstance(turn, str) else None), by=by, module=MODULE,
            limitations='A scheduler request to adjust the plan or return it to the planner.')
    pause(host, task_id, f'Replan {row["obs_id"]}: ' + reason.strip()[:300], by=by)
    return dict(admitted=True, outcome='replan_requested', request_id=row['obs_id'])


def _replan_changes(host, task_id, graph, patch, reason):
    """Translate a bounded scheduler patch to the graph's existing revision operations."""
    if (not isinstance(patch, dict) or not patch or set(patch) - {'add', 'update', 'cancel'}
            or any(not isinstance(rows, list) for rows in patch.values())
            or not 1 <= sum(map(len, patch.values())) <= 32):
        raise ValueError('A scheduler plan patch has 1 to 32 add, update or cancel operations')
    nodes = {n['node_id']: n for n in graph['nodes']}
    changes = []
    for op, rows in patch.items():
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get('node_id'), str):
                raise ValueError('Every scheduler plan operation needs a node_id')
            key = row['node_id']
            if op == 'add':
                changes.append(dict(node_id=key, action='add', reason=reason, node=row))
                continue
            node = nodes.get(key)
            if node is None or node['state'] in {'done', 'running', 'cancelled', 'superseded'} or _active(host, task_id, key):
                raise ValueError(f'Scheduler plan change needs an inactive unfinished node: {key}')
            if op == 'cancel':
                if set(row) != {'node_id'}:
                    raise ValueError('Scheduler cancel takes node_id only')
                changes.append(dict(node_id=key, action='cancel', reason=reason))
                continue
            if set(row) != {'node_id', 'depends_on'} or not isinstance(row['depends_on'], list):
                raise ValueError('Scheduler update takes node_id and depends_on')
            # Restore the planner/handwritten check and clear the final for the changed dependencies.
            check = node.get('preliminary_check') if node.get('final_contract') else node.get('check')
            if check is None and node.get('final_contract'):
                from .scheduler import _contracts, preliminary_for
                from .node_contract import check_spec
                task = host.get_task(task_id)
                check = check_spec(preliminary_for(task, node, _contracts(host, task)))
            changes.append(dict(node_id=key, action='update', reason=reason, depends_on=row['depends_on'],
                                state='proposed', unfinalize=True, **({'check': check} if check else {})))
    return changes


def _apply_replan(host, task_id, request):
    from .taskgraph import _apply_patch, plan_get
    from .run_pause import current, resume
    with host._transaction():
        graph = plan_get(host, task_id)
        if graph['rev'] != request['graph_rev']:
            raise ValueError('The plan changed since the scheduler requested its patch')
        changes = _replan_changes(host, task_id, graph, request['plan_patch'], request['reason'])
        view = _apply_patch(host, task_id, {'revise': changes}, graph['rev'], 0, operator=True)
        result = host_record(host, task_id, REPLAN_DONE_KIND, dict(request_id=request['obs_id'],
                             outcome='revised', graph_rev=view['rev'], at=time.time()),
                             by='controller', module=MODULE, limitations='The graph admitted the scheduler plan patch.')
    paused = current(host, task_id)
    if paused and paused['by'] == request['by'] and paused['reason'].startswith(f'Replan {request["obs_id"]}:'):
        resume(host, task_id, 'scheduler plan patch admitted', by='controller')
    return result


def open_replans(store, task_id):
    host = _host(store)
    handled = {v.get('request_id') for _, v, _ in _records(host, task_id, REPLAN_DONE_KIND)
               if v['outcome'] == 'revised' or (v['outcome'] == 'surfaced' and v.get('target') == 'replanner')}
    return [dict(v, obs_id=o) for o, v, _ in _records(host, task_id, REPLAN_KIND) if o not in handled]


DEFAULT_REPLANNER = 'jiuwenswarm.factory.ai_planner:replan_for_scheduler'


def _replanner():
    import importlib
    raw = os.environ.get('FACTORY_REPLANNER')
    spec = (raw or '').strip()
    if not spec or spec.lower() in {'none', 'off', '0', 'false'}:
        return None
    module, _, name = spec.partition(':')
    if not module or not name:
        raise ValueError('FACTORY_REPLANNER must be module:function')
    return getattr(importlib.import_module(module), name)


def run_replans(store, task_id):
    """Deliver open requests to the replanner, pausing on failure so the operator can repair and retry."""
    from .contract import load_for_task
    from .node_contract import for_task
    from .run_pause import current
    from .store import NotFound
    from .taskgraph import operator_revise, plan_get
    host = _host(store)
    results = []
    history = [v for _, v, _ in _records(host, task_id, REPLAN_DONE_KIND)]
    previous = {v['request_id']: v for v in history}
    operator_notes = {v['request_id'] for v in history if v.get('file')}
    for request in open_replans(host, task_id):
        last = previous.get(request['obs_id'], {})
        paused = current(host, task_id)
        if paused and last.get('stop_reason') and last['stop_reason'] in paused['reason']:
            continue  # retry the failed planner call after the operator resumes
        result = dict(request_id=request['obs_id'], at=time.time())
        try:
            if request.get('plan_patch') is not None:
                results.append(_apply_replan(host, task_id, request))
                continue
            planner = _replanner()
            if planner is None and os.environ.get('FACTORY_REPLANNER', '').strip().lower() not in {'none', 'off', '0', 'false'}:
                if getattr(host, 'home', None) and any(
                        folder.joinpath('metadata.json').is_file()
                        for folder in (Path(host.home) / 'planner_handoff',
                                       Path(host.home) / 'planner_handoff' / task_id)):
                    from .ai_planner import replan_for_scheduler
                    planner = replan_for_scheduler
            if planner is None:
                path = Path(host.home, 'REPLAN.md')
                if request['obs_id'] in operator_notes:
                    continue
                with path.open('a', encoding='utf-8') as out:
                    out.write(f'# Replan requested: {task_id} ({request["obs_id"]})\n\n{request["reason"]}\n\nEvidence: '
                              f'{", ".join(request["evidence_ids"])}\n\nNo replanner is configured '
                              '(FACTORY_REPLANNER). Write a contract revision, then: jiuwenswarm-factory revise '
                              f'{task_id} "<reason>" --contract-revision <name>, and resume.\n\n')
                result.update(outcome='surfaced', target='operator', file=str(path))
            else:
                task = host.get_task(task_id)
                contract, nodes = load_for_task(task, task['contract_id']), for_task(task)
                try:
                    advice = planner_capsule_advice(host, task_id, request['node_id'])
                except (NotFound, ValueError):
                    # Optional advice cannot justify blocking an otherwise valid replan.
                    advice = []
                    result['capsule_advice_unavailable'] = 'Task-local capsule registration could not be verified'
                if advice:
                    result['capsule_advice'] = advice
                    request = dict(request, capsule_advice=advice)
                from .ai_planner import replan_for_scheduler

                kwargs = {'store': host} if planner is replan_for_scheduler else {}
                answer = planner(task, contract, nodes, request, **kwargs)
                revision = answer.get('contract_revision') if isinstance(answer, dict) else None
                if isinstance(answer, dict) and answer.get('outcome') == 'surfaced' and not revision:
                    result.update(outcome='surfaced', target='replanner')
                elif not isinstance(revision, str) or not revision:
                    result.update(outcome='no_plan', answer=str(answer)[:500])
                else:
                    operator_revise(host, task_id, 'replan: ' + request['reason'][:300], contract_revision=revision)
                    try:
                        updated_task = host.get_task(task_id)
                        revised_doc = load_for_task(updated_task, updated_task['contract_id'])
                        rev_bytes = revised_doc.path.read_bytes()
                        rev_sha = hashlib.sha256(rev_bytes).hexdigest()
                        host.put_artifact(task_id, 'release-contract:' + rev_sha, rev_bytes, 'application/json', None)
                    except Exception:  # noqa: BLE001 - mock operator_revise in unit tests need not repin a file
                        pass
                    result.update(outcome='revised', contract_revision=revision,
                                  graph_rev=plan_get(host, task_id)['rev'])
        except Exception as exc:  # noqa: BLE001 - a failed replan is recorded once; the run stays paused
            result.update(outcome='error', error=f'{type(exc).__name__}: {exc}'[:500])
        if result['outcome'] in ('no_plan', 'error'):
            reason = 'no plan returned: ' + result['answer'] if result['outcome'] == 'no_plan' else result['error']
            result['stop_reason'] = f'Replan request {request["obs_id"]}: {reason}'
        host_record(host, task_id, REPLAN_DONE_KIND, result, by='controller', module=MODULE,
                    limitations='What the planner seam did with a replan request.')
        if 'stop_reason' in result:
            _pause_request(host, task_id, result['stop_reason'])
        results.append(result)
    return results


def scheduler_capsule_action(home, task_id, capability, inputs, token):
    """Apply a scheduler-only capsule action under the host-issued turn authority."""
    from .execution_binding import verify_task
    from .store import ScopeDenied, Store
    fields = {'node_id', 'reason', 'evidence_ids'}
    stop = capability == 'end_run'
    if not isinstance(inputs, dict) or not fields <= inputs.keys() or set(inputs) - (fields if stop else fields | {'plan_patch'}):
        raise ValueError('Invalid scheduler decision fields')
    if not token or os.environ.get('FACTORY_AGENT_ROLE') != 'scheduler':
        raise ScopeDenied('A scheduler action needs the host-issued scheduler turn token')
    with Store(home) as host:
        store = host.scoped(task_id)
        verify_task(store, task_id)
        if stop:
            return end_run(store, task_id, **inputs, turn=token)
        return request_replan(store, task_id, **inputs, turn=token)


if __name__ == '__main__':
    import argparse
    from .store import Store

    parser = argparse.ArgumentParser(description="Cancel a factory capsule request as the operator.")
    parser.add_argument('action', choices=['cancel-cc-request'])
    parser.add_argument('task_id')
    parser.add_argument('request_id')
    parser.add_argument('reason')
    parser.add_argument('--home', type=Path, required=True)
    args = parser.parse_args()
    if not (args.home / 'factory.sqlite').is_file():
        parser.error('The specified home has no factory store')
    with Store(args.home) as host:
        print(json.dumps(cancel_cc_request(host, args.task_id, args.request_id, args.reason)))


def lab_repair_brief(store, task_id, request_id, *, report_result=None):
    """Build a bounded worker_brief from Lab-intake native build/link diagnostics."""
    from .lab_report_custody import extract_lab_build_diagnostics

    diag = extract_lab_build_diagnostics(store, task_id, request_id, report_result=report_result)
    err_lines = '; '.join(diag['errors'][:5]) or diag['summary'] or f'Lab {diag["stage"]} failure'
    files_hint = ', '.join(diag['files_mentioned'][:6]) or 'modified candidate files'
    what_failed = f'Lab native {diag["stage"]} rejected {request_id}: {err_lines}'[:TEXT_MAX]
    what_to_change = (
        f'Fix the native {diag["stage"]} error in {files_hint} on a new revision without altering healthy sibling branches. '
        f'Diagnostics: {err_lines}'
    )[:TEXT_MAX]
    return dict(
        what_failed=what_failed,
        what_to_change=what_to_change,
        evidence_ids=list(diag['evidence_ids']),
        cc_sections=[],
        diagnostics=diag,
    )


def reopen_branch_for_lab_build_failure(store, task_id, deliver_node_id, request_id, *, report_result=None):
    """Record a Lab build failure as stable_failure and reopen ONLY the responsible branch predecessor.

    Healthy sibling branches stay done/untouched while the rejected branch gets a focused repair brief.
    """
    from . import scheduler as _sched
    from .taskgraph import operator_patch, plan_get

    host = getattr(store, '_store', store)
    brief = lab_repair_brief(host, task_id, request_id, report_result=report_result)
    diag = brief['diagnostics']
    if not diag['is_build_failure']:
        return dict(reopened=False, reason='not_a_build_failure', diagnostics=diag)

    try:
        _sched.record_node_reuse(
            host,
            task_id,
            deliver_node_id,
            'stable_failure',
            diag['evidence_ids'][0] if diag['evidence_ids'] else request_id,
            metadata=diag,
        )
    except Exception:
        pass

    graph = plan_get(host, task_id)
    nodes = {n['node_id']: n for n in graph['nodes']}
    deliver_node = nodes.get(deliver_node_id)
    if not deliver_node:
        return dict(reopened=False, reason='unknown_deliver_node', diagnostics=diag)

    deps = [d for d in (deliver_node.get('depends_on') or ()) if d in nodes]
    target_node_id = deps[0] if deps else deliver_node_id
    reason = f'Lab native {diag["stage"]} failure on {request_id}: {(diag["errors"] or [diag["summary"]])[0][:240]}'
    operator_patch(host, task_id, 'reopen', target_node_id, reason)
    host.append_observation(task_id, dict(
        kind=MERGE_REOPEN_KIND,
        values=dict(
            node_id=target_node_id,
            deliver_node_id=deliver_node_id,
            request_id=request_id,
            worker_brief={k: brief[k] for k in ('what_failed', 'what_to_change', 'evidence_ids', 'cc_sections')},
            diagnostics=diag,
        ),
        source_artifacts=[],
        error={},
        host_run={'by': 'lab-intake-repair'},
        confidence=1.0,
        limitations='Targeted branch reopen from Lab native build/link diagnostic.',
    ))
    return dict(reopened=True, target_node_id=target_node_id, deliver_node_id=deliver_node_id, brief=brief)

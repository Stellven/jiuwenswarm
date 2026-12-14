"""The run manager's first step: one manager turn per durable checkpoint, limited to fix notes and questions.

The controller stops a run at a halt (halt_policy: repeated failed checks or runs, a host fault), at a step
checkpoint (a node held before it runs) and when the scheduler could not finalize a node (a reject). Each of those
is a durable record, so it names one checkpoint. For each checkpoint the controller runs exactly one manager turn
(``run_turn``; idempotent across restarts): the manager reads the checkpoint and its evidence and proposes actions;
control code admits or refuses each one and records it with ``by = manager-agent``.

This first step admits two actions:

* ``fix_note``: a specific fix for the worker or the operator, citing evidence of this task that belongs to the
  checkpoint (its evidence, or a record of the same node);
* ``question``: a question for the human, written to FACTORY_HOME/QUESTIONS.md.

Everything else is refused and recorded: the manager may never pass a check, change a verifier, its inputs or the
gate, excuse an attempt, release or hold a node, lift a pause, or approve a model load. Builder, verifier, gate and
manager stay separate roles; the node stays held (and the run paused) until an authorized operator action resolves it.
"""
from __future__ import annotations

import json
from pathlib import Path
import time

BY = 'manager-agent'
TURN_KIND, ACTION_KIND = 'manager_turn', 'manager_action'
ALLOWED = ('fix_note', 'question')
FIELDS = {'fix_note': {'type', 'text', 'evidence_ids', 'node_id'}, 'question': {'type', 'text', 'evidence_ids', 'node_id'}}
# Actions a manager may try that belong to another role; named so the refusal says whose they are.
OTHER_ROLES = {
    'pass_check': 'the verifier and the host gate decide checks',
    'edit_verifier_inputs': 'verifier inputs come from the final node contract and the host',
    'change_verifier': 'verifiers come from the node contract',
    'excuse': 'only the operator excuses an attempt',
    'approve_model_load': 'model loads follow the approved ledger the operator set',
    'release': 'only the operator releases a held node',
    'hold': 'holds are an operator action in this step',
    'reopen': 'reopens are an operator action in this step',
    'resume': 'only the operator lifts a pause',
    'revise': 'revisions are proposed to the operator, not applied',
    'finalize': 'the scheduler finalizes node contracts',
}
MAX_ACTIONS, MAX_TEXT, MAX_EVIDENCE, RECORD_CHARS = 12, 2000, 16, 4000


def _records(host, task_id, kind):
    rows = host._db.execute('SELECT obs_id, "values", host_run FROM observations WHERE task_id=? AND kind=? ORDER BY rowid',
                            (task_id, kind))
    out = []
    for obs_id, values, host_run in rows:
        try:
            if json.loads(host_run or '{}'):
                out.append((obs_id, json.loads(values)))
        except ValueError:
            continue
    return out


def checkpoints(store, task_id):
    """Durable checkpoints of the run: every recorded halt and every step-checkpoint hold."""
    from .halt_policy import STEP_REASON
    from .taskgraph import plan_get
    host = getattr(store, '_store', store)
    found = [dict(checkpoint='halt:' + obs_id, kind='halt', node_id=v.get('node_id'), reason=v.get('reason'),
                  evidence=[obs_id, *(v.get('evidence') or [])]) for obs_id, v in _records(host, task_id, 'operator_halt')]
    try:
        history = plan_get(host, task_id)['history']
    except Exception:  # noqa: BLE001 - no plan, no step checkpoints
        history = []
    for event in history:
        if event.get('origin') != 'operator':
            continue
        for item in (event.get('patch') or {}).get('hold') or []:
            if item.get('reason') == STEP_REASON:
                found.append(dict(checkpoint=f'step:{item["node_id"]}:{event["rev"]}', kind='step', node_id=item['node_id'],
                                  reason='step checkpoint before ' + item['node_id'], evidence=[]))
    return found


def turns(store, task_id):
    host = getattr(store, '_store', store)
    return {v['checkpoint']: dict(v, obs_id=o) for o, v in _records(host, task_id, TURN_KIND)}


def actions(store, task_id):
    host = getattr(store, '_store', store)
    return [dict(v, obs_id=o) for o, v in _records(host, task_id, ACTION_KIND)]


def _exists(host, task_id, record_id):
    try:
        host.read(task_id, record_id)
        return True
    except Exception:  # noqa: BLE001 - not a record of this task
        return False


def _node_of(host, task_id, record_id):
    row = host._db.execute('SELECT "values" FROM observations WHERE task_id=? AND obs_id=?', (task_id, record_id)).fetchone()
    try:
        return json.loads(row[0]).get('node_id') if row else None
    except (ValueError, AttributeError):
        return None


def _check_action(host, task_id, checkpoint, action):
    """The admitted action (normalized), or raise ValueError with the refusal reason."""
    if not isinstance(action, dict):
        raise ValueError('an action is an object with a type')
    kind = action.get('type')
    if kind not in ALLOWED:
        why = OTHER_ROLES.get(kind, 'it is not a run-manager action')
        raise ValueError(f'the run manager may write fix notes and ask questions only; {kind!r} is refused: {why}')
    extra = set(action) - FIELDS[kind]
    if extra:
        raise ValueError(f'a {kind} carries text and evidence only; refused fields: ' + ', '.join(sorted(map(str, extra))))
    text = action.get('text')
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT:
        raise ValueError(f'a {kind} needs text of 1 to {MAX_TEXT} characters')
    evidence = action.get('evidence_ids', [])
    if not isinstance(evidence, list) or len(evidence) > MAX_EVIDENCE or not all(isinstance(e, str) and e for e in evidence):
        raise ValueError(f'evidence_ids lists at most {MAX_EVIDENCE} record ids')
    missing = [e for e in evidence if not _exists(host, task_id, e)]
    if missing:
        raise ValueError('evidence_ids name records this task does not have: ' + ', '.join(missing))
    node_id = checkpoint.get('node_id')
    if action.get('node_id') not in (None, node_id):
        raise ValueError(f'this checkpoint is about node {node_id}')
    if kind == 'fix_note':
        linked = [e for e in evidence if e in checkpoint.get('evidence', []) or (node_id and _node_of(host, task_id, e) == node_id)]
        if not linked:
            raise ValueError("a fix note cites evidence of its checkpoint (the checkpoint's records or a record of "
                             'its node)')
    return dict(type=kind, text=text.strip(), evidence_ids=evidence, node_id=node_id)


def brief(store, task_id, checkpoint):
    """What the manager reads for one checkpoint: the checkpoint, its evidence (bounded) and the plan's state."""
    from .scheduler_brief import _record
    from .taskgraph import plan_get
    host = getattr(store, '_store', store)
    try:
        nodes = [{k: n.get(k) for k in ('node_id', 'state', 'hold', 'reason', 'final_contract')} for n in plan_get(host, task_id)['nodes']]
    except Exception:  # noqa: BLE001
        nodes = []
    return dict(schema='factory.manager-brief/1', task_id=task_id, checkpoint=checkpoint,
                evidence=[_record(host, task_id, rid, RECORD_CHARS) for rid in checkpoint.get('evidence', [])[:MAX_EVIDENCE]],
                plan=nodes, allowed=list(ALLOWED),
                rule='Write evidence-linked fix notes and questions for the human. You cannot pass a check, change a '
                     'verifier or its inputs, excuse an attempt, release a node, lift a pause or approve a model load.')


def run_turn(store, task_id, checkpoint, manager):
    """One manager turn for one checkpoint; a checkpoint that already had its turn returns that record."""
    host = getattr(store, '_store', store)
    done = turns(host, task_id).get(checkpoint['checkpoint'])
    if done is not None:
        return dict(done, already=True)
    error = None
    try:
        proposed = manager(brief(host, task_id, checkpoint))
    except Exception as exc:  # noqa: BLE001 - a failed turn is recorded once, not retried in a loop
        proposed, error = [], f'{type(exc).__name__}: {exc}'[:500]
    if not isinstance(proposed, list):
        proposed, error = [], error or 'the manager returned no list of actions'
    admitted, refused = [], []
    for index, action in enumerate(proposed):
        if index >= MAX_ACTIONS:
            refused.append(dict(index=index, reason=f'at most {MAX_ACTIONS} actions per checkpoint'))
            continue
        try:
            item = _check_action(host, task_id, checkpoint, action)
        except ValueError as exc:
            kind = action.get('type') if isinstance(action, dict) else None
            refused.append(dict(index=index, type=str(kind)[:60] if kind is not None else None, reason=str(exc)[:500]))
            continue
        row = host.append_observation(task_id, dict(
            kind=ACTION_KIND, values=dict(item, by=BY, checkpoint=checkpoint['checkpoint'], at=time.time()),
            host_run=dict(by=BY, module='jiuwenswarm.factory.run_manager'),
            limitations='A run-manager note or question; it changes no check, verifier, gate, attempt or node state.'))
        admitted.append(row['obs_id'])
        if item['type'] == 'question':
            _ask(host, task_id, checkpoint, item)
    row = host.append_observation(task_id, dict(
        kind=TURN_KIND, values=dict(checkpoint=checkpoint['checkpoint'], kind=checkpoint.get('kind'),
                                    node_id=checkpoint.get('node_id'), by=BY, admitted=admitted, refused=refused,
                                    error=error, at=time.time()),
        host_run=dict(by='controller', module='jiuwenswarm.factory.run_manager'),
        limitations='One run-manager turn for one durable checkpoint; refused actions changed nothing.'))
    return dict(row['values'], obs_id=row['obs_id'])


def _ask(host, task_id, checkpoint, item):
    path = Path(host.home, 'QUESTIONS.md')
    lines = [] if path.exists() else ['# Questions from the run manager', '']
    lines += [f'- **{task_id}** ({checkpoint["checkpoint"]}, {time.strftime("%Y-%m-%d %H:%M:%S")}): {item["text"]}']
    if item['evidence_ids']:
        lines.append('  evidence: ' + ', '.join(item['evidence_ids']))
    with path.open('a', encoding='utf-8') as out:
        out.write('\n'.join(lines) + '\n')


def manage(store, task_id, manager, extra=(), *, admit_worker=None):
    """Run the manager once for every checkpoint (recorded ones plus ``extra``) that has not had its turn."""
    if manager is None:
        return []
    done = turns(store, task_id)
    seen, results = set(), []
    for checkpoint in [*checkpoints(store, task_id), *extra]:
        key = checkpoint['checkpoint']
        if key in done or key in seen:
            continue
        seen.add(key)
        if admit_worker is not None:
            admit_worker()
        results.append(run_turn(store, task_id, checkpoint, manager))
    return results

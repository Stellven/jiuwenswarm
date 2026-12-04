"""Read-only activity from the Scheduler's persisted observations and actor journal."""

import json
import re
from pathlib import Path

from jiuwenswarm.factory.scheduler_actions import END_KIND
from jiuwenswarm.factory.store import NotFound


def _actor_calls(store, task_id, node_ids):
    filename = f'{task_id}.jsonl'
    if Path(filename).name != filename:
        return []
    journal = store.home / 'sessions' / filename
    if not journal.is_file():
        return []
    calls = {}
    with journal.open(encoding='utf-8') as stream:
        for line in stream:
            try:
                event = json.loads(line)
            except ValueError:
                continue  # A running actor can still be appending its last event.
            session = event.get('session_id') or ''
            prefix = task_id + '-'
            match = re.fullmatch(r'(.+)-g\d+', session.removeprefix(prefix))
            if not session.startswith(prefix) or not match or match[1] not in node_ids:
                continue
            if event.get('event_type') == 'chat.tool_call':
                tool = event['tool_call']
                if tool['name'].rsplit('.', 1)[-1] != 'cc_call':
                    continue
                args = tool.get('arguments')
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except ValueError:
                        continue
                if not isinstance(args, dict) or not args.get('cc') or not args.get('capability'):
                    continue
                key = tool['tool_call_id']
                row = dict(id=key, time=event['t'], node_id=match[1], kind='cc_call',
                           label=f"{args['cc']}.{args['capability']}", state='running')
                # Present the actual Source Workbench change using its recorded invocation.
                if args['cc'] == 'factory.source_workbench' and args['capability'] == 'edit':
                    inputs = args.get('inputs') or {}
                    row['change'] = {key: inputs[key] for key in ('path', 'replacements') if key in inputs}
                calls[(session, key)] = row
            elif event.get('event_type') == 'chat.tool_result':
                row = calls.get((session, event.get('tool_call_id')))
                if row is None:
                    continue
                result = event.get('result') or {}
                envelope = result.get('result') or {}
                content = envelope.get('content') or []
                try:
                    receipt = json.loads(content[0]['text']) if content else {}
                except (IndexError, KeyError, TypeError, ValueError):
                    receipt = {}
                provenance = receipt.get('provenance') or {}
                row.update(
                    state=receipt.get('state') or ('error' if envelope.get('isError') else result.get('status', 'returned')),
                    receipt=receipt.get('call'), reason=receipt.get('reason'),
                    seconds=max(0, (provenance.get('finished') or event['t']) - (provenance.get('started') or row['time'])),
                )
    return list(calls.values())


def activity(store, task_id, node_ids):
    task = store.get_task(task_id)
    events = _actor_calls(store, task_id, node_ids)
    rows = store._db.execute(
        'SELECT obs_id, kind, "values", created FROM observations WHERE task_id=? ORDER BY rowid', (task_id,),
    )
    turns = {}
    checks = {}
    terminal = None
    for obs_id, kind, raw, created in rows:
        if kind == 'operator_input':
            continue
        value = json.loads(raw)
        row = dict(id=obs_id, time=created, kind=kind, label=kind, node_id=value.get('node_id'))
        if kind == 'cc_call' and value.get('cc') and value.get('capability'):
            row['label'] = f"{value['cc']}.{value['capability']}"
        if kind == 'scheduler_turn':
            turns[value.get('turn_id')] = value.get('issued', created)
        if kind == 'scheduler_turn_outcome' and value.get('turn_id') in turns:
            row['seconds'] = max(0, value.get('at', created) - turns[value['turn_id']])
        if kind == 'node_check_request':
            checks[(value.get('key'), value.get('seq'))] = created
            row['subject'] = value.get('output')
        if kind == 'node_check':
            requested = checks.get((value.get('key'), value.get('request_seq')))
            if requested is not None:
                row['seconds'] = max(0, created - requested)
            selector = value.get('output', '')
            row['label'] = 'node_verifier' if selector == 'node' else (
                'capsule_checker' if selector.startswith('cc:') else 'host_output_check')
            row['subject'] = value.get('cc') or selector
            row['reason'] = value.get('reason')
        else:
            row['reason'] = next((value[field] for field in ('reason', 'stop_reason', 'rationale',
                                 'problems', 'summary', 'code') if isinstance(value.get(field), (str, list))), None)
        if kind == 'taskgraph_patch':
            row['subject'] = f"rev {value['rev']}" if 'rev' in value else None
            patch = value.get('patch') or {}
            for action in ('reopen', 'hold', 'release', 'retire', 'cancel'):
                for index, change in enumerate(patch.get(action) or []):
                    if isinstance(change, dict):
                        events.append(dict(row, id=f'{obs_id}:{action}:{index}', label=f'graph_{action}',
                                           node_id=change.get('node_id'), reason=change.get('reason')))
        if kind == 'source_diff' and value.get('patch_artifact'):
            try:
                patch = store.artifact_bytes(task_id, value['patch_artifact'])
                row['patch'] = patch[:65536].decode('utf-8', errors='replace')
            except NotFound:
                pass
        if kind in {'lab_request', 'lab_status', 'lab_report', 'lab_reference_report', 'lab_ab_comparison'}:
            row['subject'] = value.get('request_id')
        if kind == END_KIND:
            terminal = created
        row['state'] = value.get('verdict') or value.get('outcome') or value.get('state') or value.get('action')
        events.append(row)

    for decision_id, action, hypothesis, created in store._db.execute(
        'SELECT decision_id, action, hypothesis, created FROM decisions WHERE task_id=?', (task_id,),
    ):
        value = json.loads(action)
        events.append(dict(id=decision_id, time=created, kind='decision', label='run_decision',
                           node_id=value.get('node_id'), state=value.get('type'), reason=hypothesis))

    for attempt, kind, state, started, ended in store._db.execute(
        'SELECT attempt_id, kind, state, started, ended FROM attempts WHERE task_id=?', (task_id,),
    ):
        if started is not None:
            events.append(dict(id=attempt, time=started, kind='attempt', label=kind, state=state,
                               seconds=max(0, ended - started) if ended is not None else None))

    return dict(started=task['created'], ended=terminal, events=sorted(events, key=lambda row: row['time']))

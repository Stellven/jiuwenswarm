"""Read-only helpers for projecting recorded factory runs (used by the Factory Runs gateway views).

Everything here works on records the factory already wrote (``node_contract_final`` diffs, attempts and
``capped_run`` records, ``taskgraph_patch`` history, the scheduler agent transcript). Nothing writes to the
factory home.

* ``rebuild_preliminary`` / ``verified_preliminary``: the preliminary node contract from an admitted final and
  its recorded diff, accepted only when it reproduces the recorded preliminary digest exactly.
* ``run_view``: one durable job and its capped-run record as a flat row.
* ``replay_graph``: node states per recorded graph revision, tolerant of operations it does not know.
* ``read_briefs`` / ``tool_text``: what each scheduler session read, proposed and said.
* ``STEP_PREFIX``: the hold reason prefix of a step checkpoint (from ``halt_policy``).
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

from .halt_policy import STEP_REASON
from .node_finalize import digest, is_preliminary
from .story import replay_duration, replay_origin

STEP_PREFIX = STEP_REASON.split(':', 1)[0]
RECIPE_WORDS = {'convert': 'conversion', 'quantize': 'quantization', 'serve': 'server load', 'build': 'engine build',
                'manifest': 'pack digest', 'accuracy': 'accuracy run'}


def _clip(text, n=400):
    text = ' '.join(str(text or '').split())
    return text if len(text) <= n else text[:n - 1].rstrip() + '…'


# -- preliminary contracts -----------------------------------------------------------------------------------


def _list_key(items):
    if items and all(isinstance(x, dict) for x in items):
        return next((k for k in ('output', 'name', 'id') if all(k in x for x in items)), None)
    return None


def _walk(container, parts):
    """(parent, key) of a node_finalize.diff path inside container; keys may contain dots."""
    parent, rest = container, list(parts)
    while True:
        if isinstance(parent, dict):
            for cut in range(len(rest), 0, -1):
                key = '.'.join(rest[:cut])
                if key in parent or cut == 1:
                    if cut == len(rest):
                        return parent, key
                    parent, rest = parent.get(key), rest[cut:]
                    break
        elif isinstance(parent, list):
            key_name = _list_key(parent)
            for cut in range(len(rest), 0, -1):
                key = '.'.join(rest[:cut])
                match = next((x for x in parent if key_name and x.get(key_name) == key), None)
                if match is not None or cut == 1:
                    if cut == len(rest):
                        return parent, key
                    if match is None:
                        raise KeyError('.'.join(parts))
                    parent, rest = match, rest[cut:]
                    break
        else:
            raise KeyError('.'.join(parts))


def rebuild_preliminary(final, changes):
    """The preliminary node contract from an admitted final and its recorded diff (before values)."""
    prelim = copy.deepcopy(final)
    for change in sorted(changes or [], key=lambda c: -len(str(c.get('path', '')))):
        parent, key = _walk(prelim, str(change['path']).split('.'))
        before = copy.deepcopy(change.get('before'))
        if isinstance(parent, dict):
            if before is None:
                parent.pop(key, None)
            else:
                parent[key] = before
        else:
            key_name = _list_key(parent)
            index = next((i for i, x in enumerate(parent) if x.get(key_name) == key), None)
            if before is None:
                if index is not None:
                    parent.pop(index)
            elif index is None:
                parent.append(before)
            else:
                parent[index] = before
    return prelim


def verified_preliminary(final, changes, expected_digest):
    """The reconstructed preliminary contract when it is preliminary and its digest equals expected_digest exactly.

    None when it cannot be verified (no digest, a diff that does not apply, or a different digest)."""
    if not isinstance(expected_digest, str) or not expected_digest or not isinstance(final, dict):
        return None
    try:
        rebuilt = rebuild_preliminary(final, changes)
    except (ValueError, TypeError, AttributeError, KeyError, IndexError):
        return None
    return rebuilt if is_preliminary(rebuilt) and digest(rebuilt) == expected_digest else None


# -- jobs ----------------------------------------------------------------------------------------------------

def run_view(attempt, capped):
    """One durable job and its capped-run record (either may be missing)."""
    request = (attempt or {}).get('request') or (capped or {}).get('request') or {}
    result, error = (capped or {}).get('result') or {}, (capped or {}).get('error') or {}
    history = (attempt or {}).get('history') or []
    queued = next((h.get('created') for h in history if h.get('state') == 'queued'), None)
    started = next((h.get('created') for h in history if h.get('state') == 'running'), None) or (attempt or {}).get('started')
    ended = (attempt or {}).get('ended')
    seconds = (capped or {}).get('seconds')
    if capped and ended is None:
        ended = capped.get('_created')
    if started is None and ended is not None and isinstance(seconds, (int, float)):
        started = ended - seconds
    if seconds is None and started is not None and ended is not None:
        seconds = ended - started
    state = (attempt or {}).get('state') or ('succeeded' if (capped or {}).get('outcome') == 'ok' else 'failed')
    if capped and capped.get('outcome') not in (None, 'ok') and state == 'succeeded':
        state = 'failed'
    recipe = request.get('recipe') or (capped or {}).get('recipe')
    written = result.get('bytes') if recipe in {'convert', 'quantize', 'build'} else None
    source = (capped or {}).get('replayed_from') or request.get('replayed_from')
    origin = replay_origin(source)
    what = RECIPE_WORDS.get(recipe, recipe) or (attempt or {}).get('kind') or 'job'
    return dict(attempt_id=(attempt or {}).get('attempt_id') or (capped or {}).get('attempt_id'),
                node_id=request.get('node_id') or (capped or {}).get('node_id'), recipe=recipe,
                what=f'{what} replay verification' if origin else what, label=request.get('label') or request.get('name'),
                state=state, t_queued=queued, t_start=started, t_end=ended, seconds=seconds,
                memory_cap=(capped or {}).get('memory_cap'), peak_memory_bytes=(capped or {}).get('peak_memory_bytes'),
                min_available_bytes=(capped or {}).get('min_available_bytes'), bytes=None if origin else written,
                verified_bytes=written if origin and state == 'succeeded' else None,
                replayed_from=source, replay_source=origin,
                verification_duration=replay_duration(result.get('seconds', seconds)) if origin else None,
                bytes_read=result.get('bytes') if recipe == 'manifest' else None,
                probe=result.get('probe'), load_seconds=result.get('ready_s'), rows=result.get('rows'),
                commit=result.get('commit'), error=dict(code=error.get('code'), message=_clip(error.get('message'), 300)) if error else None,
                recorded=bool(capped))


# -- graph history -------------------------------------------------------------------------------------------

def graph_history(observations, task_id):
    return sorted([o['values'] for o in observations if o.get('kind') == 'taskgraph_patch'
                   and o.get('task_id', task_id) == task_id], key=lambda h: h['rev'])


NODE_DEFAULTS = dict(capability=None, inputs=[], depends_on=[], state='proposed', attempt_ids=[], evidence_ids=[], reason='')


def _apply_lenient(nodes, entry):
    """Apply one recorded graph patch the way taskgraph does, without validating it.

    A viewer must keep working on records written by newer factory code (an operator ``revise``, ops this
    module does not know yet): unknown operations are skipped and listed, never raised.
    """
    patch, origin, unknown = entry.get('patch') or {}, entry.get('origin'), []

    def restart(node, reason):
        node.update(state='proposed', reason=reason, evidence_ids=[])
        node.pop('final_contract', None)

    def descendants(key):
        out, frontier = [], [key]
        while frontier:
            parent = frontier.pop()
            for child, node in nodes.items():
                if parent in node.get('depends_on', []) and child not in out:
                    out.append(child)
                    frontier.append(child)
        return out

    for op, changes in patch.items():
        for change in changes if isinstance(changes, list) else []:
            key = change.get('node_id') if isinstance(change, dict) else None
            node = nodes.get(key)
            if op == 'add' and origin != 'operator':
                nodes[key] = copy.deepcopy(NODE_DEFAULTS) | copy.deepcopy(change)
            elif op == 'update' and node is not None:
                for field, value in change.items():
                    if field in {'attempt_ids', 'evidence_ids'}:
                        node[field] = list(dict.fromkeys(node.get(field, []) + list(value)))
                    elif field != 'node_id':
                        node[field] = value
            elif op in {'cancel', 'supersede'} and node is not None:
                node.update(state='cancelled' if op == 'cancel' else 'superseded', reason=change.get('reason', ''))
                if op == 'supersede':
                    node['superseded_by'] = change.get('by')
            elif op == 'finalize' and node is not None:
                node.update(final_contract=change.get('digest'), check=change.get('check'))
            elif op == 'hold' and node is not None:
                node['hold'] = change.get('reason', '')
            elif op == 'release' and node is not None:
                node.pop('hold', None)
            elif op == 'retire' and node is not None:
                node.update(state='cancelled', reason='retired by operator: ' + change.get('reason', ''))
                node.pop('hold', None)
                for other in nodes.values():
                    other['depends_on'] = [d for d in other.get('depends_on', []) if d != key]
            elif op == 'reopen' and node is not None:
                restart(node, 'reopened by operator: ' + change.get('reason', ''))
                for child in descendants(key):
                    if nodes[child]['state'] not in {'cancelled', 'superseded', 'proposed'}:
                        restart(nodes[child], f'upstream {key} reopened by operator')
            elif op == 'revise':
                action = change.get('action')
                if action == 'add' and isinstance(change.get('node'), dict):
                    nodes[key] = copy.deepcopy(NODE_DEFAULTS) | copy.deepcopy(change['node'])
                elif action == 'cancel' and node is not None:
                    node.update(state='cancelled', reason='retired by operator revise: ' + change.get('reason', ''))
                    node.pop('hold', None)
                elif action == 'update' and node is not None:
                    if 'depends_on' in change:
                        node['depends_on'] = list(change['depends_on'])
                    for field in ('title', 'kind', 'capability', 'check', 'resources'):
                        if field in change:
                            node[field] = change[field]
                    if change.get('unfinalize'):
                        node.pop('final_contract', None)
                    if change.get('state') == 'proposed':
                        node['state'] = 'proposed'
                else:
                    unknown.append(f'revise {action}')
            else:
                unknown.append(op)
    return unknown


def replay_graph(history):
    """{rev: {node_id: node}} for every recorded graph revision (rev 0 is the empty graph), and skipped ops."""
    graphs, nodes, skipped = {0: {}}, {}, {}
    for entry in sorted(history, key=lambda h: h['rev']):
        unknown = _apply_lenient(nodes, entry)
        if unknown:
            skipped[entry['rev']] = unknown
        graphs[entry['rev']] = copy.deepcopy(nodes)
    return graphs, skipped


# -- scheduler transcript ------------------------------------------------------------------------------------

BRIEF_SECTIONS = {'task': 'the task (title, purpose, scope)', 'plan': 'the plan with node states', 'neighbours': 'neighbouring steps',
                  'briefing': "the planner's notes for this step", 'preliminary': 'the preliminary contract',
                  'draft_final': 'a draft final contract', 'inputs': 'resolved inputs', 'upstream': 'accepted upstream evidence',
                  'failures': 'earlier failures of this step', 'earlier_finals': 'earlier finals of this step',
                  'capsules': 'capsule docs and capabilities', 'machine': 'machine state', 'constraints': 'operator constraints',
                  'resources': 'task resources', 'operator_inputs': 'operator inputs', 'refusals': 'earlier refusals',
                  'rule': 'the never-weaker rule'}


def tool_text(result):
    """The text a cc tool returned, parsed as JSON when it is JSON."""
    try:
        value = json.loads(result) if isinstance(result, str) else result
        text = value['result']['content'][0]['text']
        return json.loads(text)
    except (ValueError, KeyError, IndexError, TypeError):
        return None


def read_briefs(home, task_id):
    """Per scheduler session: the briefs it read (sections and sizes), its proposals and its closing words.

    Source: sessions/<task>.scheduler.jsonl, the scheduler agent's transcript (tool calls and results)."""
    path = Path(home) / 'sessions' / f'{task_id}.scheduler.jsonl'
    if not path.is_file():
        return []
    sessions, calls, turns, latest_turn = {}, {}, {}, {}
    with path.open(encoding='utf-8') as source:
        for line in source:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            sid = e.get('session_id')
            if e.get('event') == 'turn.start':
                latest_turn = dict(node_id=e.get('node_id'), model=e.get('model'), attempt=e.get('attempt'))
                if sid:
                    turns[sid] = latest_turn
                continue
            if not sid:
                continue
            # Existing transcripts omit the session ID from their turn headers.
            turn = turns.get(sid, latest_turn)
            session = sessions.setdefault(sid, dict(session=sid, node_id=turn.get('node_id'), model=turn.get('model'),
                                                    attempt=turn.get('attempt'), t=e.get('t'), briefs=[], proposals=[], said=None))
            kind = e.get('event_type')
            if kind == 'chat.tool_call':
                call = e.get('tool_call') or {}
                calls[sid, call.get('tool_call_id')] = call
            elif kind == 'chat.tool_result':
                call = calls.get((sid, e.get('tool_call_id'))) or {}
                args = call.get('arguments') or {}
                if call.get('name') != 'cc.cc_call':
                    continue
                value = tool_text(e.get('result'))
                outputs = (value or {}).get('outputs') or {}
                if args.get('capability') == 'brief' and isinstance(outputs.get('brief'), dict):
                    brief = outputs['brief']
                    sections = [dict(name=k, label=BRIEF_SECTIONS.get(k, k), bytes=len(json.dumps(v, ensure_ascii=False)),
                                     items=len(v) if isinstance(v, (list, dict)) else None)
                                for k, v in brief.items() if k not in {'schema', 'task_id', 'node_id', 'state'} and v not in (None, [], {}, '')]
                    session['briefs'].append(dict(t=e.get('t'), schema=brief.get('schema'), bytes=len(json.dumps(brief, ensure_ascii=False)),
                                                  sections=sorted(sections, key=lambda s: -s['bytes'])))
                elif args.get('capability') == 'propose':
                    result = outputs.get('result') or {}
                    session['proposals'].append(dict(t=e.get('t'), admitted=result.get('admitted'), problems=result.get('problems') or [],
                                                     digest=result.get('digest'), state=(value or {}).get('state')))
            elif kind == 'chat.final':
                session['said'] = _clip(e.get('content'), 700)
    return [s for s in sessions.values() if s['node_id']]


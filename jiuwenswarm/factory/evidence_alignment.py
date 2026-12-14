"""Actor feedback and repair accounting for evidence in a bound node attempt."""
import json

from . import node_check
from .store import NotFound


def _reservation(request):
    return {name: request[name] for name in ('obs_id', 'output', 'seq')}


def _inputs(subject):
    return {key: value for key, value in subject['inputs'].items() if key != 'verifier_inputs'}


def _subjects(host, request, result):
    if 'subjects' in request:
        return request['subjects']
    if result and 'subjects' in result:
        return result['subjects']
    # Older reservation rows can still name an intact, host-admitted packet.
    path = host.home / 'node-checks' / f'{request["key"]}-{request["seq"]}' / 'request.json'
    try:
        packet = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    if isinstance(packet, dict) and node_check._packet_digest(packet) == request['packet_sha256']:
        return packet.get('subjects', {})
    return {}


def _evidence_outputs(spec):
    return {output['name'] for output in spec['outputs'] if output['kind'] == 'evidence'}


def _generation(binding):
    return dict(reopen=binding['reopen'], final=binding['final_digest'], final_generation=binding['generation'])


def feedback(host, task_id, node, spec, binding, decision):
    """Display active snapshots and offer exact candidate inputs for a missing sign-off."""
    evidence = _evidence_outputs(spec)
    if not evidence or not binding or node_check._is_deterministic_only(spec):
        return None
    parts, _, _ = decision
    results = {(row['output'], row.get('request_seq'), row['key']): row
               for row in node_check.current_checks(host, task_id, node, None) if row['state'] == 'finished'}
    active, latest = {}, {}
    for request in node_check.decision_reservations(host, task_id, node, _generation(binding)):
        if request.get('binding') != binding['digest']:
            continue
        latest[request['output']] = request
        for name, digest in request['candidates'].items():
            if name not in active or active[name]['digest'] != digest:
                active[name] = dict(digest=digest, reservation=_reservation(request))
            if 'inputs' not in active[name]:
                result = results.get((request['output'], request['seq'], request['key']))
                subject = _subjects(host, request, result).get(name)
                if subject:
                    active[name]['inputs'] = _inputs(subject)

    states = {}
    for cc in spec['ccs']:
        cc_id = cc['cc']
        label = 'cc:' + cc_id
        request = latest.get(label)
        part = parts.get(cc_id)
        if request is None:
            state = dict(state='missing')
        else:
            result = results.get((label, request['seq'], request['key']))
            changed = {name: dict(previous_digest=digest, active_digest=active[name]['digest'],
                                  reservation=active[name]['reservation'])
                       for name, digest in request['candidates'].items() if active[name]['digest'] != digest}
            state = dict(reservation=_reservation(request), candidates=request['candidates'])
            if result:
                state['result_id'] = result['obs_id']
            if changed:
                state.update(state='superseded', reason='Another reservation changed the candidate', changed=changed)
            elif not result:
                state.update(state='running')
            elif part and part['obs_id'] == result['obs_id'] and part['passed'] and part['binding'] == binding['digest']:
                state.update(state='current')
            elif part and part['obs_id'] == result['obs_id'] and part['outcome'] == 'fail':
                state.update(state='failed', reason=part['reason'])
            elif result['outcome'] == 'error':
                state.update(state='error', reason=result['reason'])
            else:
                state.update(state='superseded', reason='The retained decision no longer matches its subject or measurements')
        states[cc_id] = state

        required = set(cc['outputs'])
        # Include declared sibling candidates and any extra prerequisites that this CC already supplied.
        for entry in node_check.tool_entries(dict(outputs=spec['outputs'], ccs=[cc])):
            required.update(name for name, tool in node_check._sibling_selectors(entry, entry.get('inputs', {}))
                            if tool is None)
        if request:
            required.update(request['candidates'])
        if (state['state'] in {'missing', 'superseded'} and required & evidence
                and required <= active.keys() and all('inputs' in active[name] for name in required)):
            candidates = {name: active[name]['inputs'] for name in sorted(required)}
            snapshot = dict(binding=binding['digest'], candidates={name: active[name]['digest'] for name in candidates})
            state['call'] = dict(cc='factory.node_check', capability='start',
                                 inputs=dict(node_id=node['node_id'], output=label, candidates=candidates,
                                             step_claim='Review this retained candidate snapshot.',
                                             expected_snapshot=snapshot))

    outputs = {name: dict(digest=item['digest'], reservation=item['reservation'],
                          **({'refs': item['inputs']['refs']} if 'refs' in item.get('inputs', {}) else {}))
               for name, item in active.items() if name in evidence}
    return dict(outputs=outputs, ccs=states, binding=binding['digest'], generation=_generation(binding))


def _content(host, task_id, ref):
    """Project receipt content for progress accounting. Exact custody still uses _subject."""
    try:
        artifact = host._get('artifacts', task_id, ref)
        return {('artifact', artifact['sha256'])}
    except NotFound:
        pass
    try:
        row = host._get('observations', task_id, ref)
    except NotFound:
        return set()
    if row.get('error') or row['kind'] in {node_check.KIND, node_check.REQUEST_KIND}:
        return set()
    provenance = {k: v for k, v in (row['host_run'] or {}).items() if k not in {'call_id', 'cc_attempt'}}
    blobs = set()
    for artifact_id in row['source_artifacts']:
        try:
            blob = host._get('artifacts', task_id, artifact_id)
        except NotFound:
            continue
        blobs.add(('artifact', blob['sha256']))
    return blobs | {('observation', node_check._sha(
        [row['kind'], row['values'], provenance, sorted(blobs)]))}


def repair_progress(host, task_id, node, spec, binding):
    """Replay settled realignments in ledger order, independently of actor turns and restarts."""
    if not binding or node_check._is_deterministic_only(spec):
        return {}
    reviewers = {name: {'cc:' + cc['cc'] for cc in spec['ccs'] if name in cc['outputs']}
                 for name in _evidence_outputs(spec)}
    reviewers = {name: labels for name, labels in reviewers.items() if len(labels) > 1}
    if not reviewers:
        return {}
    generation = _generation(binding)
    requests, active, finished, progress, content = {}, {}, {}, {}, {}
    rows = host._db.execute(
        'SELECT obs_id, kind, "values", host_run FROM observations WHERE task_id=? AND kind IN (?, ?) '
        'AND json_extract("values", \'$.node_id\')=? AND json_extract("values", \'$.binding\')=? ORDER BY rowid',
        (task_id, node_check.REQUEST_KIND, node_check.KIND, node['node_id'], binding['digest']))
    for obs_id, kind, values, host_run in rows:
        row = json.loads(values)
        if row.get('generation') != generation or 'candidates' not in row:
            continue
        label = row['output']
        if kind == node_check.REQUEST_KIND:
            if json.loads(host_run or '{}'):
                requests[label] = row
                active.update(row['candidates'])
                finished.pop(label, None)
            continue
        request = requests.get(label)
        if (not request or row['state'] != 'finished' or row['request_seq'] != request['seq']
                or row['key'] != request['key'] or label in finished):
            continue
        finished[label] = row['outcome']
        if (row['outcome'] not in {'pass', 'fail'} or (row['passed'] and not node_check._has_agent_judgment(row))
                or any(active[name] != digest for name, digest in row['candidates'].items())):
            continue
        for name, digest in row['candidates'].items():
            if label not in reviewers.get(name, ()):
                continue
            state = progress.setdefault(name, dict(digest=None, used=0, seen=set(), judged={}, passing=set()))
            if digest != state['digest']:
                subject = row.get('subjects', request.get('subjects', {})).get(name)
                if not subject:
                    continue  # An older receipt may preserve the digest without the reference snapshot.
                refs = subject['inputs']['refs']
                coverage = set()
                for ref in refs.get('evidence_ids', []) + refs.get('artifact_ids', []):
                    if ref not in content:
                        content[ref] = _content(host, task_id, ref)
                    coverage.update(content[ref])
                if coverage - state['seen']:
                    state['used'] = 0
                elif any(other != label and previous != digest for other, previous in state['judged'].items()):
                    state.update(used=state['used'] + 1, result_id=obs_id)
                state['seen'].update(coverage)
                state.update(digest=digest, passing=set())
            elif row['passed'] and label not in state['passing']:
                state['used'] = 0  # One more CC now signs the same scope.
            if row['passed']:
                state['passing'].add(label)
            else:
                state['passing'].discard(label)
            state['judged'][label] = digest
    return {name: dict(used=state['used'], result_id=state.get('result_id'), digest=state['digest'])
            for name, state in progress.items()
            if state['digest'] == active[name] and state['passing'] != reviewers[name]
            and all(label not in requests or finished.get(label) in {'pass', 'fail', 'superseded'}
                    or requests[label]['candidates'].get(name) != active[name] for label in reviewers[name])}

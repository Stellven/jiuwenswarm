"""Read the enrolled task and its CCv2 call ledger without opening a writable Factory store."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'integrations' / 'm2'))
from trace import Trace, document_digest


def readonly(path):
    return sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=2)


def receipts(route, proposal):
    home = Path(route['home']).resolve(strict=True)
    task, node = route['task_id'], route['node_id']
    with closing(readonly(home / 'factory.sqlite')) as db:
        db.row_factory = sqlite3.Row
        db.execute('BEGIN')
        trace = Trace(db, home, task, False).capsule_evidence()
    evidence = []
    request = next((r for r in trace['cc_requests'] if r.get('rsi_proposal', {}).get('observation_id') == proposal
                    and r['values']['node_id'] == node and r['rsi_proposal']['values']['finding_id'] == route['finding_id']), None)
    if not request:
        return evidence
    rid = request['request_id']
    evidence.append(dict(kind='admitted', ref=rid))
    parent = request['current_release']
    if parent and parent['status'] == 'manifest_verified':
        evidence.append(dict(kind='scheduler_parent', ref=rid, parent_release=parent['release_digest']))
    for job in trace['cc_factory_jobs']:
        result = job['result']
        if job['values'].get('request_id') == rid and result and result['values']['outcome'] != 'experimental_admitted':
            value = result['values']
            reasons = [reason for candidate in value['candidates'] for reason in candidate.get('reasons', [])]
            return evidence + [dict(kind='failed', ref=result['observation_id'], reason=str([value['outcome'], *reasons])[:800])]
    for action in request['actions']:
        if action['kind'] == 'cc_request_expired':
            return evidence + [dict(kind='failed', ref=action['observation_id'], reason=action['values'].get('reason') or 'Request expired')]
    reg = request['registration']
    if not reg:
        return evidence
    pin = reg['values']
    evidence.append(dict(kind='registered', ref=reg['observation_id'], cc=pin['cc'], release=pin['release'],
                         version=pin['version'], qualification=pin['qualification']['verification_ids']))
    criterion = route.get('success')
    if not criterion or criterion['kind'] != 'node':
        return evidence
    bindings = {b['values']['digest'] for b in trace['cc_dispatch_bindings']
                if reg['observation_id'] in b['registration_ids'] and b['values']['node_id'] == node}
    if not bindings:
        return evidence
    with closing(readonly(home / 'ccstore' / 'calls.sqlite')) as calls:
        rows = calls.execute("""SELECT receipt FROM calls WHERE json_extract(receipt,'$.consumer_scope.registration')=?
                                ORDER BY rowid""", (reg['observation_id'],))
        for (raw,) in rows:
            call = json.loads(raw)
            scope = call['consumer_scope']
            if (scope.get('task_id') != task or scope.get('node_id') != node or scope.get('cc') != pin['cc']
                    or scope.get('binding') not in bindings or call['release'] != pin['release']
                    or call['capability'] != criterion['operation'] or call['state'] not in ('succeeded', 'failed', 'blocked')
                    or document_digest(call['provenance'].get('inputs')) != criterion['inputs_sha256']):
                continue
            actual = call.get('outputs', {})
            for name in criterion['output_path']:
                if not isinstance(actual, dict) or name not in actual:
                    return evidence + [dict(kind='failed', ref=call['key'], release=pin['release'],
                                            reason='Expected node output is missing: ' + str(call.get('reason')))]
                actual = actual[name]
            expected = criterion['expected']
            passed = (call['state'] == 'succeeded' and call['completeness'] == 'complete'
                      and isinstance(actual, bool) == isinstance(expected, bool) and actual == expected)
            evidence.append(dict(kind='node', ref=call['key'], node_id=node, operation=call['capability'],
                                 inputs_sha256=criterion['inputs_sha256'], release=call['release'], passed=passed,
                                 expected=expected, actual=actual if type(actual) in (int, float, bool, str) else None,
                                 reason=f'{call["state"]}: expected {expected!r}, observed {str(actual)[:180]}'))
            break
    return evidence


if __name__ == '__main__':
    packet = json.load(sys.stdin)
    print(json.dumps(receipts(packet['route'], packet['proposal'])))


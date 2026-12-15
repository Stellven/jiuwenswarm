"""Host custody for exact Source Workbench recertification claims."""
from hashlib import sha256
import json
import os
import re
import stat
import tempfile
import time

from .source_check_evidence import CC, encode
from .source_workbench import MAX_FILE_BYTES, Workbench, _parts, require_source_guard
from .store import Store

CLAIM_TYPE = 'factory.workbench-source-ranges/1'
HEX = re.compile(r'[0-9a-f]{64}')
LEGACY_ID = re.compile(r'[0-9a-f]{32}')
RECHECK = 'cc.cc_source_recheck_ranges'
RANGE_FIELDS = {'path', 'offset', 'end_offset', 'sha256'}
MAX_PROOF_BYTES = 1024 * 1024


def range_inputs(ranges):
    """The same bounded input contract at recertification and when opening a proof."""
    if not isinstance(ranges, list) or not 1 <= len(ranges) <= 32:
        raise ValueError('Supply one to 32 bounded source ranges')
    total = 0
    for row in ranges:
        if (not isinstance(row, dict) or row.keys() != RANGE_FIELDS
                or not isinstance(row['sha256'], str) or not HEX.fullmatch(row['sha256'])
                or type(row['offset']) is not int or type(row['end_offset']) is not int
                or not 0 <= row['offset'] < row['end_offset'] <= MAX_FILE_BYTES
                or row['end_offset'] - row['offset'] > 8192):
            raise ValueError('Each bounded range needs the file, its SHA256 and at most 8192 bytes')
        _parts(row['path'])
        total += row['end_offset'] - row['offset']
    if total > 64 * 1024:
        raise ValueError('Combined bounded source ranges exceed 64 KiB')


def _read(path, limit):
    if path.resolve() != path:
        raise ValueError('Source claim proof is outside its host archive')
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError('Invalid source claim proof file')
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError('Source claim proof exceeds its archive bound')
    return data


def seal(home, consumer, release, identity, stamps, result):
    """Persist a host-issued proof before exposing its content address."""
    proof = dict(format=CLAIM_TYPE, consumer=consumer, release=release, identity=identity, stamps=stamps,
                 result=result, issued_at=time.time())
    data = encode(proof)
    digest = sha256(data).hexdigest()
    root = home / 'source-claims'
    root.mkdir(mode=0o700, exist_ok=True)
    if root.resolve() != root or len(data) > MAX_PROOF_BYTES:
        raise ValueError('Invalid source claim archive')
    with tempfile.NamedTemporaryFile(dir=root) as staged:
        staged.write(data)
        staged.flush()
        os.fsync(staged.fileno())
        target = root / digest
        try:
            os.link(staged.name, target)
        except FileExistsError:
            if _read(target, MAX_PROOF_BYTES) != data:
                raise ValueError('Source claim archive differs from its digest')
        Store._fsync_dir(root)
        Store._fsync_dir(home)
    return dict(claim_type=CLAIM_TYPE, ref=digest)


def _legacy(store, consumer, binding, ref, deadline, since):
    """Require one exact tool call/result pair in the admitted task Actor journal."""
    task_id, node_id = consumer['task_id'], consumer['node_id']
    path = store.home / 'sessions' / (task_id + '.jsonl')
    journal = _read(path, 32 * 1024 * 1024)
    starts, ends, calls, results = {}, {}, [], []
    for line in journal.splitlines():
        event = json.loads(line)
        kind = event.get('event_type', event.get('event'))
        turn = event.get('turn')
        if kind == 'turn.start':
            starts.setdefault(turn, []).append(event)
        elif kind == 'turn.end':
            ends.setdefault(turn, []).append(event)
        elif kind == 'chat.tool_call' and (event.get('tool_call') or {}).get('tool_call_id') == ref:
            calls.append(event)
        elif kind == 'chat.tool_result' and event.get('tool_call_id') == ref:
            results.append(event)
    call, = calls
    result, = results
    start, = starts[call['turn']]
    finish, = ends[call['turn']]
    session = start['session_id']
    args = call['tool_call']['arguments']
    transport = result['result']
    if not isinstance(transport, dict) or transport.get('status') != 'success' or transport['result']['isError'] is not False:
        raise ValueError('Historical Workbench tool call did not succeed')
    packet = transport['result']
    output = packet.get('structuredContent')
    if output is None:
        block, = packet['content']
        if block['type'] != 'text':
            raise ValueError('Invalid historical Workbench response')
        output = json.loads(block['text'])
    query = json.loads(start['query'])
    node = query['node']
    dispatch = consumer['binding']
    if (call['tool_call']['name'] != RECHECK or result['tool_name'] != RECHECK
            or not isinstance(session, str) or not session
            or result['turn'] != call['turn'] or result['session_id'] != session or call['session_id'] != session
            or finish.get('session_id', session) != session
            or not since <= start['t'] <= call['t'] <= result['t'] <= min(finish['t'], deadline)
            or query['task_id'] != task_id or query['node_id'] != node_id or node['node_id'] != node_id
            or query.get('dispatch', node.get('dispatch')) != dispatch or node.get('dispatch', dispatch) != dispatch
            or node['generation'] != dict(final=binding['final_digest'], final_generation=binding['generation'],
                                          reopen=binding['reopen'])
            or not isinstance(output, dict) or query.get('checkout', query.get('workspace')) != output['checkout']['root']
            or output.keys() != {'checkout', 'dispatch', 'inspection_call_ids', 'ranges'}
            or args.keys() != {'expected_head', 'ranges'} or args['expected_head'] != output['checkout']['head']
            or args['ranges'] != [{k: r[k] for k in RANGE_FIELDS} for r in output['ranges']]):
        raise ValueError('Historical Workbench receipt differs from its admitted Actor call')
    # The opaque transport ID has no independent custody. Require an exact copy of
    # the paired response in the task's transport archive, then validate all native calls.
    directory = store.home / 'tool-receipts' / sha256(task_id.encode()).hexdigest()
    retained, = directory.glob('*/' + ref + '.json')
    if json.loads(_read(retained, MAX_PROOF_BYTES)) != transport:
        raise ValueError('Historical Workbench transport differs from the Actor journal')
    return output, (call['t'], result['t']), sha256(encode(transport)).hexdigest()


def _native(read, call, consumer, release, checkout, capability, inputs):
    receipt = read(call)
    if (receipt['call_id'] != call or receipt['producer'] != CC or receipt['release'] != release
            or receipt['completeness'] != 'complete'
            or receipt.get('consumer_scope') != consumer or receipt['capability'] != capability
            or receipt['resources'].get('workspace') != dict(kind='workspace', path=checkout['root'])
            or receipt['inputs'] != inputs):
        raise ValueError('Native Workbench receipt is outside the exact consumer, release or request')
    return receipt


def _checkout_identity(workbench):
    head, tree = workbench.git('rev-parse', 'HEAD', 'HEAD^{tree}').splitlines()
    info = workbench.root.stat()
    return dict(root=str(workbench.root), head=head, tree=tree, device=info.st_dev, inode=info.st_ino)


def snapshot(workbench, paths):
    identity = _checkout_identity(workbench)
    if workbench.git('status', '--porcelain', '--untracked-files=all'):
        raise ValueError('Source certification requires a clean Workbench checkout')
    return identity, {path: workbench.source_stamp(path) for path in dict.fromkeys(paths)}


def _verify(store, read, consumer, release, proof, bounds, identity=None, stamps=None):
    """Authenticate each exact native request and compare the archived bytes with current source."""
    if proof['dispatch'] != consumer['binding']:
        raise ValueError('Workbench proof belongs to another dispatch')
    checkout = proof['checkout']
    prior, final = proof['inspection_call_ids']
    ranges = proof['ranges']
    requested = [{k: row[k] for k in RANGE_FIELDS} for row in ranges]
    range_inputs(requested)
    workbench = Workbench(store, consumer['task_id'], checkout=checkout['root'], bound_node=consumer['node_id'])
    current, current_stamps = snapshot(workbench, (row['path'] for row in requested))
    if checkout != {k: current[k] for k in ('root', 'head', 'tree')} or (identity is not None and current != identity):
        raise ValueError('Workbench checkout identity changed')
    if stamps is not None and current_stamps != stamps:
        raise ValueError('Certified Workbench file was replaced or modified')

    def evidence(receipt):
        return {key: receipt[key] for key in ('call_id', 'request_sha256', 'receipt_sha256', 'build_record_sha256')
                if key in receipt}

    start, end = (_native(read, call, consumer, release, checkout, 'inspect', {'limit': 1})
                  for call in (prior, final))
    previous = start['finished']
    if not bounds[0] <= start['started'] <= previous < end['started'] <= end['finished'] <= bounds[1]:
        raise ValueError('Native Workbench calls are outside the recertification interval')
    for inspect in (start, end):
        result = inspect['outputs']['result']
        if result['status'] or checkout != {k: result[k] for k in checkout}:
            raise ValueError('Native Workbench inspection differs from the clean checkout')
    files, verified = {}, []
    for row, requested_row in zip(ranges, requested):
        path, offset, stop, digest = (row[k] for k in ('path', 'offset', 'end_offset', 'sha256'))
        call, = row['bounded_read_call_ids']
        if row.keys() != RANGE_FIELDS | {'bounded_read_call_ids'}:
            raise ValueError('Invalid certified Workbench range')
        inputs = dict(path=path, offset=offset, limit=stop-offset)
        require_source_guard(workbench, 'read', inputs)
        if path not in files:
            data, _ = workbench.bytes(path)
            if stamps is None and current_stamps[path][-1] > int(start['started'] * 1_000_000_000):
                raise ValueError('Certified Workbench file was replaced or modified')
            files[path] = data, sha256(data).hexdigest()
        data, actual_digest = files[path]
        archived = _native(read, call, consumer, release, checkout, 'read', inputs)
        result = archived['outputs']['result']
        endpoint = result['next_offset'] if result['next_offset'] is not None else result['bytes']
        if (not previous < archived['started'] <= archived['finished'] < end['started'] or result['path'] != path
                or actual_digest != digest or result['sha256'] != digest or result['bytes'] != len(data)
                or not stop <= len(data) or endpoint != stop or result['text'].encode('utf-8') != data[offset:stop]):
            raise ValueError('Certified Workbench path, hash or byte extent differs from current source')
        previous = archived['finished']
        verified.append(dict(requested_row, **evidence(archived), span_sha256=sha256(data[offset:stop]).hexdigest()))
    if snapshot(workbench, current_stamps) != (current, current_stamps):
        raise ValueError('Workbench source changed during claim validation')
    return dict(checkout=checkout, inspections=[evidence(start), evidence(end)], ranges=verified,
                witness=dict(identity=current, stamps=current_stamps))


def require_current(store, task_id, node_id, witnesses):
    for witness in witnesses:
        identity = witness['identity']
        workbench = Workbench(store, task_id, checkout=identity['root'], bound_node=node_id)
        if snapshot(workbench, witness['stamps']) != (identity, witness['stamps']):
            raise ValueError('The authenticated Workbench source changed after projection')


def resolve(store, req, binding, name, subject, read, since):
    """Resolve only claims explicitly attached to the reserved output observation."""
    proofs = []
    task_id, node_id = req['task_id'], req['node_id']
    for record in subject.get('records', []):
        values = record.get('values')
        if not isinstance(values, dict) or 'workbench' not in values:
            continue
        claim = values['workbench']
        if not isinstance(claim, dict):
            raise ValueError('Invalid Workbench claim')
        if (subject['sha256'] != req['candidates'][name] or binding['digest'] != req['binding']
                or binding['task_id'] != task_id or binding['node_id'] != node_id):
            raise ValueError('Workbench claim differs from the reserved candidate or dispatch')
        consumer = dict(task_id=task_id, node_id=node_id, cc=CC, binding=binding['digest'])
        release = binding['releases'][CC]['release']
        from .scheduler_actions import selected_capsules
        selected = selected_capsules(store, task_id, node_id, bound_releases={CC: release})
        if (pin := selected.get(CC)) and pin.get('registration') and pin['release'] == release:
            consumer['registration'] = pin['registration']
        obs_id = record['obs_id']
        if obs_id not in subject['refs'].get('evidence_ids', []):
            raise ValueError('Link the Workbench observation through refs.evidence_ids')
        original = store.read(task_id, obs_id)
        if original['values']['workbench'] != claim:
            raise ValueError('Workbench claim differs from the reserved observation')
        deadline = original['created']
        if original['values'].get('node_id') != node_id or values.get('output', name) != name:
            raise ValueError('Workbench claim addresses a different output or node')
        for key, expected in dict(task_id=task_id, dispatch=binding['digest'],
                                  final_contract=binding['final_digest']).items():
            if values.get(key, expected) != expected:
                raise ValueError('Workbench claim addresses a different task or dispatch')

        legacy = 'native_recheck_receipt' in claim
        if legacy:
            ref = claim['native_recheck_receipt']
            if (claim.keys() != {'native_recheck_receipt', 'inspection_call_ids', 'file_sha256'}
                    or not isinstance(ref, str) or not LEGACY_ID.fullmatch(ref)):
                raise ValueError('Invalid historical Workbench claim')
            source, bounds, transport_digest = _legacy(store, consumer, binding, ref, deadline, since)
            hashes = {row['path']: row['sha256'] for row in source['ranges']}
            if (values.get('commit') != source['checkout']['head'] or values.get('tree') != source['checkout']['tree']
                    or claim['inspection_call_ids'] != source['inspection_call_ids'] or claim['file_sha256'] != hashes):
                raise ValueError('Historical Workbench receipt differs from the submitted source scope')
            verified = _verify(store, read, consumer, release, source, bounds)
            verified['legacy_transport_sha256'] = transport_digest
        else:
            ref = claim.get('ref')
            if (claim.keys() != {'claim_type', 'ref'} or claim['claim_type'] != CLAIM_TYPE
                    or not isinstance(ref, str) or not HEX.fullmatch(ref)):
                raise ValueError('Invalid typed Workbench claim')
            data = _read(store.home / 'source-claims' / ref, MAX_PROOF_BYTES)
            proof = json.loads(data)
            if (sha256(data).hexdigest() != ref or proof['format'] != CLAIM_TYPE or proof['consumer'] != consumer
                    or proof['release'] != release or not since <= proof['issued_at'] <= deadline):
                raise ValueError('Retained Workbench proof differs from its reference or review scope')
            verified = _verify(store, read, consumer, release, proof['result'], (since, proof['issued_at']),
                               proof['identity'], proof['stamps'])
        checkout = verified['checkout']
        if (values.get('dirty', False) is not False
                or any(values.get(k, expected) != expected for k, expected in (
                    ('root', checkout['root']), ('checkout', checkout['root']), ('head', checkout['head']),
                    ('commit', checkout['head']), ('tree', checkout['tree'])))):
            raise ValueError('Workbench claim differs from the submitted checkout')
        proofs.append(dict(verified, claim_type=CLAIM_TYPE, ref=ref, output=name, observation=obs_id,
                           candidate_sha256=subject['sha256'], release=release, consumer=consumer))
    return proofs

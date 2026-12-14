"""Evidence from a successful task-owned Spark image build."""
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import tarfile

from .execution_binding import digest
from .release import open_payload, payload_path
from .store import ArtifactConflict, NotFound


CHECKOUT_NAMESPACE = ':checkout:'  # ScopedStore reserves colon-delimited IDs for host evidence.


def _fields(value, keys):
    return {key: value[key] for key in keys if key in value}


def _json_file(path, root):
    if payload_path(path, root) != path:
        raise ValueError('Builder invocation file is outside its recorded directory')
    with open_payload(path) as stream:
        data = stream.read((4 << 20) + 1)
    if len(data) > 4 << 20:
        raise ValueError('Builder invocation file exceeds its evidence limit')
    return json.loads(data), hashlib.sha256(data).hexdigest()


def _submit_event(store, task_id, attempt):
    path = store.home / 'telemetry' / 'events.jsonl'
    if not path.is_file():
        return None
    with path.open(encoding='utf-8') as stream:
        for line in stream:
            if attempt['attempt_id'] not in line or 'builder.submit' not in line:
                continue
            event = json.loads(line)
            if event.get('replay'):
                continue
            if (event.get('event'), event.get('task_id'), event.get('capability'), event.get('outcome'),
                    event.get('attempt_id'), (event.get('inputs') or {}).get('idem_key')) == (
                    'cc.call', task_id, 'builder.submit', 'ok', attempt['attempt_id'], attempt['idem_key']):
                if re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', event.get('call_id') or ''):
                    return event
    return None


def _submission(store, task_id, attempt):
    from jiuwenswarm.ccv2.ccv2 import Host
    from .final_binding import BINDING_KIND
    from .redact import sanitize

    event = _submit_event(store, task_id, attempt)
    ccstore = store.home / 'ccstore'
    if event is None or not (ccstore / 'calls.sqlite').is_file():
        return None
    call_id = event['call_id']
    directory = ccstore / 'attempts' / call_id
    if not all((directory / name).is_file() for name in ('request.json', 'receipt.json')):
        return None
    request, request_sha = _json_file(directory / 'request.json', ccstore)
    receipt, receipt_sha = _json_file(directory / 'receipt.json', ccstore)
    host = Host(ccstore)
    with host.db() as db:
        recorded = db.execute('SELECT fingerprint,receipt FROM calls WHERE key=?', (receipt['key'],)).fetchone()
    release = request['release']
    declaration, _ = host.release(release)
    normalized = attempt['request']
    node_id = normalized['node_id']
    row = store._db.execute('SELECT obs_id, "values" FROM observations WHERE task_id=? AND kind=? AND created<=? '
                            'AND host_run != ? AND json_extract("values", \'$.node_id\')=? '
                            'ORDER BY created DESC, rowid DESC LIMIT 1',
                            (task_id, BINDING_KIND, receipt['provenance']['started'], '{}', node_id)).fetchone()
    binding = json.loads(row['values']) if row else {}
    pin = (binding.get('releases') or {}).get('factory.builder') or {}
    inputs = request['inputs']
    submitted = inputs['request']
    if (recorded is None or recorded[0] != request_sha or json.loads(recorded[1]) != receipt
            or (receipt['call'], receipt['release'], receipt['capability'], receipt['state']) != (
                call_id, release, 'submit', 'succeeded') or request['capability'] != 'submit'
            or receipt['outputs']['attempt_id'] != attempt['attempt_id']
            or receipt['provenance']['inputs'] != inputs or receipt['provenance']['source_release'] != release
            or event['inputs'] != sanitize(inputs) or inputs['idem_key'] != attempt['idem_key']
            or inputs.get('node_id', node_id) != node_id or declaration['id'] != 'factory.builder'):
        raise ValueError('Builder submission differs from the persisted call or attempt')
    if (pin.get('version'), pin.get('release')) != (declaration['version'], release):
        raise ValueError('Builder submission release differs from the Builder pin at the original dispatch')
    if (any(submitted.get(key) != normalized.get(key) for key in ('target', 'tag'))
            or submitted.get('build_target', 'strata-dsv41') != normalized.get('build_target')
            or (submitted.get('deadline_s') and submitted['deadline_s'] != normalized.get('deadline_s'))
            or submitted.get('verify_image', False) is not normalized.get('verify_image', False)
            or any(submitted[name]['commit'] != normalized[name]['commit'] or
                   Path(submitted[name]['path']).expanduser().resolve() != Path(normalized[name]['path'])
                   for name in ('source', 'dependency'))):
        raise ValueError('Decoded Builder submit inputs differ from the successful build request')
    decoded = _fields(submitted, ('target', 'build_target', 'tag', 'deadline_s', 'verify_image', 'delivery'))
    decoded.update({name: _fields(submitted[name], ('path', 'commit')) for name in ('source', 'dependency')})
    dispatch = dict(record_id=row['obs_id'], digest=binding['digest'], generation=binding.get('generation'),
                    builder_pin=_fields(pin, ('version', 'release')))
    if 'dependencies' in binding:
        dispatch['predecessors'] = [item['node_id'] for item in binding['dependencies']]
    return dict(attempt_id=attempt['attempt_id'], call_id=call_id, capsule=declaration['id'],
                version=declaration['version'], release=release, capability='submit',
                request_sha256=request_sha, receipt_sha256=receipt_sha, telemetry_sha256=digest(event),
                telemetry_sequence=event['seq'], dispatch_binding=dispatch,
                inputs=dict(node_id=node_id, idem_key=attempt['idem_key'], request=decoded),
                receipt_output=_fields(receipt['outputs'], ('attempt_id', 'state', 'jobq_id')))


def _result_artifact(store, task_id, attempt, name, expected=None):
    artifact_id = f'{attempt["attempt_id"]}:{name}'
    if artifact_id not in attempt['result_refs']:
        raise ValueError(f'Builder attempt does not cite {artifact_id}')
    artifact = store.read_artifact(task_id, artifact_id)
    ref = _fields(artifact, ('artifact_id', 'sha256'))
    if artifact['producer_attempt'] != attempt['attempt_id'] or (expected is not None and ref != expected):
        raise ValueError(f'Builder result ownership or digest differs for {artifact_id}')
    return ref


def checkout_measurements(store, task_id, attempt, image_id, refs):
    """Authenticate cited Builder measurements using their host-reserved artifact IDs."""
    attempt_id = attempt['attempt_id']
    prefix = attempt_id + CHECKOUT_NAMESPACE
    measurements = []
    artifacts, evidence = (refs.get(key, []) for key in ('artifact_ids', 'evidence_ids'))
    if not all(isinstance(ids, list) and all(isinstance(ref, str) for ref in ids) for ids in (artifacts, evidence)):
        raise ValueError('Image evidence references must be lists of IDs')
    for artifact_id in dict.fromkeys(artifacts + evidence):
        if not artifact_id.startswith(prefix):
            continue
        record = store.read_artifact(task_id, artifact_id)
        if (artifact_id != prefix + record['sha256'] or record['producer_attempt'] != attempt_id
                or record['media_type'] != 'application/json' or record['size'] > 64 << 10):
            raise ValueError('Checkout measurement has an invalid artifact identity')
        measured = json.loads(store.artifact_bytes(task_id, artifact_id))
        if (measured['attempt_id'], measured['node_id'], measured['image_id'], measured['expected_commit']) != (
                attempt_id, attempt['request']['node_id'], image_id, attempt['request']['source']['commit']):
            raise ValueError('Checkout measurement belongs to a different build')
        measurements.append(dict(artifact_id=artifact_id, sha256=record['sha256'], measurement=measured))
    return measurements


def _archive(store, task_id, attempt, record_ref, record, source_pin):
    expected_inventory = record.get('frozen-source_sha256')
    if not expected_inventory:
        return None
    attempt_id = attempt['attempt_id']
    artifact_id = f'{attempt_id}:frozen-source-bundle'
    try:
        existing = store.read_artifact(task_id, artifact_id)
    except NotFound:
        existing = None
    if existing is not None:
        path = store.home / existing['location']
    else:
        root = store.home / 'builds'
        if root.resolve() != root or not root.is_dir():
            return None
        owner = re.escape(attempt_id) + r'(?:-[0-9a-f]{32})?'
        paths = []
        for candidate in root.iterdir():
            out = candidate / 'engine'
            original, archive = out / 'build-record.json', out / 'frozen-source.tar'
            if not re.fullmatch(owner, candidate.name) or not original.is_file() or not archive.is_file():
                continue
            _, sha = _json_file(original, root)
            if sha == record_ref['sha256']:
                paths.append(archive)
        if len(paths) > 1:
            raise ValueError('More than one frozen source archive is linked to this build')
        if not paths:
            return None
        path = paths[0]
    if payload_path(path, store.home) != path:
        raise ValueError('The frozen source archive is outside the task store or build attempt')
    members = {}
    try:
        with open_payload(path) as stream:
            start = os.fstat(stream.fileno())
            if not 0 < start.st_size <= 2 << 30:
                raise ValueError('Frozen source archive size is outside the verification limit')
            archive_sha = hashlib.file_digest(stream, 'sha256').hexdigest()
            stream.seek(0)
            with tarfile.open(fileobj=stream, mode='r:') as archive:
                for index, member in enumerate(archive, 1):
                    name = PurePosixPath(member.name)
                    if (index > 100_000 or name.is_absolute() or '..' in name.parts or len(member.name) > 4096
                            or not (member.isdir() or member.isfile())):
                        raise ValueError('Frozen source archive contains an invalid or excessive member list')
                    if member.isdir() or '.git' in name.parts or '__pycache__' in name.parts or name.suffix == '.pyc':
                        continue
                    key = name.as_posix()
                    if key in members or name == PurePosixPath('.'):
                        raise ValueError('Frozen source archive repeats a file path')
                    with archive.extractfile(member) as content:
                        members[key] = hashlib.file_digest(content, 'sha256').hexdigest()
                commit = archive.pax_headers.get('comment')
            end = os.fstat(stream.fileno())
            if (not members or commit != source_pin['commit'] or digest(members) != expected_inventory
                    or (start.st_size, start.st_mtime_ns, start.st_ctime_ns) !=
                    (end.st_size, end.st_mtime_ns, end.st_ctime_ns)):
                raise ValueError('Frozen source archive differs from the compiled commit and inventory')
            if existing is None:
                stream.seek(0)
                existing = store.put_artifact(task_id, artifact_id, stream, 'application/x-tar', attempt_id,
                                              expected=(archive_sha, start.st_size))
    except (tarfile.TarError, ArtifactConflict) as exc:
        raise ValueError(f'Cannot authenticate the frozen source archive: {exc}') from exc
    if (existing['sha256'], existing['size'], existing['producer_attempt'], existing['media_type']) != (
            archive_sha, start.st_size, attempt_id, 'application/x-tar'):
        raise ValueError('Registered source archive differs from the authenticated build archive')
    bundle = dict(artifact_id=artifact_id, sha256=archive_sha, size=start.st_size, producer_attempt=attempt_id,
                  commit=commit, tree=source_pin['tree'], inventory_sha256=expected_inventory, files=len(members))
    ggml = {path: sha for path, sha in members.items() if path.startswith('ggml/')}
    if ggml:
        bundle['embedded_ggml'] = dict(archive_prefix='ggml/', files=len(ggml), inventory_sha256=digest(ggml))
    return bundle


def image_evidence(store, task_id, attempt, receipt):
    """Return optional evidence and its artifact IDs, preserving receipt-only historical builds."""
    request = attempt['request']
    if (attempt['kind'] != 'build' or attempt['state'] != 'succeeded' or request.get('target') != 'spark-gb10'
            or request.get('mode') or request.get('repackage')
            or not receipt.get('image_id') or not receipt.get('request') or not receipt.get('build_record')):
        return None, []
    attempt_id = attempt['attempt_id']
    receipt_name = 'receipt'
    recovered = []
    if (attempt['resources'].get('shared_source_attempt_id')
            and receipt['request']['artifact_id'] != f'{attempt_id}:request'):
        from .builder import _legacy_shared_provenance

        legacy_ref = _result_artifact(store, task_id, attempt, 'receipt')
        receipt, recovered = _legacy_shared_provenance(store, attempt, legacy_ref)
        if receipt is None:
            return None, recovered
        receipt_name = 'reuse-receipt'
        attempt = dict(attempt, result_refs=[*attempt['result_refs'], *recovered])
    if not request.get('node_id'):
        return None, recovered
    receipt_ref = _result_artifact(store, task_id, attempt, receipt_name)
    request_ref = _result_artifact(store, task_id, attempt, 'request', receipt['request'])
    record_ref = _result_artifact(store, task_id, attempt, 'build-record', receipt['build_record'])
    admitted = json.loads(store.artifact_bytes(task_id, request_ref['artifact_id']))
    record = json.loads(store.artifact_bytes(task_id, record_ref['artifact_id']))
    if (receipt.get('request_fingerprint') != attempt['fingerprint']
            or admitted != dict(fingerprint=attempt['fingerprint'], request=request)
            or receipt.get('target') != request['target'] or record['target'] != request['target']
            or record['build_target'] != request['build_target'] or record['status'] != 'success'
            or record['image']['Id'] != receipt['image_id'] or record['source']['commit'] != request['source']['commit']):
        raise ValueError('Build request or compiled image identity disagrees with the successful attempt')
    artifacts = [request_ref['artifact_id'], record_ref['artifact_id']]
    pins = {}
    for name, prefix in (('source', ''), ('dependency', 'dependency-')):
        pin = _fields(request[name], ('path', 'commit', 'tree'))
        logs = {}
        for check, expect in (('head', pin['commit'].encode('ascii')), ('clean', b'')):
            log = f'engine-{prefix}{check}.log'
            if f'{attempt_id}:{log}' not in attempt['result_refs']:
                continue
            ref = _result_artifact(store, task_id, attempt, log)
            if store.read_artifact(task_id, ref['artifact_id'])['size'] > 128 or (
                    store.artifact_bytes(task_id, ref['artifact_id']).strip() != expect):
                raise ValueError(f'Retained {name} Git {check} log disagrees with the successful build')
            logs[check] = ref
            artifacts.append(ref['artifact_id'])
        if 'head' in logs:
            pin['head'] = pin['commit']
        if 'clean' in logs:
            pin['clean'] = True
        pins[name] = dict(pin, receipts=logs)
    settings = dict(**_fields(request, ('target', 'build_target', 'tag', 'deadline_s')),
                    delivery=request.get('delivery', 'image'), verify_image=request.get('verify_image', False))
    compilation = dict(attempt_id=attempt_id, image_id=receipt['image_id'], receipt=receipt_ref,
                       request=request_ref, build_record=record_ref, inputs=pins, settings=settings,
                       **_fields(receipt, ('reused', 'source_request_fingerprint', 'source_receipt_sha256')),
                       **_fields(record, ('executable_sha256', 'flags', 'phase_seconds')))
    returned = []
    if delta := receipt.get('source_delta'):
        if delta['commit'] != pins['source']['commit']:
            raise ValueError('Retained source diff names a different compiled revision')
        ref = _result_artifact(store, task_id, attempt, 'source.diff', _fields(delta, ('artifact_id', 'sha256')))
        compilation['source_delta'] = dict(ref, **_fields(delta, ('base_commit', 'commit')))
        artifacts.append(ref['artifact_id'])
    if bundle := _archive(store, task_id, attempt, record_ref, record, pins['source']):
        compilation['source_bundle'] = bundle
        returned.append(bundle['artifact_id'])
    submission = _submission(store, task_id, attempt)
    dispatch = submission['dispatch_binding'] if submission else {}
    if 'predecessors' in dispatch:
        compilation['graph_predecessors'] = dispatch['predecessors']
        if not dispatch['predecessors']:
            compilation['upstream_changes'] = []
    submission_kind = 'reuse' if receipt.get('reused') else 'compilation'
    document = dict(format='factory.build-provenance/1', task_id=task_id, node_id=request['node_id'],
                    compilation=compilation, builder_submissions={submission_kind: submission} if submission else {})
    payload = json.dumps(document, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    artifact_id = f'{attempt_id}:build-provenance:{hashlib.sha256(payload).hexdigest()}'
    artifact = store.put_artifact(task_id, artifact_id, payload, 'application/json', attempt_id)
    returned.append(artifact_id)
    return dict(provenance_manifest=dict(**_fields(artifact, ('artifact_id', 'sha256', 'size')), content=document),
                result_artifact_ids=returned), list(dict.fromkeys([*recovered, *artifacts, *returned]))

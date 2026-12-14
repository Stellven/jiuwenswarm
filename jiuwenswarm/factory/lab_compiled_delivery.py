"""Seal a retained Builder binary for the Lab Manager's compiled-engine route."""
from __future__ import annotations

import hashlib
import json
import re
import tarfile
from pathlib import Path

from .contract_v2 import schema_errors
from .lab_mailbox import MailboxError, canonical
from .store import NotFound, ScopeDenied

PACKAGE = 'factory.lab-package/2'
ARCHIVE_MEDIA = 'application/vnd.factory.compiled-engine+tar'
TASK_PINS = ('assembly_recipe', 'model', 'tests')


def descriptor(artifact):
    return {key: artifact[key] for key in ('sha256', 'size')}


def _artifact(store, task_id, attempt, name, expected=None):
    artifact_id = f'{attempt["attempt_id"]}:{name}'
    artifact = store.read_artifact(task_id, artifact_id)
    if (artifact_id not in attempt['result_refs'] or artifact['producer_attempt'] != attempt['attempt_id']
            or (expected is not None and expected != {'artifact_id': artifact_id, 'sha256': artifact['sha256']})):
        raise ScopeDenied(f'Build artifact {name} does not belong to this successful attempt')
    return artifact


def retained_build(store, task_id, attempt_id):
    """Resolve the archive, receipt and exact source from one successful task-owned build."""
    try:
        attempt = store._get('attempts', task_id, attempt_id)
        if attempt['kind'] != 'build' or attempt['state'] != 'succeeded':
            raise ValueError('Compiled delivery requires a successful Builder attempt')
        receipt_artifact = _artifact(store, task_id, attempt, 'receipt')
        receipt = json.loads(store.artifact_bytes(task_id, receipt_artifact['artifact_id']))
        request = attempt['request']
        if (receipt.get('delivery') != 'native' or not receipt.get('compiled_engine')
                or receipt.get('request_fingerprint') != attempt['fingerprint']
                or receipt.get('target') != request.get('target')):
            raise ValueError('The successful attempt has no matching compiled-engine receipt')
        archive = _artifact(store, task_id, attempt, 'compiled-engine', receipt['compiled_engine'])
    except NotFound:
        raise ValueError('Compiled delivery requires a build and its archive and receipt in this task') from None
    if archive['media_type'] != ARCHIVE_MEDIA:
        raise ValueError('The Builder artifact is not a compiled-engine tarball')
    from .targets import PROFILES
    profile = request['target']
    source = {key: request['source'][key] for key in ('commit', 'tree')}
    if any(not re.fullmatch(r'[0-9a-f]{40}', val) for val in source.values()):
        raise ValueError('The compiled engine requires a full source commit and tree')

    try:
        _check_archive(store.home / archive['location'], receipt, source, profile, PROFILES[profile])
    except (tarfile.TarError, KeyError) as exc:
        raise ValueError('The compiled engine archive contains no valid manifest') from exc
    return attempt, archive, receipt_artifact


def _check_archive(archive_path, receipt, source, profile, target):
    with tarfile.open(archive_path, 'r:') as bundle:
        member = bundle.getmember('manifest.json')
        if not member.isfile() or member.size > 1 << 20:
            raise ValueError('The compiled engine archive needs a bounded manifest.json')
        with bundle.extractfile(member) as stream:
            manifest = json.load(stream)
        files = manifest.get('files') or {}
        if (manifest.get('schema') != 'factory.compiled-engine/1' or manifest.get('source') != source
                or manifest.get('target') != profile
                or manifest.get('platform') != 'linux/' + target['architecture']
                or (profile == 'spark-gb10' and manifest.get('sm') != '121')):
            raise ValueError('The compiled engine manifest differs from the build source or target ABI')
        executable = manifest.get('executable')
        path = f'bin/{executable}'
        if not isinstance(files, dict) or path not in files:
            raise ValueError('compiled_archive_legacy_layout: manifest must name bin/ paths; rebuild the same source')
        if files[path] != (receipt.get('executable') or {}).get('sha256'):
            raise ValueError('The compiled engine executable differs from the Builder receipt')
        members = bundle.getmembers()
        names = [item.name for item in members]
        if (len(names) != len(set(names)) or set(names) != {'manifest.json', *files}
                or any(not item.isfile() for item in members)):
            raise ValueError('The compiled archive members differ from its manifest')
        with bundle.extractfile(path) as stream:
            if hashlib.file_digest(stream, 'sha256').hexdigest() != files[path]:
                raise ValueError('The compiled engine executable bytes differ from the manifest SHA-256')


def subject_attempt(store, task_id, subject):
    """Recognize a Builder archive by artifact type or retained attempt, independent of subject kind."""
    artifact_id = (subject.get('identity') or {}).get('artifact_id')
    artifact_id = artifact_id or (subject.get('payload') or {}).get('artifact_id')
    attempt_id = subject.get('build_attempt_id')
    if artifact_id:
        try:
            artifact = store.read_artifact(task_id, artifact_id)
        except NotFound:
            artifact = {}
        if artifact.get('media_type') == ARCHIVE_MEDIA:
            producer = artifact.get('producer_attempt')
            if not producer or (attempt_id and attempt_id != producer):
                raise ScopeDenied('Compiled archive must name its own Builder attempt')
            return producer
    if attempt_id:
        try:
            attempt = store._get('attempts', task_id, attempt_id)
        except NotFound:
            return None
        if attempt['kind'] == 'build':
            if attempt_id + ':compiled-engine' in attempt['result_refs']:
                return attempt_id
            try:
                receipt = json.loads(store.artifact_bytes(task_id, attempt_id + ':receipt'))
            except NotFound:
                return None
            if receipt.get('compiled_engine'):
                return attempt_id
    return None


def predecessor_attempts(store, task_id, node_id):
    """Find compiled builds on this delivery's completed dependency path."""
    from .parallel import ancestors
    from .taskgraph import plan_get

    rows = store._db.execute(
        """SELECT attempt_id, json_extract(request, '$.node_id') AS node_id
           FROM attempts WHERE task_id=? AND kind='build' AND state='succeeded'
           AND EXISTS (SELECT 1 FROM json_each(result_refs) WHERE value=attempt_id || ':compiled-engine')""",
        (task_id,),
    ).fetchall()
    if not rows:
        return []
    nodes = plan_get(store, task_id)['nodes']
    if not any(node['node_id'] == node_id for node in nodes):
        return []
    predecessors = set(ancestors(nodes, node_id))
    return [row['attempt_id'] for row in rows if row['node_id'] in predecessors]


def compiled_task_pins(contract):
    """Return the explicit, pinned settings that enable a compiled handoff."""
    if not contract or (contract.get('scope') or {}).get('source_only'):
        return None
    pins = (contract.get('extensions') or {}).get('factory.compiled-lab-task')
    if isinstance(pins, dict) and all(key in pins for key in TASK_PINS):
        return pins
    return None


def pinned_task(contract, *, arm_id=None, lab_task_id=None, purpose=None, arm_settings=None, extensions=None):
    """Draft one compiled task only from pinned evaluation inputs and the selected arm."""
    pins = compiled_task_pins(contract)
    if pins is None:
        raise ValueError('Compiled delivery requires pinned assembly_recipe, model and ordered tests; compose one v2 Lab task')
    arm = pins.get('arm', {}) if arm_settings is None else arm_settings
    if arm_id is None:
        arm_id = arm.get('id')
    if arm_id is None:
        arms = contract.get('arms', [])
        choices = [entry['id'] for entry in arms if len(arms) == 1 or entry['role'] in {'candidate', 'combined'}]
        if len(choices) != 1:
            raise ValueError('Compiled delivery requires exactly one selected contract arm')
        arm_id = choices[0]
    if arm.get('id', arm_id) != arm_id:
        raise ValueError('Compiled delivery arm differs from its pinned launch settings')
    target = contract['target']
    return dict(lab_task_id=lab_task_id or pins.get('lab_task_id') or f'{contract["contract_id"]}-lab',
                purpose=purpose or pins.get('purpose') or contract['purpose'],
                lab_profile=target['profile'] if isinstance(target, dict) else target,
                arm=dict(id=arm_id, args=arm.get('args', []), env=arm.get('env', {})),
                extensions=pins.get('extensions', {}) if extensions is None else extensions,
                **{key: pins[key] for key in TASK_PINS})


def from_subjects(manager, task_id, lab_task, subjects, contract):
    """Convert a single archive subject to a v2 task without guessing evaluation pins."""
    if len(lab_task['subjects']) != 1 or len(lab_task['arms']) != 1 or len(subjects) != 1:
        raise ValueError('Compiled delivery requires one engine and one arm per package')
    name, attempt_id = next(iter(subjects.items()))
    arm_id, arm = next(iter(lab_task['arms'].items()))
    if arm['subject'] != name:
        raise ValueError('The compiled delivery arm must cite its archive subject')
    _, archive, receipt_artifact = retained_build(manager.store, task_id, attempt_id)
    identity = lab_task['subjects'][name]['identity']
    receipt = json.loads(manager.store.artifact_bytes(task_id, receipt_artifact['artifact_id']))
    if (identity.get('artifact_id', archive['artifact_id']) != archive['artifact_id']
            or identity.get('executable_sha256', receipt['executable']['sha256']) != receipt['executable']['sha256']):
        raise ScopeDenied('Compiled subject does not match its Builder archive and executable')
    return attempt_id, pinned_task(contract, arm_id=arm_id, lab_task_id=lab_task['lab_task_id'],
                                   purpose=lab_task['purpose'], arm_settings=arm,
                                   extensions=lab_task.get('extensions'))


def delivery_binding(manager, task_id, node_id, attempt, actor_node):
    from .lab_manager import requires_lab_report
    from .parallel import ancestors
    from .scheduler import attempt_generation
    from .scheduler_direct import _upstream_diff_receipt
    from .store import encoded
    from .taskgraph import dispatch_precondition, plan_get

    graph = plan_get(manager.store, task_id)
    if not graph['nodes'] and actor_node is None:
        return {}, attempt['request']['source']['commit']
    if node_id != actor_node and actor_node is not None:
        raise ScopeDenied('Only the delivery node that composed the package may use its build')
    dispatch_precondition(manager.store, task_id, node_id)
    nodes = {node['node_id']: node for node in graph['nodes']}
    node = nodes[node_id]
    if node['kind'] != 'deliver':
        raise ScopeDenied('Compiled-engine delivery must originate from a delivery node')
    if requires_lab_report(node):
        raise ValueError('Compiled-engine intake does not support a report-bound delivery on this receiver')
    request = attempt['request']
    producer = request.get('node_id')
    if producer not in ancestors(graph['nodes'], node_id):
        raise ScopeDenied('The compiled engine must come from a completed predecessor of this delivery')
    parent = nodes[producer]
    if request.get('dispatch_generation') != hashlib.sha256(
            encoded(attempt_generation(manager.store, task_id, parent, graph)).encode()).hexdigest():
        raise ScopeDenied('The compiled engine belongs to a stale build dispatch')
    accepted = _upstream_diff_receipt(manager.store, task_id, parent)
    if not accepted or accepted['head_tree'] != request['source']['tree']:
        raise ScopeDenied('The compiled engine does not match the accepted candidate source tree for its build')
    binding = manager._delivery_dispatch(task_id, node_id, None, actor_node=actor_node or node_id)
    branch = node.get('branch') or parent.get('branch') or {}
    return binding, branch.get('hypothesis') or request['source']['commit']


def _package_id(package):
    return 'labpkg-' + hashlib.sha256(canonical({k: v for k, v in package.items() if k != 'package_id'}).encode()).hexdigest()


def compose(manager, task_id, lab_task, node_id, attempt_id, contract_id, release, actor_node):
    task = manager.store.get_task(task_id)
    contract, digest = manager._contract(task, contract_id)
    if not isinstance(node_id, str) or not node_id.strip():
        raise ValueError('Compiled delivery requires its origin node_id')
    if not isinstance(attempt_id, str) or not attempt_id.strip():
        raise ValueError('compiled_engine.build_attempt_id must name a successful build')
    attempt, archive, receipt = retained_build(manager.store, task_id, attempt_id)
    binding, candidate_id = delivery_binding(manager, task_id, node_id, attempt, actor_node)
    # Carry the exact pinned JSON because canonical transport can reorder object keys
    # and change the bytes that Lab Manager checks against the contract digest.
    contract_bytes = contract.path.read_bytes()
    if hashlib.sha256(contract_bytes).hexdigest() != digest:
        raise ValueError('The pinned contract changed while composing the delivery')
    requested = json.loads(canonical(lab_task))
    requested.setdefault('extensions', {})
    package = dict(schema=PACKAGE,
                   origin=dict(run_id=manager._factory_run_id(task_id), task_id=task_id, node_id=node_id,
                               candidate_id=candidate_id),
                   contract=dict(id=contract['contract_id'], sha256=digest, document=contract_bytes.decode('utf-8')),
                   compiled_engine=dict(archive=descriptor(archive), builder_receipt=descriptor(receipt)),
                   lab_task=requested)
    package['package_id'] = _package_id(package)
    problems = schema_errors(package, 'lab-package-2.schema.json')
    if problems:
        raise ValueError('Invalid compiled lab package: ' + '; '.join(problems[:15]))
    profile = requested['lab_profile']
    target = contract.get('target')
    target_profile = target['profile'] if isinstance(target, dict) else target
    if profile != attempt['request']['target'] or profile != target_profile:
        raise ValueError('The compiled build, contract and Lab task must target the same profile')
    arm = requested['arm']
    arms = {spec['id']: spec['role'] for spec in contract.get('arms') or []}
    if contract.get('schema') == 'factory.contract/2' and arm['id'] not in arms:
        raise ValueError('The compiled delivery arm does not exist in the pinned contract')
    known_role = arms.get(arm['id'])
    if known_role and arm.get('role', known_role) != known_role:
        raise ValueError('The compiled delivery role differs from the pinned contract arm')
    if known_role in {'baseline', 'candidate'}:
        arm['role'] = known_role
    if (type(requested['model']['pack_manifest_size']) is not int
            or any(type(test['repeats']) is not int for test in requested['tests'])):
        raise ValueError('Pack manifest size and test repeats must be integers')
    test_ids = [test['id'] for test in requested['tests']]
    if len(test_ids) != len(set(test_ids)):
        raise ValueError('A compiled delivery must name each pinned test once')
    # If the contract declares compiled execution settings, use those exact pins.
    compiled_pins = (contract.get('extensions') or {}).get('factory.compiled-lab-task', {})
    if not isinstance(compiled_pins, dict):
        raise ValueError('The pinned compiled delivery settings must be an object')
    if actor_node is not None and 'source_ref' in requested['model'] and 'model' not in compiled_pins:
        raise ScopeDenied('An actor model source_ref must be authorized by the pinned contract')
    for name in ('assembly_recipe', 'model', 'tests'):
        if name in compiled_pins and compiled_pins[name] != requested[name]:
            raise ValueError(f'The compiled delivery {name} differs from the pinned contract')
    contract_inputs = contract.get('inputs') or {}
    for test in requested['tests']:
        for key in ('workload', 'benchmark'):
            pin = test[key]
            spec = contract_inputs.get(pin['ref']) or {}
            if spec.get('sha256') and spec['sha256'] != pin['sha256']:
                raise ValueError(f'The compiled test {test["id"]} {key} differs from the pinned contract input')
    if release:
        document = manager._release(task_id, release)
        manifest = (document.get('pack') or {}).get('manifest')
        if document.get('contract') != {'id': contract['contract_id'], 'sha256': digest}:
            raise ValueError('The model pack release belongs to another pinned contract')
        if manifest is None or descriptor(manifest) != {
                'sha256': requested['model']['pack_manifest_sha256'], 'size': requested['model']['pack_manifest_size']}:
            raise ValueError('The sealed pack manifest does not match the compiled delivery model')
    package_id = package['package_id'] = _package_id(package)
    source = dict(build_attempt_id=attempt_id, release=release, dispatch=binding)
    manager._record(task_id, 'compiled-delivery-inputs:' + package_id, canonical(source).encode())
    artifact_id = manager._record(task_id, 'lab-package:' + package_id, (canonical(package) + '\n').encode())
    return dict(package_id=package_id, artifact_id=artifact_id, contract=contract['contract_id'],
                contract_sha256=digest, engine_id=archive['sha256'], tests=test_ids)


def _custody_binding(package, request_id, delivery_key):
    origin = package['origin']
    arm = package['lab_task']['arm']
    role = {'role': arm['role']} if 'role' in arm else {}
    return dict(schema='factory.lab-custody-receipt/1', package_schema=PACKAGE,
                request_id=request_id, delivery_key=delivery_key, package_id=package['package_id'],
                payload_sha256=hashlib.sha256(canonical(package).encode()).hexdigest(),
                engine_id=package['compiled_engine']['archive']['sha256'], arm_id=arm['id'],
                **origin, **role)


def send(manager, task_id, request_id, package, idem_key, actor_node):
    """Acknowledge custody first, then transfer content using existing digest negotiation."""
    from .lab_http import RemoteError, RemoteMailbox

    if not isinstance(manager.mailbox, RemoteMailbox):
        raise MailboxError('A compiled package needs the HTTP Lab Manager package-v2 endpoint')
    package_id = package['package_id']
    origin = package['origin']
    if (package_id != _package_id(package) or origin['task_id'] != task_id
            or origin['run_id'] != manager._factory_run_id(task_id)):
        raise ScopeDenied('The compiled package identity or Factory run changed')
    if actor_node is not None and origin['node_id'] != actor_node:
        raise ScopeDenied('Only the originating delivery node can send the compiled package')
    inputs = json.loads(manager.store.artifact_bytes(task_id, 'compiled-delivery-inputs:' + package_id))
    _, digest = manager._contract(manager.store.get_task(task_id), package['contract']['id'])
    if digest != package['contract']['sha256']:
        raise ScopeDenied('The compiled package contract changed before send')
    attempt, archive, receipt = retained_build(manager.store, task_id, inputs['build_attempt_id'])
    binding, candidate_id = delivery_binding(manager, task_id, origin['node_id'], attempt, actor_node)
    if (inputs['dispatch'] != binding
            or package['compiled_engine'] != dict(archive=descriptor(archive), builder_receipt=descriptor(receipt))
            or origin['candidate_id'] != candidate_id):
        raise ScopeDenied('The sealed build or delivery dispatch changed before send')

    # Include the run in the receiver's task + key namespace; the same key in a new run is independent.
    delivery_key = origin['run_id'] + ':' + idem_key
    expected = _custody_binding(package, request_id, delivery_key)
    intent = dict(**expected, endpoint_sha256=hashlib.sha256(manager.mailbox.root.encode()).hexdigest())
    manager._record(task_id, request_id + ':compiled-send-intent', canonical(intent).encode())
    custody_id = request_id + ':compiled-custody'
    try:
        custody = json.loads(manager.store.artifact_bytes(task_id, custody_id))
    except NotFound:
        response = manager.mailbox.submit_compiled_package(package, request_id, delivery_key)
        custody = response.get('custody_receipt') if isinstance(response, dict) else None
        if (not isinstance(custody, dict) or response.get('request_id') != request_id
                or any(custody.get(key) != value for key, value in expected.items())):
            raise MailboxError('Lab Manager custody receipt differs from the sealed compiled package')
        manager._record(task_id, custody_id, canonical(custody).encode())

    status = dict(request_id=request_id, package_id=package_id, engine_id=expected['engine_id'],
                  state='custody_acknowledged', custody_receipt=custody)
    try:
        status['transfer'] = _transfer(manager, task_id, request_id, inputs['release'], archive, receipt)
    except RemoteError as exc:
        if exc.status != 404:
            raise
        status['transfer'] = dict(state='receiver_blob_intake_unavailable')
    else:
        if binding:
            current, _ = delivery_binding(manager, task_id, origin['node_id'], attempt, actor_node)
            if current != binding:
                raise ScopeDenied('The compiled delivery dispatch changed during transfer')
            evidence = manager._observation(task_id, request_id + ':request', dict(
                kind='lab_compiled_custody',
                values=dict(request_id=request_id, package_id=package_id, engine_id=expected['engine_id'],
                            delivery=dict(binding, custody=True)),
                source_artifacts=['lab-package:' + package_id, custody_id],
                limitations='Lab acknowledged custody and the requested blobs are present.'))
            status['evidence_id'] = evidence['obs_id']
    return status


def _transfer(manager, task_id, request_id, release, archive, receipt):
    from .blobstore import push
    from .lab_manager import _ReleaseSource

    root = manager.store.home
    engine_files = [(descriptor(item), root / item['location']) for item in (archive, receipt)]
    engine_transfer = push(manager.mailbox, request_id, engine_files)
    result = dict(state='engine_transferred', engine=engine_transfer)
    if not release:
        return result
    pack = manager._release(task_id, release)['pack']
    try:
        raw = manager.store.artifact_bytes(task_id, 'release-sources-scoped:' + release)
    except NotFound:
        raw = manager.store.artifact_bytes(task_id, 'release-sources:' + release)
    sources = json.loads(raw)

    def item(row):
        where = sources[row['sha256']]
        return row, _ReleaseSource(Path(where['path']), where.get('root'), row['size'], where)

    # The receiver must verify the manifest before it can authorize any member digest.
    result['pack_manifest'] = push(manager.mailbox, request_id, [item(pack['manifest'])])
    result['pack_members'] = push(manager.mailbox, request_id, [item(row) for row in pack['members']])
    result['state'] = 'package_blobs_transferred'
    return result


def checked_report(store, task, node, custody, sealed, report_id):
    """Link a locally collected execution report to the current compiled delivery."""
    from .final_binding import frozen_binding, require_binding_current
    from .lab_manager import matches_custody_receipt, return_problems, verdict_of

    task_id, node_id = task['task_id'], node['node_id']
    binding = frozen_binding(store, task_id, node_id)
    if not binding or not matches_custody_receipt(custody, binding):
        raise ValueError('The compiled Lab request belongs to another delivery dispatch')
    require_binding_current(store, task_id, node_id, binding)
    if not isinstance(report_id, str) or not report_id.endswith(':report'):
        raise ValueError('The compiled Lab request requires its collected execution report')

    request_id = custody['values']['request_id']
    engine_id = sealed['compiled_engine']['archive']['sha256']
    report = store.read(task_id, report_id)
    values = report['values']
    agent_request_id = values.get('request_id')
    if (report.get('kind') != 'lab_report' or report_id != f'{agent_request_id}:report'
            or (values.get('v2_request_id'), values.get('engine_id')) != (request_id, engine_id)
            or (values.get('valid'), values.get('verdict'), values.get('outcome')) != (True, 'pass', 'completed')):
        raise ValueError('The compiled Lab report must pass for the current request and engine')

    execution_id = 'lab-package:' + values['package_id']
    execution = json.loads(store.artifact_bytes(task_id, execution_id))
    provenance = execution['origin']
    expected_origin = dict(sealed['origin'], v2_request_id=request_id, v2_package_id=sealed['package_id'])
    if (any(provenance.get(key) != value for key, value in expected_origin.items())
            or execution['contract']['sha256'] != sealed['contract']['sha256']
            or execution['lab_task']['extensions']['factory.lab-package-v2']['engine_id'] != engine_id):
        raise ValueError('The execution package does not match the sealed compiled delivery')

    message_id = f'{agent_request_id}:report.json'
    if message_id not in report['source_artifacts']:
        raise ValueError('The compiled Lab report must cite its sealed report message')
    message_bytes = store.artifact_bytes(task_id, message_id)
    message = json.loads(message_bytes)
    if return_problems(message['body'], execution, agent_request_id, message['files']) or verdict_of(message['body']) != 'pass':
        raise ValueError('The compiled Lab report message does not pass for its execution package')
    for ref in message['files']:
        artifact_id = f'{agent_request_id}:file:{ref["sha256"][:16]}:{ref["name"]}'
        artifact = store.read_artifact(task_id, artifact_id)
        if artifact_id not in report['source_artifacts'] or descriptor(artifact) != descriptor(ref):
            raise ValueError('The compiled Lab report attachment differs from its sealed reference')

    return dict(request_id=request_id, agent_request_id=agent_request_id, package_id=sealed['package_id'],
                contract_sha256=sealed['contract']['sha256'], release_digest=execution['release']['digest'],
                tests=[test['id'] for test in execution['lab_task']['tests']], evidence_ids=[report_id],
                report_sha256=hashlib.sha256(message_bytes).hexdigest(), report_files=message['files'],
                artifacts=[*custody['source_artifacts'], execution_id, *report['source_artifacts']])


def custody_status(store, task_id, request_id):
    try:
        custody = json.loads(store.artifact_bytes(task_id, request_id + ':compiled-custody'))
    except NotFound:
        return None
    result = dict(request_id=request_id, package_id=custody['package_id'], engine_id=custody['engine_id'],
                  state='custody_acknowledged', custody_receipt=custody)
    try:
        result['evidence_id'] = store.read(task_id, request_id + ':request')['obs_id']
    except NotFound:
        pass
    return result

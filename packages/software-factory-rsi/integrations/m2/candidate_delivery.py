"""Publish and reconcile a PC-built RSI engine through the native Factory Lab mailbox."""

from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import fcntl
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from reproduction_bridge import (
    BridgeError, MailboxBusy, artifact_ref, mailbox_for, native_request_record, preflight,
    require, text_field,
)
from trace import Trace, factory_run_id, snapshot_db

from jiuwenswarm.factory import release
from jiuwenswarm.factory.blobstore import hash_file
from jiuwenswarm.factory.contract import load_for_task
from jiuwenswarm.factory.lab_mailbox import MailboxError, canonical
from jiuwenswarm.factory.lab_manager import LabManager, contract_view, task_problems
from jiuwenswarm.factory.node_contract import from_contract
from jiuwenswarm.factory.run_record import MEDIA_TYPE, retain_contract, run_record
from jiuwenswarm.factory.store import NotFound, Store
from jiuwenswarm.factory.targets import PROFILES

HEX = '[a-f0-9]{64}'
IMAGE = 'sha256:' + HEX
BINDING = 'rsi-candidate-intent.json'
DELIVERY = 'rsi-candidate-delivery.json'
OWNER = '.rsi-candidate-factory'
BUILD_ATTEMPT = 'pc-engine-build'


def record(store, task, name, value, media_type='application/json', producer_attempt=None):
    return store.put_artifact(task, name, canonical(value).encode(), media_type, producer_attempt)


def read_record(store, task, name):
    try:
        return json.loads(store.artifact_bytes(task, name))
    except NotFound:
        return None


def real_path(data, field, *, exists=True):
    path = Path(text_field(data, field))
    require(path.is_absolute() and path.resolve(strict=exists) == path, f'Expected a canonical absolute {field}')
    return path


def disjoint(first, second):
    return not first.is_relative_to(second) and not second.is_relative_to(first)


@contextmanager
def private_factory(home, submitting):
    if not submitting and not home.exists():
        yield None
        return
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = home / '.rsi-candidate.lock'
    marker = home / OWNER
    require(lock.resolve() == lock and marker.resolve() == marker, 'Unexpected private Factory marker or lock path')
    require(all(entry == lock for entry in home.iterdir()) or marker.is_file(),
            'Private Factory home is already in use')
    with lock.open('a+b') as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        if not marker.is_file():
            require(list(home.iterdir()) == [lock], 'Private Factory home is already in use')
            if not submitting:
                yield None
                return
            marker.touch(mode=0o600, exist_ok=False)
            Store._fsync_dir(home)
        require(marker.stat().st_size == 0, 'Unexpected private Factory owner')
        require((home / 'factory.sqlite').resolve() == home / 'factory.sqlite', 'Unexpected private Factory database path')
        with Store(home) as store:
            yield store


def build_pin(identity, build):
    require(isinstance(identity, dict) and isinstance(build, dict), 'Expected the pinned source identity and PC build receipt')
    keys = dict(base_revision='[a-f0-9]{40}', result_revision='[a-f0-9]{40}', patch_sha256=HEX, target_arch='arm64')
    pins = {key: text_field(identity, key, pattern) for key, pattern in keys.items()}
    require(pins['base_revision'] != pins['result_revision'] and all(build.get(key) == value for key, value in pins.items()),
            'PC build differs from the pinned source, patch or target architecture')
    require(build.get('status') == 'succeeded', 'Candidate delivery requires a successful PC build')
    source = text_field(build, 'source_revision', '[a-f0-9]{40}')
    runtime = text_field(build, 'runtime_manifest_digest', IMAGE)
    engine = build.get('engine')
    require(isinstance(engine, dict), 'PC build did not provide an engine receipt')
    executable = text_field(engine, 'executable', '/opt/llamacpp/llama-server')
    require(engine.get('entrypoint') == [executable], 'The PC build must launch the measured executable')
    size = engine.get('size')
    require(type(size) is int and size > 0, 'The PC build did not measure its executable size')
    return dict(**pins, source_revision=source, runtime_manifest_digest=runtime,
                engine=dict(executable=executable, sha256=text_field(engine, 'sha256', HEX), size=size,
                            manifest_digest=text_field(engine, 'manifest_digest', IMAGE),
                            config_digest=text_field(engine, 'config_digest', IMAGE)))


class LayoutBlobs:
    def __init__(self, paths):
        self.paths = paths

    def path(self, sha256):
        return self.paths[sha256]


def seal_engine(build, pin, profile, private_home, template_home):
    root = real_path(build, 'artifact_root')
    require(disjoint(root, template_home) and disjoint(root, private_home), 'PC build artifacts must have a separate private root')
    receipt_path = root / 'build-receipt.json'
    require(receipt_path.resolve() == receipt_path and receipt_path.is_file()
            and canonical(json.loads(receipt_path.read_bytes())) == canonical(build),
            'PC build input differs from the retained build receipt')
    layout = real_path(build['engine'], 'oci_layout')
    require(layout.is_relative_to(root), 'Engine OCI layout is outside the PC build artifacts')
    path = pin['engine']['executable']
    expected = pin['engine']
    target = PROFILES.get(profile)
    require(profile == 'spark-gb10' and target['architecture'] == pin['target_arch'],
            'The approved Lab target must support the PC-built Spark engine')
    engine, paths = release.engine_section(layout, 'linux/' + pin['target_arch'],
                                            dict(profile=profile, cuda=target['cuda'], sm=target['sm']),
                                            executable=dict(path=path, sha256=expected['sha256']), scope_root=root)
    require(engine.get('entrypoint') == [path] and engine.get('platform', {}).get('os') == 'linux'
            and engine['platform'].get('architecture') == pin['target_arch']
            and engine['manifest']['digest'] == expected['manifest_digest']
            and engine['config']['digest'] == expected['config_digest'] and engine.get('layers'),
            'PC image identity, platform or entrypoint differs from the verified build')
    for row in release.blobs(dict(engine=engine)):
        digest, size = hash_file(paths[row['sha256']])
        require(digest == row['sha256'] and size == row['size'], 'PC OCI blob differs from its sealed descriptor')
    require(release.executable_in_layers(LayoutBlobs(paths), engine, path) == expected['sha256'],
            'Shipped image does not contain the measured PC executable')
    return engine, {sha: dict(path=str(payload), root=str(layout)) for sha, payload in paths.items()}


def template_inputs(target, home, template_home):
    task_id = text_field(target, 'task_id', '[A-Za-z0-9][A-Za-z0-9_.-]{0,199}')
    package_id = text_field(target, 'package_id', 'labpkg-[a-f0-9]{32}')
    origin = target.get('origin_home') or str(template_home)
    template_run = text_field(target, 'run_id', '[a-f0-9]{24}')
    source_run = text_field(target, 'source_run_id', '[a-f0-9]{24}')
    require(factory_run_id(origin, task_id) == template_run and template_run != source_run
            and disjoint(home, Path(origin)),
            'The approved template must resolve to a distinct Factory run')
    _, package, _, _ = preflight(target, template_home, task_id, package_id)
    release_pin = package['release']
    document = release_pin['document']
    arm = target['arm']
    launch = document.get('launch', {}).get('arms', {}).get(arm)
    require(isinstance(launch, dict) and launch.get('argv'), 'The approved template needs a sealed launch for the selected arm')
    require(launch['argv'][0].startswith('-') or launch['argv'][0] == '/opt/llamacpp/llama-server',
            'The approved launch must use the PC-built executable or pass arguments to its entrypoint')
    lab_task = deepcopy(package['lab_task'])
    selected = lab_task['arms'][arm]
    tests = [test for test in lab_task['tests'] if arm in test['arms']]
    require(not any(test.get('compare') for test in tests), 'The candidate needs a single-arm screening template without paired tests')
    for test in tests:
        test['arms'] = [arm]
    lab_task.update(arms={arm: selected}, tests=tests)
    subject = selected['subject']
    del lab_task['subjects'][subject]
    # Side inputs such as the approved prompts can travel as immutable artifacts.
    lab_task['subjects'] = {k: v for k, v in lab_task['subjects'].items() if v['kind'] == 'artifact'}
    retained = {k: document[k] for k in ('pack', 'workload') if k in document}
    rows = release.blobs(retained, parts=True)
    with snapshot_db(template_home, 'rsi-candidate-template-') as db:
        trace = Trace(db, template_home, task_id, False)
        prior_task = dict(db.execute('SELECT * FROM tasks WHERE task_id=?', (task_id,)).fetchone())
        prior_task.update(_base_dir=str(template_home), constraints=json.loads(prior_task['constraints']))
        contract = load_for_task(prior_task, package['contract']['id'])
        require(not (from_contract(contract) or {}).get('staged_release'),
                'The template requires a native staged Factory delivery and cannot screen a private candidate directly')
        raw_contract = contract.path.read_bytes()
        require(hashlib.sha256(raw_contract).hexdigest() == target['contract_sha256'],
                'The approved Factory contract changed during preflight')
        files = {}
        if rows:
            map_id = 'release-sources:' + release_pin['digest']
            scoped_id = 'release-sources-scoped:' + release_pin['digest']
            exists = db.execute('SELECT 1 FROM artifacts WHERE task_id=? AND artifact_id=?', (task_id, scoped_id)).fetchone()
            sources = trace.artifact(scoped_id if exists else map_id, document=True)[1]
            for row in rows:
                where = sources[row['sha256']]
                if 'artifact_id' in where:
                    ref, _ = trace.artifact(where['artifact_id'])
                    require(ref['sha256'] == row['sha256'] and ref['size'] == row['size'],
                            'Approved workload artifact differs from its release descriptor')
                    files[row['sha256']] = dict(path=str(template_home / ref['location']), root=str(template_home / 'artifacts'))
                else:
                    asset = Path(where['path'])
                    root = Path(where.get('root') or asset.parent)
                    require(asset.is_absolute() and root.is_absolute() and not asset.is_relative_to(home),
                            'Approved pack or workload source path overlaps the private Factory home')
                    files[row['sha256']] = {**where, 'root': str(root)}
        side_inputs = {}
        for name, item in lab_task['subjects'].items():
            identity = item['identity']
            require(not item.get('build_attempt_id') and item.get('transfer') == 'attach'
                    and identity.get('artifact_id'), 'Only pinned attached artifacts can accompany the candidate engine')
            ref, _ = trace.artifact(identity['artifact_id'])
            require(package['subjects'][name]['payload']['sha256'] == ref['sha256'],
                    'Approved attached input differs from its sealed digest')
            side_inputs[identity['artifact_id']] = ref
    return lab_task, subject, retained, files, launch, contract, raw_contract, side_inputs


def template_profile(lab_task, contract, approved):
    profile = lab_task.get('constraints', {}).get('lab_profile') or contract_view(contract)['target']
    require(profile == 'spark-gb10' and approved in (None, profile),
            'The template profile differs from the approved Spark Lab profile')
    return profile


def prepare(store, manager, task_id, data, target, template_home, pin):
    lab_task, subject, sections, sources, launch, contract, raw_contract, side_inputs = template_inputs(
        target, store.home, template_home)
    profile = template_profile(lab_task, contract, data.get('lab_profile'))
    window = int(data['spark_time_h'] * 3600)
    constraints = lab_task.setdefault('constraints', {})
    constraints.update(lab_profile=profile, wall_clock_s=min(constraints.get('wall_clock_s', window), window))
    require(constraints['wall_clock_s'] > 0, 'The approved Spark reservation does not allow a screening run')
    engine, image_files = seal_engine(data['build'], pin, profile, store.home, template_home)
    executable = engine['executable']
    lab_task['lab_task_id'] = task_id + '-screening'
    lab_task['subjects'][subject] = dict(kind='container_image', transfer='none', build_attempt_id=BUILD_ATTEMPT,
                                          identity=dict(id=engine['config']['digest'], executable_sha256=executable['sha256']))
    require(not task_problems(lab_task, contract, target['contract_sha256']),
            'Candidate Lab task does not satisfy the approved contract')
    relative_contract = 'candidate-contracts/' + target['contract_sha256'] + '.json'
    path = store.home / relative_contract
    path.parent.mkdir(mode=0o700, exist_ok=True)
    require(path.resolve() == path, 'Unexpected private contract path')
    if not path.exists():
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as pending:
            pending.write(raw_contract)
            pending.flush()
            os.fsync(pending.fileno())
        os.replace(pending.name, path)
        Store._fsync_dir(path.parent)
    require(path.read_bytes() == raw_contract, 'Private Factory contract bytes differ from the approved contract')
    task = store.get_task(task_id)
    contract, contract_sha = manager._contract(task, contract['contract_id'])
    retain_contract(store, task, contract, contract_sha)
    for aid, ref in side_inputs.items():
        require(aid not in {BINDING, DELIVERY, BUILD_ATTEMPT + ':receipt'}, 'Approved attachment name conflicts with delivery evidence')
        attached = store.put_artifact(task_id, aid, template_home / ref['location'], ref['media_type'], None)
        require(attached['sha256'] == ref['sha256'], 'The approved attached input changed')
    try:
        attempt = store.read(task_id, BUILD_ATTEMPT)
    except NotFound:
        attempt = store.create_attempt(task_id, dict(attempt_id=BUILD_ATTEMPT, kind='build',
            idem_key=BUILD_ATTEMPT, fingerprint=release.digest_of(pin), request=pin))
    if attempt['state'] == 'queued':
        attempt = store.transition_attempt(task_id, BUILD_ATTEMPT, 'running')
    receipt = record(store, task_id, BUILD_ATTEMPT + ':receipt',
                     dict(source=pin, image_id=engine['config']['digest'], executable=executable),
                     producer_attempt=BUILD_ATTEMPT)
    if attempt['state'] == 'running':
        store.transition_attempt(task_id, BUILD_ATTEMPT, 'succeeded', result_refs=[receipt['artifact_id']])
    evidence = dict(build=pin, receipt_sha256=receipt['sha256'], template_run_id=target['run_id'],
                    template_package_id=target['package_id'], template_release_digest=target['release_digest'],
                    expected_lab=data['expected_lab'], lab_profile=profile,
                    **{key: data[key] for key in ('hardware_ref', 'environment_ref') if data.get(key) is not None})
    try:
        observation = store.read(task_id, 'rsi-pc-build')
    except NotFound:
        store.append_observation(task_id, dict(obs_id='rsi-pc-build', kind='rsi_pc_build',
            host_run=dict(by='rsi_candidate_delivery', module=__name__), values=evidence,
            source_artifacts=[receipt['artifact_id']],
            limitations='Producer receipt binds the candidate source to the PC-built OCI engine.'))
    else:
        require(observation['values'] == evidence, 'Private build provenance differs from this delivery')
    native = run_record(store, task_id)
    native_sha = release.digest_of(native)
    source = record(store, task_id, 'run-record:' + native_sha, native, MEDIA_TYPE)
    document, digest = release.make(**sections, engine=engine, launch=release.launch_section({target['arm']: launch}),
                                    contract=dict(id=contract['contract_id'], sha256=contract_sha),
                                    run_record=dict(name='run-record.json', role='run-record', media_type=MEDIA_TYPE,
                                                    sha256=native_sha, size=source['size']))
    record(store, task_id, 'release:' + digest, document, 'application/vnd.factory.release+json')
    record(store, task_id, 'release-sources:' + digest, sources | image_files | {native_sha: dict(artifact_id=source['artifact_id'])})
    sealed = manager.compose(task_id, lab_task, contract_id=contract['contract_id'], release=digest)
    result = dict(package_id=sealed['package_id'], release_digest=digest, executable_sha256=executable['sha256'],
                  image_manifest_digest=engine['manifest']['digest'], image_config_digest=engine['config']['digest'],
                  build_artifact=artifact_ref(receipt), lab_profile=profile)
    record(store, task_id, DELIVERY, result)
    return result

def check_deadline(deadline):
    require(datetime.now(timezone.utc) < deadline, 'Candidate Lab publication deadline has expired')


def ingest(store, manager, task_id, request_id, document, expected_lab, profile):
    status = manager.status(task_id, request_id)
    require(not status['invalid'], 'Candidate mailbox thread contains invalid messages')
    if status['state'] != 'reported':
        return status['state'], None
    observation_id = request_id + ':report'
    try:
        observation = store.read(task_id, observation_id)
    except NotFound:
        # Stage attachments first so a transient transfer error can be retried
        # before LabManager writes its immutable report-validation observation.
        thread = manager.mailbox.thread(request_id)
        ignored = {row['id'] for row in thread['ignored']}
        envelope = next(m for m in thread['messages'] if m['type'] == 'report' and m['id'] not in ignored)
        for ref in envelope['files']:
            manager.mailbox.file_path(request_id, ref)
        manager.report(task_id, request_id)
        observation = store.read(task_id, observation_id)
    values = observation['values']
    artifact = store.read_artifact(task_id, request_id + ':report.json')
    require(observation['kind'] == 'lab_report' and values['request_id'] == request_id
            and values['release_digest'] == release.digest_of(document)
            and artifact['artifact_id'] in observation['source_artifacts'],
            'Private Lab report observation does not bind to this candidate')
    message = json.loads(store.artifact_bytes(task_id, artifact['artifact_id']))
    body = message['body']
    admission = body.get('admission')
    admission = admission if isinstance(admission, dict) else {}
    setup = body.get('setup')
    setup = setup if isinstance(setup, dict) else {}
    problems = []
    if not values['valid']:
        problems.append('Factory rejected the Lab report')
    if any(identity != expected_lab for identity in (status.get('lab'), body.get('lab'), admission.get('lab'))):
        problems.append('Accepted, admitted and reported Lab identities must match the approved Lab')
    if admission.get('profile') != profile or setup.get('profile', profile) != profile:
        problems.append('Lab report or admission profile differs from the approved release')
    if values['valid'] and (values['admitted_executable_sha256'] != document['engine']['executable']['sha256']
                            or (admission.get('image') or {}).get('delivery') != 'blobs'):
        problems.append('Lab admission executable differs from the exact PC build')
    assets = (document.get('workload') or {}).get('assets')
    if assets and admission.get('workload') != [{k: item[k] for k in ('name', 'sha256')} for item in assets]:
        problems.append('Lab admission does not name the sealed workload assets')
    report = dict(valid=not problems, verdict=values['verdict'] if not problems else 'invalid',
                  native_valid=values['valid'], native_verdict=values['verdict'],
                  outcome=values.get('outcome'), observation_id=observation_id,
                  artifact=artifact_ref(artifact), problems=problems,
                  admitted_executable_sha256=values.get('admitted_executable_sha256'),
                  admitted_image=values.get('admitted_image'), admission_id=values.get('admission_id'),
                  lab=body.get('lab'), setup=values.get('setup'),
                  checks=values.get('checks', []), results=values.get('results', []),
                  not_run=values.get('not_run', []), files=values.get('files', []))
    return 'reported', report


def lab_pins(data):
    lab = data.get('expected_lab')
    require(isinstance(lab, dict) and set(lab) <= {'name', 'kind', 'version'} and
            lab.get('kind') in {'command', 'external', 'operator'},
            'Expected a Lab identity that can execute a sealed OCI release')
    text_field(lab, 'name', '[A-Za-z0-9][A-Za-z0-9_.-]{0,199}')
    if 'version' in lab:
        text_field(lab, 'version')
    profile = data.get('lab_profile')
    require(profile in (None, 'spark-gb10'), 'Expected the Spark Lab profile')
    conditions = {}
    for key in ('hardware_ref', 'environment_ref'):
        ref = data.get(key)
        if ref is not None:
            require(isinstance(ref, dict) and isinstance(ref.get('id'), str) and ref['id']
                    and isinstance(ref.get('sha256'), str) and re.fullmatch(HEX, ref['sha256']),
                    f'Invalid approved {key}')
            conditions[key] = ref
    return lab, profile, conditions


def execute(data):
    require(isinstance(data, dict), 'Expected one candidate delivery operation')
    operation = text_field(data, 'operation')
    require(operation in {'preflight', 'verify', 'submit', 'lookup'}, 'Unknown candidate delivery operation')
    target = data.get('target')
    require(isinstance(target, dict), 'An approved PR06 Lab producer is required')
    home = real_path(data, 'factory_home', exists=False)
    template_home = real_path(target, 'factory_home', exists=operation != 'lookup')
    template_root = template_home.parent if template_home.name.startswith('sched-') else template_home
    require(disjoint(home, template_root), 'A separate private Factory home is required')
    expected_lab, lab_profile, conditions = lab_pins(data)
    endpoint_sha = text_field(target, 'endpoint_sha256', HEX)
    contract_sha = text_field(target, 'contract_sha256', HEX)
    if operation == 'preflight':
        marker = home / OWNER
        require(not home.exists() or (home.is_dir() and
                ((marker.resolve() == marker and marker.is_file() and marker.stat().st_size == 0)
                 or all(entry.name == '.rsi-candidate.lock' for entry in home.iterdir()))),
                'Private Factory home is already in use')
        lab_task, _, _, _, _, contract, _, _ = template_inputs(target, home, template_home)
        profile = template_profile(lab_task, contract, lab_profile)
        mailbox_for(dict(operation=operation, endpoint_sha256=endpoint_sha))
        return dict(state='ready', endpoint_sha256=endpoint_sha, lab_profile=profile, expected_lab=expected_lab)
    pin = build_pin(data.get('identity'), data.get('build'))
    idem_key = text_field(data, 'idem_key')
    spark_time = data.get('spark_time_h')
    require(type(spark_time) in (int, float) and math.isfinite(spark_time) and 0 < spark_time <= 1e6,
            'A positive Spark time reservation is required')
    deadline_value = text_field(data, 'deadline')
    deadline = datetime.fromisoformat(deadline_value.replace('Z', '+00:00'))
    require(deadline.utcoffset() is not None, 'Candidate Lab deadline must include a time zone')
    binding = dict(target=target, pc_build=pin, expected_lab=expected_lab, lab_profile=lab_profile,
                   spark_time_h=spark_time, deadline=deadline_value, **conditions)
    task_id = 'rsi-candidate-' + hashlib.sha256(idem_key.encode()).hexdigest()[:32]
    trace = dict(task_id=task_id, run_id=factory_run_id(str(home), task_id), contract_sha256=contract_sha,
                 endpoint_sha256=endpoint_sha, source_run_id=target['source_run_id'], template_run_id=target['run_id'],
                 executable_sha256=pin['engine']['sha256'], expected_lab=expected_lab, **conditions)
    mailbox, _ = mailbox_for(dict(operation=operation, endpoint_sha256=endpoint_sha))
    if operation == 'verify':
        lab_task, _, _, _, _, contract, _, _ = template_inputs(target, home, template_home)
        profile = template_profile(lab_task, contract, lab_profile)
        seal_engine(data['build'], pin, profile, home, template_home)
        return dict(trace, state='verified')

    submitting = operation == 'submit'
    with private_factory(home, submitting) as store:
        if store is None:
            return dict(trace, state='not_found', request_id=None, report=None)
        mailbox.cache = home / 'mailbox-cache'
        require(mailbox.cache.resolve() == mailbox.cache, 'Unexpected private mailbox cache path')
        manager = LabManager(store, mailbox, route='mailbox')
        previous = read_record(store, task_id, BINDING)
        require(previous is None or canonical(previous) == canonical(binding), 'Idempotency key is bound to another candidate delivery')
        delivery = read_record(store, task_id, DELIVERY)
        require(previous is not None or delivery is None, 'Candidate delivery has no durable intent')
        if delivery is None:
            if not submitting:
                return dict(trace, state='not_found', request_id=None, report=None)
            check_deadline(deadline)
            try:
                store.get_task(task_id)
            except NotFound:
                store.create_task(dict(task_id=task_id, objective='Screen the exact PC-built candidate in the Lab',
                                       contract_id=f'candidate-contracts/{contract_sha}.json',
                                       constraints=dict(contract_sha256=contract_sha)))
            record(store, task_id, BINDING, binding)
            delivery = prepare(store, manager, task_id, data, target, template_home, pin)
        package_id = delivery['package_id']
        package_artifact = store.read_artifact(task_id, 'lab-package:' + package_id)
        package = json.loads(store.artifact_bytes(task_id, package_artifact['artifact_id']))
        release_digest = delivery['release_digest']
        sealed = json.loads(store.artifact_bytes(task_id, 'release:' + release_digest))
        require(package['origin']['task_id'] == task_id and package['package_id'] == package_id
                and package_id == 'labpkg-' + release.digest_of({k: v for k, v in package.items() if k != 'package_id'})[:32]
                and package['contract']['sha256'] == contract_sha and package['release']['digest'] == release_digest
                and canonical(package['release']['document']) == canonical(sealed) and release.digest_of(sealed) == release_digest
                and sealed['engine']['executable']['sha256'] == pin['engine']['sha256']
                and sealed['engine']['manifest']['digest'] == pin['engine']['manifest_digest']
                and sealed['engine']['config']['digest'] == pin['engine']['config_digest'],
                'Private package and release do not name the exact approved PC build')
        request_id = 'labreq-' + hashlib.sha256(f'{task_id}\0{package_id}\0{idem_key}'.encode()).hexdigest()[:24]
        trace.update(delivery, request_id=request_id, package_artifact=artifact_ref(package_artifact),
                     release_artifact=artifact_ref(store.read_artifact(task_id, 'release:' + release_digest)))
        local = native_request_record(store, task_id, request_id, package, idem_key)
        published = mailbox.published(request_id, package)
        require(published or not local, 'Private Factory has a receipt for a missing mailbox request')
        if not published and not submitting:
            return dict(trace, state='not_found', report=None)
        if not local:
            mailbox.reconcile_only = published
            send = mailbox.post

            def guarded_post(request, sender, kind, body=None, files=()):
                if sender == 'factory' and kind == 'request':
                    check_deadline(deadline)
                return send(request, sender, kind, body, files)

            mailbox.post = guarded_post
            try:
                if not published:
                    check_deadline(deadline)
                    mailbox.require_idle(request_id)
                manager.send(task_id, package_id, idem_key)
            except MailboxBusy:
                return dict(trace, state='deferred_busy', report=None)
            except MailboxError:
                if not mailbox.published(request_id, package):
                    raise
                mailbox.reconcile_only = True
                manager.send(task_id, package_id, idem_key)
        state, report = ingest(store, manager, task_id, request_id, sealed, expected_lab, delivery['lab_profile'])
        return dict(trace, state=state, report=report)


def main():
    try:
        print(canonical(execute(json.load(sys.stdin))))
    except BridgeError as error:
        print(f'M2 candidate delivery failed: {error}', file=sys.stderr)
        return 1
    except Exception as error:
        print(f'M2 candidate delivery failed ({type(error).__name__})', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

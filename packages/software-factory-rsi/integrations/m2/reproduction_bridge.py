"""Dispatch a host-approved, presealed performance reproduction through M2 LabManager."""

from contextlib import closing, contextmanager
import fcntl
import json
import math
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import sqlite3
import sys
import urllib.parse

# The Factory code is installed in the producer runtime. A checkout can also
# run this entry point with isolated Python and the same Factory dependencies.
HERE = Path(__file__).resolve().parent
CHECKOUT = (HERE / '../../../..').resolve()
sys.path.insert(0, str(HERE))
if (CHECKOUT / 'jiuwenswarm' / 'factory').is_dir():
    sys.path.insert(1, str(CHECKOUT))

from jiuwenswarm.factory.contract import load_for_task
from jiuwenswarm.factory.contract_v2 import file_sha256
from jiuwenswarm.factory.lab_http import RemoteMailbox
from jiuwenswarm.factory.lab_mailbox import FORMAT, TERMINAL, MailboxError, canonical, manager_url, request_published
from jiuwenswarm.factory.lab_manager import LabManager, contract_view, task_problems
from jiuwenswarm.factory.release import pack_identity
from jiuwenswarm.factory.store import NotFound, Store
from trace import Trace, digest, document_digest, factory_run_id, snapshot_db


class BridgeError(ValueError):
    """A host-facing diagnostic without mailbox contents or credentials."""


class MailboxBusy(BridgeError):
    """A published Factory request has priority over fresh reproduction work."""


def require(condition, message):
    if not condition:
        raise BridgeError(message)


def text_field(data, name, pattern=None):
    value = data.get(name)
    require(isinstance(value, str) and 0 < len(value) <= 4096 and '\0' not in value
            and (pattern is None or re.fullmatch(pattern, value)), f'Invalid {name}')
    return value


def artifact_ref(record):
    return {key: record[key] for key in ('artifact_id', 'sha256', 'size', 'location')}


def validate_measurement(selector, tests, contract):
    require(isinstance(selector, dict), 'Expected a Lab measurement selector')
    arm, metric, test_id = (text_field(selector, key) for key in ('arm', 'metric', 'test_id'))
    test = tests.get(test_id, {})
    require(arm in test.get('arms', []) and metric in test.get('measure', []),
            'Destination package does not measure the selected test, arm and metric')
    requests = test.get('requests') or contract['requests'] or []
    require('request' in selector and (selector['request'] in requests if requests else selector['request'] is None),
            'Destination package does not cover the selected workload request')
    if 'unit' in selector and contract['metrics'] is not None:
        require(selector['unit'] == contract['metrics'].get(metric), 'Selected metric unit differs from the contract')


def release_identities(document):
    pack = document.get('pack')
    workload = document.get('workload')
    assets = [dict(name=item['name'], sha256=item['sha256']) for item in workload['assets']] if workload else None
    return dict(pack_sha256=pack_identity(pack)['sha256'] if pack else None,
                workload_sha256=document_digest(assets) if workload else None)


def preflight(data, home, task_id, package_id):
    """Read the package and release using the same integrity checks as the trace."""
    with snapshot_db(home, 'rsi-reproduction-') as db:
        task = db.execute('SELECT * FROM tasks WHERE task_id=?', (task_id,)).fetchone()
        require(task is not None, 'Destination Factory task does not exist')
        trace = Trace(db, home, task_id, True)
        artifact, package = trace.artifact('lab-package:' + package_id, document=True)
        release_digest = text_field(data, 'release_digest', '[0-9a-f]{64}')
        trace.release(release_digest)
    require(artifact['sha256'] == text_field(data, 'package_sha256', '[0-9a-f]{64}'),
            'Destination package artifact digest mismatch')
    unsigned = {key: value for key, value in package.items() if key != 'package_id'}
    require(package.get('schema') == 'factory.lab-package/1' and package['origin']['task_id'] == task_id
            and package['package_id'] == package_id == 'labpkg-' + document_digest(unsigned)[:32],
            'Destination package identity mismatch')

    contract_pin = package['contract']
    task = dict(task)
    task.update(_base_dir=str(home), constraints=json.loads(task['constraints'] or '{}'))
    contract = load_for_task(task, contract_pin['id'])
    contract_sha256 = text_field(data, 'contract_sha256', '[0-9a-f]{64}')
    require(contract_pin['sha256'] == contract_sha256 == file_sha256(contract.path)
            and canonical(contract_pin['document']) == canonical(dict(contract)),
            'Destination contract does not match the current Factory pin')
    release = package.get('release') or {}
    require(release.get('digest') == release_digest == document_digest(release.get('document')),
            'Destination release does not match the approved release')
    release_ids = release_identities(release['document'])
    require(all(data.get(field, value) == value for field, value in release_ids.items()),
            'Destination release pack or workload differs from the approved identities')

    lab_task = package['lab_task']
    require(not task_problems(lab_task, contract, contract_sha256),
            'Destination Lab task does not satisfy the pinned contract')
    spark_time_h = data.get('spark_time_h')
    require(type(spark_time_h) in (int, float) and math.isfinite(spark_time_h) and spark_time_h > 0,
            'A positive Spark time reservation is required')
    wall_clock_s = lab_task.get('constraints', {}).get('wall_clock_s')
    require(wall_clock_s is None or wall_clock_s / 3600 <= spark_time_h,
            'Sealed Lab task wall clock exceeds the Spark time reservation')
    tests = {test['id']: test for test in lab_task['tests']}
    view = contract_view(contract)
    validate_measurement(data, tests, view)
    guards = data.get('guards', [])
    require(isinstance(guards, list), 'Scored guards must be a list')
    for guard in guards:
        validate_measurement(guard, tests, view)
    arm = data['arm']
    checks = data.get('mandatory_checks')
    require(isinstance(checks, list), 'Mandatory checks must be an explicit list')
    for item in checks:
        require(isinstance(item, dict) and set(item) == {'test_id', 'check'},
                'Mandatory check needs its test ID and check name')
        check_test = tests.get(text_field(item, 'test_id'), {})
        require(arm in check_test.get('arms', []) and check_test.get('check') == text_field(item, 'check'),
                'Destination package does not cover a mandatory check on the selected arm')

    spec = lab_task['arms'][arm]
    subject = package['subjects'][spec['subject']]
    launch = (release['document'].get('launch') or {}).get('arms', {})
    projection = dict(subject=spec['subject'], kind=subject['kind'], identity=subject['identity'],
                      build_attempt_id=subject.get('build_attempt_id'),
                      execution_options_sha256=document_digest(dict(args=spec.get('args', []), env=spec.get('env', {}))),
                      release_launch_sha256=document_digest(launch[arm]) if arm in launch else None)
    return artifact_ref(artifact), package, projection, release_ids


class ProducerMailbox(RemoteMailbox):
    """Use the native send path to repair local receipts for a published request."""

    def __init__(self, url):
        super().__init__(url)
        self.reconcile_only = False

    def open_request(self, request_id, package):
        if not self.reconcile_only:
            return super().open_request(request_id, package)
        require(canonical(self.package(request_id)) == canonical(package),
                'Mailbox package differs from the approved package')
        return False

    def post(self, request_id, sender, kind, body=None, files=()):
        require(not self.reconcile_only, 'The published request could not be reconciled')
        if sender == 'factory' and kind == 'request':
            self.require_idle(request_id)
        return super().post(request_id, sender, kind, body, files)

    def require_idle(self, request_id):
        for other_id in self.requests():
            if other_id == request_id:
                continue
            thread = self.thread(other_id)
            require(not thread['invalid'], 'Factory priority could not be checked for the Lab mailbox')
            if request_published(thread) and thread['state'] not in TERMINAL:
                raise MailboxBusy('Another Factory request is outstanding on the Lab mailbox')

    def thread(self, request_id):
        thread = super().thread(request_id)
        require(not self.reconcile_only or request_published(thread),
                'The published request disappeared during reconciliation')
        return thread

    def published(self, request_id, package):
        try:
            remote = self.package(request_id)
        except MailboxError as error:
            if type(error) is MailboxError and str(error) == 'Unknown lab request':
                return False
            raise
        require(canonical(remote) == canonical(package), 'Mailbox package differs from the approved package')
        thread = self.thread(request_id)
        require(not thread['invalid'], 'Lab mailbox contains an invalid request message')
        messages = [m for m in thread['messages'] if m['sender'] == 'factory' and m['type'] == 'request']
        if not messages:
            return False
        expected = dict(package_id=package['package_id'], lab_task_id=package['lab_task']['lab_task_id'],
                        release_digest=package['release']['digest'])
        require(len(messages) == 1 and all(messages[0]['body'].get(k) == v for k, v in expected.items()),
                'Published request does not match the approved package')
        return True


def mailbox_for(data):
    url = manager_url()
    address = urllib.parse.urlsplit(url or '')
    require(address.hostname and not (address.username or address.password or address.query or address.fragment),
            'A configured remote Factory Lab Manager endpoint is required')
    endpoint = digest(url.encode())
    if data['operation'] != 'verify' or 'endpoint_sha256' in data:
        require(endpoint == text_field(data, 'endpoint_sha256', '[0-9a-f]{64}'),
                'Factory Lab Manager endpoint differs from the approved endpoint')
    mailbox = ProducerMailbox(url)
    health = mailbox.health()
    require(health.get('format') == FORMAT and health.get('role') == 'factory',
            'The configured token must have the Factory producer role')
    return mailbox, endpoint


@contextmanager
def bound_operation(directory, idem_key, binding, *, submit):
    """Persist the key binding before publication and serialize local recovery."""
    directory.mkdir(mode=0o700, exist_ok=True)
    Store._fsync_dir(directory.parent)
    key_digest = digest(idem_key.encode())
    with (directory / (key_digest + '.lock')).open('a+b') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with closing(sqlite3.connect(directory / 'operations.sqlite', timeout=30)) as db:
            db.execute('PRAGMA synchronous=FULL')
            with db:
                db.execute('CREATE TABLE IF NOT EXISTS bindings (key TEXT PRIMARY KEY, intent TEXT NOT NULL)')
                if submit:
                    db.execute('INSERT OR IGNORE INTO bindings VALUES (?,?)', (key_digest, binding))
                row = db.execute('SELECT intent FROM bindings WHERE key=?', (key_digest,)).fetchone()
                require(row is None or row[0] == binding, 'Idempotency key is bound to another reproduction')
        yield row is not None


def native_request_record(store, task_id, request_id, package, idem_key):
    try:
        row = store.read(task_id, request_id + ':request')
    except NotFound:
        return False
    expected = dict(request_id=request_id, package_id=package['package_id'], idem_key=idem_key,
                    lab_task_id=package['lab_task']['lab_task_id'], contract=package['contract']['id'],
                    release_digest=package['release']['digest'])
    require(row.get('kind') == 'lab_request' and all(row['values'].get(k) == v for k, v in expected.items())
            and 'lab-package:' + package['package_id'] in row['source_artifacts'],
            'Factory request receipt differs from the bound reproduction')
    return True


def ingest(store, manager, task_id, request_id, selector):
    result = manager.report(task_id, request_id)
    if result['state'] != 'reported':
        return result['state'], None
    values = result['report']
    fields = ('test_id', 'arm', 'metric', 'request')
    measurements = {tuple(item[key] for key in fields) for item in [selector, *selector.get('guards', [])]}
    expected_checks = {(item['test_id'], item['check']) for item in selector['mandatory_checks']}
    wanted_tests = {key[0] for key in measurements | expected_checks}
    artifact = store.read_artifact(task_id, request_id + ':report.json')
    report = dict(valid=result['valid'], verdict=values['verdict'], outcome=values.get('outcome'),
                  evidence_id=result['evidence_id'], artifact=artifact_ref(artifact),
                  problems=['Factory rejected the Lab report'] if result['problems'] else [],
                  results=[row for row in values.get('results', [])
                           if tuple(row.get(key) for key in fields) in measurements],
                  checks=[row for row in values.get('checks', [])
                          if (row['test_id'], row['check']) in expected_checks
                          and row.get('arm', selector['arm']) == selector['arm']],
                  not_run=[row for row in values.get('not_run', []) if row['test_id'] in wanted_tests])
    return 'reported', report


def execute(data):
    require(isinstance(data, dict), 'Expected a JSON operation object')
    operation = text_field(data, 'operation')
    require(operation in {'verify', 'submit', 'lookup'}, 'Unknown reproduction operation')
    home = Path(text_field(data, 'factory_home')).resolve(strict=True)
    require((home / 'factory.sqlite').is_file(), 'Destination Factory home is missing its database')
    source_home = text_field(data, 'origin_home') if data.get('origin_home') is not None else str(home)
    require(PurePosixPath(source_home).is_absolute() or PureWindowsPath(source_home).is_absolute(),
            'Factory origin home must be absolute')
    task_id = text_field(data, 'task_id', r'[A-Za-z0-9][A-Za-z0-9_.-]{0,199}')
    package_id = text_field(data, 'package_id', r'labpkg-[a-f0-9]{32}')
    run_id, source_run_id = (text_field(data, key, '[a-f0-9]{24}') for key in ('run_id', 'source_run_id'))
    require(run_id == factory_run_id(source_home, task_id) and source_run_id != run_id
            and source_run_id != factory_run_id(str(home), task_id),
            'Destination must be a distinct Factory run with the configured producer home')
    package_ref, package, subject, release_ids = preflight(data, home, task_id, package_id)
    mailbox, endpoint = mailbox_for(data)
    output = dict(run_id=run_id, task_id=task_id, package_id=package_id, source_home=source_home,
                  endpoint_sha256=endpoint)
    if operation == 'verify':
        return dict(output, state='verified', package=package_ref, subject=subject, **release_ids)

    state_path = Path(text_field(data, 'state_directory'))
    require(state_path.is_absolute(), 'RSI producer state directory must be absolute')
    state_directory = state_path.resolve()
    factory_root = home.parent if re.fullmatch(r'sched-[A-Za-z0-9_.-]+', home.name) else home
    require(not state_path.is_relative_to(factory_root) and not state_directory.is_relative_to(factory_root),
            'RSI producer state must be outside the Factory home')
    idem_key = text_field(data, 'idem_key')
    request_id = 'labreq-' + digest(f'{task_id}\0{package_id}\0{idem_key}'.encode())[:24]
    keys = ('source_run_id', 'package_sha256', 'contract_sha256', 'release_digest', 'test_id',
            'arm', 'metric', 'request', 'mandatory_checks', 'spark_time_h')
    binding = canonical(dict(output, factory_home=str(home), request_id=request_id, guards=data.get('guards', []),
                             **release_ids,
                             **{key: data[key] for key in keys}))
    submitting = operation == 'submit'
    with bound_operation(state_directory, idem_key, binding, submit=submitting) as bound:
        with Store(home) as store:
            local = native_request_record(store, task_id, request_id, package, idem_key)
            published = mailbox.published(request_id, package)
            require(published or not local, 'Factory has a receipt for a missing mailbox request')
            require(bound or not published, 'Mailbox request has no matching reproduction intent')
            if not published and not submitting:
                return dict(output, request_id=request_id, state='not_found', report=None)
            manager = LabManager(store, mailbox, route='mailbox')
            if not local:
                mailbox.reconcile_only = published
                try:
                    if not published:
                        mailbox.require_idle(request_id)
                    manager.send(task_id, package_id, idem_key)
                except MailboxBusy:
                    return dict(output, request_id=request_id, state='deferred_busy', report=None)
                except MailboxError:
                    # An HTTP reply can be lost after the server posts the request.
                    # Only its confirmed presence permits repairing the Factory receipt.
                    if not mailbox.published(request_id, package):
                        raise
                    mailbox.reconcile_only = True
                    manager.send(task_id, package_id, idem_key)
            state, report = ingest(store, manager, task_id, request_id, data)
    return dict(output, request_id=request_id, state=state, report=report)


def main():
    try:
        result = execute(json.load(sys.stdin))
        print(canonical(result))
    except BridgeError as error:
        print(f'M2 reproduction bridge failed: {error}', file=sys.stderr)
        return 1
    except Exception as error:
        # Native error text can contain remote bodies, paths, or configuration.
        print(f'M2 reproduction bridge failed ({type(error).__name__})', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

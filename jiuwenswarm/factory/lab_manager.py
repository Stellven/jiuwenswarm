"""Lab manager: the factory side of work done by a lab agent.

A software agent hands the lab manager what it built (a container image, a native build,
a source revision or a stored artifact) together with a lab task (``factory.lab-task/1``):
which contract arms those results fill, which checks and measurements to run and what to
deliver. The lab manager checks the lab task against the task's pinned contract, seals the
three into a lab package (``factory.lab-package/1``) and posts it to the lab mailbox
(``lab_mailbox``). Any lab agent that reads the mailbox can take it, set up the lab, answer
questions and deliver a report (``factory.lab-report/1``). The lab manager checks the
report against the package and records it as factory evidence. Retained Builder
archives use the compiled package endpoint with ``factory.lab-package/2``.

A subject marked ``transfer: attach`` travels with the package: a container image as a
``docker save`` archive, a stored artifact as it is (``lab_payload``), or a source bundle:
the diff of a repository, branch or fork against a base commit plus its build recipe and
source dependencies, which the lab assembles into an image on its own hardware
(``lab_build``, made with ``source_bundle``). The mailbox may
be a directory or an HTTP address (``lab_http``), so the lab can be another machine.

A **release** (``factory.release/1``, ``release``) names everything one delivery needs by
digest: the source change, the engine image, the weight pack, the launch of every arm and the
workload assets. ``release`` seals one from factory files; ``compose(..., release=digest)``
puts it in the package; ``send`` first asks the lab manager which blobs it lacks and uploads
only those (resumable, verified on both ends, bounded parallel), then posts the request. The
lab admits the release (``release.admit``) before it loads anything, and its report carries
that admission receipt, which ``report`` checks against the package.

Routing (``$FACTORY_LAB_ROUTE``): ``mailbox`` leaves every request to the lab manager
and its lab agents. Production names the lab manager with ``$FACTORY_LAB_MANAGER_URL``
(an ``http(s)://`` endpoint); then the route is always ``mailbox`` and ``queue`` is refused.
``queue`` is a development mode: the factory's own lab queue, the system behind
``factory.lab_client``, works every request it can run, in process, whenever the lab
manager is asked for the status or the report. ``auto`` (the default) is ``mailbox`` for an
HTTP endpoint and ``queue`` (development) only for a local mailbox directory with no lab
manager endpoint configured. A request the queue cannot run stays open for a lab agent.
"""
from __future__ import annotations

import copy
import hashlib
import math
import json
import os
from pathlib import Path
import subprocess
import re
import tempfile
import time

import yaml

from . import lab_compiled_delivery
from .lab_mailbox import (MailboxError, QueueClaimError, TERMINAL, canonical, check_report_destination, diagnosis_report,
                          fold, legacy_request_id_for, manager_url, open_mailbox, request_id_for, request_published, sha256_file)
from .pack_parts import Slice, _SliceReader
from .lab_screening import decode_screen_enabled
from .store import ArtifactConflict, NotFound, ScopeDenied

PACKAGE = 'factory.lab-package/1'
QUEUE_LAB = 'factory-queue'
DELIVERY_ORIGIN = 'factory.delivery-origin'
PAIRED_VERIFICATION_EXTENSION = 'factory.activation-parity-prefix'


def package_run_id(package):
    """The Factory run identity sealed by composition, if this package carries one."""
    if isinstance(package, dict) and package.get('schema') == lab_compiled_delivery.PACKAGE:
        return package['origin']['run_id']
    task = package.get('lab_task') if isinstance(package, dict) else None
    extensions = task.get('extensions') if isinstance(task, dict) else None
    origin = extensions.get(DELIVERY_ORIGIN) if isinstance(extensions, dict) else None
    return origin.get('run_id') if isinstance(origin, dict) else None


class _ReleaseSource(Slice):
    """A whole release file or shard range opened through the checked payload path."""

    def __init__(self, path, root, size, source):
        self.root = root
        self.partition = 'offset' in source
        super().__init__(path, source.get('offset', 0), source.get('length', size))

    def open(self, mode='rb'):
        from .release import open_payload, payload_path

        if mode != 'rb':
            raise ValueError('Release payloads are read-only')
        path = payload_path(self.path, self.root)
        if path != self.path:
            raise ValueError('Release payload path changed after sealing')
        stream = open_payload(path)
        if not self.partition:
            return stream
        try:
            return _SliceReader(stream, self.offset, self.length)
        except BaseException:
            stream.close()
            raise


# ---- contracts as the lab manager sees them --------------------------------------------
def contract_view(contract):
    """Arms, checks, metrics and requests a lab task may name. None means not declared."""
    if contract.get('schema') == 'factory.contract/2':
        from . import contract_v2
        checks = contract.get('correctness', {}).get('checks', [])
        metrics = contract.get('measurement', {}).get('metrics', {})
        return dict(format=2, arms=contract_v2.arm_ids(contract),
                    roles={arm['id']: arm['role'] for arm in contract.get('arms', [])},
                    checks={check['id']: check for check in checks},
                    metrics={name: spec['unit'] for name, spec in metrics.items()},
                    requests=contract_v2.request_ids(contract), target=contract['target']['profile'])
    checks = {'reference_parity': dict(id='reference_parity', does='Output equals the frozen reference output.',
                                       applies_to=['candidate'])}
    for name in [*contract.get('engagement_checks', []), *contract.get('candidate_engagement_checks', [])]:
        checks[name] = dict(id=name, does='Engagement line or check named by the contract.', applies_to=['candidate'])
    return dict(format=1, arms=None, roles={}, checks=checks, metrics=None, requests=None,
                target=contract.get('target'))


_ARM_RUNTIME_FIELDS = frozenset({'env', 'args', 'activation_markers', 'notes'})


def _arm_envelope(arm, subject, runtime_spec, *, allowed_env_keys=None):
    entry = dict(subject=subject)
    if runtime_spec is None:
        return entry
    if not isinstance(runtime_spec, dict) or runtime_spec.keys() - _ARM_RUNTIME_FIELDS:
        raise ValueError(f'arm_runtimes/{arm}: expected an object with optional env, args, activation_markers, notes')
    from . import bluezone_screen
    decoded = bluezone_screen.arm_runtime(runtime_spec, allowed_env_keys=allowed_env_keys)
    launch_args, launch_env = bluezone_screen.launch(decoded, allowed_env_keys=allowed_env_keys)
    if launch_env:
        entry['env'] = launch_env
    if launch_args:
        entry['args'] = launch_args
    if decoded.get('activation_markers'):
        entry['activation_markers'] = list(decoded['activation_markers'])
    if 'notes' in runtime_spec and runtime_spec['notes'] is not None:
        notes = runtime_spec['notes']
        if not isinstance(notes, str) or not notes.strip():
            raise ValueError(f'arm_runtimes/{arm}/notes: expected non-empty text')
        entry['notes'] = notes
    return entry


def parse_lab_task(value):
    if isinstance(value, str):
        try:
            value = yaml.safe_load(value)
        except yaml.YAMLError as exc:
            raise ValueError('lab_task is not valid YAML: ' + str(exc)[:200]) from None
    if not isinstance(value, dict):
        raise ValueError('lab_task must be an object or YAML text')
    return value


def paired_stock_arm(contract, lab_task, subjects):
    """Resolve only a pre-staged stock subject pinned by the paired contract."""
    extension = (contract.get('extensions') or {}).get(PAIRED_VERIFICATION_EXTENSION)
    image = extension.get('baseline_image_id') if isinstance(extension, dict) else None
    baseline = [arm['id'] for arm in contract.get('arms', []) if arm['role'] == 'baseline']
    if len(baseline) != 1 or not isinstance(image, str) or not re.fullmatch(r'sha256:[0-9a-f]{64}', image):
        return None
    arm, = baseline
    subject = subjects.get(lab_task['arms'].get(arm, {}).get('subject'), {})
    if (subject.get('kind') == 'stock' and subject.get('identity', {}).get('id') == image
            and subject.get('transfer', 'none') == 'none' and not subject.get('build_attempt_id')):
        return arm
    return None


def task_problems(lab_task, contract, contract_sha256):
    from .contract_v2 import schema_errors
    found = schema_errors(lab_task, 'lab-task-1.schema.json')
    if found:
        return found
    if decode_screen_enabled(contract):
        from .lab_control import decode_screen
        try:
            decode_screen.validate_task(lab_task, contract, contract_sha256)
        except ValueError as exc:
            found.append(str(exc))
    extension = (contract.get('extensions') or {}).get(PAIRED_VERIFICATION_EXTENSION)
    if extension is not None:
        from .lab_screening import gate_policy
        try:
            gate_policy(extension)
        except ValueError as exc:
            found.append(str(exc))
    view = contract_view(contract)
    named = lab_task['contract']
    if named['id'] not in {contract['contract_id'], str(getattr(contract, 'path', '')), getattr(getattr(contract, 'path', None), 'stem', None)}:
        found.append(f'contract/id: {named["id"]!r} is not the task contract {contract["contract_id"]!r}')
    if named.get('sha256') and named['sha256'] != contract_sha256:
        found.append('contract/sha256: differs from the pinned contract file')
    subjects = lab_task['subjects']
    for arm, spec in lab_task['arms'].items():
        if view['arms'] is not None and arm not in view['arms']:
            found.append(f'arms/{arm}: not an arm of the contract ({", ".join(view["arms"])})')
        if spec['subject'] not in subjects:
            found.append(f'arms/{arm}/subject: unknown subject {spec["subject"]!r}')
    seen = set()
    for test in lab_task['tests']:
        where = f'tests/{test["id"]}'
        if test['id'] in seen:
            found.append(f'{where}: test id is declared twice')
        seen.add(test['id'])
        for arm in test['arms']:
            if arm not in lab_task['arms']:
                found.append(f'{where}/arms: {arm!r} is not an arm of this lab task')
        if 'check' in test:
            check = view['checks'].get(test['check'])
            if check is None:
                found.append(f'{where}/check: {test["check"]!r} is not a check of the contract ({", ".join(view["checks"])})')
            elif view['format'] == 2:
                from .contract_v2 import arms_for
                applies = set(arms_for(contract, check['applies_to']))
                for arm in test['arms']:
                    if arm in lab_task['arms'] and arm not in applies:
                        found.append(f'{where}/arms: check {test["check"]} does not apply to arm {arm}')
        for metric in test.get('measure', []):
            if view['metrics'] is not None and metric not in view['metrics']:
                found.append(f'{where}/measure: {metric!r} is not a metric of the contract')
        for request in test.get('requests', []):
            if view['requests'] is not None and request not in view['requests']:
                found.append(f'{where}/requests: {request!r} is not a request of the contract')
        compare = test.get('compare')
        if compare:
            for side in ('base', 'candidate'):
                if compare[side] not in test['arms']:
                    found.append(f'{where}/compare/{side}: {compare[side]!r} is not one of the test arms')
            if compare['base'] == compare['candidate']:
                found.append(f'{where}/compare: base and candidate must differ')
    names = [f['name'] for f in lab_task.get('deliverables', {}).get('files', [])]
    if len(names) != len(set(names)):
        found.append('deliverables/files: a file name is listed twice')
    profile = lab_task.get('constraints', {}).get('lab_profile')
    if profile and view['target'] and profile != view['target']:
        found.append(f'constraints/lab_profile: {profile!r} differs from the contract target {view["target"]!r}')
    from .contract_v2 import host_paths
    from .extensions import hooks
    allowed = hooks('lab_host_path', contract.get('extensions') or {})
    for path in host_paths(lab_task):
        # An extension may allow one immutable path inside the delivered runtime (never a host file or mount).
        if any(hook(contract, config, lab_task, path) for hook, config in allowed):
            continue
        found.append(f'{path.lstrip("/")}: absolute host path; a lab task names results by identity, not location')
    return found


def report_problems(report, package):
    """Every reason a report does not answer the package it claims to answer."""
    from .contract_v2 import schema_errors
    found = schema_errors(report, 'lab-report-1.schema.json')
    if found:
        return found
    lab_task, contract = package['lab_task'], package['contract']
    for key, expected in (('package_id', package['package_id']), ('lab_task_id', lab_task['lab_task_id'])):
        if report[key] != expected:
            found.append(f'{key}: {report[key]!r} is not {expected!r}')
    if report['contract'] != dict(id=contract['id'], sha256=contract['sha256']):
        found.append('contract: id or sha256 differs from the package')
    view = contract_view(contract['document'])
    extension = (contract['document'].get('extensions') or {}).get(PAIRED_VERIFICATION_EXTENSION)
    if extension is not None:
        from .lab_screening import QUALITY, gate_policy
        try:
            if gate_policy(extension) == QUALITY:
                if report['outcome'] == 'completed':
                    found.append('outcome: Stage 1 cannot complete held-out non-inferiority')
                if (any(row['check'] == 'greedy_token_parity' and row['verdict'] != 'not_run'
                        for row in report['checks'])
                        or any(row['metric'] == 'bit_exact_parity' for row in report['results'])):
                    found.append('Stage 1 quality policy does not authorize an exact-token comparison')
        except ValueError as exc:
            found.append(str(exc))
    tests = {test['id']: test for test in lab_task['tests']}
    covered = {}
    for row in report['results']:
        test = tests.get(row['test_id'])
        if test is None:
            found.append(f'results: unknown test {row["test_id"]!r}')
            continue
        covered.setdefault(row['test_id'], set()).add(('metric', row['metric']))
        if row['arm'] not in test['arms']:
            found.append(f'results/{row["test_id"]}: arm {row["arm"]!r} is not an arm of the test')
        if row['metric'] not in test.get('measure', []):
            found.append(f'results/{row["test_id"]}: metric {row["metric"]!r} is not measured by the test')
        elif view['metrics'] is not None and view['metrics'].get(row['metric']) != row['unit']:
            found.append(f'results/{row["test_id"]}/{row["metric"]}: unit {row["unit"]!r} is not the contract unit {view["metrics"].get(row["metric"])!r}')
        if 'request' in row and row['request'] not in test.get('requests', view['requests'] or [row['request']]):
            found.append(f'results/{row["test_id"]}: request {row["request"]!r} is not a request of the test')
        if lab_task.get('deliverables', {}).get('raw_samples') and 'samples' not in row:
            found.append(f'results/{row["test_id"]}/{row["metric"]}: raw samples were asked for')
    for row in report['checks']:
        test = tests.get(row['test_id'])
        if test is None:
            found.append(f'checks: unknown test {row["test_id"]!r}')
            continue
        covered.setdefault(row['test_id'], set()).add(('check', row['check']))
        if row['check'] != test.get('check'):
            found.append(f'checks/{row["test_id"]}: check {row["check"]!r} is not the check of the test')
        if 'arm' in row and row['arm'] not in test['arms']:
            found.append(f'checks/{row["test_id"]}: arm {row["arm"]!r} is not an arm of the test')
    skipped = {}
    for row in report['not_run']:
        if row['test_id'] not in tests:
            found.append(f'not_run: unknown test {row["test_id"]!r}')
        skipped[row['test_id']] = row['reason']
    for test_id, test in tests.items():
        if test_id in skipped:
            continue
        have = covered.get(test_id, set())
        if 'check' in test and ('check', test['check']) not in have:
            found.append(f'tests/{test_id}: no verdict for check {test["check"]} and not listed in not_run')
        for metric in test.get('measure', []):
            if ('metric', metric) not in have:
                found.append(f'tests/{test_id}: no result for {metric} and not listed in not_run')
    not_run_verdicts = [row for row in report['checks'] if row['verdict'] == 'not_run']
    if report['outcome'] == 'completed' and (skipped or not_run_verdicts):
        found.append('outcome: completed, but some tests or checks were not run; use partial')
    names = [f['name'] for f in report['files']]
    if len(names) != len(set(names)):
        found.append('files: a file name is listed twice')
    for wanted in lab_task.get('deliverables', {}).get('files', []):
        if wanted['name'] not in names and report['outcome'] != 'failed':
            found.append(f'files: deliverable {wanted["name"]!r} is missing')
    builds = report.get('builds') or {}
    # A direct source handoff has no release admission to identify the engine under test.
    if report['outcome'] == 'completed' and not package.get('release'):
        tested_subjects = {lab_task['arms'][arm]['subject'] for test in tests.values() for arm in test['arms']}
        for name in sorted(tested_subjects - builds.keys()):
            payload = package['subjects'][name].get('payload') or {}
            if payload.get('format') == 'source-bundle':
                found.append(f'builds/{name}: no Lab build receipt for the tested source bundle')
    for name, build in builds.items():
        payload = (package.get('subjects', {}).get(name) or {}).get('payload') or {}
        if payload.get('format') != 'source-bundle':
            found.append(f'builds/{name}: not a subject shipped as source')
        elif build.get('head_tree') != payload.get('head_tree'):
            found.append(f'builds/{name}/head_tree: the lab built another tree than the sealed one')
    for section in lab_task.get('deliverables', {}).get('sections', []):
        if section not in report.get('sections', {}) and report['outcome'] != 'failed':
            found.append(f'sections: deliverable section {section!r} is missing')
    from .muse_q2_pack import report_problems as q2_report_problems
    return found + q2_report_problems(report, package)


def return_problems(report, package, request_id, attached):
    """Validate the wire report and its exact set of attachment identities."""
    from .lab_mailbox import check_reference
    found = report_problems(report, package)
    if found:
        return found
    if report['request_id'] != request_id:
        found.append('request_id: names another request')
    listed = {row['name']: row for row in report['files']}
    wanted_media = {row['name']: row['media_type'] for row in package['lab_task'].get('deliverables', {}).get('files', [])
                    if 'media_type' in row}
    seen = set()
    for i, ref in enumerate(attached):
        try:
            check_reference(ref)
        except MailboxError as exc:
            found.append(f'files/{i}: {exc}')
            continue
        name = ref['name']
        if name in seen:
            found.append(f'files/{name}: duplicate attachment')
        seen.add(name)
        if name not in listed:
            found.append(f'files/{name}: attachment is absent from report')
            continue
        if name in wanted_media and ref.get('media_type') != wanted_media[name]:
            found.append(f'files/{name}/media_type: differs from the requested deliverable')
        if 'media_type' in listed[name] and ref.get('media_type') != listed[name]['media_type']:
            found.append(f'files/{name}/media_type: differs from attachment')
        for key in ('sha256', 'size'):
            if type(ref[key]) is not type(listed[name][key]) or ref[key] != listed[name][key]:
                found.append(f'files/{name}/{key}: differs from attachment')
    for name in sorted(listed.keys() - seen):
        found.append(f'files/{name}: not attached to the report message')
    return found + admission_problems(report, package, request_id)


def delivery_report_message(request_id, package, thread):
    """Select the terminal report and check its destination before processing evidence."""
    message = diagnosis_report(thread)
    if thread.get('request_id') != request_id or message is None or message.get('request_id') != request_id:
        raise MailboxError('Expected a Lab report envelope for the requested delivery')
    check_report_destination(request_id, package, message['body'])
    return message


def read_report_file(path, reference, limit):
    """Read a bounded evidence file and verify the bytes being interpreted."""
    from .release import open_payload
    if reference['size'] > limit:
        raise ValueError(f"files/{reference['name']}: exceeds the {limit}-byte evidence limit")
    with open_payload(Path(path).absolute()) as stream:
        data = stream.read(limit + 1)
    if len(data) != reference['size'] or hashlib.sha256(data).hexdigest() != reference['sha256']:
        raise ValueError(f"files/{reference['name']}: bytes differ from the report reference")
    return data


def verdict_of(report, package=None):
    """Classify a valid report, reserving a distinct result for shortlist-only screens."""
    verdicts = [row['verdict'] for row in report.get('checks', [])]
    if 'fail' in verdicts or report.get('outcome') == 'failed':
        return 'fail'
    if report.get('outcome') == 'completed' and all(v == 'pass' for v in verdicts):
        if package and decode_screen_enabled(package.get('contract', {}).get('document', {})):
            return 'screening_pass'
        return 'pass'
    return 'incomplete'


def admission_problems(report, package, request_id=None):
    """A package with a release needs a report that names the admission of that release."""
    release = package.get('release')
    admission = report.get('admission')
    if not release:
        return []
    if not isinstance(admission, dict):
        return ['admission: the package carries a release; the report must carry its admission receipt']
    found = []
    expected = dict(release_digest=release['digest'], package_id=package['package_id'],
                    contract_sha256=package['contract']['sha256'])
    if request_id:
        expected['request_id'] = request_id
    for key, value in expected.items():
        if admission.get(key) != value:
            found.append(f'admission/{key}: {admission.get(key)!r} is not {value!r}')
    if admission.get('decision') != 'admitted':
        found.append('admission/decision: the release was not admitted; nothing may have run')
    launch = (release['document'].get('launch') or {}).get('digest')
    if launch and admission.get('launch_digest') != launch:
        found.append('admission/launch_digest: differs from the sealed launch')
    engine = release['document'].get('engine') or {}
    image = admission.get('image') or {}
    for key, digest in (('manifest_digest', (engine.get('manifest') or {}).get('digest')),
                        ('config_digest', (engine.get('config') or {}).get('digest'))):
        if digest and image.get(key) != digest:
            found.append(f'admission/image/{key}: differs from the sealed engine')
    executable = (engine.get('executable') or {}).get('sha256')
    if executable and admission.get('executable_sha256') != executable:
        found.append('admission/executable_sha256: differs from the sealed engine executable')
    pack = release['document'].get('pack')
    if pack:
        from .release import pack_identity

        admitted_pack = admission.get('pack') or {}
        for field, value in pack_identity(pack).items():
            if admitted_pack.get(field) != value:
                found.append(f'admission/pack/{field}: differs from the sealed pack')
    return found


# ---- the factory side ------------------------------------------------------------------
class LabManager:
    def __init__(self, store, mailbox=None, route=None):
        self.store = store
        self.mailbox = mailbox or open_mailbox(None, store.home)
        route = route or os.environ.get('FACTORY_LAB_ROUTE', 'auto')
        if route not in {'auto', 'queue', 'mailbox'}:
            raise ValueError('FACTORY_LAB_ROUTE is auto, queue or mailbox')
        remote = str(getattr(self.mailbox, 'root', '')).startswith(('http://', 'https://'))
        if route == 'queue' and (remote or manager_url()):
            raise ValueError('The in-process lab queue is a development mode; a lab manager endpoint is configured')
        if route == 'auto':
            route = 'mailbox' if remote or manager_url() else 'queue'
        self.route = route

    def profile_wave(self, wave_handoff, requests):
        """Schedule or poll post-score diagnostics via the trusted multi-target Manager."""
        from .kernel_delivery import verify_wave
        verify_wave(wave_handoff)
        if not hasattr(self.mailbox, 'profile_wave'):
            raise ValueError('Post-score diagnostics require a remote Lab Manager')
        return self.mailbox.profile_wave(wave_handoff, requests)

    def _advance(self, request_id, package):
        """With the queue route, let the factory lab queue take one step on this request."""
        if self.route != 'queue':
            return None
        from .lab_agent import LabAgent, QueueAdapter, accepted_by
        thread = self.mailbox.thread(request_id)
        if not request_published(thread) or thread['state'] in TERMINAL:
            return None
        owner = accepted_by(thread)
        if owner not in (None, QUEUE_LAB):
            return None
        adapter = QueueAdapter(self.store.home, self.store.home / 'lab-state' / QUEUE_LAB)
        if thread['state'] == 'requested':
            reason = adapter.unsupported(package)
            if reason:
                return f'left for a lab agent: {reason}'
        agent = LabAgent(self.mailbox, QUEUE_LAB, 'queue')
        try:
            adapter.step(agent, request_id, package, thread)
        except QueueClaimError as exc:
            return str(exc)  # Status remains readable while preparation or another claimant owns the slot.
        agent.auto_answer(request_id)
        return 'factory lab queue'

    def _payload(self, task_id, name, subject, scratch):
        """Store the bytes of a subject marked transfer: attach; return the payload reference."""
        identity = subject['identity']
        if identity.get('artifact_id'):
            try:
                record = self.store._get('artifacts', task_id, identity['artifact_id'])
            except NotFound:
                raise ValueError(f'subjects/{name}/identity/artifact_id: no such artifact in this task') from None
            if record['media_type'] == lab_compiled_delivery.ARCHIVE_MEDIA:
                raise ValueError('A compiled engine requires factory.lab-package/2')
            from .lab_build import MEDIA_TYPE, read_bundle
            if record['media_type'] == MEDIA_TYPE:
                source = read_bundle(self.store.home / record['location'])
                if subject['kind'] != 'source':
                    raise ValueError(f'subjects/{name}: a source bundle ships a subject of kind source')
                if identity.get('head_tree') and identity['head_tree'] != source['source']['head_tree']:
                    raise ValueError(f'subjects/{name}/identity/head_tree: differs from the source bundle')
                return dict(name=f'{name}.src.tar', sha256=record['sha256'], size=record['size'], media_type=MEDIA_TYPE,
                            format='source-bundle', artifact_id=identity['artifact_id'], recipe=source['recipe'],
                            head_tree=source['source']['head_tree'], base_commit=source['source']['base_commit'])
            return dict(name=f'{name}.bin', sha256=record['sha256'], size=record['size'],
                        media_type=record['media_type'], format='file', artifact_id=identity['artifact_id'])
        if subject['kind'] != 'container_image':
            raise ValueError(f'subjects/{name}/transfer: attach needs identity.artifact_id, or a container image')
        from .lab_payload import DOCKER_ARCHIVE, save_image
        image = identity.get('id') or identity.get('tag')
        if not image:
            raise ValueError(f'subjects/{name}/identity: a container image needs id or tag')
        archive = Path(scratch) / f'{name}.tar'
        image_id = save_image(image, archive, identity.get('id'))
        sha, size = sha256_file(archive)
        artifact_id = f'lab-payload:{sha[:32]}'
        self.store.put_artifact(task_id, artifact_id, archive, DOCKER_ARCHIVE, None)
        return dict(name=f'{name}.tar', sha256=sha, size=size, media_type=DOCKER_ARCHIVE,
                    format='docker-archive', image_id=image_id, artifact_id=artifact_id)

    def _payload_path(self, task_id, payload):
        record = self.store._get('artifacts', task_id, payload['artifact_id'])
        if record['sha256'] != payload['sha256']:
            raise ValueError(f'Stored payload {payload["artifact_id"]} differs from the sealed package')
        return self.store.home / record['location']

    # helpers
    def _factory_run_id(self, task_id):
        try:
            from .scheduler_handoff import compute_run_id

            return compute_run_id(self.store.home, task_id)
        except ModuleNotFoundError as exc:
            if exc.name != 'fcntl':
                raise
            resolved = str(Path(self.store.home).expanduser().resolve())
            return hashlib.sha256((resolved + '\0' + task_id).encode('utf-8')).hexdigest()[:24]

    def _contract(self, task, contract_id):
        from .contract import load_for_task
        from .contract_v2 import file_sha256
        contract = load_for_task(task, contract_id or task.get('contract_id'))
        digest = file_sha256(contract.path)
        pinned = task.get('constraints', {}).get('contract_sha256')
        if pinned and pinned != digest:
            raise ValueError('The task contract file changed after it was pinned')
        return contract, digest

    def _verify_subject(self, task_id, name, subject):
        attempt_id = subject.get('build_attempt_id')
        if not attempt_id:
            return dict(verified=False, against=None, note='no build attempt named; identity is as stated')
        try:
            build = self.store._get('attempts', task_id, attempt_id)
        except NotFound:
            raise ValueError(f'subjects/{name}/build_attempt_id: no such attempt in this task') from None
        if build['kind'] != 'build' or build['state'] != 'succeeded':
            raise ValueError(f'subjects/{name}/build_attempt_id: not a succeeded build')
        try:
            receipt = json.loads(self.store.artifact_bytes(task_id, attempt_id + ':receipt'))
        except NotFound:
            raise ValueError(f'subjects/{name}: the build has no receipt') from None
        identity = subject['identity']
        if subject['kind'] == 'container_image':
            if identity.get('id') != receipt.get('image_id'):
                raise ValueError(f'subjects/{name}/identity/id: differs from the build receipt image id')
        elif subject['kind'] == 'native_build':
            executable = receipt.get('executable') or {}
            stated = identity.get('executable_sha256')
            recorded = executable.get('sha256') if isinstance(executable, dict) else None
            if stated and recorded and stated != recorded:
                raise ValueError(f'subjects/{name}/identity/executable_sha256: differs from the build receipt')
            if receipt.get('compiled_engine'):
                artifact = receipt['compiled_engine']
                if (stated != recorded or identity.get('artifact_id') != artifact['artifact_id']
                        or subject.get('transfer') != 'attach'):
                    raise ValueError(f'subjects/{name}: compiled engine must attach the exact build artifact')
                stored = self.store.read_artifact(task_id, artifact['artifact_id'])
                if (stored['sha256'] != artifact['sha256'] or stored['producer_attempt'] != attempt_id
                        or artifact['artifact_id'] not in build['result_refs']):
                    raise ValueError(f'subjects/{name}: compiled engine does not match its build receipt')
        return dict(verified=True, against=f'build receipt of {attempt_id}')

    def _package_for(self, task_id, request_id, *, delivered=False):
        try:
            package = self.mailbox.package(request_id)
        except MailboxError as exc:
            if str(exc) == 'Unknown lab request':
                raise ValueError('Unknown lab request') from None
            raise
        if package.get('origin', {}).get('task_id') != task_id:
            raise ScopeDenied('Lab request belongs to another task')
        package_id = package.get('package_id')
        if delivered:
            # A task can have many sealed candidates. Follow the immutable send
            # receipt for this request even if the mailbox names another one.
            try:
                receipt = self.store._get('observations', task_id, f'{request_id}:request')
            except NotFound:
                raise ScopeDenied('Published lab request has no stored delivery receipt in this Factory task') from None
            sent = receipt['values']
            package_id = sent.get('package_id')
            expected_id = request_id_for(task_id, package_id, sent.get('idem_key'), run_id=package_run_id(package))
            legacy_id = (
                legacy_request_id_for(task_id, package_id, sent.get('idem_key'))
                if isinstance(package_id, str) and package_id and isinstance(sent.get('idem_key'), str) and sent.get('idem_key')
                else None
            )
            id_matches = request_id == expected_id or (legacy_id is not None and request_id == legacy_id)
            run_matches = (
                sent.get('run_id') == package_run_id(package)
                or (legacy_id is not None and request_id == legacy_id and sent.get('run_id') in (None, package_run_id(package)))
            )
            if (receipt['kind'] != 'lab_request' or sent.get('request_id') != request_id
                    or not id_matches or not run_matches
                    or 'lab-package:' + str(package_id) not in receipt['source_artifacts']):
                raise ScopeDenied('Lab request differs from its stored delivery receipt')
        # Judge the lab against the package the factory sealed, never a copy in the mailbox.
        try:
            sealed = json.loads(self.store.artifact_bytes(task_id, 'lab-package:' + str(package_id)))
        except NotFound:
            raise ScopeDenied('Lab request names no package sealed by this task') from None
        if canonical(sealed) != canonical(package):
            raise ScopeDenied('The mailbox copy of the lab package differs from the sealed package')
        return sealed

    def _record(self, task_id, artifact_id, data, media_type='application/json'):
        return self.store.put_artifact(task_id, artifact_id, data, media_type, None)['artifact_id']

    def _observation(self, task_id, obs_id, record):
        try:
            return self.store._get('observations', task_id, obs_id)
        except NotFound:
            return self.store.append_observation(task_id, dict(record, obs_id=obs_id))

    # capabilities
    def source_bundle(self, task_id, checkout, base, recipe='source-only', repository=None, include_base=None,
                      worktree=True, deps=(), extra_flags=(), receipt=None, expected_head_tree=None):
        """Store a source bundle of ``checkout`` against ``base``; return a subject that ships it."""
        from .lab_build import COMMIT, MEDIA_TYPE, _git, make_bundle
        task = self.store.get_task(task_id)
        if include_base is None:
            include_base = ((task.get('constraints') or {}).get('lab_delivery') == 'custody')
        if recipe is None:
            recipe = 'source-only'
        expected_base = None
        if receipt is not None:
            if not isinstance(receipt, dict):
                raise ValueError('receipt must be a verify_change receipt object')
            expected_base = receipt.get('base_commit')
            receipt_tree = receipt.get('head_tree')
            if not COMMIT.fullmatch(str(expected_base or '')) or not COMMIT.fullmatch(str(receipt_tree or '')):
                raise ValueError('receipt must carry full 40-hex base_commit and head_tree')
            if expected_head_tree is not None and expected_head_tree != receipt_tree:
                raise ValueError('expected_head_tree differs from receipt head_tree')
            expected_head_tree = receipt_tree
        if expected_head_tree is not None and not COMMIT.fullmatch(str(expected_head_tree)):
            raise ValueError('expected_head_tree must be a full 40-hex git tree id')
        resolved_base = _git(checkout, 'rev-parse', '--verify', f'{base}^{{commit}}')
        if subprocess.run(['git', '-C', str(checkout), 'merge-base', '--is-ancestor', resolved_base, 'HEAD'],
                          capture_output=True, stdin=subprocess.DEVNULL).returncode != 0:
            raise ValueError(f'base commit {resolved_base} is not an ancestor of HEAD')
        if expected_base is not None and resolved_base != expected_base:
            raise ValueError(f'base commit {resolved_base} differs from receipt base_commit {expected_base}')
        if expected_head_tree is not None:
            if worktree:
                with tempfile.TemporaryDirectory(prefix='factory-check-') as check_scratch:
                    env = dict(os.environ, GIT_INDEX_FILE=str(Path(check_scratch) / 'index'))
                    _git(checkout, 'read-tree', 'HEAD', env=env)
                    _git(checkout, 'add', '-A', env=env)
                    actual_tree = _git(checkout, 'write-tree', env=env)
            else:
                actual_tree = _git(checkout, 'rev-parse', 'HEAD^{tree}')
            if actual_tree != expected_head_tree:
                raise ValueError(f'checkout head_tree {actual_tree} differs from expected {expected_head_tree}')
        with tempfile.TemporaryDirectory(dir=self.store.home) as scratch:
            made = make_bundle(checkout, resolved_base, Path(scratch) / 'source.tar', recipe, repository, include_base,
                               worktree, deps, extra_flags)
            if expected_head_tree is not None and made['head_tree'] != expected_head_tree:
                raise ValueError(f'bundled head_tree {made["head_tree"]} differs from expected {expected_head_tree}')
            artifact_id = f'lab-source:{made["sha256"][:32]}'
            self.store.put_artifact(task_id, artifact_id, Path(made['path']), MEDIA_TYPE, None)
        identity = dict(base_commit=made['base_commit'], head_tree=made['head_tree'], artifact_id=artifact_id)
        if made['repository']:
            identity['repository'] = made['repository']
        return dict(artifact_id=artifact_id, sha256=made['sha256'], size=made['size'], recipe=recipe, deps=made['deps'],
                    subject=dict(kind='source', identity=identity, transfer='attach'))

    def draft_task(self, task_id, arm_subjects, subjects, contract_id=None, lab_task_id=None, purpose=None,
                   arm_runtimes=None, *, allowed_env_keys=None):
        """A lab task that runs every check and metric of the contract on the given arms."""
        task = self.store.get_task(task_id)
        contract, digest = self._contract(task, contract_id)
        if contract.get('schema') != 'factory.contract/2':
            raise ValueError('draft_task needs a format-2 contract; write the lab task by hand for format 1')
        if 'measurement' not in contract:
            raise ValueError('draft_task needs a measured contract with lab arms')
        from .contract_v2 import arms_for, metric_ids, request_ids
        if not isinstance(arm_subjects, dict) or not arm_subjects:
            raise ValueError('arm_subjects maps contract arms to subject names')
        arms = [arm for arm in (a['id'] for a in contract['arms']) if arm in arm_subjects]
        if arm_runtimes is not None:
            if not isinstance(arm_runtimes, dict):
                raise ValueError('arm_runtimes must map contract arms to runtime activation objects')
            unknown_arms = [arm for arm in arm_runtimes if arm not in arms]
            if unknown_arms:
                raise ValueError(f'arm_runtimes/{unknown_arms[0]}: not one of the drafted arms ({", ".join(arms)})')
        arm_specs = {
            arm: _arm_envelope(arm, arm_subjects[arm],
                               arm_runtimes.get(arm) if arm_runtimes is not None else None,
                               allowed_env_keys=allowed_env_keys)
            for arm in arms
        }
        tests = []
        for check in contract['correctness']['checks']:
            applies = [arm for arm in arms_for(contract, check['applies_to']) if arm in arms]
            if applies:
                tests.append(dict(id=check['id'], does=check['does'], check=check['id'], arms=applies))
        tests.append(dict(id='measure', does='Every contract metric on every arm and request.',
                          measure=metric_ids(contract), arms=arms, requests=request_ids(contract)))
        draft = dict(schema='factory.lab-task/1', lab_task_id=lab_task_id or f'{contract["contract_id"]}-lab',
                     purpose=purpose or contract['purpose'], contract=dict(id=contract['contract_id'], sha256=digest),
                     subjects=subjects, arms=arm_specs, tests=tests,
                     deliverables=dict(raw_samples=True, sections=['setup', 'results', 'deviations']),
                     constraints=dict(lab_profile=contract['target']['profile']), questions=dict(allowed=True))
        # A pinned IFBench plan groups metrics with their own workloads. The
        # generic all-metric cross-product is unsuitable for mixed benchmarks.
        extensions = contract.get('extensions') or {}
        ifbench = extensions.get('factory.ifbench') or {}
        explicit_tests = ifbench.get('tests') if isinstance(ifbench, dict) else None
        if isinstance(ifbench, dict) and 'wall_clock_s' in ifbench:
            budget = ifbench['wall_clock_s']
            if type(budget) is not int or not 30 <= budget <= 21600:
                raise ValueError('factory.ifbench.wall_clock_s must be an integer in 30..21600')
            draft['constraints']['wall_clock_s'] = budget
        if explicit_tests is not None:
            if (not isinstance(explicit_tests, list) or not explicit_tests
                    or len(explicit_tests) > 128
                    or any(not isinstance(test, dict) for test in explicit_tests)):
                raise ValueError('factory.ifbench.tests must contain 1..128 test objects')
            draft['tests'] = json.loads(json.dumps(explicit_tests))
        if 'factory.sol-execbench' in extensions:
            from deploy.lab_agent.sol_lab import add_lab_tests
            add_lab_tests(draft, extensions['factory.sol-execbench'])
        if explicit_tests is not None:
            plan_problems = task_problems(draft, contract, digest)
            if plan_problems:
                raise ValueError('Invalid sealed benchmark test plan: ' + '; '.join(plan_problems))
            covered_metrics = {metric for test in draft['tests'] for metric in test.get('measure', [])}
            covered_checks = {test['check'] for test in draft['tests'] if test.get('check')}
            covered_requests = {request for test in draft['tests'] for request in test.get('requests', [])}
            if set(request_ids(contract)) - covered_requests:
                raise ValueError('Sealed benchmark test plan omits contract workloads')
            if set(metric_ids(contract)) - covered_metrics:
                raise ValueError('Sealed benchmark test plan omits contract metrics')
            if {check['id'] for check in contract['correctness']['checks']} - covered_checks:
                raise ValueError('Sealed benchmark test plan omits contract correctness checks')
        from .extensions import task_hooks
        for hook, config in task_hooks('lab_draft', task):
            draft = hook(task, config, contract, draft)
        pinned_base = ((contract.get('measurement') or {}).get('pinned_baseline')
                       if isinstance(contract, dict) else None)
        if isinstance(pinned_base, dict) and pinned_base.get('reuse_if_recorded', True):
            draft.setdefault('constraints', {})['pinned_baseline'] = dict(pinned_base)
        if decode_screen_enabled(contract):
            from .lab_control import decode_screen
            decode_screen.bind_task(draft, contract, digest)
        return dict(lab_task=draft, problems=task_problems(draft, contract, digest))

    # ---- releases ---------------------------------------------------------------------
    def _retained_engine(self, task_id, attempt_id, actor_node):
        from .release import DIGEST
        from .targets import PROFILES

        if not isinstance(attempt_id, str) or not attempt_id:
            raise ValueError('engine.build_attempt_id must name a successful build in this task')
        receipt_id = attempt_id + ':receipt'
        try:
            attempt = self.store._get('attempts', task_id, attempt_id)
            receipt_artifact = self.store.read_artifact(task_id, receipt_id)
        except NotFound:
            raise ValueError('engine.build_attempt_id has no retained build receipt in this task') from None
        if (attempt['kind'] != 'build' or attempt['state'] != 'succeeded'
                or receipt_id not in attempt['result_refs'] or receipt_artifact['producer_attempt'] != attempt_id):
            raise ValueError('engine.build_attempt_id requires a successful build and its retained receipt')
        request = attempt['request']
        receipt = json.loads(self.store.artifact_bytes(task_id, receipt_id))
        image_id = receipt.get('image_id')
        if actor_node is not None:
            from .node_check import CheckError, accepted_groups
            from .parallel import ancestors
            from .taskgraph import dispatch_precondition, plan_get

            dispatch_precondition(self.store, task_id, actor_node)
            nodes = plan_get(self.store, task_id)['nodes']
            node = next(item for item in nodes if item['node_id'] == actor_node)
            if node['kind'] != 'deliver' or request.get('node_id') not in ancestors(nodes, actor_node):
                raise ScopeDenied('The engine build must belong to a completed predecessor of the active delivery node')
            producer = next(item for item in nodes if item['node_id'] == request['node_id'])

            def matches(check):
                found = check.get('found') or {}
                return (found.get('build_attempt_id') == attempt_id and found.get('image_id') == image_id
                        and receipt_id in found.get('artifacts', ()) and receipt_id in check.get('source_artifacts', ()))

            try:
                groups = accepted_groups(self.store, task_id, producer, kind='image')
                accepted = any(all(matches(check) for check in checks) for _, checks in groups)
            except CheckError as exc:
                raise ScopeDenied(f'The build predecessor has no current accepted image output: {exc}') from exc
            if not accepted:
                raise ScopeDenied('The engine must match the build attempt, image ID and receipt of an accepted image output')
        oci = receipt.get('oci') or {}
        if not oci.get('layout'):
            raise ValueError('The successful build receipt does not name a retained OCI layout')
        profile = request.get('target')
        executable = oci.get('executable_path')
        if not executable and profile in {'spark-gb10', 'x86-64-cpu'} and request.get('build_target') == 'llama-server':
            executable = '/opt/llamacpp/llama-server'
        if (receipt.get('request_fingerprint') != attempt['fingerprint'] or receipt.get('target') != profile
                or profile not in PROFILES or not DIGEST.fullmatch(image_id or '')
                or not DIGEST.fullmatch(oci.get('manifest_digest') or '')
                or not executable or not DIGEST.fullmatch('sha256:' + (receipt.get('executable_sha256') or ''))):
            raise ValueError('The successful build has no complete retained OCI image and executable identity')
        engine = dict(oci_layout=oci['layout'], platform=oci.get('platform') or 'linux/' + PROFILES[profile]['architecture'],
                      profile=profile, executable=dict(path=executable, sha256=receipt['executable_sha256']))
        return engine, dict(oci, image_id=image_id)

    def release(self, task_id, source_artifact=None, pack_manifest=None, pack_files=(), pack_root=None,
                engine=None, launch=None, workload=(), regenerate=None, contract_id=None, shard_parts=True, *,
                scope_root=None, actor_node=None):
        """Seal a ``factory.release/1`` from factory results; return its digest and size.

        ``source_artifact`` is a stored source bundle (``source_bundle``). The pack comes from a
        ``factory.pack-manifest/1`` file or from ``pack_files`` in order. ``engine`` can name
        only ``build_attempt_id`` to seal the retained OCI image of that succeeded build. It
        can also describe an ``oci_layout`` (its blobs travel) or the image digests
        (``manifest_digest``/``config_digest``) of an image the lab pulls or builds, plus
        ``platform``, ``profile``, ``executable`` {path, sha256} and ``repository``.
        ``launch`` maps arms to {argv, env, mounts, limits}. Local paths stay in the factory:
        the release names content only, and the paths are kept in a private source map.
        ``shard_parts`` (default on) seals every GGUF shard with its header and data parts (pack_parts.py), so
        a later release whose shards differ only in metadata moves only the header parts, and a dropped transfer
        resumes per part. It reads each shard once more while sealing; ``False`` skips that.
        """
        from . import release as rel
        from .run_record import MEDIA_TYPE, retain_contract, run_record
        task = self.store.get_task(task_id)
        contract, digest = self._contract(task, contract_id)
        sections, sources = {}, {}

        def remember(found, payload_root=None):
            for sha, source in found.items():
                entry = dict(source) if isinstance(source, dict) else {'path': str(source)}
                path = Path(entry['path'])
                root = payload_root if payload_root is not None and path.is_relative_to(payload_root) else scope_root
                if root is not None:
                    entry['root'] = str(root)
                sources[sha] = entry

        if source_artifact:
            record = self.store.read_artifact(task_id, source_artifact)
            path = self.store.home / record['location']
            sections['source'] = rel.source_section(path)
            sources[record['sha256']] = dict(artifact_id=source_artifact)
        if pack_manifest or pack_files:
            pack_directory = pack_root or (Path(pack_manifest).expanduser().parent if pack_manifest else None)
            pack_scope = rel.payload_path(pack_directory, scope_root, directory=True) if pack_directory is not None else None
            sections['pack'], found = rel.pack_section(pack_files, pack_manifest, pack_root, parts=shard_parts,
                                                       scope_root=scope_root)
            remember(found, pack_scope)
        if engine:
            from .targets import PROFILES

            build_attempt_id = engine.get('build_attempt_id')
            engine_scope = scope_root
            retained = None
            if 'build_attempt_id' in engine:
                if set(engine) != {'build_attempt_id'}:
                    raise ValueError('engine.build_attempt_id supplies the complete engine identity')
                engine, retained = self._retained_engine(task_id, build_attempt_id, actor_node)
            profile = engine.get('profile') or contract_view(contract)['target']
            requires = None
            if isinstance(profile, str) and 'cuda' in PROFILES.get(profile, {}):
                requires = dict(profile=profile, cuda=PROFILES[profile]['cuda'], sm=PROFILES[profile]['sm'])
            layout = engine.get('oci_layout')
            try:
                if retained is not None:
                    engine_scope = rel.payload_path(self.store.home / 'builds', directory=True)
                layout = rel.payload_path(layout, engine_scope, directory=True) if layout else None
            except ValueError as exc:
                if retained is None:
                    raise
                raise ValueError(f'The retained OCI layout is unavailable for build {build_attempt_id}: {exc}') from exc
            sections['engine'], found = rel.engine_section(
                layout, engine.get('platform', 'linux/arm64'), requires, engine.get('executable'),
                engine.get('entrypoint'), engine.get('repository'), engine.get('manifest_digest'),
                engine.get('config_digest'), engine.get('index_digest'), scope_root=engine_scope)
            if retained is not None:
                sealed = sections['engine']
                for name in ('manifest', 'config'):
                    sha = sealed[name]['digest']
                    expected = retained.get(name + '_digest')
                    with rel.open_payload(found[sha[7:]]) as stream:
                        actual = 'sha256:' + hashlib.file_digest(stream, 'sha256').hexdigest()
                    if (expected is not None and sha != expected) or actual != sha:
                        raise ValueError(f'Retained OCI {name} differs from the successful build')
                if retained['image_id'] not in (sealed['config']['digest'], sealed['manifest']['digest']):
                    raise ValueError('The build receipt image ID differs from the retained OCI config and manifest')
                sealed['build_attempt_id'] = build_attempt_id
            remember(found, layout)
        if launch:
            sections['launch'] = rel.launch_section(launch)
        if workload:
            sections['workload'], found = rel.workload_section(workload, scope_root=scope_root)
            remember(found)
        if regenerate:
            sections['regenerate'] = dict(regenerate)
        sections['contract'] = dict(id=contract['contract_id'], sha256=digest)
        retain_contract(self.store, task, contract, digest)
        record = run_record(self.store, task_id)
        if record['task']['contract'] != sections['contract']:
            raise ValueError('The task contract changed while sealing the release')
        data = rel.canonical(record).encode()
        sha = rel.digest_of(record)
        artifact_id = self._record(task_id, 'run-record:' + sha, data, MEDIA_TYPE)
        sections['run_record'] = dict(name='run-record.json', role='run-record', media_type=MEDIA_TYPE,
                                      sha256=sha, size=len(data))
        sources[sha] = dict(artifact_id=artifact_id)
        document, release_digest = rel.make(**sections)
        self._record(task_id, 'release:' + release_digest, (canonical(document) + '\n').encode(), 'application/vnd.factory.release+json')
        # Where this factory keeps the bytes: never sent, only used by send.
        source_id = 'release-sources:' + release_digest
        source_data = (canonical(sources) + '\n').encode()
        try:
            self._record(task_id, source_id, source_data)
        except ArtifactConflict:
            previous = json.loads(self.store.artifact_bytes(task_id, source_id))
            compatible = {sha: {key: value for key, value in entry.items()
                                if key != 'root' or 'root' in previous.get(sha, {})}
                          for sha, entry in sources.items()}
            if previous != compatible:
                raise
            # Keep the immutable historical reference and retain the scope checked on this seal.
            self._record(task_id, 'release-sources-scoped:' + release_digest, source_data)
        listed = rel.blobs(document)
        return dict(release_digest=release_digest, blobs=len(listed), bytes=sum(b['size'] for b in listed),
                    launch_digest=(sections.get('launch') or {}).get('digest'), document=document)

    def _release(self, task_id, release_digest):
        try:
            document = json.loads(self.store.artifact_bytes(task_id, 'release:' + release_digest))
        except NotFound:
            raise ValueError('Unknown release; seal it with release first') from None
        return document

    def _push_release(self, task_id, request_id, package):
        """Upload the release blobs the lab manager lacks; return what moved."""
        from .blobstore import push
        release_digest = package['release']['digest']
        try:
            source_data = self.store.artifact_bytes(task_id, 'release-sources-scoped:' + release_digest)
        except NotFound:
            source_data = self.store.artifact_bytes(task_id, 'release-sources:' + release_digest)
        sources = json.loads(source_data)
        from .release import blobs
        document = package['release']['document']

        def source_path(where, size):
            if where.get('artifact_id'):
                record = self.store._get('artifacts', task_id, where['artifact_id'])
                path = self.store.home / record['location']
                root = self.store.home / 'artifacts'
            else:
                path = Path(where['path']).expanduser().absolute()
                root = Path(where['root']) if 'root' in where else None
            return _ReleaseSource(path, root, size, where)

        # A shard sealed with parts travels as its header and data parts when the lab lacks it whole: a change of
        # metadata alone then moves only the header part. The lab installs the shard once the parts hash to it.
        partable = {m['sha256']: m for m in (document.get('pack') or {}).get('members', []) if m.get('parts')}
        lacking = set()
        if partable:
            lacking = {row['sha256'] for row in self.mailbox.blobs_missing(
                request_id, [dict(sha256=m['sha256'], size=m['size']) for m in partable.values()])}
        items = []
        for row in blobs(document):
            if row['sha256'] in partable:
                if row['sha256'] not in lacking:
                    continue
                for part in partable[row['sha256']]['parts']:
                    where = sources.get(part['sha256'])
                    if where is None or 'offset' not in where:
                        raise ValueError(f'shard part {part["sha256"][:16]}: this factory does not hold its bytes')
                    items.append((dict(sha256=part['sha256'], size=part['size'],
                                       name=f'{row.get("name")}.{part["role"]}'),
                                  source_path(where, part['size'])))
                continue
            where = sources.get(row['sha256'])
            if where is None:
                raise ValueError(f'release blob {row["sha256"][:16]}: this factory does not hold its bytes')
            items.append((row, source_path(where, row['size'])))
        import time as _time
        started = _time.monotonic()
        moved = push(self.mailbox, request_id, items)
        if lacking:
            # The lab installs a shard once its parts hash to it, off its request threads: poll until every shard
            # is in, allowing time to read and write each one (ASSEMBLY_BYTES_S) and a floor for small packs.
            wanted = [dict(sha256=s, size=partable[s]['size']) for s in lacking]
            deadline = _time.monotonic() + ASSEMBLY_FLOOR_S + sum(w['size'] for w in wanted) / ASSEMBLY_BYTES_S
            pause = 0.2
            while True:
                still = self.mailbox.blobs_missing(request_id, wanted)
                if not still or _time.monotonic() >= deadline:
                    break
                _time.sleep(pause)
                pause = min(pause * 2, 10)
            if still:
                raise ValueError('the lab manager did not install shards from their parts in time: '
                                 + ', '.join(partable[r['sha256']]['name'] for r in still))
            moved['assembled'] = len(lacking)
        moved['seconds'] = round(_time.monotonic() - started, 3)
        return moved

    def compose(self, task_id, lab_task, contract_id=None, node_id=None, release=None, *,
                compiled_engine=None, actor_node=None):
        lab_task = parse_lab_task(lab_task)
        if compiled_engine is not None:
            if not isinstance(compiled_engine, dict) or set(compiled_engine) != {'build_attempt_id'}:
                raise ValueError('compiled_engine must supply exactly one build_attempt_id')
            return lab_compiled_delivery.compose(
                self, task_id, lab_task, node_id, compiled_engine['build_attempt_id'], contract_id, release, actor_node)
        task = self.store.get_task(task_id)
        contract, digest = self._contract(task, contract_id or (lab_task.get('contract') or {}).get('id'))
        if 'arm' in lab_task:
            attempts = lab_compiled_delivery.predecessor_attempts(self.store, task_id, node_id)
            if len(attempts) != 1:
                raise ValueError('Select exactly one compiled Builder attempt for this v2 Lab task')
            return lab_compiled_delivery.compose(
                self, task_id, lab_task, node_id, attempts[0], contract_id, release, actor_node)
        found = task_problems(lab_task, contract, digest)
        if found:
            raise ValueError('Invalid lab task: ' + '; '.join(found[:20]))
        compiled_subjects = {name: attempt for name, subject in lab_task['subjects'].items()
                             if (attempt := lab_compiled_delivery.subject_attempt(self.store, task_id, subject))}
        if compiled_subjects:
            attempt, compiled_task = lab_compiled_delivery.from_subjects(
                self, task_id, lab_task, compiled_subjects, contract)
            return lab_compiled_delivery.compose(
                self, task_id, compiled_task, node_id, attempt, contract['contract_id'], release, actor_node)
        lab_task = json.loads(canonical(lab_task))
        from .node_contract import from_contract
        if (from_contract(contract) or {}).get('staged_release'):
            self._verify_factory_stage(task_id, node_id, lab_task, contract=contract)
        from .extensions import task_hooks
        for hook, config in task_hooks('lab_compose', task):
            hook(self.store, task, config, node_id, lab_task)
        lab_task['contract'] = dict(id=contract['contract_id'], sha256=digest)
        subjects = {name: dict(subject, verification=self._verify_subject(task_id, name, subject))
                    for name, subject in lab_task['subjects'].items()}
        document = self._release(task_id, release) if release else None
        if decode_screen_enabled(contract):
            from .lab_control import decode_screen
            decode_screen.validate_release(lab_task, contract, document)
        if document:
            pinned = (document.get('contract') or {}).get('sha256')
            if pinned and pinned != digest:
                raise ValueError('The release was sealed under another contract digest than the lab task')
            if source_build := (document.get('engine') or {}).get('build_attempt_id'):
                stock = paired_stock_arm(contract, lab_task, subjects)
                for arm_id, arm in lab_task['arms'].items():
                    if arm_id == stock:
                        continue
                    subject = subjects[arm['subject']]
                    if subject['kind'] != 'container_image' or subject.get('build_attempt_id') != source_build:
                        raise ValueError('The lab arm must cite the successful build that produced the sealed engine')
        with tempfile.TemporaryDirectory(dir=self.store.home) as scratch:
            for name, subject in subjects.items():
                if subject.get('transfer') == 'attach':
                    subject['payload'] = self._payload(task_id, name, subject, scratch)
        package = dict(schema=PACKAGE, origin=dict(task_id=task_id, **({'node_id': node_id} if node_id else {})),
                       lab_task=lab_task, subjects=subjects,
                       contract=dict(id=contract['contract_id'], sha256=digest,
                                     format=contract_view(contract)['format'], document=dict(contract)))
        if document:
            package['release'] = dict(digest=release, document=document, fetch=dict(blobs='lab-manager'))
            from .lab_observed_report import seal_evidence_mode
            seal_evidence_mode(package)
        from .muse_q2_pack import REPORT_SECTION, accepted_pack, require_release
        if expected := accepted_pack(self.store, task, contract, node_id):
            package['compiled_q2_pack'] = require_release(expected, (package.get('release') or {}).get('document'),
                                                          lab_task, contract)
            sections = lab_task.setdefault('deliverables', {}).setdefault('sections', [])
            if REPORT_SECTION not in sections:
                sections.append(REPORT_SECTION)
        # Ordinary deliveries need a Factory run binding to distinguish identical
        # submissions. Explicit Spark plans already bind a target and attempt
        # through the operator grant, and native workers allowlist their extensions.
        run_id = None
        if 'spark.agent-v1' not in lab_task.get('extensions', {}):
            run_id = self._factory_run_id(task_id)
            lab_task.setdefault('extensions', {})[DELIVERY_ORIGIN] = {'run_id': run_id}
        package['package_id'] = 'labpkg-' + hashlib.sha256(canonical(package).encode()).hexdigest()[:32]
        artifact = self._record(task_id, 'lab-package:' + package['package_id'], (canonical(package) + '\n').encode())
        return dict(package_id=package['package_id'], artifact_id=artifact, contract=package['contract']['id'],
                    contract_sha256=digest, tests=[t['id'] for t in lab_task['tests']],
                    **({'run_id': run_id} if run_id is not None else {}),
                    **({'release_digest': release} if release else {}),
                    subjects={name: s['verification'] for name, s in subjects.items()},
                    payloads={name: {k: s['payload'][k] for k in ('name', 'sha256', 'size', 'format')}
                              for name, s in subjects.items() if 'payload' in s})

    def _verify_factory_stage(self, task_id, node_id, lab_task, contract=None):
        from .node_check import accepted_stage
        from .taskgraph import plan_get
        node = next((item for item in plan_get(self.store, task_id)['nodes'] if item['node_id'] == node_id), None)
        if not node or node['kind'] != 'deliver':
            raise ValueError('Staged lab composition requires the contracted delivery node')
        subjects = lab_task['subjects']
        roles = contract_view(contract)['roles'] if contract else {}
        candidate_arms = [arm_id for arm_id in lab_task['arms'] if roles.get(arm_id) in {'candidate', 'combined'}]
        if not candidate_arms:
            candidate_arms = list(lab_task['arms'])
        candidate_subjects = [subjects[lab_task['arms'][arm_id]['subject']] for arm_id in candidate_arms]
        all_arm_subjects = [subjects[arm['subject']] for arm in lab_task['arms'].values()]
        if (candidate_subjects
                and all(subj.get('kind') == 'source' for subj in candidate_subjects)
                and not any(subj.get('kind') == 'container_image' for subj in all_arm_subjects)):
            from .lab_build import COMMIT, MEDIA_TYPE, read_bundle
            for arm_id, arm in lab_task['arms'].items():
                subj_name = arm['subject']
                subj = subjects[subj_name]
                if subj.get('kind') != 'source':
                    continue
                identity = subj.get('identity') or {}
                base_commit = identity.get('base_commit')
                head_tree = identity.get('head_tree')
                artifact_id = identity.get('artifact_id')
                if not COMMIT.fullmatch(str(base_commit or '')) or not COMMIT.fullmatch(str(head_tree or '')):
                    raise ValueError(f'subjects/{subj_name}/identity: source delivery requires 40-hex base_commit and head_tree')
                if not isinstance(artifact_id, str) or not artifact_id:
                    raise ValueError(f'subjects/{subj_name}/identity/artifact_id: source delivery requires a stored bundle artifact')
                try:
                    record = self.store._get('artifacts', task_id, artifact_id)
                except NotFound:
                    raise ValueError(f'subjects/{subj_name}/identity/artifact_id: no such stored artifact in this task') from None
                if record.get('media_type') == MEDIA_TYPE:
                    bundle = read_bundle(self.store.home / record['location'])
                    if (bundle['source']['base_commit'] != base_commit
                            or bundle['source']['head_tree'] != head_tree):
                        raise ValueError(f'subjects/{subj_name}: stored source bundle differs from declared base_commit or head_tree')
            return
        _, check = accepted_stage(self.store, task_id, node, 'factory_stage')
        sealed = (check.get('verifier') or {}).get('sealed_artifact')
        evidence = subjects.get('factory_stage') or {}
        if (not sealed or evidence.get('kind') != 'artifact' or evidence.get('transfer') != 'attach'
                or evidence.get('identity', {}).get('artifact_id') != sealed):
            raise ValueError('Staged delivery must attach the accepted factory-stage verifier artifact as factory_stage')
        stage = json.loads(self.store.artifact_bytes(task_id, sealed))
        for arm in lab_task['arms'].values():
            image = subjects[arm['subject']]
            if (image['kind'] != 'container_image' or not image.get('build_attempt_id')
                    or image['identity'].get('id') != stage.get('image_id')):
                raise ValueError('The staged lab arms must use the checked container image and name its build attempt')

    def _delivery_dispatch(self, task_id, node_id, engine, *, actor_node=None):
        from .final_binding import frozen_binding, require_binding_current

        caller = actor_node if actor_node is not None else os.environ.get('FACTORY_NODE_ID')
        if not node_id or node_id != caller:
            if engine:
                raise ScopeDenied('Only the delivery node that composed the package can publish it')
            raise ValueError('Only the delivery node that composed the package can await its report')
        binding = frozen_binding(self.store, task_id, node_id)
        if binding is None:
            raise ValueError('Publishing a retained engine requires a frozen delivery dispatch' if engine
                             else 'Waiting for a report requires a frozen delivery dispatch')
        require_binding_current(self.store, task_id, node_id, binding)
        if engine:
            current, retained = self._retained_engine(task_id, engine['build_attempt_id'], node_id)
            manifest, config = engine['manifest']['digest'], engine['config']['digest']
            if (manifest != retained['manifest_digest'] or retained.get('config_digest') not in (None, config)
                    or retained['image_id'] not in (manifest, config) or current['executable'] != engine['executable']):
                raise ScopeDenied('The sealed engine differs from the build accepted for delivery')
        return dict(node_id=node_id, dispatch=binding['digest'], final_digest=binding['final_digest'])

    def send(self, task_id, package_id, idem_key, *, wait_for_report=False, actor_node=None):
        poll_deadline = time.monotonic() + 45  # The capsule API subprocess has a 49-second deadline.
        if not isinstance(idem_key, str) or not idem_key:
            raise ValueError('idem_key is required')
        if not isinstance(wait_for_report, bool):
            raise ValueError('wait_for_report must be a boolean')
        try:
            package = json.loads(self.store.artifact_bytes(task_id, 'lab-package:' + package_id))
        except NotFound:
            raise ValueError('Unknown lab package; compose it first') from None
        compiled = package.get('schema') == lab_compiled_delivery.PACKAGE
        if not compiled and any(
                lab_compiled_delivery.subject_attempt(self.store, task_id, subject)
                or (subject.get('payload') or {}).get('media_type') == lab_compiled_delivery.ARCHIVE_MEDIA
                for subject in package.get('subjects', {}).values()):
            raise ValueError('A compiled engine requires factory.lab-package/2; compose this legacy package again')
        if compiled and wait_for_report:
            raise ValueError('Compiled-engine intake only supports custody acknowledgement on this receiver')
        wait_s = 0
        if wait_for_report:
            wait_s = float(os.environ.get('FACTORY_LAB_REPORT_WAIT_S', '5'))
            if not math.isfinite(wait_s) or wait_s < 0:
                raise ValueError('FACTORY_LAB_REPORT_WAIT_S must be a finite nonnegative duration')
        request_id = request_id_for(task_id, package_id, idem_key, run_id=package_run_id(package))
        legacy_id = legacy_request_id_for(task_id, package_id, idem_key)
        if not compiled and legacy_id != request_id:
            try:
                legacy_receipt = self.store._get('observations', task_id, f'{legacy_id}:request')
            except NotFound:
                legacy_receipt = None
            if legacy_receipt is not None and legacy_receipt['kind'] == 'lab_request':
                retained = legacy_receipt.get('values') or {}
            else:
                try:
                    retained = json.loads(self.store.artifact_bytes(task_id, legacy_id + ':send-intent'))
                except NotFound:
                    retained = {}
            if (retained.get('request_id') == legacy_id and retained.get('package_id') == package_id
                    and retained.get('idem_key') == idem_key):
                request_id = legacy_id
        # The remote message log and Factory store cannot commit in one transaction.
        # Serialize callers sharing this Factory home; the durable intent also survives a crash.
        lock_dir = self.store.home / 'lab-send-locks'
        lock_dir.mkdir(exist_ok=True)
        with (lock_dir / request_id).open('a+b') as lock:
            if os.name == 'nt':
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            if compiled:
                caller = actor_node if actor_node is not None else os.environ.get('FACTORY_NODE_ID')
                return lab_compiled_delivery.send(self, task_id, request_id, package, idem_key, caller)
            status = self._publish(task_id, request_id, package, idem_key, wait_for_report, actor_node=actor_node)
        if wait_for_report:
            self._wait_for_report(task_id, package, status, min(wait_s, max(0, poll_deadline - time.monotonic())))
        return status

    def _publication_binding(self, task_id, request_id, package, wait_for_report, retained, existing, *, actor_node=None):
        node_id = package['origin'].get('node_id')
        task = self.store.get_task(task_id)
        graph_node = None
        if node_id:
            from .taskgraph import plan_get
            graph_node = next((n for n in plan_get(self.store, task_id)['nodes'] if n['node_id'] == node_id), None)
        custody = (graph_node and custody_delivery(task, graph_node)
                   and not wait_for_report and self.route == 'mailbox' and direct_source_package(package))
        caller = actor_node if actor_node is not None else os.environ.get('FACTORY_NODE_ID')
        if retained or custody:
            if node_id and node_id != caller:
                raise ScopeDenied('Only the delivery node that composed the package can publish it')
            try:
                authorization = json.loads(self.store.artifact_bytes(task_id, 'lab-publication:' + request_id))
            except NotFound:
                authorization = None
            if (existing or authorization) and request_published(self.mailbox.thread(request_id)):
                # A completed transfer may outlive the original dispatch. Reconcile the posted
                # bytes with the sealed package and durable authorization without issuing a new POST.
                if existing is None:
                    delivery = authorization['delivery']
                else:
                    delivery = existing.get('delivery', {})
                if wait_for_report and not delivery:
                    raise ValueError('Request key already belongs to another delivery dispatch or wait policy')
                return None, delivery  # Recovery can only read the already published request.

        contract, current_digest = self._contract(task, package['contract']['id'])
        if package['contract']['sha256'] != current_digest:
            raise ValueError('The lab package was sealed under a stale contract. Compose it again.')
        from .muse_q2_pack import accepted_pack, check_package
        if expected := accepted_pack(self.store, task, contract, node_id):
            from .taskgraph import dispatch_precondition
            dispatch_precondition(self.store, task_id, node_id)
            check_package(expected, package, contract)
        report_required = wait_for_report or requires_lab_report(graph_node or {})
        dispatch = self._delivery_dispatch(task_id, node_id, retained, actor_node=actor_node) if retained or report_required or custody else {}
        if custody:
            return dispatch, dict(dispatch, custody=True)
        return dispatch, dispatch if report_required else {}

    def _publish(self, task_id, request_id, package, idem_key, wait_for_report, *, actor_node=None):
        package_id = package['package_id']
        package_sha256 = hashlib.sha256(canonical(package).encode()).hexdigest()
        release_digest = (package.get('release') or {}).get('digest')
        try:
            existing = self.store.read(task_id, request_id + ':request')['values']
        except NotFound:
            existing = None
        if existing is not None and (
                existing.get('package_id') != package_id
                or (existing.get('package_sha256') is not None and existing.get('package_sha256') != package_sha256)
                or existing.get('release_digest') != release_digest):
            raise ValueError('idem_key already bound to a different lab package')
        intent_id = request_id + ':send-intent'
        try:
            previous_intent = json.loads(self.store.artifact_bytes(task_id, intent_id))
        except NotFound:
            previous_intent = None
        if previous_intent is not None and (
                previous_intent.get('package_id') != package_id
                or (previous_intent.get('package_sha256') is not None
                    and previous_intent.get('package_sha256') != package_sha256)
                or previous_intent.get('release_digest', release_digest) != release_digest):
            raise ValueError('idem_key already bound to a different lab package')
        run_id = package_run_id(package)
        is_legacy = request_id == legacy_request_id_for(task_id, package_id, idem_key)
        if (existing is not None and existing.get('run_id') != run_id
                and not (is_legacy and existing.get('run_id') is None)):
            raise ScopeDenied('Lab package belongs to another Factory run than its send receipt')
        if existing is None and run_id is not None and run_id != self._factory_run_id(task_id):
            raise ScopeDenied('Lab package was sealed by another Factory run')
        engine = ((package.get('release') or {}).get('document') or {}).get('engine') or {}
        retained = engine if engine.get('build_attempt_id') else None
        dispatch, delivery = self._publication_binding(task_id, request_id, package, wait_for_report, retained, existing, actor_node=actor_node)
        if existing is not None and existing.get('delivery', {}) != delivery:
            raise ValueError('Request key already belongs to another delivery dispatch or wait policy')
        may_publish = existing is None and dispatch is not None
        if may_publish:
            if retained or delivery.get('custody'):
                try:
                    self.store.read_artifact(task_id, 'lab-publication:' + request_id)
                except NotFound:
                    pass
                else:
                    # Older authorization records have no destination. They may already have
                    # produced a POST on another server. Recover them only from a posted thread.
                    try:
                        self.store.read_artifact(task_id, intent_id)
                    except NotFound:
                        raise MailboxError('Original mailbox required to reconcile retained publication') from None
            # A route can change between calls. Only the original destination may
            # resume an uncertain POST; other views may confirm an existing publication.
            mailbox_id = hashlib.sha256(str(self.mailbox.root).encode()).hexdigest()
            intent = dict(request_id=request_id, package_id=package_id, idem_key=idem_key,
                          package_sha256=package_sha256, release_digest=release_digest,
                          delivery=delivery, mailbox_sha256=mailbox_id)
            try:
                self._record(task_id, intent_id, canonical(intent).encode())
            except ArtifactConflict:
                previous = json.loads(self.store.artifact_bytes(task_id, intent_id))
                # Normalize legacy send-intents (which may omit default empty delivery
                # or mailbox_sha256, or carry a matching run_id) so an upgrade after
                # committed remote publication reconciles cleanly without duplicating.
                if (previous.get('package_id') != package_id
                        or previous.get('package_sha256') not in (None, package_sha256)
                        or previous.get('release_digest', release_digest) != release_digest):
                    raise ValueError('idem_key already bound to a different lab package') from None
                normalized_prev = dict(
                    request_id=previous.get('request_id'),
                    package_id=previous.get('package_id'),
                    idem_key=previous.get('idem_key'),
                    package_sha256=package_sha256,
                    release_digest=release_digest,
                    delivery=previous.get('delivery', {}),
                    mailbox_sha256=mailbox_id,
                )
                if normalized_prev != intent or previous.get('run_id') not in (None, run_id):
                    raise ValueError('Request key already belongs to another delivery dispatch or wait policy') from None
                may_publish = False
        if may_publish:
            self.mailbox.open_request(request_id, package)
            thread = self.mailbox.thread(request_id)
        else:
            try:
                remote_package = self.mailbox.package(request_id)
                thread = self.mailbox.thread(request_id)
            except (MailboxError, OSError) as exc:
                known = 'Manager already recorded publication' if existing is not None else 'original mailbox required'
                raise MailboxError(f'{request_id}: {known}; could not reconcile publication: {exc}') from exc
            if canonical(remote_package) != canonical(package):
                raise ScopeDenied('The mailbox copy of the lab package differs from the sealed package')
        lab_task = package['lab_task']
        body = dict(package_id=package_id, lab_task_id=lab_task['lab_task_id'], purpose=lab_task['purpose'],
                    lab_profile=lab_task.get('constraints', {}).get('lab_profile') or contract_view(package['contract']['document'])['target'])
        if package.get('release'):
            body['release_digest'] = package['release']['digest']
        payloads = [s['payload'] for s in package['subjects'].values() if s.get('payload')]
        files = [{k: p[k] for k in ('name', 'sha256', 'size', 'media_type')} for p in payloads]
        transfer = None
        if not request_published(thread):
            if not may_publish:
                raise MailboxError(f'{request_id}: cannot reconcile publication in this mailbox; use the original mailbox')
            if package.get('release'):
                transfer = self._push_release(task_id, request_id, package)
            for payload, expected in zip(payloads, files):
                attached = self.mailbox.attach(request_id, self._payload_path(task_id, payload),
                                               payload['name'], payload['media_type'], sha256=payload['sha256'])
                if attached != expected:
                    raise ValueError(f'Payload {payload["name"]} changed after the package was sealed')
            if dispatch:
                if self._delivery_dispatch(task_id, package['origin']['node_id'], retained, actor_node=actor_node) != dispatch:
                    raise ScopeDenied('The delivery dispatch changed during transfer')
                if retained or delivery.get('custody'):
                    authorization = dict(dispatch=dispatch, delivery=delivery)
                    self._record(task_id, 'lab-publication:' + request_id, canonical(authorization).encode())
            try:
                message = self.mailbox.post(request_id, 'factory', 'request', body, files)
            except (MailboxError, OSError):
                # A dropped reply can follow a committed POST. Never repeat it blindly.
                thread = self.mailbox.thread(request_id)
                if not request_published(thread):
                    raise
            else:
                thread = fold(request_id, [*thread['messages'], message], thread['invalid'])
        published = [m for m in thread['messages'] if m['type'] == 'request' and m['sender'] == 'factory']
        if len(published) != 1 or published[0]['body'] != body or published[0]['files'] != files:
            raise MailboxError(f'{request_id}: published request differs from the sealed handoff')
        values = dict(request_id=request_id, package_id=package_id, idem_key=idem_key,
                      package_sha256=package_sha256, release_digest=release_digest,
                      lab_task_id=lab_task['lab_task_id'], contract=package['contract']['id'])
        if run_id is not None:
            values['run_id'] = run_id
        if delivery:
            values['delivery'] = delivery
        if existing is not None:
            transfer = existing.get('transfer')
        if transfer is not None:
            values['transfer'] = transfer
        self._observation(task_id, request_id + ':request', dict(
            kind='lab_request', values=values,
            source_artifacts=['lab-package:' + package_id],
            limitations='A request records what was asked of a lab, not that it was done.'))
        if self.route == 'queue':
            route = self._advance(request_id, package)
            thread = self.mailbox.thread(request_id)
        else:
            route = self.route
        status = self._thread_status(thread, route)
        if transfer is not None:
            status['transfer'] = transfer
        return status

    def status(self, task_id, request_id):
        if compiled := lab_compiled_delivery.custody_status(self.store, task_id, request_id):
            return compiled
        package = self._package_for(task_id, request_id)
        route = self._advance(request_id, package)
        return self._thread_status(self.mailbox.thread(request_id), route)

    def _thread_status(self, thread, route):
        published = request_published(thread)
        accepted = next((m for m in thread['messages'] if m['type'] == 'accepted'), None)
        return dict(request_id=thread['request_id'], state=thread['state'] if published else 'staged',
                    published=published, route=route or self.route,
                    lab=(accepted or {}).get('body', {}).get('lab'),
                    messages=[dict(id=m['id'], type=m['type'], at=m['at'],
                                   note=str(m['body'].get('note') or m['body'].get('reason') or m['body'].get('text') or '')[:300],
                                   **({'problems': m['body']['problems']} if m['type'] in {'failed', 'rejected'} and
                                      'problems' in m['body'] else {}))
                              for m in thread['messages']],
                    open_questions=thread['open_questions'], invalid=thread['invalid'], ignored=thread['ignored'])

    def _wait_for_report(self, task_id, package, status, timeout_s):
        """Bound the time spent polling for a report after durable publication.

        Collection of an observed report uses the usual verified artifact transfer path.
        """
        from .lab_http import RemoteMailbox

        deadline = time.monotonic() + timeout_s
        request_id = status['request_id']
        mailbox = self.mailbox
        if isinstance(mailbox, RemoteMailbox):
            # Default HTTP retry/backoff and socket timeouts may exceed the entire poll budget.
            mailbox = copy.copy(mailbox)
            mailbox.retries = 1
        error = None
        while status['state'] not in TERMINAL:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if isinstance(mailbox, RemoteMailbox):
                mailbox.timeout_s = min(self.mailbox.timeout_s, remaining)
            try:
                route = self._advance(request_id, package)
                status.update(self._thread_status(mailbox.thread(request_id), route))
                error = None
            except (MailboxError, OSError) as exc:
                error = str(exc)
            if status['state'] not in TERMINAL:
                time.sleep(max(0, min(0.25, deadline - time.monotonic())))
        state = status['state']
        detail = dict(timed_out=state not in TERMINAL)
        if state == 'reported':
            try:
                collected = self.report(task_id, request_id)
            except (MailboxError, OSError) as exc:
                detail['reason'] = f'Report published; Manager collection failed: {exc}'
            else:
                detail.update({k: collected[k] for k in ('evidence_id', 'valid', 'problems') if k in collected})
                detail['reason'] = ('Manager validated the received report' if collected.get('valid')
                                    else 'Manager could not validate the received report')
        elif state in TERMINAL:
            detail['reason'] = next((m['note'] for m in status['messages'] if m['type'] == state and m['note']), state)
        else:
            detail['reason'] = {
                'requested': 'Request published; no Lab acknowledgment observed',
                'accepted': 'Lab accepted the request; no report observed',
                'running': 'Lab reported progress; no report observed',
                'cancel_requested': 'Cancellation requested; no terminal response observed',
                'staged': 'Package staged; request publication unconfirmed',
            }[state]
        if error:
            detail['poll_error'] = error
        status['report_wait'] = detail

    def cancel(self, task_id, request_id, reason=None):
        self._package_for(task_id, request_id)
        self.mailbox.post(request_id, 'factory', 'cancel', dict(reason=reason or 'cancelled by the factory'))
        return self.status(task_id, request_id)

    def ask(self, task_id, request_id, question, wants=None):
        package = self._package_for(task_id, request_id)
        if package['lab_task'].get('questions', {}).get('allowed') is False:
            raise ValueError('This lab task does not allow questions')
        if not isinstance(question, str) or not question.strip():
            raise ValueError('question must be text')
        if wants is not None and (not isinstance(wants, dict) or set(wants) - {'files', 'metrics', 'tests'}
                                  or any(not isinstance(v, list) or not all(isinstance(i, str) for i in v) for v in wants.values())):
            raise ValueError('wants may list files, metrics and tests by name')
        message = self.mailbox.post(request_id, 'factory', 'question', dict(text=question.strip(), **({'wants': wants} if wants else {})))
        return dict(request_id=request_id, question=message['id'])

    def _ingest_files(self, task_id, request_id, files):
        stored = []
        for reference in files:
            path = self.mailbox.file_path(request_id, reference)
            artifact = f'{request_id}:file:{reference["sha256"][:16]}:{reference["name"]}'
            committed = self.store.put_artifact(
                task_id, artifact, path, reference.get('media_type') or 'application/octet-stream', None)
            if (committed['sha256'], committed['size']) != (reference['sha256'], reference['size']):
                raise MailboxError(f'files/{reference["name"]}: stored bytes differ from the report attachment')
            stored.append(dict(reference, artifact_id=artifact))
        return stored

    def reply(self, task_id, request_id, question):
        self._package_for(task_id, request_id)
        thread = self.mailbox.thread(request_id)
        if question not in {m['id'] for m in thread['messages'] if m['type'] == 'question'}:
            raise ValueError('Unknown question id for this request')
        answer_id = thread['answered'].get(question)
        if answer_id is None:
            return dict(request_id=request_id, question=question, state='pending')
        answer = next(m for m in thread['messages'] if m['id'] == answer_id)
        files = self._ingest_files(task_id, request_id, answer['files'])
        record = self._record(task_id, f'{request_id}:answer:{question}.json',(canonical(answer) + '\n').encode())
        observation = self._observation(task_id, f'{request_id}:answer:{question}', dict(
            kind='lab_answer', values=dict(request_id=request_id, question=question, answer=answer['body'], files=files),
            source_artifacts=[record, *(f['artifact_id'] for f in files)],
            limitations='An answer is the lab agent\'s statement; it is checked only for file digests.'))
        return dict(request_id=request_id, question=question, state='answered', answer=answer['body'],
                    files=files, evidence_id=observation['obs_id'])

    def report(self, task_id, request_id, *, expected_node_id=None):
        thread = self.mailbox.thread(request_id)
        if thread.get('request_id') != request_id:
            raise MailboxError('Mailbox returned a thread for another request')
        published = request_published(thread)
        package = self._package_for(task_id, request_id, delivered=published)
        if expected_node_id is not None:
            origin_node_id = package.get('origin', {}).get('node_id')
            delivery_node_id = None
            try:
                sent_obs = self.store.read(task_id, request_id + ':request')['values']
                delivery_node_id = (sent_obs.get('delivery') or {}).get('node_id')
            except NotFound:
                pass
            actual_node_id = delivery_node_id or origin_node_id
            if actual_node_id != expected_node_id or (origin_node_id is not None and origin_node_id != expected_node_id):
                raise ScopeDenied(f'Lab request belongs to delivery node {actual_node_id!r}, not {expected_node_id!r}')
        if published and self.route == 'queue' and thread['state'] not in TERMINAL:
            self._advance(request_id, package)
            thread = self.mailbox.thread(request_id)
        state = thread['state'] if published else 'staged'
        ignored = {row['id'] for row in thread['ignored']}
        if state != 'reported':
            result = dict(request_id=request_id, state=state, published=published, report=None)
            notes = dict(staged='Package staged; request publication unconfirmed',
                         requested='Request published; no Lab acknowledgment observed',
                         accepted='Lab accepted the request; no report observed',
                         running='Lab reported progress; no report observed',
                         cancel_requested='Cancellation requested; no terminal response observed')
            if state in notes:
                return dict(result, note=notes[state])
            terminal = next(m for m in thread['messages'] if m['type'] == state and m['id'] not in ignored)
            body = terminal['body']
            return dict(result, note=body.get('reason') or body.get('note') or state,
                        message_id=terminal['id'], problems=body.get('problems', []))
        message = delivery_report_message(request_id, package, thread)
        body = message['body']
        found = return_problems(body, package, request_id, message['files'])
        files = []
        if not found:
            try:
                files = self._ingest_files(task_id, request_id, message['files'])
            except MailboxError as exc:
                # A remote service outage cannot establish a permanent invalid receipt.
                from .lab_http import RemoteError
                if isinstance(exc, RemoteError):
                    raise
                found.append(str(exc))
        if not found:
            from .lab_observed_report import validate_observed_report
            by_name = {ref['name']: ref for ref in files}

            def read_file(name, limit):
                ref = by_name[name]
                stored = self.store.read_artifact(task_id, ref['artifact_id'])
                return read_report_file(self.store.home / stored['location'], ref, limit)

            found.extend(validate_observed_report(body, package, read_file))
            if ('factory.engine-experiment' in package['contract']['document'].get('extensions', {})
                    and body['outcome'] == 'completed'):
                from .managed_engine_experiment import checked_response

                try:
                    checked_response(body, package, read_file)
                except (ValueError, TypeError, KeyError, OverflowError) as exc:
                    found.append(f'Managed engine evidence: {str(exc)[:300]}')
        record = self._record(task_id, f'{request_id}:report.json',(canonical(message) + '\n').encode())
        valid = not found
        admission = body.get('admission') if valid else None
        values = dict(request_id=request_id, package_id=package['package_id'], valid=valid, problems=found,
                      lab_task_id=package['lab_task']['lab_task_id'], contract=package['contract']['id'],
                      node_id=package['origin'].get('node_id'),
                      contract_sha256=package['contract']['sha256'],
                      release_digest=(package.get('release') or {}).get('digest'),
                      admission_id=(admission or {}).get('admission_id'),
                      admitted_image=(admission or {}).get('image'),
                      admitted_executable_sha256=(admission or {}).get('executable_sha256'),
                      admitted_pack_sha256=((admission or {}).get('pack') or {}).get('sha256'),
                      admitted_pack_manifest_sha256=((admission or {}).get('pack') or {}).get('manifest_sha256'),
                      admitted_launch_digest=(admission or {}).get('launch_digest'),
                      verdict=verdict_of(body, package) if valid else 'invalid')
        if valid:
            values.update(outcome=body['outcome'], lab=body['lab'], summary=body['summary'], setup=body.get('setup', {}),
                          results=body['results'], checks=body['checks'], not_run=body['not_run'], files=files)
            from .profile_gaps import collect_measurements

            try:
                old = self.store._get('observations', task_id, f'{request_id}:report')
            except NotFound:
                measurements = collect_measurements(self.store, task_id, package, body,
                                                    [item['artifact_id'] for item in files])
            else:
                measurements = old['values'].get('profile_measurements')
            if measurements:
                values['profile_measurements'] = measurements
        limits = '; '.join(body.get('limits', [])) if valid else 'Report rejected by the lab manager: ' + '; '.join(found[:10])
        obs_id = f'{request_id}:report'
        observation_data = dict(kind='lab_report', values=values,
                                source_artifacts=[record, *(f['artifact_id'] for f in files)],
                                host_run={'by': 'lab_manager', 'module': __name__},
                                limitations=limits or 'none stated')
        try:
            observation = self._observation(task_id, obs_id, observation_data)
        except ValueError as exc:
            # Another collector can win the unique insert after our first read.
            try:
                observation = self.store._get('observations', task_id, obs_id)
            except NotFound:
                raise exc
        if ({key: value for key, value in observation['values'].items() if key != 'profile_measurements'}
                != {key: value for key, value in values.items() if key != 'profile_measurements'}
                or observation['source_artifacts'] != observation_data['source_artifacts']):
            reason = '; '.join((found or observation['values'].get('problems') or [])[:10])
            raise MailboxError('Stored Manager observation differs from the current report; reconcile its history. ' + reason)
        return dict(request_id=request_id, state='reported', published=True, valid=valid, problems=found,
                    evidence_id=observation['obs_id'], report=values, report_message_id=message['id'],
                    report_artifact_id=record, report_sha256=hashlib.sha256(canonical(body).encode()).hexdigest())


ASSEMBLY_FLOOR_S = 60  # how long the lab may take to install shards from their parts, beyond the bytes below
ASSEMBLY_BYTES_S = 100 << 20  # a conservative rate for reading, hashing and writing a shard on the lab


def requires_lab_report(node):
    return any(output.get('require_report') and output['kind'] == 'lab_request'
               for output in (node.get('check') or {}).get('outputs', []))


def direct_source_package(package):
    subjects = package['subjects']
    arms = package['lab_task']['arms']
    return not package.get('release') and bool(arms) and all(
        (subjects[arm['subject']].get('payload') or {}).get('format') == 'source-bundle'
        for arm in arms.values())


def custody_delivery(task, node):
    outputs = (node.get('check') or {}).get('outputs', [])
    return ((task.get('constraints') or {}).get('lab_delivery') == 'custody'
            and node.get('kind') == 'deliver' and node.get('final_contract')
            and len(outputs) == 1 and outputs[0]['kind'] == 'lab_request'
            and not requires_lab_report(node))


def matches_custody_receipt(receipt, binding):
    values = receipt['values']
    request_id = values.get('request_id')
    expected = dict(node_id=binding['node_id'], dispatch=binding['digest'],
                    final_digest=binding['final_digest'], custody=True)
    return (receipt['kind'] in {'lab_request', 'lab_compiled_custody'} and isinstance(request_id, str) and bool(request_id)
            and receipt['obs_id'] == request_id + ':request' and values.get('delivery') == expected)


def custody_receipt(store, task, node, evidence_ids=None):
    """Find a Manager publication receipt for this exact, current delivery dispatch."""
    if not custody_delivery(task, node):
        return None
    from .final_binding import frozen_binding, require_binding_current
    task_id, node_id = task['task_id'], node['node_id']
    binding = frozen_binding(store, task_id, node_id)
    if not binding:
        return None
    require_binding_current(store, task_id, node_id, binding)
    cursor = 0
    while True:
        page = store.query(task_id, kinds=['lab_request', 'lab_compiled_custody'], since=cursor)
        if not page['items']:
            return None
        cursor = page['cursor']
        for item in page['items']:
            if evidence_ids is not None and item['id'] not in evidence_ids:
                continue
            receipt = store.read(task_id, item['id'])
            if matches_custody_receipt(receipt, binding):
                return receipt['obs_id']


def latest_report_requests(store, task_id, bindings):
    """The most recently sent report-bound request for each exact dispatch in the task."""
    latest = {}
    cursor = 0
    while True:
        page = store.query(task_id, kinds=['lab_request'], since=cursor)
        if not page['items']:
            return latest
        cursor = page['cursor']
        for item in page['items']:
            sent = store.read(task_id, item['id'])['values']
            delivery = sent.get('delivery', {})
            node_id = delivery.get('node_id')
            binding = bindings.get(node_id)
            if (binding and not delivery.get('custody') and binding['digest'] == delivery.get('dispatch')
                    and binding['final_digest'] == delivery.get('final_digest')):
                latest[node_id] = sent['request_id']


def pending_reports(store, task_id, runnable):
    """Find runnable deliveries awaiting a report for their current frozen dispatch."""
    from .final_binding import frozen_binding
    from .taskgraph import plan_get
    task = store.get_task(task_id)
    plan_nodes = {n['node_id']: n for n in plan_get(store, task_id)['nodes']}
    bindings = {}
    for item in runnable:
        if item.get('kind') != 'deliver':
            continue
        node = plan_nodes.get(item['node_id'], item)
        if custody_delivery(task, node) or not requires_lab_report(node):
            continue
        bindings[item['node_id']] = frozen_binding(store, task_id, item['node_id'])
    latest = latest_report_requests(store, task_id, bindings) if bindings else {}
    if not latest:
        return set()
    mailbox = LabManager(store).mailbox
    return {node_id for node_id, request_id in latest.items()
            if mailbox.thread(request_id)['state'] not in TERMINAL}


def _fields(value, allowed, required=()):
    if not isinstance(value, dict) or set(value) - set(allowed) or set(required) - set(value):
        raise ValueError('Invalid or missing input fields')


def dispatch(store, task_id, operation, inputs):
    fields = _fields
    if hasattr(store, '_check'):
        store._check(task_id, write=True)
        host = store._store
    else:
        host = store
    manager = LabManager(host)
    if operation == 'source_bundle':
        fields(inputs, {'checkout', 'base', 'recipe', 'repository', 'include_base', 'worktree', 'deps', 'extra_flags',
                        'receipt', 'expected_head_tree'},
               {'checkout', 'base'})
        if host is not store:  # an agent: its checkouts must be in its workspace
            roots = [Path(v).expanduser().resolve() for v in (os.environ.get('FACTORY_WORKSPACE'),) if v]
            for path in [inputs['checkout'], *(d.get('checkout', '') for d in inputs.get('deps') or [])]:
                if not roots or not any(Path(path).expanduser().resolve().is_relative_to(root) for root in roots):
                    raise ScopeDenied('A checkout to bundle must be inside the agent workspace')
            if ((host.get_task(task_id).get('constraints') or {}).get('lab_delivery') == 'custody'):
                inputs = {**inputs, 'include_base': True}
        return manager.source_bundle(task_id, **inputs)
    if operation == 'draft_task':
        fields(inputs, {'arm_subjects', 'subjects', 'contract_id', 'lab_task_id', 'purpose', 'arm_runtimes'},
               {'arm_subjects', 'subjects'})
        return manager.draft_task(task_id, **inputs)
    if operation == 'compose':
        fields(inputs, {'lab_task', 'contract_id', 'node_id', 'release', 'compiled_engine'}, {'lab_task'})
        actor_node = os.environ.get('FACTORY_NODE_ID', '') if host is not store else None
        return manager.compose(task_id, **inputs, actor_node=actor_node)
    if operation == 'release':
        fields(inputs, {'source_artifact', 'pack_manifest', 'pack_files', 'pack_root', 'engine', 'launch', 'workload',
                        'regenerate', 'contract_id', 'shard_parts'}, set())
        if inputs.get('engine') is not None and not isinstance(inputs['engine'], dict):
            raise ValueError('engine must be an object')
        for name in ('pack_files', 'workload'):
            if name in inputs and (not isinstance(inputs[name], list)
                                   or any(not isinstance(path, str) or not path for path in inputs[name])):
                raise ValueError(f'{name} must be a list of file path strings. Supply agent-workspace paths; '
                                 'put container mount settings under launch.')
        scope_root = None
        if host is not store:  # an agent: every file it names must be in its workspace
            from .release import payload_path

            files = [inputs.get('pack_manifest'), *(inputs.get('pack_files') or []), *(inputs.get('workload') or [])]
            directories = [inputs.get('pack_root'), (inputs.get('engine') or {}).get('oci_layout')]
            if any(files) or any(directories):
                try:
                    workspace = os.environ.get('FACTORY_WORKSPACE')
                    if not workspace:
                        raise ValueError('An agent workspace is required')
                    scope_root = payload_path(workspace, directory=True)
                    for path in filter(None, files):
                        payload_path(path, scope_root)
                    for path in filter(None, directories):
                        payload_path(path, scope_root, directory=True)
                except ValueError as exc:
                    raise ScopeDenied('A release input must be inside the agent workspace') from exc
        if 'shard_parts' in inputs and not isinstance(inputs['shard_parts'], bool):
            raise ValueError('shard_parts must be true or false')
        actor_node = os.environ.get('FACTORY_NODE_ID', '') if host is not store else None
        result = manager.release(task_id, **inputs, scope_root=scope_root, actor_node=actor_node)
        result.pop('document', None)
        return result
    if operation == 'send':
        fields(inputs, {'package_id', 'idem_key', 'wait_for_report'}, {'package_id', 'idem_key'})
        actor_node = os.environ.get('FACTORY_NODE_ID') if host is not store else None
        return manager.send(task_id, **inputs, actor_node=actor_node)
    if operation == 'status':
        fields(inputs, {'request_id'}, {'request_id'})
        return manager.status(task_id, **inputs)
    if operation == 'report':
        fields(inputs, {'request_id', 'expected_node_id'}, {'request_id'})
        result = manager.report(task_id, **inputs)
        if result['state'] == 'reported':
            # The released Lab Manager capsule reconstructs this product exactly from Store.
            return {key: result[key] for key in ('request_id', 'state', 'evidence_id', 'report', 'valid', 'problems')}
        return result
    if operation == 'cancel':
        fields(inputs, {'request_id', 'reason'}, {'request_id'})
        return manager.cancel(task_id, **inputs)
    if operation == 'ask':
        fields(inputs, {'request_id', 'question', 'wants'}, {'request_id', 'question'})
        return manager.ask(task_id, **inputs)
    if operation == 'reply':
        fields(inputs, {'request_id', 'question'}, {'request_id', 'question'})
        return manager.reply(task_id, **inputs)
    raise ValueError('Unknown lab manager capability')


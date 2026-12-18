"""Lab agent side of the lab mailbox, with stand-ins until a real lab agent exists.

Any lab agent works the same way: read a request's package (``factory.lab-package/1``),
accept or reject it, set up the lab, answer questions and post one report
(``factory.lab-report/1``). ``LabAgent`` does those steps and checks a report against
the package before posting it, so a lab learns about a bad report before the factory does.

Stand-ins, chosen with ``serve --adapter``:

* ``operator`` (no adapter): a person or a coding agent at the lab machine drives the
  steps by hand through this command line. This is what the lead engineer did on
  2026-11-20 for the DGX Spark contract, now through a recorded protocol.
* ``queue``: the factory's own lab queue (``Manager``) runs format-1 contracts for
  container images it built, as ``factory.lab_client`` did before.
* ``command``: a lab command is run for each request with the package path and an
  output directory, and must write ``report.json`` and ``files/``. Shipped subjects
  (``transfer: attach``) are fetched and checked first; ``{payloads}`` names a JSON file
  mapping each subject to its local file (and ``--load-images`` loads image archives).
  An optional ``--preflight-command 'COMMAND {package}'`` checks prerequisites before
  claim. Exit 3 may provide a public configuration reason on its first stdout line.
  Release a held delivery through the operator CLI after correcting its prerequisites.
  A package with a release (``factory.release/1``) is admitted first (``admit``): missing
  blobs are fetched into this lab's verified cache, every digest is checked and the pack is
  exposed read-only under its file names. A refusal fails the request before the command
  starts. ``{release}``, ``{admission}`` and ``{pack}`` name the release document, the
  admission receipt and the pack directory; the receipt goes into the report.

The mailbox is a directory or an HTTP address (``--mailbox http://host:8790`` with
``$FACTORY_LAB_TOKEN``), so the lab agent can run on another machine.

Every stand-in also answers questions that ask for files, metrics or tests already
in its report. Other questions wait for the operator.

    python -m jiuwenswarm.factory.lab_agent inbox
    python -m jiuwenswarm.factory.lab_agent show <request>
    python -m jiuwenswarm.factory.lab_agent fetch <request> --load
    python -m jiuwenswarm.factory.lab_agent admit <request> --profile spark-gb10
    python -m jiuwenswarm.factory.lab_agent accept <request> --note "..."
    python -m jiuwenswarm.factory.lab_agent report <request> report.json --file ttft=samples.json
    python -m jiuwenswarm.factory.lab_agent serve --adapter queue --once
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager, nullcontext
import errno
import hashlib
import json
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import tempfile
import time

from .lab_device import BLUEZONE_LOCK_BUSY, GPU_BUSY, GPU_PROFILES, command_lease, device_heartbeat, dispatch_problem
from .lab_mailbox import MailboxError, TERMINAL, canonical, default_root, now, open_mailbox, request_published

VERSION = '1'


def _contract_doc(package):
    return package['contract']['document']


def lab_profile(package):
    from .lab_manager import contract_view
    task = package['lab_task']
    if profile := task.get('lab_profile') or (task.get('constraints') or {}).get('lab_profile'):
        return profile
    target = contract_view(_contract_doc(package))['target']
    return target.get('profile') if isinstance(target, dict) else target


def accepted_by(thread):
    """Name of the lab agent that accepted the request, or None."""
    message = next((m for m in thread['messages'] if m['type'] == 'accepted'), None)
    return ((message or {}).get('body', {}).get('lab') or {}).get('name')


def owned(agent, thread):
    """A stand-in acts on an accepted request only when it accepted it itself."""
    owner = accepted_by(thread)
    return owner is None or owner == agent.name


class LabAgent:
    def __init__(self, mailbox, name='operator', kind='operator', profile=None, cache=None, state=None):
        self.mailbox, self.name, self.kind, self.profile = mailbox, name, kind, profile
        # Verified blobs: the mailbox's own cache when the agent sits next to it, else a local one.
        self.cache, self.state = cache, Path(state).expanduser() if state else None
        self.admissions = {}

    @property
    def identity(self):
        return dict(name=self.name, kind=self.kind, version=VERSION)

    def matches(self, package):
        if package.get('schema') == 'factory.lab-package/2':
            return False  # Lab Manager assembles intake packages before publishing an execution request.
        return self.profile is None or lab_profile(package) in {None, self.profile}

    def inbox(self, everything=False):
        rows = []
        for request_id in self.mailbox.requests():
            package = self.mailbox.package(request_id)
            if not self.matches(package):
                continue
            thread = self.mailbox.thread(request_id)
            if not request_published(thread):
                continue
            if everything or thread['state'] not in TERMINAL or thread['open_questions']:
                rows.append(dict(request_id=request_id, state=thread['state'], lab_task_id=package['lab_task']['lab_task_id'],
                                 contract=package['contract']['id'], profile=lab_profile(package),
                                 open_questions=thread['open_questions'], origin_task=package['origin']['task_id']))
        return rows

    def show(self, request_id):
        package = self.mailbox.package(request_id)
        return dict(package=package, thread=self.mailbox.thread(request_id))

    def fetch(self, request_id, load=False, build=False, build_cache=None):
        """Download and check every shipped subject.

        ``load`` runs ``docker load`` on image archives; ``build`` assembles source bundles
        into images on this machine (``lab_build``).
        """
        package = self.mailbox.package(request_id)
        request = self.mailbox.latest(request_id, 'request')
        if request is None:
            raise MailboxError('Wait for the factory request message before fetching subjects')
        sent = {f['sha256']: f for f in request.get('files', [])}
        fetched = {}
        for name, subject in package['subjects'].items():
            payload = subject.get('payload')
            if not payload:
                continue
            if payload['sha256'] not in sent:
                raise MailboxError(f'subject {name}: its payload was not sent with the request')
            path = self.mailbox.file_path(request_id, dict(name=payload['name'], sha256=payload['sha256'], size=payload['size']))
            row = dict(path=str(path), sha256=payload['sha256'], size=payload['size'], format=payload['format'])
            if payload['format'] == 'docker-archive':
                from .lab_payload import archive_image_ids, load_image
                expected = subject['identity'].get('id') or payload.get('image_id')
                found = archive_image_ids(path)
                if not found or (expected and expected not in found):
                    raise MailboxError(f'subject {name}: the archive holds {found[:1] or "no image"}, not {expected}')
                row['image_id'] = expected or found[0]
                if load:
                    row['loaded'] = load_image(path, expected)
            elif payload['format'] == 'source-bundle':
                from .lab_build import assemble, read_bundle
                bundle = read_bundle(path)
                if bundle['source']['head_tree'] != payload['head_tree']:
                    raise MailboxError(f'subject {name}: the source bundle is not the sealed tree')
                if bundle['recipe'] != payload['recipe']:
                    raise MailboxError(f'subject {name}: the source bundle is not the sealed recipe')
                row.update(head_tree=payload['head_tree'], recipe=payload['recipe'])
                if build:
                    record = assemble(path, build_cache or os.environ.get('FACTORY_LAB_BUILD_CACHE', '~/.jiuwenswarm-factory/lab-build'))
                    row['build'] = record
                    if record.get('image_id'):
                        row['image_id'] = record['image_id']
            fetched[name] = row
        return fetched

    def blob_store(self):
        from .blobstore import BlobStore
        if self.cache:
            return BlobStore(self.cache)
        if hasattr(self.mailbox, 'blobs'):
            return self.mailbox.blobs
        return BlobStore(os.environ.get('FACTORY_LAB_BLOB_CACHE') or '~/.jiuwenswarm-factory/lab-blobs')

    def admit(self, request_id, verify=False, docker=None, progress=None):
        """Fetch what the release of a request needs, check it, and return the admission receipt.

        Nothing is loaded. Blobs this lab already holds are not fetched again; the pack is exposed
        read-only under its file names only after every member verified.
        """
        from .blobstore import pull
        from .release import admit, blobs
        package = self.mailbox.package(request_id)
        if self.mailbox.latest(request_id, 'request') is None:
            raise MailboxError('Wait for the factory request message before admitting the release')
        release = package.get('release')
        if not release:
            raise MailboxError('This request carries no release')
        store = self.blob_store()
        import time as _time
        started = _time.monotonic()
        moved = pull(self.mailbox, request_id, blobs(release['document']), store, progress=progress)
        moved['seconds'] = round(_time.monotonic() - started, 3)
        from .targets import uses_native_x86
        profile = self.profile or lab_profile(package)
        engine = release['document'].get('engine') or {}
        native = uses_native_x86(profile, engine)
        receipt = admit(release['document'], release['digest'], store, profile=profile,
                        request_id=request_id, package_id=package['package_id'],
                        contract_sha256=package['contract']['sha256'], lab=self.identity,
                        verify=verify or bool(package.get('compiled_q2_pack')), docker=docker,
                        native_binary=os.environ.get('FACTORY_LAB_NATIVE_BINARY', '') if native else None)
        receipt['transfer'] = moved
        self.admissions[request_id] = receipt
        if self.state:
            target = self.state / 'admissions' / f'{request_id}.json'
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(canonical(receipt))
        return receipt

    def admission(self, request_id):
        if request_id in self.admissions:
            return self.admissions[request_id]
        if self.state and (self.state / 'admissions' / f'{request_id}.json').is_file():
            return json.loads((self.state / 'admissions' / f'{request_id}.json').read_text())
        return None

    def accept(self, request_id, note=None):
        return self.mailbox.post(request_id, 'lab', 'accepted', dict(lab=self.identity, **({'note': note} if note else {})))

    def reject(self, request_id, reason):
        return self.mailbox.post(request_id, 'lab', 'rejected', dict(lab=self.identity, reason=reason))

    def progress(self, request_id, note, data=None):
        return self.mailbox.post(request_id, 'lab', 'progress', dict(note=note, **({'data': data} if data else {})))

    def request_diagnosis(self, request_id, run_id, report_sha256, question):
        return self.mailbox.post(request_id, 'lab', 'request_diagnosis',
                                 dict(run_id=run_id, report_sha256=report_sha256, question=question.strip()))

    def fail(self, request_id, reason, problems=None):
        return self.mailbox.post(request_id, 'lab', 'failed', dict(reason=reason, **({'problems': problems} if problems else {})))

    def cancelled(self, request_id, note='cancelled as the factory asked'):
        return self.mailbox.post(request_id, 'lab', 'cancelled', dict(note=note))

    def _attach(self, request_id, files):
        refs = []
        for name, path in (files or {}).items():
            media = 'application/json' if str(path).endswith('.json') else 'text/plain' if str(path).endswith(('.txt', '.md', '.log', '.csv')) else 'application/octet-stream'
            refs.append(self.mailbox.attach(request_id, path, name, media))
        return refs

    def answer(self, request_id, question, text, data=None, files=None, refs=()):
        attached = self._attach(request_id, files) + list(refs)
        return self.mailbox.post(request_id, 'lab', 'answer',
                                 dict(question=question, text=text, **({'data': data} if data is not None else {})), attached)

    def complete_report(self, request_id, report, attached):
        package = self.mailbox.package(request_id)
        filled = dict(report)
        filled.setdefault('schema', 'factory.lab-report/1')
        filled.setdefault('request_id', request_id)
        filled.setdefault('package_id', package['package_id'])
        filled.setdefault('lab_task_id', package['lab_task']['lab_task_id'])
        filled.setdefault('contract', dict(id=package['contract']['id'], sha256=package['contract']['sha256']))
        filled.setdefault('lab', self.identity)
        if package.get('release') and 'admission' not in filled:
            receipt = self.admission(request_id)
            if receipt:
                filled['admission'] = receipt
        if isinstance(filled.get('admission'), dict):
            from .release import report_admission
            filled['admission'] = report_admission(filled['admission'])
        for key in ('results', 'checks', 'not_run', 'limits'):
            filled.setdefault(key, [])
        # A draft can omit file metadata. Explicit claims must survive to validation.
        refs = {ref['name']: ref for ref in attached}
        declared = filled.setdefault('files', [])
        if isinstance(declared, list):
            merged, names = [], set()
            for row in declared:
                if isinstance(row, dict) and isinstance(row.get('name'), str):
                    names.add(row['name'])
                    merged.append({**refs.get(row['name'], {}), **row})
                else:
                    merged.append(row)
            filled['files'] = merged + [dict(ref) for ref in attached if ref['name'] not in names]
        return filled

    def _report_parts(self, request_id, report, files):
        from .lab_mailbox import BLOCK, FILE_NAME
        from .lab_manager import read_report_file, return_problems
        from .release import open_payload

        attached, problems = [], []
        files = files or {}
        declared = report.get('files') if isinstance(report, dict) else None
        media_types = {}
        if isinstance(declared, list):
            for row in declared:
                if isinstance(row, dict) and isinstance(row.get('name'), str) and isinstance(row.get('media_type'), str):
                    media_types[row['name']] = row['media_type']
        if not isinstance(files, dict):
            return None, [], ['files: expected a mapping of attachment names to paths']
        for name in sorted(files, key=str):
            try:
                if not isinstance(name, str) or not FILE_NAME.fullmatch(name):
                    raise ValueError('invalid attachment name')
                source = files[name]
                path = Path(source).absolute()
                suffix = Path(name).suffix or path.suffix
                media = ('application/json' if suffix == '.json' else 'text/plain'
                         if suffix in ('.txt', '.md', '.log', '.csv') else 'application/octet-stream')
                digest, size = hashlib.sha256(), 0
                with open_payload(path) as stream:
                    for block in iter(lambda: stream.read(BLOCK), b''):
                        digest.update(block)
                        size += len(block)
                ref = dict(name=name, sha256=digest.hexdigest(), size=size, media_type=media_types.get(name, media))
                attached.append(ref)
            except (ValueError, OSError, TypeError) as exc:
                problems.append(f'files/{name}: {exc}')
        if not isinstance(report, dict):
            return None, attached, problems + ['(top): report must be an object']
        package = self.mailbox.package(request_id)
        try:
            filled = json.loads(canonical(self.complete_report(request_id, report, attached)))
        except (ValueError, TypeError) as exc:
            return None, attached, problems + [f'(top): report cannot be serialized: {exc}']
        problems.extend(return_problems(filled, package, request_id, attached))
        if not problems:
            from .lab_observed_report import validate_observed_report
            refs = {ref['name']: ref for ref in attached}

            def read_file(name, limit):
                return read_report_file(files[name], refs[name], limit)

            problems.extend(validate_observed_report(filled, package, read_file))
        return filled, attached, problems

    def check_report(self, request_id, report, files=None):
        """Problems in the serialized report and its evidence, without posting."""
        return self._report_parts(request_id, report, files)[2]

    def _publish_report(self, request_id, body, attached):
        """Reconcile the one report accepted by this immutable request thread."""
        def recorded():
            thread = self.mailbox.thread(request_id)
            ignored = {row['id'] for row in thread['ignored']}
            message = next((m for m in thread['messages'] if m['type'] == 'report' and m['id'] not in ignored), None)
            if message and (canonical(message['body']) != canonical(body)
                            or canonical(message['files']) != canonical(attached)):
                raise MailboxError('A different report is already recorded for this request')
            return message

        message = recorded()
        if message:
            return message
        from .lab_http import RemoteError
        for attempt in range(2):
            try:
                self.mailbox.post(request_id, 'lab', 'report', body, attached)
                break
            except (MailboxError, OSError) as exc:
                message = recorded()
                if message:
                    return message
                # Retry only transport failures. A protocol refusal is authoritative.
                transient = isinstance(exc, OSError) or isinstance(exc, RemoteError) and exc.retryable
                if attempt or not transient:
                    raise
        message = recorded()
        if message is None:
            raise MailboxError('Report publication has no matching mailbox receipt')
        return message

    def retry_report(self, request_id, digest):
        """Replay a validated, durably staged envelope using only its request-scoped uploaded blobs."""
        from .lab_mailbox import REQUEST_ID, SHA256
        from .lab_manager import read_report_file, return_problems
        from .lab_observed_report import validate_observed_report

        if not self.state or not REQUEST_ID.fullmatch(request_id) or not SHA256.fullmatch(digest):
            raise MailboxError('Report retry requires a state directory, request ID and envelope digest')
        envelope = json.loads((self.state / 'reports' / request_id / (digest + '.json')).read_bytes())
        if hashlib.sha256(canonical(envelope).encode()).hexdigest() != digest:
            raise MailboxError('Stored report envelope differs from its digest')
        body, refs = envelope['body'], envelope['files']
        package = self.mailbox.package(request_id)
        problems = return_problems(body, package, request_id, refs)
        if not problems:
            by_name = {ref['name']: ref for ref in refs}

            def read_file(name, limit):
                ref = by_name[name]
                if ref['size'] > limit:
                    raise ValueError(f'files/{name}: exceeds the {limit}-byte evidence limit')
                return read_report_file(self.mailbox.file_path(request_id, ref), ref, limit)

            problems.extend(validate_observed_report(body, package, read_file))
        if problems:
            raise MailboxError('Stored report does not answer the package: ' + '; '.join(problems[:20]))
        return self._publish_report(request_id, body, refs)

    def report(self, request_id, report, files=None):
        from .contract import atomic_json
        filled, refs, problems = self._report_parts(request_id, report, files)
        if problems:
            raise MailboxError('Report does not answer the package: ' + '; '.join(problems[:20]))
        for ref in refs:
            uploaded = self.mailbox.attach(request_id, files[ref['name']], ref['name'], ref['media_type'],
                                           sha256=ref['sha256'])
            if uploaded != ref:
                raise MailboxError(f"files/{ref['name']}: uploaded bytes differ from the validated report")
        if self.state:
            envelope = dict(body=filled, files=refs)
            digest = hashlib.sha256(canonical(envelope).encode()).hexdigest()
            atomic_json(self.state / 'reports' / request_id / (digest + '.json'), envelope)
        return self._publish_report(request_id, filled, refs)

    def auto_answer(self, request_id, thread=None):
        """Answer open questions that ask only for files, metrics or tests already reported."""
        thread = thread if thread is not None else self.mailbox.thread(request_id)
        report = next((m for m in thread['messages'] if m['type'] == 'report'), None)
        answered = []
        if report is None:
            return answered
        body = report['body']
        files = {f['name']: f for f in report['files']}
        for question in [m for m in thread['messages'] if m['id'] in thread['open_questions']]:
            wants = question['body'].get('wants')
            if not wants:
                continue
            missing = [f for f in wants.get('files', []) if f not in files]
            metrics = set(wants.get('metrics', []))
            tests = set(wants.get('tests', []))
            reported_metrics = {row['metric'] for row in body['results']}
            reported_tests = {row['test_id'] for row in body['results'] + body['checks'] + body['not_run']}
            missing += sorted(metrics - reported_metrics) + sorted(tests - reported_tests)
            if missing:
                continue
            rows = [row for row in body['results'] if row['metric'] in metrics or row['test_id'] in tests]
            checks = [row for row in body['checks'] if row['test_id'] in tests]
            self.answer(request_id, question['id'], 'From the posted report.',
                        data=dict(results=rows, checks=checks), refs=[files[f] for f in wants.get('files', [])])
            answered.append(question['id'])
        return answered


def build_summary(row):
    """The report entry for a subject this lab assembled from source."""
    record = row['build']
    return {k: record[k] for k in ('head_tree', 'base_commit', 'recipe', 'machine', 'warm', 'seconds', 'executable_sha256',
                                   'image_id', 'jobs', 'generator', 'ccache') if k in record}


# ---- stand-in adapters -----------------------------------------------------------------
class QueueAdapter:
    """Runs format-1 contracts on the factory's own lab queue for images the factory built."""
    kind = 'queue'

    def __init__(self, home, state_root):
        self.home = Path(home).expanduser()
        self.state_root = Path(state_root)

    def _state(self, request_id):
        path = self.state_root / (request_id + '.json')
        return path, (json.loads(path.read_text()) if path.is_file() else {})

    def _save(self, path, state):
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(dir=path.parent, prefix='.pending-')
        with os.fdopen(fd, 'w') as stream:
            json.dump(state, stream, sort_keys=True)
        os.replace(temporary, path)

    def unsupported(self, package):
        document = _contract_doc(package)
        if package['contract']['format'] != 1:
            return 'the factory lab queue runs format-1 contracts only'
        if document.get('external_execution_only'):
            return 'the contract requires execution outside the factory lab queue'
        lab_task = package['lab_task']
        for arm, spec in lab_task['arms'].items():
            subject = package['subjects'][spec['subject']]
            if subject['kind'] != 'container_image' or not subject.get('build_attempt_id'):
                return f'arm {arm}: the queue runs container images built by the factory (with build_attempt_id)'
            if spec.get('args'):
                return f'arm {arm}: the queue cannot change the scored argv'
        for test in lab_task['tests']:
            unknown = [m for m in test.get('measure', []) if m not in {'decode_ms_per_token', 'ab_ratio'}]
            if unknown:
                return f'test {test["id"]}: the queue cannot measure {", ".join(unknown)}'
            if test.get('compare') and set(test['arms']) != {test['compare']['base'], test['compare']['candidate']}:
                return f'test {test["id"]}: an A/B test names exactly its base and candidate arms'
        return None

    def _manager(self):
        from .manager import Manager
        from .store import Store
        store = Store(self.home)
        return store, Manager(store, store.home / 'lab-spool')

    def submit(self, request_id, package):
        store, manager = self._manager()
        try:
            task_id = package['origin']['task_id']
            lab_task = package['lab_task']
            contract_id = package['contract']['id']
            submitted = []

            def image(arm):
                subject = package['subjects'][lab_task['arms'][arm]['subject']]
                return dict(tag=subject['identity']['tag'], id=subject['identity']['id']), subject['build_attempt_id']

            for test in lab_task['tests']:
                compare = test.get('compare')
                if compare:
                    (base, _), (candidate, _) = image(compare['base']), image(compare['candidate'])
                    component = compare.get('component') or store.get_task(task_id).get('component_cc')
                    attempt = manager.ab_submit(task_id, base, candidate, lab_task['arms'][compare['base']].get('env', {}),
                                                lab_task['arms'][compare['candidate']].get('env', {}), compare.get('rounds', 2),
                                                f'{request_id}:{test["id"]}', component, contract_id)
                    submitted.append(dict(test=test['id'], arm=None, attempt_id=attempt['attempt_id'], mode='ab'))
                    continue
                for arm in test['arms']:
                    ref, build = image(arm)
                    admission = manager.admit(task_id, ref, build)
                    subject = package['subjects'][lab_task['arms'][arm]['subject']]
                    capsule = subject['identity'].get('capsule_execution')
                    options = dict(node_id=package['origin'].get('node_id'), capsule=capsule) if capsule is not None else {}
                    attempt = manager.submit_run(task_id, admission['admission_id'], contract_id,
                                                 dict(env=lab_task['arms'][arm].get('env', {})),
                                                 f'{request_id}:{test["id"]}:{arm}', **options)
                    submitted.append(dict(test=test['id'], arm=arm, attempt_id=attempt['attempt_id'], mode='run'))
            return submitted
        finally:
            store.close()

    def poll(self, submitted):
        store, manager = self._manager()
        try:
            rows = []
            for row in submitted:
                read = manager.ab_result if row['mode'] == 'ab' else manager.result
                rows.append(dict(row, result=read(row['attempt_id'])))
            return rows
        finally:
            store.close()

    def cancel(self, submitted):
        store, manager = self._manager()
        try:
            for row in submitted:
                try:
                    manager.cancel(row['attempt_id'])
                except Exception:  # an attempt that already ended cannot be cancelled
                    pass
        finally:
            store.close()

    @staticmethod
    def build_report(package, polled, directory):
        lab_task = package['lab_task']
        tests = {t['id']: t for t in lab_task['tests']}
        results, checks, not_run, files = [], [], [], {}
        for row in polled:
            test, result = tests[row['test']], row['result']
            name = f'attempt-{row["test"]}-{row["arm"] or "ab"}.json'
            path = Path(directory) / name
            path.write_text(canonical(result))
            files[name] = path
            outcome = result.get('execution_outcome')
            evaluation = result.get('evaluation') or {}
            if row['mode'] == 'ab':
                values = result.get('ab_result') or {}
                gate = values.get('gate')
                if 'check' in test:
                    verdict = 'pass' if gate in {'accept', 'pass'} else 'fail' if gate in {'reject', 'fail'} else 'not_run'
                    checks.append(dict(test_id=test['id'], check=test['check'], verdict=verdict,
                                       detail=f'A/B gate {gate}; outcome {outcome}'))
                if 'ab_ratio' in test.get('measure', []):
                    if isinstance(values.get('ratio'), (int, float)):
                        results.append(dict(test_id=test['id'], arm=test['compare']['candidate'], metric='ab_ratio',
                                            unit='ratio', value=values['ratio'], statistic='ratio'))
                    else:
                        not_run.append(dict(test_id=test['id'], reason=f'no A/B ratio; outcome {outcome}'))
                continue
            if 'check' in test:
                correctness = evaluation.get('correctness')
                verdict = {'pass': 'pass', 'fail': 'fail'}.get(correctness, 'not_run')
                checks.append(dict(test_id=test['id'], check=test['check'], arm=row['arm'], verdict=verdict,
                                   detail=f'correctness {correctness}; outcome {outcome}'))
            if 'decode_ms_per_token' in test.get('measure', []):
                value = ((evaluation.get('inputs') or {}).get('details') or {}).get('eval_ms_per_token')
                if isinstance(value, (int, float)):
                    results.append(dict(test_id=test['id'], arm=row['arm'], metric='decode_ms_per_token',
                                        unit='ms/token', value=value, statistic='single'))
                elif not any(r['test_id'] == test['id'] for r in not_run):
                    not_run.append(dict(test_id=test['id'], reason=f'no decode timing in the lab result; outcome {outcome}'))
        verdicts = [c['verdict'] for c in checks]
        incomplete = bool(not_run) or 'not_run' in verdicts
        return dict(outcome='partial' if incomplete else 'completed',
                    summary=f'{len(polled)} lab attempt(s) on the factory lab queue; '
                            f'{verdicts.count("pass")} check(s) passed, {verdicts.count("fail")} failed.',
                    setup=dict(runner='factory lab queue (jobq)', deviations=[]),
                    results=results, checks=checks, not_run=not_run,
                    limits=['Run by the factory lab queue stand-in, not an independent lab agent.']), files

    def step(self, agent, request_id, package, thread):
        path, state = self._state(request_id)
        status = thread['state']
        if not owned(agent, thread):
            return None
        if status == 'requested':
            reason = self.unsupported(package)
            return agent.reject(request_id, reason) if reason else agent.accept(request_id, 'factory lab queue')
        if status == 'cancel_requested':
            self.cancel(state.get('submitted', []))
            return agent.cancelled(request_id)
        if status not in {'accepted', 'running'}:
            return None
        if 'submitted' not in state:
            try:
                if package.get('release') and any('capsule_execution' in s['identity'] for s in package['subjects'].values()):
                    state['admission'] = agent.admission(request_id) or agent.admit(request_id)
                state['submitted'] = self.submit(request_id, package)
            except Exception as exc:
                return agent.fail(request_id, f'submission failed: {type(exc).__name__}: {str(exc)[:300]}')
            self._save(path, state)
            return agent.progress(request_id, 'submitted to the factory lab queue',
                                  dict(attempts=[r['attempt_id'] for r in state['submitted']]))
        polled = self.poll(state['submitted'])
        if not all(row['result'].get('state') in {'succeeded', 'failed', 'cancelled'} for row in polled):
            return None
        with tempfile.TemporaryDirectory(prefix='factory-scratch-') as scratch:
            report, files = self.build_report(package, polled, scratch)
            if state.get('admission'):
                report['admission'] = state['admission']
            return agent.report(request_id, report, files)


class CommandAdapter:
    """Runs one lab command per request: ``COMMAND {package} {output}``.

    The command reads the package, runs the lab and writes ``{output}/report.json`` (the
    report without the identity fields, which are filled in) and any files under
    ``{output}/files/``. Its exit status 0 means a report was written.
    """
    kind = 'command'
    preflight_timeout_s = 10

    def __init__(self, command, work_root, timeout_s=None, load_images=False, build_sources=False, build_cache=None,
                 verify_blobs=False, recover_command=None, preflight_command=None):
        self.command, self.work_root, self.timeout_s = command, Path(work_root), timeout_s
        self.load_images, self.build_sources, self.build_cache = load_images, build_sources, build_cache
        self.verify_blobs = verify_blobs
        self.recover_command = recover_command
        self.preflight_command = preflight_command

    def _preflight_problem(self, package, profile):
        if self.preflight_command is None:
            return None
        try:
            with tempfile.TemporaryDirectory(prefix='.preflight-', dir=self.work_root) as directory:
                package_path = Path(directory) / 'package.json'
                package_path.write_text(canonical(package), encoding='utf-8')
                argv = [part.replace('{package}', str(package_path)) for part in shlex.split(self.preflight_command)]
                if not argv:
                    return 'Lab preflight command is empty'
                env = dict(os.environ, FACTORY_LAB_PROFILE=profile) if profile else os.environ
                process = self._run(argv, self.preflight_timeout_s, env)
        except subprocess.TimeoutExpired:
            return 'Lab preflight command timed out'
        except (OSError, ValueError):
            return 'Lab preflight command could not run'
        if process.returncode == 0:
            return None
        if process.returncode == 3:
            # Only the reserved configuration exit may publish an operator-safe reason.
            first_line = process.stdout[:350].partition('\n')[0]
            reason = ''.join(character if character.isprintable() else ' ' for character in first_line).strip()
            if profile == 'bluezone-sm89' and BLUEZONE_LOCK_BUSY.fullmatch(reason):
                return GPU_BUSY
            return reason or 'Lab preflight reports an unavailable prerequisite'
        return f'Lab preflight command failed with exit status {process.returncode}'

    @staticmethod
    def _hold_for_preflight(agent, request_id, problem):
        from .lab_http import RemoteError

        reason = f'Target configuration: {problem}'
        hold = getattr(agent.mailbox, 'set_delivery_readiness', None)
        if hold is not None:
            try:
                hold(request_id, False, reason)
                return None
            except NotImplementedError:
                pass
            except RemoteError as exc:
                if exc.status not in {404, 405, 501}:
                    raise
        # Older mailboxes understand the terminal failure message, even before claim.
        return agent.fail(request_id, reason)

    def _recover(self, request_id):
        if self.recover_command:
            argv = [part.replace('{request_id}', request_id) for part in shlex.split(self.recover_command)]
            subprocess.run(argv, check=True, timeout=60)

    @staticmethod
    def _run(argv, limit, env, *, bluezone_fd=None):
        if os.name == 'nt':
            return subprocess.run(argv, capture_output=True, text=True, timeout=limit, env=env)
        pass_fds = ()
        if bluezone_fd is not None:
            env = dict(env, FACTORY_LAB_BLUEZONE_LEASE_FD=str(bluezone_fd))
            pass_fds = (bluezone_fd,)
        with subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                              start_new_session=True, env=env, pass_fds=pass_fds) as process:
            try:
                stdout, stderr = process.communicate(timeout=limit)
                return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)
            finally:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

    @contextmanager
    def target_slot(self, lab):
        """Pollers for the same command target share its execution slot across processes."""
        self.work_root.mkdir(parents=True, exist_ok=True)
        key = hashlib.sha256(lab.encode()).hexdigest()
        with (self.work_root / f'.target-{key}.lock').open('a+b') as lock:
            try:
                if os.name == 'nt':
                    import msvcrt
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                yield False
                return
            yield True

    @staticmethod
    def _checkpoint(work, package, phase, **fields):
        from .blobstore import _fsync_dir
        from .contract_v2 import _atomic_write

        work.mkdir(parents=True, exist_ok=True)
        _atomic_write(work / 'command-state.json', dict(package_id=package['package_id'], phase=phase, **fields))
        _fsync_dir(work)

    def _fail_command(self, agent, request_id, package, work, reason):
        self._recover(request_id)
        self._checkpoint(work, package, 'finished', failure=reason)
        return agent.fail(request_id, reason)

    @staticmethod
    def _saved_document(path):
        try:
            document = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError) as exc:
            raise ValueError(f'could not read {path.name}') from exc
        if not isinstance(document, dict):
            raise ValueError(f'{path.name} must contain an object')
        return document

    @classmethod
    def _saved_payloads(cls, work, package):
        payloads = cls._saved_document(work / 'payloads.json')
        expected = {name: subject['payload'] for name, subject in package['subjects'].items() if subject.get('payload')}
        fields = ('sha256', 'size', 'format')
        if payloads.keys() != expected.keys() or any(
            not isinstance(row, dict) or not isinstance(row.get('path'), str)
            or any(row.get(key) != expected[name][key] for key in fields)
            or not isinstance(row.get('build', {}), dict) for name, row in payloads.items()
        ):
            raise ValueError('payloads.json differs from the sealed package')
        return payloads

    @classmethod
    def _saved_admission(cls, work, request_id, package):
        receipt = cls._saved_document(work / 'admission.json')
        if (receipt.get('request_id') != request_id or receipt.get('package_id') != package['package_id']
                or receipt.get('release_digest') != package['release']['digest'] or receipt.get('decision') != 'admitted'
                or not isinstance(receipt.get('admission_id'), str) or not isinstance(receipt.get('pack', {}), dict)):
            raise ValueError('admission.json does not identify the admitted release')
        return receipt

    @classmethod
    def _return_report(cls, agent, request_id, work, package):
        from .lab_http import RemoteError

        output = work / 'out'
        try:
            if package.get('release'):
                agent.admissions[request_id] = cls._saved_admission(work, request_id, package)
            report = cls._saved_document(output / 'report.json')
            payloads = cls._saved_payloads(work, package)
            files = {p.name: p for p in sorted((output / 'files').iterdir()) if p.is_file()}
        except (OSError, ValueError) as exc:
            return agent.fail(request_id, 'saved lab command output is invalid', [str(exc)[:1000]])
        try:
            builds = {name: build_summary(row) for name, row in payloads.items() if row.get('build')}
            if builds and 'builds' not in report:
                report['builds'] = builds
            return agent.report(request_id, report, files)
        except ValueError as exc:
            if isinstance(exc, RemoteError) and exc.retryable:
                raise
            return agent.fail(request_id, 'lab command wrote an invalid report', [str(exc)[:1000]])

    def step(self, agent, request_id, package, thread):
        from .blobstore import _fsync_dir
        from .contract_v2 import _atomic_write
        from .lab_screening import decode_screen_enabled
        from .lab_http import RemoteError

        status = thread['state']
        if not owned(agent, thread):
            return None
        if status == 'requested':
            problem = dispatch_problem(agent.profile, thread, package) or self._preflight_problem(package, agent.profile)
            if problem is GPU_BUSY:
                # A transient physical lease keeps its FIFO position for the next poll.
                return None
            if problem is not None:
                return self._hold_for_preflight(agent, request_id, problem)
            return agent.accept(request_id, 'lab command ' + shlex.split(self.command)[0])
        if status not in {'accepted', 'running', 'cancel_requested'}:
            return None
        work = self.work_root / request_id
        checkpoint_path = work / 'command-state.json'
        checkpoint = {}
        if checkpoint_path.is_file():
            try:
                checkpoint = json.loads(checkpoint_path.read_text())
                if (checkpoint.get('package_id') != package['package_id']
                        or checkpoint.get('phase') not in {'fetched', 'prepared', 'executing', 'finished'}):
                    raise ValueError('Invalid command checkpoint')
            except (AttributeError, ValueError) as exc:
                return self._fail_command(agent, request_id, package, work, f'could not read lab command state: {exc}')
        phase = checkpoint.get('phase')
        if phase == 'finished':
            if reason := checkpoint.get('failure'):
                return agent.fail(request_id, reason)
            return self._return_report(agent, request_id, work, package)
        progress = [message['body'].get('note') for message in thread['messages'] if message['type'] == 'progress']
        if status == 'cancel_requested':
            if phase == 'executing' or (phase is None and progress):
                self._recover(request_id)
            return agent.cancelled(request_id)
        if phase == 'executing' or (status == 'running' and phase != 'prepared'):
            return self._fail_command(agent, request_id, package, work,
                                      'the lab command was interrupted before it reported; send the request again')

        output = work / 'out'
        (output / 'files').mkdir(parents=True, exist_ok=True)
        package_path = work / 'package.json'
        payloads_path = work / 'payloads.json'
        if phase is None:
            _atomic_write(package_path, package)
            try:
                from .targets import uses_native_x86
                engine = ((package.get('release') or {}).get('document') or {}).get('engine')
                native = uses_native_x86(agent.profile or lab_profile(package), engine)
                fetched = agent.fetch(request_id, self.load_images and not native, self.build_sources, self.build_cache)
            except (ValueError, OSError) as exc:
                if isinstance(exc, RemoteError) and exc.retryable:
                    raise
                return agent.fail(request_id, f'could not fetch the shipped subjects: {str(exc)[:400]}')
            _atomic_write(payloads_path, fetched)
            self._checkpoint(work, package, 'fetched')
        try:
            if self._saved_document(package_path) != package:
                raise ValueError('package.json differs from the sealed package')
            payloads = self._saved_payloads(work, package)
        except ValueError as exc:
            return agent.fail(request_id, 'saved lab command inputs are invalid', [str(exc)[:1000]])
        if phase != 'prepared':
            if package.get('release'):
                try:
                    receipt = agent.admit(request_id, verify=self.verify_blobs)
                except (ValueError, OSError) as exc:
                    if isinstance(exc, RemoteError) and exc.retryable:
                        raise
                    return agent.fail(request_id, f'could not stage the release: {str(exc)[:400]}')
                if receipt['decision'] != 'admitted':
                    return agent.fail(request_id, 'release refused before launch', receipt['problems'][:50])
                _atomic_write(work / 'admission.json', receipt)
                _atomic_write(work / 'release.json', package['release'])
                from .release import materialize
                materialize(package['release']['document'], agent.blob_store(), work / 'inputs')
            # Persist preparation before writing progress. The mailbox may have recorded
            # progress even if the reply was lost, but no command can be running yet.
            self._checkpoint(work, package, 'prepared')
        release_path = admission_path = pack_dir = ''
        extra_env = {}
        if package.get('release'):
            admission_path = work / 'admission.json'
            release_path = work / 'release.json'
            try:
                receipt = self._saved_admission(work, request_id, package)
                if self._saved_document(release_path) != package['release']:
                    raise ValueError('release.json differs from the sealed release')
            except ValueError as exc:
                return agent.fail(request_id, 'saved lab command inputs are invalid', [str(exc)[:1000]])
            pack_dir = (receipt.get('pack') or {}).get('view', '')
            extra_env = dict(FACTORY_LAB_RELEASE=str(release_path), FACTORY_LAB_ADMISSION=str(admission_path),
                             FACTORY_LAB_PACK_DIR=str(pack_dir), FACTORY_LAB_INPUTS=str(work / 'inputs'),
                             FACTORY_LAB_BLOB_CACHE=str(agent.blob_store().root))
            if 'release admitted' not in progress:
                agent.progress(request_id, 'release admitted', dict(admission_id=receipt['admission_id'],
                                                                    transfer=receipt.get('transfer')))
        # Admission can span a restart or a device reassignment.
        problem = dispatch_problem(agent.profile, thread, package)
        if problem:
            if problem is GPU_BUSY:
                return None
            return agent.fail(request_id, problem)
        argv = [part.replace('{package}', str(package_path)).replace('{output}', str(output))
                .replace('{payloads}', str(payloads_path)).replace('{release}', str(release_path))
                .replace('{admission}', str(admission_path)).replace('{pack}', str(pack_dir))
                for part in shlex.split(self.command)]
        limit = self.timeout_s or package['lab_task'].get('constraints', {}).get('wall_clock_s') or 6 * 3600
        contract = package.get('contract', {}).get('document', {})
        if decode_screen_enabled(contract):
            from .lab_control import decode_screen
            try:
                plan = decode_screen.validate_task(package['lab_task'], contract, package['contract']['sha256'])
            except ValueError as exc:
                return self._fail_command(agent, request_id, package, work, f'Invalid decode screen: {exc}')
            limit = min(limit, plan['decode_screen']['time_budget_s'])
        with command_lease(agent.profile, thread, package) as (problem, launch):
            if problem is GPU_BUSY:
                return None  # Remain prepared on this worker until the next poll.
            if problem:
                return agent.fail(request_id, problem)
            if 'lab command started' not in progress:
                agent.progress(request_id, 'lab command started',
                               dict(payloads={k: v['sha256'] for k, v in payloads.items()}) if payloads else None)
            # A cancellation posted while staging or acknowledging progress can still
            # stop the launch. Cancellations after this final read follow the running path.
            latest = agent.mailbox.thread(request_id)
            if not owned(agent, latest):
                return None
            if latest['state'] == 'cancel_requested':
                return agent.cancelled(request_id)
            if latest['state'] != 'running':
                return None
            self._checkpoint(work, package, 'executing')
            if agent.profile:
                extra_env['FACTORY_LAB_PROFILE'] = agent.profile
            env = dict(os.environ, FACTORY_LAB_PACKAGE=str(package_path), FACTORY_LAB_OUTPUT=str(output),
                       FACTORY_LAB_PAYLOADS=str(payloads_path), **extra_env)
            try:
                process = self._run(argv, limit, env, **launch)
            except subprocess.TimeoutExpired:
                return self._fail_command(agent, request_id, package, work, f'lab command exceeded {limit} s')
        (work / 'stdout.txt').write_text(process.stdout)
        (work / 'stderr.txt').write_text(process.stderr)
        report_path = output / 'report.json'
        from .engine_experiment_delivery import EXTENSION

        if (process.returncode == getattr(os, 'EX_TEMPFAIL', 75) and not report_path.is_file()
                and EXTENSION in (_contract_doc(package).get('extensions') or {})):
            # The native worker keeps its admitted request and build while waiting for the GPU lease.
            self._checkpoint(work, package, 'prepared')
            return None
        if process.returncode != 0 or not report_path.is_file():
            tail = ' | '.join(process.stderr.strip().splitlines()[-3:])[-400:]
            return self._fail_command(agent, request_id, package, work,
                                      f'lab command exited {process.returncode} without a report: {tail}')
        for path in (report_path, *((output / 'files').iterdir())):
            if path.is_file():
                with path.open('rb') as stream:
                    os.fsync(stream.fileno())
        _fsync_dir(output / 'files')
        _fsync_dir(output)
        self._checkpoint(work, package, 'finished')
        return self._return_report(agent, request_id, work, package)


def _serve_once(agent, adapter, log, observe=None):
    mailbox = agent.mailbox
    command = isinstance(adapter, CommandAdapter)
    queue = getattr(mailbox, 'delivery_queue', None)
    try:
        rows = queue() if queue else None
    except NotImplementedError:  # An older HTTP gateway only exposes /v1/requests.
        rows = None
    publish_idle = False
    if rows is None:
        if observe:
            observe()
        rows = [dict(request_id=rid) for rid in mailbox.requests()]
    elif observe:
        owner = next((row['request_id'] for row in rows if row.get('state') in {'accepted', 'running'}), None)
        if owner:
            observe(owner)
        else:
            publish_idle = True

    candidates = []
    for row in rows:
        if row.get('state') in TERMINAL and not row.get('open_questions'):
            continue
        if row.get('state') == 'requested' and row['readiness'] != 'ready':
            continue
        request_id = row['request_id']
        try:
            package = mailbox.package(request_id)
            if not agent.matches(package):
                continue
            thread = mailbox.thread(request_id)
            if not request_published(thread):
                continue
            if adapter is not None and thread['state'] not in TERMINAL and owned(agent, thread):
                if command:
                    # Finish existing work on this slot before admitting fresh work.
                    requested = thread['state'] == 'requested'
                    order = row.get('receipt_sequence')
                    if order is None:
                        order = next(m['at'] for m in thread['messages'] if m['type'] == 'request')
                    candidates.append((requested, order, request_id, package, thread))
                else:
                    message = adapter.step(agent, request_id, package, thread)
                    if message:
                        log(f'{now()} {request_id} {message["type"]}')
            for question in agent.auto_answer(request_id, thread):
                log(f'{now()} {request_id} answered {question}')
        except Exception as exc:  # One bad request never stops the lab.
            log(f'{now()} {request_id} error {type(exc).__name__}: {str(exc)[:300]}')

    if candidates:
        _, _, request_id, package, thread = min(candidates, key=lambda row: row[:3])
        if publish_idle:
            # A simultaneous idle probe could mistake our own preflight lock for another user.
            if thread['state'] in {'accepted', 'running'}:
                observe(request_id)
                publish_idle = False
            else:
                observe()
        try:
            message = adapter.step(agent, request_id, package, thread)
            if message:
                if publish_idle and message['type'] == 'accepted':
                    observe(request_id)
                log(f'{now()} {request_id} {message["type"]}')
                return True
        except Exception as exc:
            log(f'{now()} {request_id} error {type(exc).__name__}: {str(exc)[:300]}')
    if publish_idle:
        observe(None)
    return False


def serve(agent, adapter, once=False, interval_s=10.0, log=print):
    monitor = (not once and isinstance(adapter, CommandAdapter) and agent.kind == 'command'
               and agent.profile in GPU_PROFILES and hasattr(agent.mailbox, 'publish_device'))
    with device_heartbeat(agent) if monitor else nullcontext() as observe:
        _poll(agent, adapter, once, interval_s, log, observe)


def _poll(agent, adapter, once, interval_s, log, observe):
    from .lab_http import RemoteError

    while True:
        slot = adapter.target_slot(agent.name) if isinstance(adapter, CommandAdapter) else nullcontext(True)
        try:
            with slot as available:
                if observe and not available:
                    observe()
                progressed = available and _serve_once(agent, adapter, log, observe)
        except RemoteError as exc:
            # A remote mailbox can restart while the worker is between jobs.
            if once or not exc.retryable:
                raise
            if observe:
                observe()
            log(f'{now()} mailbox poll failed; retrying')
            progressed = False
        if once:
            return
        if not progressed:
            time.sleep(interval_s)


# ---- command line ----------------------------------------------------------------------
def _files(values):
    result = {}
    for value in values or []:
        name, _, path = value.partition('=')
        if not path:
            raise SystemExit('--file takes NAME=PATH')
        result[name] = Path(path)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(prog='lab-agent', description='Work lab requests from the factory lab mailbox.')
    parser.add_argument('--mailbox', help='mailbox directory or http(s):// address (default: $FACTORY_LAB_MAILBOX or $FACTORY_HOME/lab-mailbox)')
    parser.add_argument('--token', help='token for an HTTP mailbox (default: $FACTORY_LAB_TOKEN or $FACTORY_LAB_TOKEN_FILE)')
    parser.add_argument('--state', help='where this lab agent keeps its own state and work (default: <mailbox>/lab-state, or ~/.jiuwenswarm-factory/lab-agent for an HTTP mailbox)')
    parser.add_argument('--lab', default=os.environ.get('FACTORY_LAB_NAME', 'operator'), help='this lab agent\'s name')
    parser.add_argument('--profile', help='only take requests for this lab profile, for example spark-gb10')
    parser.add_argument('--cache', help='verified blob cache (default: the mailbox cache for a directory mailbox, '
                                        'else $FACTORY_LAB_BLOB_CACHE or ~/.jiuwenswarm-factory/lab-blobs)')
    sub = parser.add_subparsers(dest='command', required=True)
    inbox = sub.add_parser('inbox', help='list open requests and open questions')
    inbox.add_argument('--all', action='store_true')
    sub.add_parser('queue', help='list published, unclaimed deliveries in receipt order, including held deliveries')
    hold = sub.add_parser('hold', help='hold a pending delivery while a prerequisite is unavailable')
    hold.add_argument('request_id')
    hold.add_argument('--reason', required=True)
    release = sub.add_parser('release', help='mark a pending delivery ready again at its original queue position')
    release.add_argument('request_id')
    fetch = sub.add_parser('fetch', help='download and check the shipped subjects of a request')
    fetch.add_argument('request_id')
    fetch.add_argument('--load', action='store_true', help='docker load image archives after checking them')
    fetch.add_argument('--build', action='store_true', help='assemble source bundles into images on this machine')
    admit_cmd = sub.add_parser('admit', help='stage and check the release of a request; print the admission receipt')
    admit_cmd.add_argument('request_id')
    admit_cmd.add_argument('--verify', action='store_true', help='rehash every cached blob first')
    for name in ('show', 'accept', 'reject', 'progress', 'fail', 'cancelled'):
        command = sub.add_parser(name)
        command.add_argument('request_id')
        if name != 'show':
            command.add_argument('--note' if name in {'accept', 'progress', 'cancelled'} else '--reason',
                                 required=name in {'reject', 'fail', 'progress'})
    diagnosis = sub.add_parser('request-diagnosis', help='ask RSI to investigate a posted Lab report')
    diagnosis.add_argument('request_id')
    diagnosis.add_argument('--run-id', required=True)
    diagnosis.add_argument('--report-sha256', required=True)
    diagnosis.add_argument('--question', required=True)
    answer = sub.add_parser('answer', help='answer a question')
    answer.add_argument('request_id')
    answer.add_argument('question')
    answer.add_argument('--text', required=True)
    answer.add_argument('--data', help='JSON value to include')
    answer.add_argument('--file', action='append', help='NAME=PATH to attach')
    report = sub.add_parser('report', help='check and post the report')
    report.add_argument('request_id')
    report.add_argument('report', help='report JSON; identity fields are filled in')
    report.add_argument('--file', action='append', help='NAME=PATH to attach')
    report.add_argument('--check', action='store_true', help='only check, do not post')
    run = sub.add_parser('serve', help='run a stand-in lab agent')
    run.add_argument('--adapter', choices=['operator', 'queue', 'command'], default='operator')
    run.add_argument('--command', dest='lab_command', help='for --adapter command: COMMAND {package} {output}')
    run.add_argument('--home', help='for --adapter queue: the factory home (default $FACTORY_HOME)')
    run.add_argument('--load-images', action='store_true', help='for --adapter command: docker load shipped images first')
    run.add_argument('--build-sources', action='store_true', help='for --adapter command: assemble shipped source bundles first')
    run.add_argument('--recover-command', help='for --adapter command: clean interrupted resources for {request_id}')
    run.add_argument('--preflight-command', help='for --adapter command: check prerequisites before claim with {package}')
    run.add_argument('--verify-blobs', action='store_true', help='for --adapter command: rehash cached release blobs before admission')
    run.add_argument('--once', action='store_true')
    run.add_argument('--interval', type=float, default=10.0)
    args = parser.parse_args(argv)
    spec = args.mailbox or os.environ.get('FACTORY_LAB_MAILBOX') or default_root(args.home if args.command == 'serve' else None)
    mailbox = open_mailbox(spec, token=args.token)
    remote = str(spec).startswith(('http://', 'https://'))
    state = Path(args.state).expanduser() if args.state else (
        Path('~/.jiuwenswarm-factory/lab-agent').expanduser() if remote else Path(spec).expanduser())
    kind = args.adapter if args.command == 'serve' and args.adapter != 'operator' else 'operator'
    agent = LabAgent(mailbox, args.lab, kind, args.profile, cache=args.cache, state=state / 'lab-agent-state' / args.lab)
    exit_code = 0
    try:
        if args.command == 'inbox':
            result = agent.inbox(args.all)
        elif args.command == 'queue':
            snapshot = mailbox.delivery_queue_snapshot() if remote else dict(deliveries=mailbox.delivery_queue())
            unavailable = snapshot.get('unavailable_targets', [])
            result = []
            for row in snapshot['deliveries']:
                if row['state'] != 'requested':
                    continue
                if args.profile:
                    if 'lab_profile' in row:
                        if row['lab_profile'] not in (None, args.profile):
                            continue
                    elif row.get('target_id') in unavailable or not agent.matches(mailbox.package(row['request_id'])):
                        continue
                result.append(row)
            if unavailable:
                print(json.dumps(dict(warning='Delivery queue could not be refreshed for some targets',
                                      unavailable_targets=unavailable)), file=sys.stderr)
                exit_code = 2
        elif args.command == 'hold':
            result = mailbox.set_delivery_readiness(args.request_id, False, args.reason)
        elif args.command == 'release':
            result = mailbox.set_delivery_readiness(args.request_id, True)
        elif args.command == 'show':
            result = agent.show(args.request_id)
        elif args.command == 'fetch':
            result = agent.fetch(args.request_id, args.load, args.build)
        elif args.command == 'admit':
            result = agent.admit(args.request_id, verify=args.verify)
        elif args.command == 'accept':
            result = agent.accept(args.request_id, args.note)
        elif args.command == 'reject':
            result = agent.reject(args.request_id, args.reason)
        elif args.command == 'progress':
            result = agent.progress(args.request_id, args.note)
        elif args.command == 'fail':
            result = agent.fail(args.request_id, args.reason)
        elif args.command == 'cancelled':
            result = agent.cancelled(args.request_id, args.note or 'cancelled as the factory asked')
        elif args.command == 'request-diagnosis':
            result = agent.request_diagnosis(args.request_id, args.run_id, args.report_sha256, args.question)
        elif args.command == 'answer':
            result = agent.answer(args.request_id, args.question, args.text,
                                  json.loads(args.data) if args.data else None, _files(args.file))
        elif args.command == 'report':
            body = json.loads(Path(args.report).read_text())
            if args.check:
                problems = agent.check_report(args.request_id, body, _files(args.file))
                result = dict(valid=not problems, problems=problems)
            else:
                result = agent.report(args.request_id, body, _files(args.file))
        else:
            adapter = None
            if args.adapter == 'queue':
                from .telemetry import home_path
                home = home_path(args.home)
                adapter = QueueAdapter(home, state / 'lab-state' / args.lab)
            elif args.adapter == 'command':
                if not args.lab_command:
                    raise SystemExit('--adapter command needs --command')
                adapter = CommandAdapter(args.lab_command, state / 'lab-work' / args.lab, load_images=args.load_images,
                                         build_sources=args.build_sources, verify_blobs=args.verify_blobs,
                                         recover_command=args.recover_command, preflight_command=args.preflight_command)
            serve(agent, adapter, args.once, args.interval)
            return 0
    except (MailboxError, ValueError, NotImplementedError) as exc:
        print(json.dumps(dict(error=str(exc))), file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return exit_code


if __name__ == '__main__':
    sys.exit(main())

"""The lab mailbox (``factory.lab-mailbox/1``): how the factory and a lab agent talk.

One directory per lab request::

    <root>/requests/<request_id>/package.json         the sealed lab package (written once)
    <root>/requests/<request_id>/messages/<from>-<seq>.json
    <root>/requests/<request_id>/files/<sha256>        content-addressed attachments
    <root>/blobs/sha256/<sha256>                       manager-wide verified blob cache

Each side only ever creates its own message files (``factory-000001.json``,
``lab-000001.json``) and never rewrites one, so the directory can be copied or synced
between machines in both directions without conflicts. A message becomes visible only
when complete: it is written to a temporary name and then hard-linked into place, which
fails if the name is taken.

Message types by sender:

    factory  request, question, cancel
    lab      accepted, rejected, progress, answer, report, request_diagnosis, failed, cancelled

The state of a request is folded from the lab's messages in order, plus whether the
factory asked to cancel. Questions and answers never change the state, and can be sent
at any time, including after the report.

Attachments live once in a blob cache shared by every request (``blobstore``): a request's
``files/<sha256>`` is a hard link to the cached blob, so the same bytes sent under another
request, or sent again, are never stored or moved twice. A request whose package carries a
release (``factory.release/1``) may also read and write the release's blobs by digest
(``blobs_missing``, ``blob_upload``, ``blob_download``); a digest the package does not name is
refused, so the cache is shared but every read is authorized by a request.

The same mailbox can be reached over HTTP (``lab_http``): ``open_mailbox`` returns a local
``Mailbox`` for a directory and a ``RemoteMailbox`` for an ``http(s)://`` address, and both
offer the same methods.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import threading

from .blobstore import BlobError, BlobStore, _fsync_dir

FORMAT = 'factory.lab-mailbox/1'
MESSAGE = 'factory.lab-message/1'
SENDERS = {'factory': {'request', 'question', 'cancel'},
           'lab': {'accepted', 'rejected', 'progress', 'answer', 'report', 'request_diagnosis', 'failed', 'cancelled'},
           'rsi': {'diagnosis_advisory'}}
TERMINAL = {'rejected', 'reported', 'failed', 'cancelled'}
# lab message type -> (states it may follow, resulting state)
LAB_TRANSITIONS = {
    'accepted': ({'requested', 'cancel_requested'}, 'accepted'),
    'rejected': ({'requested', 'cancel_requested'}, 'rejected'),
    'progress': ({'accepted', 'running', 'cancel_requested'}, 'running'),
    'report': ({'accepted', 'running', 'cancel_requested'}, 'reported'),
    'failed': ({'requested', 'accepted', 'running', 'cancel_requested'}, 'failed'),
    'cancelled': ({'requested', 'accepted', 'running', 'cancel_requested'}, 'cancelled'),
}
NAME = re.compile(r'^(factory|lab|rsi)-(\d{6})\.json$')
REQUEST_ID = re.compile(r'^labreq-[a-f0-9]{16,64}$')
SHA256 = re.compile(r'^[a-f0-9]{64}$')
FILE_NAME = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$')
BLOCK = 1 << 20


class MailboxError(ValueError):
    pass


class QueueClaimError(MailboxError):
    """Another consumer or a preparation hold prevented this claim."""


def now():
    return datetime.now(timezone.utc).isoformat()


def legacy_request_id_for(task_id, package_id, idem_key):
    """M2-era mailbox identity derived from (task_id, package_id, idem_key)."""
    if (not isinstance(task_id, str) or not task_id
            or not isinstance(package_id, str) or not package_id
            or not isinstance(idem_key, str) or not idem_key):
        raise ValueError('task_id, package_id, and idem_key are required')
    seed = f'{task_id}\0{package_id}\0{idem_key}'
    return 'labreq-' + hashlib.sha256(seed.encode()).hexdigest()[:24]


def request_id_for(task_id, package_id=None, idem_key=None, *, run_id=None):
    """The mailbox identity of a particular Factory send.

    When `run_id` is supplied, derives from (task_id, run_id, idem_key).
    Without `run_id`, preserves M2's (task_id, package_id, idem_key) formula when
    `package_id` is provided, or (task_id, idem_key) for 2-argument calls.
    """
    if idem_key is None:
        idem_key = package_id
        package_id = None
    if not isinstance(task_id, str) or not task_id or not isinstance(idem_key, str) or not idem_key:
        raise ValueError('task_id and idem_key are required')
    if run_id:
        seed = f'{task_id}\0{run_id}\0{idem_key}'
    elif isinstance(package_id, str) and package_id:
        seed = f'{task_id}\0{package_id}\0{idem_key}'
    else:
        seed = f'{task_id}\0{idem_key}'
    return 'labreq-' + hashlib.sha256(seed.encode()).hexdigest()[:24]


def default_root(home=None):
    configured = os.environ.get('FACTORY_LAB_MAILBOX')
    if configured:
        return Path(configured).expanduser()
    from .telemetry import home_path
    return home_path(home) / 'lab-mailbox'


def manager_url():
    """The configured lab manager endpoint (``$FACTORY_LAB_MANAGER_URL``), or None.

    A factory that has one never falls back to a local directory: a different
    ``$FACTORY_LAB_MAILBOX`` alongside it is a configuration error, not a choice.
    """
    url = (os.environ.get('FACTORY_LAB_MANAGER_URL') or '').strip().rstrip('/')
    if not url:
        return None
    if not url.startswith(('http://', 'https://')):
        raise ValueError('FACTORY_LAB_MANAGER_URL must be an http(s):// address')
    other = (os.environ.get('FACTORY_LAB_MAILBOX') or '').strip().rstrip('/')
    if other and other != url:
        raise ValueError('FACTORY_LAB_MANAGER_URL and FACTORY_LAB_MAILBOX name different lab endpoints; set one')
    return url


def open_mailbox(spec=None, home=None, token=None):
    """A mailbox for a directory or an ``http(s)://`` address.

    Default: the lab manager endpoint (``$FACTORY_LAB_MANAGER_URL``), else
    ``$FACTORY_LAB_MAILBOX``, else a directory in the factory home (development).
    """
    spec = str(spec or manager_url() or os.environ.get('FACTORY_LAB_MAILBOX') or default_root(home))
    if spec.startswith(('http://', 'https://')):
        from .lab_http import RemoteMailbox
        return RemoteMailbox(spec, token)
    return Mailbox(spec)


def sha256_file(path):
    digest, size = hashlib.sha256(), 0
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(BLOCK), b''):
            digest.update(block)
            size += len(block)
    return digest.hexdigest(), size


def fold(request_id, messages, invalid=()):
    """The thread of a request from its messages: state, answers and open questions."""
    state, ignored, answered = 'requested', [], {}
    cancel = False
    lab = sorted((m for m in messages if m['sender'] == 'lab'), key=lambda m: m['seq'])
    for message in [m for m in messages if m['sender'] == 'factory'] + lab:
        kind = message['type']
        if message['sender'] == 'factory':
            cancel = cancel or kind == 'cancel'
            continue
        if kind == 'answer':
            question = message['body'].get('question')
            if question and question not in answered:
                answered[question] = message['id']
            continue
        if kind == 'request_diagnosis':
            continue  # A question for RSI never changes the Lab's independent verdict.
        allowed, result = LAB_TRANSITIONS[kind]
        current = 'cancel_requested' if cancel and state in {'requested', 'accepted', 'running'} else state
        if current in allowed:
            state = result
        else:
            ignored.append(dict(id=message['id'], reason=f'{kind} is not allowed while {current}'))
    if cancel and state not in TERMINAL:
        state = 'cancel_requested'
    questions = [m['id'] for m in messages if m['type'] == 'question']
    return dict(request_id=request_id, state=state, messages=messages, invalid=list(invalid), ignored=ignored,
                answered=answered, open_questions=[q for q in questions if q not in answered])


def request_published(thread):
    """The sender posts this message after transferring the sealed payload."""
    return any(m['sender'] == 'factory' and m['type'] == 'request' for m in thread['messages'])


def check_report_destination(request_id, package, body):
    """Reject a report explicitly addressed to another delivery before consuming this one's slot."""
    expected = {'request_id': request_id, 'package_id': package.get('package_id'),
                'lab_task_id': (package.get('lab_task') or {}).get('lab_task_id')}
    for key, value in expected.items():
        if key in body and body[key] != value:
            raise MailboxError(f'Report {key} differs from the originating delivery')


def check_message(sender, kind, body, thread):
    """Raise unless ``sender`` may post ``kind`` on a request in this thread."""
    if sender not in SENDERS or kind not in SENDERS[sender]:
        raise MailboxError(f'{sender} may not send {kind}')
    if not isinstance(body, (dict, type(None))):
        raise MailboxError('Message body must be an object')
    state = thread['state']
    if sender == 'factory':
        if kind == 'request' and request_published(thread):
            raise MailboxError('The request message is already posted')
        if kind != 'request' and not request_published(thread):
            raise MailboxError('Post the request first')
        if kind == 'cancel' and state in TERMINAL:
            raise MailboxError(f'Request is already {state}')
    elif not request_published(thread):
        raise MailboxError('Wait for the factory request message before acting on the package')
    elif sender == 'rsi':
        report = diagnosis_report(thread)
        allowed_keys = {'diagnosis_key', 'report_sha256', 'advisory', 'proposed_fix', 'confidence', 'run_id'}
        required_keys = {'diagnosis_key', 'report_sha256', 'advisory'}
        expected_digests = (
            {
                hashlib.sha256((canonical(report) + '\n').encode()).hexdigest(),
                hashlib.sha256(canonical(report['body']).encode()).hexdigest(),
            }
            if report else set()
        )
        proposed_fix = body.get('proposed_fix') if isinstance(body, dict) else None
        confidence = body.get('confidence') if isinstance(body, dict) else None
        run_id = body.get('run_id') if isinstance(body, dict) else None
        valid_confidence = (
            confidence is None
            or (isinstance(confidence, str) and len(confidence.strip()) <= 64)
            or (isinstance(confidence, (int, float)) and not isinstance(confidence, bool) and 0.0 <= float(confidence) <= 1.0)
        )
        if (not report or not isinstance(body, dict)
                or not required_keys.issubset(body) or set(body) - allowed_keys
                or body.get('report_sha256') not in expected_digests
                or not isinstance(body.get('diagnosis_key'), str)
                or not 1 <= len(body['diagnosis_key'].strip()) <= 128
                or not isinstance(body.get('advisory'), str)
                or not 1 <= len(body['advisory'].strip()) <= 2000
                or (proposed_fix is not None and (not isinstance(proposed_fix, str) or len(proposed_fix) > 2000))
                or (run_id is not None and (not isinstance(run_id, str) or len(run_id.strip()) > 128))
                or not valid_confidence):
            raise MailboxError('Diagnosis advisory needs a posted report, matching report_sha256, diagnosis_key, and advisory text')
    elif kind == 'request_diagnosis':
        report = diagnosis_report(thread)
        if (not report or not isinstance(body, dict) or set(body) != {'run_id', 'report_sha256', 'question'}
                or not isinstance(body['run_id'], str) or not re.fullmatch('[a-f0-9]{24}', body['run_id'])
                or body['report_sha256'] != hashlib.sha256((canonical(report) + '\n').encode()).hexdigest()
                or not isinstance(body['question'], str) or not 1 <= len(body['question'].strip()) <= 600):
            raise MailboxError('Diagnosis needs a posted report, its exact digest, a Factory run and a question')
    elif kind == 'answer':
        question = (body or {}).get('question')
        if question not in {m['id'] for m in thread['messages'] if m['type'] == 'question'}:
            raise MailboxError('An answer must name a question id of this request')
        if question in thread['answered']:
            raise MailboxError('That question is already answered')
    else:
        allowed, _ = LAB_TRANSITIONS[kind]
        if state not in allowed:
            raise MailboxError(f'A lab cannot send {kind} while the request is {state}')


def diagnosis_report(thread):
    if thread['state'] == 'reported':
        ignored = {entry['id'] for entry in thread['ignored']}
        return next((m for m in thread['messages'] if m['sender'] == 'lab'
                     and m['type'] == 'report' and m['id'] not in ignored), None)


def diagnosis_advisories(thread):
    """Advisory-only replies posted by RSI on a reported thread (never mutate Lab verdict/state)."""
    return [m for m in thread['messages'] if m['sender'] == 'rsi' and m['type'] == 'diagnosis_advisory']


def diagnosis_inbox(thread, after=0):
    report = diagnosis_report(thread)
    if not report:
        return dict(requests=[])
    requests = [dict(message_id=m['id'], **{k: m['body'].get(k) for k in ('run_id', 'report_sha256', 'question')})
                for m in thread['messages'] if m['sender'] == 'lab' and m['type'] == 'request_diagnosis'
                and m['seq'] > max(after, report['seq'])]
    return dict(requests=requests, report=canonical(report) + '\n') if requests else dict(requests=[])


def check_reference(reference):
    if (not isinstance(reference, dict) or not FILE_NAME.fullmatch(str(reference.get('name', '')))
            or not SHA256.fullmatch(str(reference.get('sha256', '')))
            or not isinstance(reference.get('size'), int) or reference['size'] < 0):
        raise MailboxError('A file reference needs name, sha256 and size')


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)


def _install(directory, name, data):
    """Create ``directory/name`` with ``data`` only if the name is free; never overwrite."""
    directory.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=directory, prefix='.pending-')
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, directory / name)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _stamp(path):
    # A file counts as checked only while its size and modification time stay the same.
    status = os.stat(path)
    return str(path), status.st_size, status.st_mtime_ns


class Mailbox:
    def __init__(self, root):
        self.root = Path(root).expanduser().resolve()
        self._verified = set()
        self.blobs = BlobStore(self.root / 'blobs')
        self._release_blobs = {}

    # ---- layout -----------------------------------------------------------------------
    def _dir(self, request_id):
        if not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
            raise MailboxError('Invalid lab request id')
        return self.root / 'requests' / request_id

    def requests(self):
        base = self.root / 'requests'
        if not base.is_dir():
            return []
        return sorted(p.name for p in base.iterdir() if REQUEST_ID.fullmatch(p.name) and (p / 'package.json').is_file())

    def device(self):
        """Keep the observation timestamp visible, even after the worker stops."""
        from .lab_device import DEVICE_TTL_S, observation_time

        try:
            device = json.loads((self.root / 'device.json').read_text(encoding='utf-8'))
            age = (datetime.now(timezone.utc) - observation_time(device)).total_seconds()
        except (OSError, ValueError):
            return None
        if not 0 <= age <= DEVICE_TTL_S:
            device['busy'] = True
        return device

    def publish_device(self, device):
        from .contract_v2 import _atomic_write
        from .lab_device import DEVICE_TTL_S, observation_time

        stamp = observation_time(device)
        with self._queue_transaction():
            current = self.device()
            now_utc = datetime.now(timezone.utc)
            if not 0 <= (now_utc - stamp).total_seconds() <= DEVICE_TTL_S:
                raise MailboxError('Device observation is outside the freshness window')
            if current and stamp <= observation_time(current) <= now_utc:
                if device == current:
                    return
                raise MailboxError('Device observation is out of order')
            _atomic_write(self.root / 'device.json', device)

    def queued_requests(self):
        """Durable published, non-terminal requests in accepted/created order across restarts."""
        found = []
        for request_id in self.requests():
            thread = self.thread(request_id)
            if not request_published(thread) or thread['state'] in TERMINAL:
                continue
            posted = next(m for m in thread['messages'] if m['sender'] == 'factory' and m['type'] == 'request')
            msg_path = self._dir(request_id) / 'messages' / f"{posted['id']}.json"
            try:
                mtime_ns = msg_path.stat().st_mtime_ns
            except OSError:
                mtime_ns = 0
            found.append((posted['at'], mtime_ns, request_id))
        found.sort()
        return [request_id for _, _, request_id in found]

    @contextmanager
    def _queue_transaction(self):
        # This database belongs to the receiving mailbox. Its transaction serializes
        # publication/claim decisions across processes as well as HTTP threads.
        self.root.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.root / 'delivery-queue.sqlite', timeout=30)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute('BEGIN IMMEDIATE')
            if db.execute('PRAGMA user_version').fetchone()[0] == 0:
                db.execute("""CREATE TABLE deliveries (
                    receipt_sequence INTEGER PRIMARY KEY, request_id TEXT UNIQUE NOT NULL,
                    package_id TEXT, origin TEXT NOT NULL,
                    readiness TEXT NOT NULL DEFAULT 'ready', reason TEXT NOT NULL DEFAULT '')""")
                db.execute('CREATE TABLE publishing (request_id TEXT PRIMARY KEY)')
                self._recover_deliveries(db, scan=True)
                db.execute('PRAGMA user_version=1')
            yield db

    def _record_delivery(self, db, request_id):
        # A damaged legacy package remains visible for inspection via the normal
        # request interface; missing metadata must not poison other deliveries.
        package_id, origin = None, '{}'
        try:
            package = self.package(request_id)
            if isinstance(package, dict):
                if isinstance(package.get('package_id'), str):
                    package_id = package['package_id'].encode('utf-8').decode('utf-8')
                if isinstance(package.get('origin'), dict):
                    origin = json.dumps(package['origin'], allow_nan=False)
        except (OSError, ValueError):
            pass  # Missing or malformed metadata does not prevent the other rows being read.
        db.execute('INSERT INTO deliveries(request_id, package_id, origin) VALUES (?, ?, ?)',
                   (request_id, package_id, origin))
        db.execute('DELETE FROM publishing WHERE request_id = ?', (request_id,))

    def _recover_deliveries(self, db, *, scan=False):
        # A committed publication intent precedes message installation, so a crash
        # before the queue transaction commits is recoverable without scanning the
        # entire mailbox on each send. Directory sync imports are discovered on poll.
        if scan:
            known = {row[0] for row in db.execute('SELECT request_id FROM deliveries')}
            directory = self.root / 'requests'
            paths = directory.iterdir() if directory.is_dir() else ()
            candidates = (p.name for p in paths if REQUEST_ID.fullmatch(p.name) and p.name not in known)
        else:
            candidates = (row[0] for row in db.execute('SELECT request_id FROM publishing'))
        missing = []
        for request_id in candidates:
            try:
                if not (self._dir(request_id) / 'package.json').is_file():
                    continue
                message = self.latest(request_id, 'request')
            except (OSError, ValueError, TypeError):
                continue  # One unreadable directory must not block unrelated work.
            if message:
                missing.append((message['at'], request_id))
        # Only historical directory-only messages lack a receiver-issued sequence.
        for _, request_id in sorted(missing):
            self._record_delivery(db, request_id)

    @staticmethod
    def _delivery_row(row, thread):
        delivery = dict(dict(row), origin=json.loads(row['origin']), state=thread['state'],
                        open_questions=thread['open_questions'])
        body = next(m['body'] for m in thread['messages'] if m['type'] == 'request')
        if 'lab_profile' in body and (body['lab_profile'] is None or isinstance(body['lab_profile'], str)):
            delivery['lab_profile'] = body['lab_profile']
        return delivery

    def delivery_receipt(self, request_id):
        """Read the committed queue receipt for an acknowledged publication."""
        with self._queue_transaction() as db:
            row = db.execute('SELECT * FROM deliveries WHERE request_id = ?', (request_id,)).fetchone()
        if row is not None:
            thread = self.thread(request_id)
            if request_published(thread):
                return self._delivery_row(row, thread)
        return None

    def delivery_queue(self):
        """Published deliveries in durable receiver order, with their current thread state."""
        with self._queue_transaction() as db:
            self._recover_deliveries(db, scan=True)
            rows = list(db.execute('SELECT * FROM deliveries ORDER BY receipt_sequence'))
        result = []
        for row in rows:
            try:
                thread = self.thread(row['request_id'])
            except (OSError, ValueError, TypeError):
                continue
            if request_published(thread):
                result.append(self._delivery_row(row, thread))
        return result

    def set_delivery_readiness(self, request_id, ready, reason=''):
        """Hold or release a published delivery before an Agent claims it."""
        self._dir(request_id)
        if type(ready) is not bool or not isinstance(reason, str) or len(reason) > 500:
            raise MailboxError('Readiness needs a boolean ready and a reason of at most 500 characters')
        if not ready and not reason.strip():
            raise MailboxError('A preparation hold requires a reason')
        with self._queue_transaction() as db:
            thread = self.thread(request_id)
            if not request_published(thread) or thread['state'] != 'requested':
                raise MailboxError('Only a published, unclaimed request can change preparation readiness')
            row = db.execute('SELECT * FROM deliveries WHERE request_id = ?', (request_id,)).fetchone()
            if row is None:
                self._recover_deliveries(db, scan=True)
            db.execute('UPDATE deliveries SET readiness = ?, reason = ? WHERE request_id = ?',
                       ('ready' if ready else 'waiting_prep', reason, request_id))
            row = db.execute('SELECT * FROM deliveries WHERE request_id = ?', (request_id,)).fetchone()
            if row is None:
                raise MailboxError('Unknown lab request')
            return self._delivery_row(row, thread)

    def close_if_unclaimed(self, request_id):
        """Permanently fence a delivery here before the factory sends it elsewhere.

        Publication and claim take this same cross-process lock. Fence even a missing
        request since a prior publication could still be in flight.
        """
        directory = self._dir(request_id)
        fence = directory / 'closed-unclaimed'
        with self._queue_transaction() as db:
            thread = self.thread(request_id)
            if thread['invalid'] or thread['ignored'] or any(m['type'] == 'accepted' for m in thread['messages']):
                return False
            if not fence.is_file():
                if thread['state'] != 'requested':
                    return False
                # A human can place a hold between the Manager's last readiness
                # read and this transaction. Only a worker preflight may move it.
                held = db.execute("SELECT reason FROM deliveries WHERE request_id=? AND readiness='waiting_prep'",
                                  (request_id,)).fetchone()
                if held and not held['reason'].startswith('Target configuration: '):
                    return False
                _install(directory, fence.name, b'')
            if request_published(thread) and thread['state'] == 'requested':
                self._append(request_id, 'factory', 'cancel', dict(reason='Delivery closed before claim'), ())
            if request_published(thread):
                _fsync_dir(directory / 'messages')
            else:
                db.execute('DELETE FROM publishing WHERE request_id = ?', (request_id,))
            for parent in (directory, directory.parent, self.root):
                _fsync_dir(parent)
            return True

    # ---- writing ----------------------------------------------------------------------
    def open_request(self, request_id, package):
        """Write the package once. Re-opening with the same package is a no-op."""
        directory = self._dir(request_id)
        data = (canonical(package) + '\n').encode('utf-8')
        target = directory / 'package.json'
        if target.is_file():
            if target.read_bytes() != data:
                raise MailboxError('Lab request id already names a different package')
            return False
        try:
            _install(directory, 'package.json', data)
        except FileExistsError:
            if target.read_bytes() != data:
                raise MailboxError('Lab request id already names a different package') from None
            return False
        return True

    def package(self, request_id):
        path = self._dir(request_id) / 'package.json'
        if not path.is_file():
            raise MailboxError('Unknown lab request')
        return json.loads(path.read_text(encoding='utf-8'))

    def attach(self, request_id, source, name, media_type='application/octet-stream', sha256=None):
        """Store a file once in the blob cache (one pass), link it to the request; return its reference."""
        if not FILE_NAME.fullmatch(name or ''):
            raise MailboxError('Invalid attachment name')
        self._dir(request_id)
        try:
            sha, size = self.blobs.put_file(source, sha256)
        except BlobError as exc:
            raise MailboxError(str(exc)) from None
        self._link(request_id, sha)
        return dict(name=name, sha256=sha, size=size, media_type=media_type)

    def _link(self, request_id, sha256):
        files = self._dir(request_id) / 'files'
        files.mkdir(parents=True, exist_ok=True)
        target = files / sha256
        if not target.exists():
            try:
                os.link(self.blobs.path(sha256), target)
            except FileExistsError:
                pass
            except OSError:
                import shutil
                shutil.copyfile(self.blobs.path(sha256), target)
        self._verified.add(_stamp(target))
        return target

    def adopt(self, request_id, sha256):
        """Link an already cached blob to this request (no bytes move). Returns its size or None."""
        if not SHA256.fullmatch(sha256 or ''):
            raise MailboxError('Invalid file digest')
        size = self.blobs.size(sha256)
        if size is None:
            return None
        self._link(request_id, sha256)
        return size

    def file_size(self, request_id, sha256):
        """Size of a stored attachment, or None. A partial upload is not stored."""
        if not SHA256.fullmatch(sha256 or ''):
            raise MailboxError('Invalid file digest')
        path = self._dir(request_id) / 'files' / sha256
        return path.stat().st_size if path.is_file() else None

    def partial_size(self, request_id, sha256):
        if not SHA256.fullmatch(sha256 or ''):
            raise MailboxError('Invalid file digest')
        self._dir(request_id)
        return self.blobs.partial_size(sha256)

    def receive(self, request_id, sha256, size, offset, stream, length, limit=None):
        """Append ``length`` bytes at ``offset`` of an upload; install it once complete.

        Uploads resume: a client asks for ``partial_size`` and sends the rest. The bytes are
        hashed as they arrive and installed in the blob cache only when the whole content hashes
        to ``sha256``; then the request links to it. Returns the bytes received so far.
        """
        if self.file_size(request_id, sha256) is not None:
            return size
        if not isinstance(size, int) or size < 0 or (limit is not None and size > limit):
            raise MailboxError('File size is missing or over the limit')
        try:
            have = self.blobs.receive(sha256, size, offset, stream, length)
        except BlobError as exc:
            raise MailboxError(str(exc)) from None
        if have == size:
            self._link(request_id, sha256)
        return have

    # ---- release blobs (authorized per request) ----------------------------------------------
    def release_blobs(self, request_id):
        """Descriptors of the blobs the request's release (or v2 package) names, by digest."""
        package = self.package(request_id)
        if package.get('schema') == 'factory.lab-package/2':
            found = {}
            ce = package.get('compiled_engine') or {}
            for key, role, name in (
                ('archive', 'engine-archive', 'compiled-engine.tar'),
                ('builder_receipt', 'builder-receipt', 'builder-receipt.json'),
            ):
                desc = ce.get(key)
                if isinstance(desc, dict) and isinstance(desc.get('sha256'), str) and SHA256.fullmatch(desc['sha256']):
                    sz = desc.get('size')
                    if type(sz) is int and sz > 0:
                        found[desc['sha256']] = dict(name=name, sha256=desc['sha256'], size=sz, role=role)
            model = (package.get('lab_task') or {}).get('model') or {}
            pm_sha = model.get('pack_manifest_sha256')
            pm_size = model.get('pack_manifest_size')
            if isinstance(pm_sha, str) and SHA256.fullmatch(pm_sha) and type(pm_size) is int and pm_size > 0:
                found[pm_sha] = dict(name='pack-manifest.json', sha256=pm_sha, size=pm_size, role='pack-manifest')
                if self.blobs.has(pm_sha, pm_size):
                    try:
                        pm_doc = json.loads(self.blobs.path(pm_sha).read_bytes().decode('utf-8'))
                    except Exception:
                        pm_doc = {}
                    if isinstance(pm_doc, dict) and (pm_doc.get('format') or pm_doc.get('schema')) == 'factory.pack-manifest/1':
                        for entry in pm_doc.get('files') or pm_doc.get('members') or []:
                            if (isinstance(entry, dict) and isinstance(entry.get('sha256'), str)
                                    and SHA256.fullmatch(entry['sha256'])):
                                f_size = entry.get('bytes') if type(entry.get('bytes')) is int else entry.get('size')
                                if type(f_size) is int and f_size >= 0:
                                    found.setdefault(entry['sha256'], dict(
                                        name=str(entry.get('name') or entry['sha256'][:16]),
                                        sha256=entry['sha256'],
                                        size=f_size,
                                        role='pack',
                                    ))
                                for part in entry.get('parts') or []:
                                    if (isinstance(part, dict) and isinstance(part.get('sha256'), str)
                                            and SHA256.fullmatch(part['sha256']) and type(part.get('size')) is int):
                                        found.setdefault(part['sha256'], dict(
                                            name=f"{entry.get('name', entry['sha256'][:16])}.{part.get('role', 'part')}",
                                            sha256=part['sha256'],
                                            size=part['size'],
                                            role='pack-part',
                                        ))
            if isinstance(package.get('release'), dict):
                from .release import blobs
                for row in blobs(package['release']['document'], parts=True):
                    found.setdefault(row['sha256'], row)
            return found

        if request_id not in self._release_blobs:
            found = {}
            if isinstance(package.get('release'), dict):
                from .release import blobs
                found = {row['sha256']: row for row in blobs(package['release']['document'], parts=True)}
            self._release_blobs[request_id] = found
        return self._release_blobs[request_id]

    def _authorized(self, request_id, sha256):
        if not SHA256.fullmatch(sha256 or ''):
            raise MailboxError('Invalid blob digest')
        row = self.release_blobs(request_id).get(sha256)
        if row is None:
            raise MailboxError('Blob not named by the release of this request')
        return row

    def blobs_missing(self, request_id, wanted):
        """The named blobs the cache lacks (with bytes already staged), so a sender moves only those."""
        rows = [self._authorized(request_id, item['sha256']) for item in wanted]
        if any(row.get('role') == 'pack' for row in rows):
            self.assemble_shards(request_id)  # a shard whose parts all arrived earlier is installed (or started)
            failed = [f'{row.get("name") or row["sha256"][:16]}: {self._assembly_errors[row["sha256"]]}'
                      for row in rows if row['sha256'] in self._assembly_errors]
            if failed:
                raise MailboxError('Shards whose parts did not install: ' + '; '.join(failed))
        return self.blobs.missing(rows)

    def blob_size(self, request_id, sha256):
        self._authorized(request_id, sha256)
        return self.blobs.size(sha256)

    def blob_receive(self, request_id, sha256, size, offset, stream, length):
        row = self._authorized(request_id, sha256)
        if size != row['size']:
            raise MailboxError('Blob size differs from the release')
        try:
            have = self.blobs.receive(sha256, size, offset, stream, length)
        except BlobError as exc:
            raise MailboxError(str(exc)) from None
        if row.get('role') == 'pack-part' and have == size:
            self.assemble_shards(request_id, wait=False)
        return have

    # Assembly of a shard from its parts reads, hashes and writes the whole shard (tens of GB for a large model).
    # The HTTP server sets ``background`` so that work never runs inside a request: an upload or a blobs_missing
    # answer starts it and returns; the sender polls blobs_missing until the shards are installed.
    background = False
    _assembling: dict[str, threading.Lock] = {}  # one lock per shard digest, shared by every request thread
    _assembly_errors: dict[str, str] = {}  # shard digest -> why its parts did not install (kept until it installs)
    _assembling_guard = threading.Lock()

    def assemble_shards(self, request_id, wait=True):
        """Install every shard of the request's release whose parts are all here (pack_parts.assemble: the
        concatenation must hash to the shard digest). Returns the names of the shards not installed yet.

        One thread assembles a given shard; the others never repeat it. In ``background`` mode the assembly runs on
        its own thread and this returns at once. Otherwise, with ``wait`` a caller blocks until an assembly in
        progress ends; without it (an upload that just finished a part) that shard counts as not installed yet."""
        package = self.package(request_id)
        members = ((package.get('release') or {}).get('document') or {}).get('pack', {}).get('members', [])
        missing = []
        for member in members:
            if self.blobs.has(member['sha256'], member['size']):
                continue
            parts = member.get('parts') or []
            if not parts or not all(self.blobs.has(p['sha256'], p['size']) for p in parts):
                missing.append(member['name'])
                continue
            if self.background:
                threading.Thread(target=self._assemble_one, args=(member, False), daemon=True,
                                 name=f'assemble-{member["sha256"][:12]}').start()
                missing.append(member['name'])
            elif not self._assemble_one(member, wait):
                missing.append(member['name'])
        return missing

    def _assemble_one(self, member, wait):
        """Assemble one shard under its lock; True once it is installed. A failure is kept for blobs_missing."""
        from .pack_parts import PackError, assemble
        with self._assembling_guard:
            lock = self._assembling.setdefault(member['sha256'], threading.Lock())
        if not lock.acquire(blocking=wait):
            return False
        try:
            done = assemble(self.blobs, member)
            if done:
                self._assembly_errors.pop(member['sha256'], None)
            return done
        except PackError as exc:
            self._assembly_errors[member['sha256']] = str(exc)
            if not self.background:
                raise MailboxError(str(exc)) from None
            return False
        finally:
            lock.release()
            if self.blobs.has(member['sha256'], member['size']):
                with self._assembling_guard:
                    self._assembling.pop(member['sha256'], None)

    def blob_upload(self, request_id, descriptor, source, progress=None):
        """Local counterpart of the HTTP upload: copy a file into the cache. Returns bytes moved."""
        self._authorized(request_id, descriptor['sha256'])
        if self.blobs.has(descriptor['sha256'], descriptor['size']):
            return 0
        try:
            self.blobs.put_file(source, descriptor['sha256'])
        except BlobError as exc:
            raise MailboxError(str(exc)) from None
        if self.release_blobs(request_id)[descriptor['sha256']].get('role') == 'pack-part':
            self.assemble_shards(request_id, wait=False)
        return descriptor['size']

    def blob_download(self, request_id, descriptor, store, progress=None):
        """Local counterpart of the HTTP download: the bytes are already here, or copied once."""
        path = self.blob_path(request_id, descriptor['sha256'])
        if Path(store.root).resolve() == self.blobs.root.resolve() or store.has(descriptor['sha256'], descriptor['size']):
            return 0
        store.put_file(path, descriptor['sha256'])
        return descriptor['size']

    def blob_path(self, request_id, sha256):
        self._authorized(request_id, sha256)
        path = self.blobs.path(sha256)
        if not path.is_file():
            raise MailboxError(f'Blob {sha256[:16]} is not in the cache')
        return path

    def file_path(self, request_id, reference):
        """Path of an attachment after checking its size and digest (once per process)."""
        check_reference(reference)
        path = self._dir(request_id) / 'files' / reference['sha256']
        if not path.is_file():
            raise MailboxError(f'Attachment {reference.get("name")!r} is missing')
        key = _stamp(path)
        if key[1] != reference['size'] or key not in self._verified:
            digest, size = sha256_file(path)
            if digest != reference['sha256'] or size != reference['size']:
                raise MailboxError(f'Attachment {reference.get("name")!r} differs from its digest')
            self._verified.add(key)
        return path

    def post(self, request_id, sender, kind, body=None, files=()):
        """Append one message and return it. Checks the sender, the state and the files first."""
        directory = self._dir(request_id)
        files = tuple(files)
        publication = sender == 'factory' and kind == 'request'
        if publication and (directory / 'package.json').is_file():
            with self._queue_transaction() as db:
                # Leave recovery intents only for an admissible, fully staged send.
                if (directory / 'closed-unclaimed').is_file():
                    raise QueueClaimError('Delivery closed before claim')
                check_message(sender, kind, body, self.thread(request_id))
                self._check_post_files(request_id, files)
                canonical(dict(body=body, files=files)).encode('utf-8')
                db.execute('''INSERT OR IGNORE INTO publishing(request_id)
                              SELECT ? WHERE NOT EXISTS (SELECT 1 FROM deliveries WHERE request_id = ?)''',
                           (request_id, request_id))
        with self._queue_transaction() as db:
            thread = self.thread(request_id)
            # A Factory cancel racing with failover must never receive a successful
            # acknowledgement from a receiver which has already released this job.
            if (sender == 'factory' or (sender == 'lab' and kind == 'accepted')) and (directory / 'closed-unclaimed').is_file():
                raise QueueClaimError('Delivery closed before claim')
            if sender == 'lab' and kind == 'accepted' and request_published(thread):
                prior_claim = any(m['type'] == 'accepted' for m in thread['messages'])
                if prior_claim or thread['state'] not in LAB_TRANSITIONS['accepted'][0]:
                    raise QueueClaimError(f"A lab cannot send accepted while the request is {thread['state']}")
                row = db.execute('SELECT readiness FROM deliveries WHERE request_id = ?', (request_id,)).fetchone()
                if row is not None and row['readiness'] == 'waiting_prep':
                    raise QueueClaimError('Delivery is waiting for preparation')
            check_message(sender, kind, body, thread)
            if kind == 'report' and body and body.keys() & {'request_id', 'package_id', 'lab_task_id'}:
                check_report_destination(request_id, self.package(request_id), body)
            if publication:
                self._recover_deliveries(db)
            message = self._append(request_id, sender, kind, body, files)
            if publication and (directory / 'package.json').is_file():
                # Persist the new message link and its directory entries before
                # acknowledging the receiver's SQLite receipt.
                for parent in (directory / 'messages', directory, directory.parent, self.root):
                    _fsync_dir(parent)
                self._record_delivery(db, request_id)
            return message

    def _check_post_files(self, request_id, files):
        for reference in files:
            check_reference(reference)
            if self.file_size(request_id, reference['sha256']) != reference['size']:
                raise MailboxError(f'File {reference["name"]!r} is not uploaded to this request')

    def _append(self, request_id, sender, kind, body, files):
        self._check_post_files(request_id, files)
        directory = self._dir(request_id) / 'messages'
        for _ in range(1000):
            seq = 1 + max((int(m.group(2)) for m in map(NAME.match, os.listdir(directory))
                           if m and m.group(1) == sender), default=0) if directory.is_dir() else 1
            if kind == 'request_diagnosis':
                if files:
                    raise MailboxError('A diagnosis request cites the posted report and takes no attachments')
                existing = next((m for m in self.messages(request_id)[0] if m['sender'] == 'lab'
                                 and m['type'] == kind and m['body'] == body), None)
                if existing:
                    return existing
            if kind == 'diagnosis_advisory':
                if files:
                    raise MailboxError('A diagnosis advisory cites the posted report and takes no attachments')
                existing = next((m for m in self.messages(request_id)[0] if m['sender'] == 'rsi'
                                 and m['type'] == kind and m['body'] == body), None)
                if existing:
                    return existing
            message = dict(schema=MESSAGE, request_id=request_id, id=f'{sender}-{seq:06d}', seq=seq,
                           sender=sender, type=kind, at=now(), body=body or {}, files=list(files))
            try:
                _install(directory, f'{sender}-{seq:06d}.json', (canonical(message) + '\n').encode('utf-8'))
                return message
            except FileExistsError:
                continue
        raise MailboxError('Could not allocate a message number')

    # ---- reading ----------------------------------------------------------------------
    def messages(self, request_id):
        """All well-formed messages in posting order, and the files that are not."""
        directory = self._dir(request_id) / 'messages'
        good, bad = [], []
        if not directory.is_dir():
            return good, bad
        for name in sorted(os.listdir(directory)):
            match = NAME.match(name)
            if name.startswith('.'):
                continue
            if not match:
                bad.append(dict(file=name, reason='not a message file name'))
                continue
            try:
                message = json.loads((directory / name).read_text(encoding='utf-8'))
                sender, seq = match.group(1), int(match.group(2))
                if (not isinstance(message, dict) or not isinstance(message.get('at'), str)
                        or message.get('schema') != MESSAGE or message.get('request_id') != request_id
                        or message.get('sender') != sender or message.get('seq') != seq
                        or message.get('id') != f'{sender}-{seq:06d}'
                        or not isinstance(message.get('type'), str) or message['type'] not in SENDERS[sender]
                        or not isinstance(message.get('body'), dict) or not isinstance(message.get('files'), list)):
                    raise ValueError('fields do not match the file name or the message format')
                good.append(message)
            except (OSError, ValueError) as exc:
                bad.append(dict(file=name, reason=str(exc)[:200]))
        good.sort(key=lambda m: (m['at'], m['sender'] != 'factory', m['seq']))
        return good, bad

    def thread(self, request_id):
        return fold(request_id, *self.messages(request_id))

    def latest(self, request_id, kind):
        found = [m for m in self.messages(request_id)[0] if m['type'] == kind]
        return found[-1] if found else None

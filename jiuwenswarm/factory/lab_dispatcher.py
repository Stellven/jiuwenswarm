"""Persistent dispatch of profile-pinned jobs to Bluezone and Spark labs.

Workers share a SQLite database and its adjacent lock directory on one host.
Call dispatch_next repeatedly to submit work and collect remote receipts.
"""
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass, field, replace
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from typing import Callable, Literal, Protocol
from uuid import uuid4

from .gui_wave_isolation import GPU_UUID, GpuLeaseBusy, share_gpu_locks
from .lab_http import RemoteError, RemoteMailbox
from .lab_mailbox import MailboxError, canonical, manager_url, now
from .redact import sanitize
from .telemetry import home_path


BackendKind = Literal['local_bluezone', 'remote_spark']
JobState = Literal['queued', 'leased', 'running', 'completed', 'failed', 'cancelled']
ResultState = Literal['running', 'completed', 'failed', 'cancelled']
_TERMINAL = {'completed', 'failed', 'cancelled'}
_INTERRUPTED = 'Dispatcher stopped before the backend recorded a receipt'


@dataclass(frozen=True)
class LabTarget:
    target_id: str
    backend_kind: BackendKind
    gpu_ids: tuple[str, ...]
    vram_mib_per_gpu: int
    endpoint: str | None = None
    capabilities: frozenset[str] = field(default_factory=frozenset)

    def __post_init__(self):
        gpu_ids = tuple(self.gpu_ids)
        if (not self.target_id or self.backend_kind not in {'local_bluezone', 'remote_spark'}
                or not gpu_ids or not all(isinstance(gpu, str) and gpu for gpu in gpu_ids)
                or len(set(gpu_ids)) != len(gpu_ids) or self.vram_mib_per_gpu <= 0):
            raise ValueError('Lab target requires a supported backend, distinct GPU IDs and positive VRAM')
        object.__setattr__(self, 'gpu_ids', gpu_ids)
        object.__setattr__(self, 'capabilities', frozenset(self.capabilities))


@dataclass(frozen=True)
class LabJob:
    job_id: str
    campaign_id: str
    wave_id: str
    target_profile: str
    model_id: str
    priority: int
    payload: dict
    required_gpus: int
    state: JobState
    assigned_target: str | None
    assigned_gpus: tuple[str, ...]
    receipt: dict | None
    error: str | None
    created_at: str
    updated_at: str
    leased_at: str | None
    started_at: str | None
    finished_at: str | None

    @property
    def bluezone_collection_pending(self):
        return (self.target_profile == 'bluezone-sm89' and 'bluezone_wave_task' in self.payload
                and self.receipt is not None and self.receipt.get('collection_pending') is True)


@dataclass(frozen=True)
class LabResult:
    state: ResultState
    receipt: dict | None = None
    error: str | None = None
    delegated: bool = False


class LabBackend(Protocol):
    def submit(self, job: LabJob) -> LabResult:
        """Run to completion or return a running result with a durable poll receipt."""
        ...

    def poll(self, job: LabJob) -> LabResult | None:
        """Return a job update, or None while the last receipt is still current."""
        ...


class _LocalContention(GpuLeaseBusy):
    pass


class BluezoneLocalLabBackend:
    """Invoke a synchronous runner while holding the provisioned Bluezone GPU locks.

    The runner receives the assigned physical GPU UUIDs in the job and returns a
    JSON receipt or a terminal result with its receipt. Existing Bluezone code
    may acquire those same locks inside the runner on the calling thread.
    """

    def __init__(self, runner: Callable[[LabJob], dict | LabResult] | None, *, lock_dir=None):
        self.runner = runner
        self.lock_dir = lock_dir
        # A wave runner owns its staged inputs and reconciles interrupted Manager requests.
        task = getattr(runner, 'wave_task_id', None)
        self.wave_task_id = task if isinstance(task, str) and task.strip() else None
        self.replay_submission = self.wave_task_id is not None

    def accepts(self, payload):
        return payload.get('bluezone_wave_task') == self.wave_task_id

    def submit(self, job: LabJob) -> LabResult:
        if self.runner is None:
            raise ValueError('Configure a Bluezone runner before dispatching Bluezone jobs')
        if not job.assigned_gpus or not all(map(GPU_UUID.fullmatch, job.assigned_gpus)):
            raise ValueError('Bluezone execution requires GPU UUIDs from the shared lock directory or FACTORY_BLUEZONE_GPU_IDS')
        with ExitStack() as stack:
            try:
                stack.enter_context(share_gpu_locks(job.assigned_gpus, lock_dir=self.lock_dir))
            except GpuLeaseBusy as exc:
                raise _LocalContention(exc.gpu) from exc
            result = self.runner(job)
            if isinstance(result, LabResult):
                if result.state not in _TERMINAL:
                    raise ValueError('A synchronous Bluezone runner must return a terminal result')
                return result
            return LabResult('completed', result)

    def poll(self, job: LabJob) -> LabResult | None:
        return None  # The local runner always produces a terminal result in submit.


class SparkRemoteLabBackend:
    """Submit a sealed, report-producing Lab package through the existing Manager.

    Job payloads name task_id, package_id and optionally actor_node. The job ID
    is the Manager's idempotency key so an interrupted submission can resume.
    """

    replay_submission = True

    def __init__(self, endpoint=None, *, token=None, factory_home=None, mailbox=None):
        self.endpoint = endpoint
        self.token = token
        self.factory_home = home_path(factory_home)
        self.mailbox = mailbox

    @contextmanager
    def _manager(self):
        from .lab_manager import LabManager
        from .store import Store

        mailbox = self.mailbox
        if mailbox is None:
            if not self.endpoint:
                raise ValueError('Set FACTORY_LAB_MANAGER_URL to dispatch Spark jobs')
            mailbox = RemoteMailbox(self.endpoint, self.token)
        with Store(self.factory_home) as store:
            yield LabManager(store, mailbox, route='mailbox')

    @staticmethod
    def _admission(mailbox, status, package_sha256):
        """Transfer scheduling only after the Manager owns this exact package."""
        probe = getattr(mailbox, 'device_queue_sequence', None)
        if probe is None:
            return LabResult('running', status)
        receipt = dict(status)
        try:
            sequence = probe(receipt['request_id'], package_sha256)
        except (ValueError, OSError):
            # The send succeeded. Retry only the read, keeping the local slot
            # reserved in case this is a direct mailbox.
            receipt['pending_admission_sha256'] = package_sha256
            return LabResult('running', receipt)
        receipt.pop('pending_admission_sha256', None)
        if sequence is None:
            return LabResult('running', receipt)
        receipt['manager_sequence'] = sequence
        return LabResult('running', receipt, delegated=True)

    def submit(self, job: LabJob) -> LabResult:
        from .lab_manager import PACKAGE, contract_view

        task_id, package_id = job.payload['task_id'], job.payload['package_id']
        with self._manager() as manager:
            package = json.loads(manager.store.artifact_bytes(task_id, 'lab-package:' + package_id))
            if package.get('schema') != PACKAGE:
                raise ValueError('Spark dispatch requires a report-producing factory.lab-package/1')
            profile = package['lab_task'].get('constraints', {}).get('lab_profile') or contract_view(
                package['contract']['document'])['target']
            if profile != job.target_profile:
                raise ValueError('The sealed package profile differs from the queued target profile')
            try:
                status = manager.send(task_id, package_id, job.job_id, actor_node=job.payload.get('actor_node'))
            except MailboxError as exc:
                # Reconciliation wraps a failed read of an existing send receipt.
                transport = exc if isinstance(exc, RemoteError) else exc.__cause__
                if not isinstance(transport, RemoteError) or not transport.retryable:
                    raise
                # Publication may already have committed. Keep the lease and replay the same send.
                return LabResult('running', {'state': 'submission_unconfirmed'})
            receipt = sanitize(status, extra_secrets=(getattr(manager.mailbox, 'token', None),))
            return self._admission(manager.mailbox, receipt, hashlib.sha256(canonical(package).encode()).hexdigest())

    def poll(self, job: LabJob) -> LabResult | None:
        if job.receipt.get('state') == 'submission_unconfirmed':
            result = self.submit(job)
            return result if result.receipt != job.receipt else None
        request_id = job.receipt['request_id']
        with self._manager() as manager:
            # The Manager can confirm admission even when the assigned
            # worker is offline. A missing proof must not hide a final report.
            if digest := job.receipt.get('pending_admission_sha256'):
                admission = self._admission(manager.mailbox, job.receipt, digest)
                if admission.receipt != job.receipt:
                    return admission
            try:
                report = manager.report(job.payload['task_id'], request_id)
            except RemoteError as exc:
                if exc.retryable:
                    return None  # The remote job still owns its reservation.
                raise
            receipt = sanitize(report, extra_secrets=(getattr(manager.mailbox, 'token', None),))
        state = report['state']
        if state == 'reported':
            if not report['valid']:
                return LabResult('failed', receipt, 'Lab Manager rejected the returned report')
            outcome = report['report']['outcome']
            if outcome == 'completed':
                return LabResult('completed', receipt)
            return LabResult('failed', receipt, f'Lab report outcome: {outcome}')
        if state == 'cancelled':
            return LabResult('cancelled', receipt, receipt.get('note'))
        if state in {'failed', 'rejected'}:
            return LabResult('failed', receipt, receipt.get('note') or state)
        return None


_SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT NOT NULL UNIQUE,
    campaign_id TEXT NOT NULL,
    wave_id TEXT NOT NULL,
    target_profile TEXT NOT NULL,
    model_id TEXT NOT NULL,
    priority INTEGER NOT NULL,
    payload TEXT NOT NULL,
    required_gpus INTEGER NOT NULL CHECK (required_gpus > 0),
    state TEXT NOT NULL CHECK (state IN ('queued', 'leased', 'running', 'completed', 'failed', 'cancelled')),
    assigned_target TEXT,
    assigned_gpus TEXT NOT NULL DEFAULT '[]',
    receipt TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    leased_at TEXT,
    started_at TEXT,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS jobs_dispatch_order ON jobs(state, priority DESC);
CREATE TABLE IF NOT EXISTS gpu_leases (
    target_id TEXT NOT NULL,
    gpu_id TEXT NOT NULL,
    job_id TEXT NOT NULL REFERENCES jobs(job_id),
    PRIMARY KEY(target_id, gpu_id)
);
CREATE INDEX IF NOT EXISTS gpu_leases_job ON gpu_leases(job_id);
COMMIT;
"""


def _json(value):
    return json.dumps(value, allow_nan=False)


def _job_id(key):
    return hashlib.sha256(key.encode()).hexdigest()[:32]


def _job(row):
    fields = dict(row)
    for key in ('payload', 'assigned_gpus', 'receipt'):
        if fields[key] is not None:
            fields[key] = json.loads(fields[key])
    fields['assigned_gpus'] = tuple(fields['assigned_gpus'])
    return LabJob(**fields)


class HeterogeneousLabDispatcher:
    def __init__(self, db_path):
        self.db_path = Path(db_path).expanduser().resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._locks = self.db_path.with_name(self.db_path.name + '.dispatch-locks')
        self._locks.mkdir(mode=0o700, exist_ok=True)
        self._targets: dict[str, tuple[LabTarget, LabBackend]] = {}
        # SQLite's first switch to WAL can report busy without honoring its busy timeout.
        with (self._locks / 'initialize').open('a+b') as lock, self._db() as db:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            if db.execute('PRAGMA journal_mode').fetchone()[0] != 'wal':
                db.execute('PRAGMA journal_mode=WAL')
            db.executescript(_SCHEMA)

    @contextmanager
    def _db(self, *, write=False):
        with closing(sqlite3.connect(self.db_path, timeout=30)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA foreign_keys=ON')
            if write:
                db.execute('BEGIN IMMEDIATE')
            yield db

    def register_target(self, target: LabTarget, backend: LabBackend):
        """Register the target inventory and backend for this worker process."""
        existing = self._targets.setdefault(target.target_id, (target, backend))
        if existing != (target, backend):
            raise ValueError(f'Target {target.target_id} is already registered')

    def enqueue(self, campaign_id, wave_id, target_profile, model_id, payload, *, priority=0, required_gpus=1,
                idempotency_key=None) -> LabJob:
        if not all(isinstance(value, str) and value for value in (campaign_id, wave_id, target_profile, model_id)):
            raise ValueError('Campaign, wave, target profile and model IDs must be nonempty strings')
        if not isinstance(payload, dict) or type(priority) is not int:
            raise ValueError('A Lab job requires an object payload and integer priority')
        if type(required_gpus) is not int or required_gpus < 1:
            raise ValueError('required_gpus must be a positive integer')
        if target_profile == 'bluezone-sm89' and 'bluezone_wave_task' in payload:
            task = payload['bluezone_wave_task']
            if not isinstance(task, str) or not task.strip():
                raise ValueError('bluezone_wave_task must be a nonempty string')
        if idempotency_key is not None and (not isinstance(idempotency_key, str) or not idempotency_key.strip()):
            raise ValueError('idempotency_key must be a nonempty string')
        job_id = uuid4().hex if idempotency_key is None else _job_id(idempotency_key)
        stamp = now()
        with self._db(write=True) as db:
            if idempotency_key is not None and (prior := self._get(db, job_id)):
                # Compare the serialized payload so true and 1 remain distinct.
                if ((prior.campaign_id, prior.wave_id, prior.target_profile, prior.model_id, prior.priority,
                     prior.required_gpus) != (campaign_id, wave_id, target_profile, model_id, priority, required_gpus)
                        or json.dumps(prior.payload, sort_keys=True) != json.dumps(payload, sort_keys=True)):
                    raise ValueError('idempotency_key already belongs to a different Lab job')
                return prior
            if target_profile in self._targets and required_gpus > len(self._targets[target_profile][0].gpu_ids):
                raise ValueError(f'{target_profile} cannot provide {required_gpus} GPUs')
            db.execute("""INSERT INTO jobs (job_id, campaign_id, wave_id, target_profile, model_id, priority,
                          payload, required_gpus, state, created_at, updated_at)
                          VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?)""",
                       (job_id, campaign_id, wave_id, target_profile, model_id, priority,
                        _json(payload), required_gpus, stamp, stamp))
            return self._get(db, job_id)

    @staticmethod
    def _get(db, job_id):
        row = db.execute('SELECT * FROM jobs WHERE job_id=?', (job_id,)).fetchone()
        return _job(row) if row is not None else None

    def get_job(self, job_id) -> LabJob | None:
        with self._db() as db:
            return self._get(db, job_id)

    def retry_bluezone_collection(self, job):
        """Reacquire the pair through normal scheduling, retaining the original report pins."""
        with self._db(write=True) as db:
            current = self._get(db, job.job_id)
            if current != job or current.state != 'failed' or not current.bluezone_collection_pending:
                return current
            return self._finish_locked(db, current, None)

    def abandon_bluezone_wave(self, task_id, *, cancelled=True):
        """Retire an exited Cockpit attempt without disturbing another runner or a committed receipt."""
        with ExitStack() as stack, self._db(write=True) as db:
            job = self._get(db, _job_id(task_id))
            if (job is None or job.target_profile != 'bluezone-sm89'
                    or job.payload.get('bluezone_wave_task') != task_id):
                return
            retire_pending = cancelled and job.state == 'failed' and job.bluezone_collection_pending
            if (job.state in _TERMINAL and not retire_pending) or not self._try_lock(job.job_id, stack):
                return
            self._finish_locked(db, job, LabResult('failed', error='Cockpit worker stopped before dispatch finished'))

    def _try_lock(self, job_id, stack):
        # Open, lock and unlink guard files only under the queue's write transaction.
        # A crash drops flock ownership, while SQLite retains the reservation to reconcile.
        with ExitStack() as attempt:
            lock = attempt.enter_context((self._locks / job_id).open('a+b'))
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            stack.enter_context(attempt.pop_all())
        return True

    def _claim(self, stack, unavailable, target_profile):
        with self._db(write=True) as db:
            leased = {}
            for row in db.execute('SELECT target_id, gpu_id FROM gpu_leases'):
                leased.setdefault(row['target_id'], set()).add(row['gpu_id'])
            for row in db.execute("""SELECT * FROM jobs WHERE state='queued' AND (? IS NULL OR target_profile=?)
                                     ORDER BY priority DESC, rowid""", (target_profile, target_profile)):
                target_id = row['target_profile']
                if target_id not in self._targets:
                    continue
                target, backend = self._targets[target_id]
                if isinstance(backend, BluezoneLocalLabBackend) and not backend.accepts(json.loads(row['payload'])):
                    continue
                busy = leased.get(target_id, set()) | unavailable.get(target_id, set())
                gpus = [gpu for gpu in target.gpu_ids if gpu not in busy][:row['required_gpus']]
                if len(gpus) != row['required_gpus'] or not self._try_lock(row['job_id'], stack):
                    continue
                job_id, stamp = row['job_id'], now()
                db.executemany('INSERT INTO gpu_leases VALUES (?, ?, ?)', ((target_id, gpu, job_id) for gpu in gpus))
                db.execute("""UPDATE jobs SET state='leased', assigned_target=?, assigned_gpus=?,
                              updated_at=?, leased_at=coalesce(leased_at, ?) WHERE job_id=?""",
                           (target_id, _json(gpus), stamp, stamp, job_id))
                return self._get(db, job_id), backend
        return None

    def _finish(self, job, result):
        with self._db(write=True) as db:
            return self._finish_locked(db, job, result)

    def _finish_locked(self, db, job, result):
        terminal = result is None or result.state in _TERMINAL
        stamp = now()
        if result is None:
            # Collection is part of the original attempt. Keep its execution timestamps.
            leased, started = (job.leased_at, job.started_at) if job.bluezone_collection_pending else (None, None)
            db.execute("""UPDATE jobs SET state='queued', assigned_target=NULL, assigned_gpus='[]',
                          updated_at=?, leased_at=?, started_at=?, finished_at=NULL, error=NULL
                          WHERE job_id=?""", (stamp, leased, started, job.job_id))
        else:
            db.execute("""UPDATE jobs SET state=?, receipt=?, error=?, updated_at=?, finished_at=?
                          WHERE job_id=?""", (result.state, _json(result.receipt) if result.receipt is not None else None,
                                              result.error, stamp, stamp if terminal else None, job.job_id))
        if terminal or result.delegated:
            db.execute('DELETE FROM gpu_leases WHERE job_id=?', (job.job_id,))
        if not terminal and result.delegated:
            # Commit the receipt and release the admission slot atomically.
            # Keep the job running so restart recovery can still collect it.
            db.execute("UPDATE jobs SET assigned_gpus='[]', leased_at=NULL WHERE job_id=?", (job.job_id,))
        if terminal:
            (self._locks / job.job_id).unlink(missing_ok=True)
        return self._get(db, job.job_id)

    def _operate(self, job, backend, *, fresh=False):
        result = None
        busy = None
        try:
            # The synchronous wave runner owns collection and any leased finalist profiling.
            if job.receipt is not None and not job.bluezone_collection_pending:
                result = backend.poll(job)
                if result is None:
                    return None, None
            elif fresh or getattr(backend, 'replay_submission', False):
                with self._db(write=True) as db:
                    stamp = now()
                    db.execute("""UPDATE jobs SET state='running', updated_at=?, started_at=coalesce(started_at, ?)
                                  WHERE job_id=?""", (stamp, stamp, job.job_id))
                    job = self._get(db, job.job_id)
                result = backend.submit(job)
            else:
                result = LabResult('failed', error=_INTERRUPTED)
            if (not isinstance(result, LabResult) or result.state not in _TERMINAL | {'running'}
                    or (result.receipt is not None and not isinstance(result.receipt, dict))
                    or (result.state == 'running' and result.receipt is None)):
                raise ValueError('Backend returned an invalid dispatch result')
            result = replace(result, error=sanitize(result.error, encoding_errors='replace'))
            _json(result.receipt)
        except _LocalContention as exc:
            busy, result = exc.gpu, None
        except BaseException as exc:
            error = sanitize(f'{type(exc).__name__}: {exc}', encoding_errors='replace')
            # Only a fresh, explicitly retryable transport failure may retain collection pins.
            result = LabResult('failed', None if job.bluezone_collection_pending else job.receipt, error)
            if not isinstance(exc, Exception):
                raise
        finally:
            if result is not None or busy is not None:
                job = self._finish(job, result)
        return job, busy

    def _refresh(self, target_profile):
        with self._db() as db:
            active = [row['job_id'] for row in db.execute(
                "SELECT job_id FROM jobs WHERE state IN ('leased', 'running') AND (? IS NULL OR assigned_target=?)",
                (target_profile, target_profile))]
        updated = None
        for job_id in active:
            with ExitStack() as stack:
                with self._db(write=True) as db:
                    job = self._get(db, job_id)
                    if (job.state not in {'leased', 'running'} or job.assigned_target not in self._targets
                            or not self._try_lock(job_id, stack)):
                        continue
                    _, backend = self._targets[job.assigned_target]
                    # Resolve abandoned leases in this transaction so a concurrent
                    # Cockpit retirement cannot race with a requeue.
                    if job.state == 'leased':
                        self._finish_locked(db, job, None)
                        continue
                    if isinstance(backend, BluezoneLocalLabBackend) and not backend.accepts(job.payload):
                        # Only the wave's own runner may reconcile the request.
                        # Ordinary callbacks cannot be retried safely.
                        result = None if job.payload.get('bluezone_wave_task') else LabResult('failed', error=_INTERRUPTED)
                        self._finish_locked(db, job, result)
                        continue
                observed, _ = self._operate(job, backend)
                if observed is not None:
                    updated = observed
        return updated

    def dispatch_next(self, *, target_profile=None) -> LabJob | None:
        """Collect active work and submit one eligible job in priority/FIFO order.

        Setting target_profile restricts both polling and submission to that profile.
        Return the submitted job, or an active job update if no queued job can
        run. Direct Spark jobs hold the slot until completion. With a device
        queue the Manager owns GPU scheduling after durable admission.
        """
        updated = self._refresh(target_profile)
        unavailable = {}
        while True:
            with ExitStack() as stack:
                claimed = self._claim(stack, unavailable, target_profile)
                if claimed is None:
                    return updated
                job, backend = claimed
                observed, busy = self._operate(job, backend, fresh=True)
            if busy is None:
                return observed
            unavailable.setdefault(job.target_profile, set()).add(busy)

    def status(self) -> dict:
        """Return a consistent queue snapshot. Utilization is dispatch lease occupancy."""
        with self._db() as db:
            db.execute('BEGIN')
            queued = dict(db.execute("SELECT target_profile, count(*) FROM jobs WHERE state='queued' GROUP BY target_profile"))
            delegated = dict(db.execute("SELECT assigned_target, count(*) FROM jobs "
                                        "WHERE state='running' AND assigned_gpus='[]' GROUP BY assigned_target"))
            active = {}
            for row in db.execute('SELECT target_id, gpu_id, job_id FROM gpu_leases ORDER BY target_id, gpu_id'):
                active.setdefault(row['target_id'], {})[row['gpu_id']] = row['job_id']
        targets = {}
        for target_id, (target, _) in self._targets.copy().items():
            total, used = len(target.gpu_ids), len(active.get(target_id, {}))
            targets[target_id] = dict(backend_kind=target.backend_kind, gpu_ids=list(target.gpu_ids),
                                      vram_mib_per_gpu=target.vram_mib_per_gpu, capabilities=sorted(target.capabilities),
                                      manager_jobs=delegated.get(target_id, 0),
                                      queued_jobs=queued.get(target_id, 0), total_gpus=total,
                                      leased_gpus=used, unleased_gpus=total - used, utilization=used / total)
        return dict(queue_depth=sum(queued.values()), active_leases=active, targets=targets)


def default_dispatcher(db_path=None, *, bluezone_runner=None, spark_mailbox=None, factory_home=None):
    """Build the default inventory without contacting the GPU driver or Spark.

    FACTORY_BLUEZONE_GPU_IDS supplies comma-separated GPU UUIDs. Without it, use
    the two provisioned UUID lock files from FACTORY_GPU_LOCK_DIR when available.
    FACTORY_SPARK_GPU_ID names the admission slot. The Manager assigns the devices.
    FACTORY_LAB_DISPATCH_DB overrides the shared queue in the Factory home.
    """
    lock_dir = os.environ.get('FACTORY_GPU_LOCK_DIR')
    configured = os.environ.get('FACTORY_BLUEZONE_GPU_IDS')
    if configured is not None:
        bluezone_ids = tuple(gpu.strip() for gpu in configured.split(','))
        if len(set(bluezone_ids)) != 2 or len(bluezone_ids) != 2 or not all(map(GPU_UUID.fullmatch, bluezone_ids)):
            raise ValueError('FACTORY_BLUEZONE_GPU_IDS must contain two distinct NVIDIA GPU UUIDs')
    else:
        provisioned = tuple(sorted(path.stem for path in Path(lock_dir).glob('GPU-*.lock')
                                   if GPU_UUID.fullmatch(path.stem))) if lock_dir else ()
        bluezone_ids = provisioned if len(provisioned) == 2 else ('0', '1')
    endpoint = manager_url()
    if endpoint is None:
        configured_mailbox = os.environ.get('FACTORY_LAB_MAILBOX', '')
        if configured_mailbox.startswith(('http://', 'https://')):
            endpoint = configured_mailbox
    if db_path is None:
        db_path = os.environ.get('FACTORY_LAB_DISPATCH_DB') or home_path(factory_home) / 'lab-dispatch.sqlite'
    dispatcher = HeterogeneousLabDispatcher(db_path)
    dispatcher.register_target(
        LabTarget('bluezone-sm89', 'local_bluezone', bluezone_ids, 16376, capabilities={'granite', 'nsys', 'ncu'}),
        BluezoneLocalLabBackend(bluezone_runner, lock_dir=lock_dir),
    )
    dispatcher.register_target(
        LabTarget('spark-gb10', 'remote_spark', (os.environ.get('FACTORY_SPARK_GPU_ID') or '0',), 131072,
                  endpoint=endpoint, capabilities={'granite', 'lfm2.5'}),
        SparkRemoteLabBackend(endpoint, factory_home=factory_home, mailbox=spark_mailbox),
    )
    return dispatcher

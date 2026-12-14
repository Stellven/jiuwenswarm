"""Durable, independently drained notification intents for trusted Lab requests."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import threading
import time

from .lab_discord import DiscordReportNotifier, redact_webhook_url, stored_report
from .store import FactoryError, NotFound, Store
from .lab_mailbox import canonical


def notification_authorized(store: Store, task_id: str, request_id: str) -> bool:
    """Use the same persisted admission for Manager and standalone collection."""
    forwarded = None
    state_path = store.home.parent / 'manager-runs.json'
    if state_path.exists():
        state = json.loads(state_path.read_text(encoding='utf-8'))
        if not isinstance(state, dict) or not isinstance(state.get('runs', {}), dict):
            raise ValueError('Invalid persisted notification admission')
        runs = state.get('runs', {})
        if not all(isinstance(r, dict) for r in runs.values()):
            raise ValueError('Invalid persisted notification admission')
        custody = state.get('req_custody', {})
        if not isinstance(custody, dict):
            raise ValueError('Invalid persisted notification admission')
        forwarded = custody.get(request_id)
        if forwarded is not None and not isinstance(forwarded, dict):
            raise ValueError('Invalid persisted notification admission')
        matches = [r for r in runs.values() if r.get('task_id') == task_id]
        # Exact authenticated forwarded custody takes precedence over unrelated
        # legacy runs of the same task; it is verified against the sealed package below.
        if matches and not (forwarded and forwarded.get('_forwarded_notification_authorized') is True):
            return all(r.get('_notification_authorized') is True for r in matches)
    # Ordinary Factory requests have trusted local publication records. Generated
    # legacy gateway packages additionally require the persisted admission above.
    request = store.read(task_id, request_id + ':request')['values']
    package = json.loads(store.artifact_bytes(task_id, 'lab-package:' + request['package_id']))
    if forwarded is not None:
        # Only the authenticated gateway PUT writes this flag. Bind it to the
        # exact published request/package; historical custody is not authority.
        return (forwarded.get('_forwarded_notification_authorized') is True
                and forwarded.get('published') is True
                and forwarded.get('task_id') == task_id
                and forwarded.get('request_id') == request_id
                and forwarded.get('package_id') == request['package_id']
                and forwarded.get('package_sha256') ==
                hashlib.sha256(canonical(package).encode('utf-8')).hexdigest())
    return not any('factory.lab-loop' in (part.get('extensions') or {}) for part in (
        package.get('lab_task', {}), package.get('contract', {}).get('document', {}),
    ))


class DiscordNotificationOutbox:
    """Register before collecting; a worker recovers even if collection exits after saving the report.

    Only locally admitted requests are registered. We do not scan arbitrary historical
    reports or infer that legacy unauthenticated experiments have notification authority.
    Network I/O never holds an outbox database transaction or runs on the collection thread.
    """

    def __init__(self, notifier: DiscordReportNotifier, home: Path):
        self.notifier = notifier
        self.home = Path(home)
        self.path = self.home / 'discord-notification-outbox.sqlite'
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = None

    @property
    def enabled(self):
        return self.notifier.enabled

    @contextmanager
    def _connect(self):
        self.home.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=0.25, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('PRAGMA synchronous=FULL')
            db.execute('''CREATE TABLE IF NOT EXISTS notifications (
                task_id TEXT NOT NULL, request_id TEXT NOT NULL, context TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
                available_at REAL NOT NULL DEFAULT 0, lease_until REAL NOT NULL DEFAULT 0,
                receipt TEXT, PRIMARY KEY (task_id, request_id))''')
            if 'delivery_key' not in {r['name'] for r in db.execute('PRAGMA table_info(notifications)')}:
                try:
                    db.execute("ALTER TABLE notifications ADD COLUMN delivery_key TEXT NOT NULL DEFAULT ''")
                except sqlite3.OperationalError:
                    if 'delivery_key' not in {r['name'] for r in db.execute('PRAGMA table_info(notifications)')}:
                        raise
            yield db
        finally:
            db.close()

    @staticmethod
    def _error(exc):
        return {'status': 'failed', 'error': redact_webhook_url(str(exc))}

    def register(self, task_id: str, request_id: str, *, authorized: bool | None = None, **context) -> dict:
        """Persist trusted request identity before any report is ingested; no HTTP calls."""
        if not self.enabled:
            return {'status': 'disabled'}
        try:
            with Store(self.home) as store:
                if authorized is False or (authorized is None and not notification_authorized(store, task_id, request_id)):
                    return {'status': 'skipped', 'reason': 'untrusted_legacy_admission'}
                obs_id = request_id + ':discord-intent'
                try:
                    intent = store.read(task_id, obs_id)['values']
                except NotFound:
                    intent = dict(request_id=request_id, delivery_key=self.notifier.delivery_key,
                                  context=context, authorized=True)
                    try:
                        store.append_observation(task_id, dict(obs_id=obs_id, kind='lab_discord_intent', values=intent,
                            limitations='Authorized notification intent; delivery is not yet acknowledged.'))
                    except ValueError:
                        intent = store.read(task_id, obs_id)['values']
            if intent['delivery_key'] != self.notifier.delivery_key:
                return {'status': 'skipped', 'reason': 'destination_policy_mismatch'}
        except (FactoryError, OSError, ValueError, TypeError, sqlite3.Error) as exc:
            return self._error(exc)
        # The authoritative intent is already in the report Store. A transient
        # lock in the delivery database cannot discard it after report ingestion.
        try:
            row = self._enqueue(task_id, intent)
            if row['delivery_key'] and row['delivery_key'] != self.notifier.delivery_key:
                return {'status': 'skipped', 'reason': 'destination_policy_mismatch'}
            self.wake()
            return self._receipt(row)
        except (OSError, sqlite3.Error) as exc:
            self.wake()
            return dict(self._error(exc), status='pending', task_id=task_id, request_id=request_id)

    def _enqueue(self, task_id, intent):
        with self._connect() as db:
            db.execute('INSERT OR IGNORE INTO notifications(task_id, request_id, context, delivery_key) VALUES (?, ?, ?, ?)',
                       (task_id, intent['request_id'], json.dumps(intent['context']), intent['delivery_key']))
            return db.execute('SELECT * FROM notifications WHERE task_id=? AND request_id=?',
                              (task_id, intent['request_id'])).fetchone()

    def _reconcile(self):
        with Store(self.home) as store:
            rows = store._db.execute('SELECT task_id, "values" FROM observations WHERE kind=?',
                                     ('lab_discord_intent',)).fetchall()
        for row in rows:
            intent = json.loads(row['values'])
            if intent.get('authorized') is True and intent.get('delivery_key') == self.notifier.delivery_key:
                self._enqueue(row['task_id'], intent)

    @staticmethod
    def _receipt(row) -> dict:
        if not row['delivery_key']:
            return {'status': 'blocked', 'reason': 'legacy_destination_unknown'}
        receipt = json.loads(row['receipt']) if row['receipt'] else {}
        if row['state'] == 'pending':
            return dict(receipt, status='pending', task_id=row['task_id'], request_id=row['request_id'],
                        attempts=row['attempts'], next_attempt_at=row['available_at'])
        return receipt

    def status(self, task_id: str, request_id: str) -> dict | None:
        if not self.enabled or not self.path.is_file():
            return None
        try:
            with self._connect() as db:
                row = db.execute('SELECT * FROM notifications WHERE task_id=? AND request_id=? AND delivery_key=?',
                                 (task_id, request_id, self.notifier.delivery_key)).fetchone()
            return self._receipt(row) if row else None
        except (OSError, ValueError, sqlite3.Error) as exc:
            return self._error(exc)

    def cancel(self, task_id: str, request_id: str) -> None:
        if not self.enabled:
            return
        try:
            with self._connect() as db:
                db.execute("UPDATE notifications SET state='done', receipt=? WHERE task_id=? AND request_id=? AND delivery_key=?",
                           (json.dumps({'status': 'skipped', 'reason': 'terminal_without_report'}), task_id, request_id,
                            self.notifier.delivery_key))
        except (OSError, sqlite3.Error) as exc:
            print(f'Discord outbox: {self._error(exc)["error"]}', file=sys.stderr)

    def process_pending(self, *, now: float | None = None, limit: int = 32) -> list[dict]:
        """One bounded worker pass. Persisted leases recover work after a worker exits."""
        if not self.enabled:
            return []
        self._reconcile()
        current = time.time() if now is None else now
        with self._connect() as db:
            rows = db.execute("SELECT * FROM notifications WHERE delivery_key=? AND state='pending' AND available_at<=? "
                              'AND lease_until<=? ORDER BY available_at, rowid LIMIT ?',
                              (self.notifier.delivery_key, current, current, limit)).fetchall()
        receipts = []
        for row in rows:
            if self._stop.is_set():
                break
            identity = (row['task_id'], row['request_id'])
            # Receipt locking also deduplicates a CLI send racing this worker.
            claim_time = time.time() if now is None else now
            lease = claim_time + max(60.0, self.notifier.config.timeout_s * 4 + 10)
            with self._connect() as db:
                claimed = db.execute("UPDATE notifications SET lease_until=? WHERE task_id=? AND request_id=? "
                                     "AND state='pending' AND lease_until<=? AND available_at<=? AND attempts=?",
                                     (lease, *identity, claim_time, claim_time, row['attempts'])).rowcount
            if not claimed:
                continue
            try:
                with Store(self.home) as store:
                    collected = stored_report(store, *identity)
                    result = self.notifier.notify_report(collected, task_id=row['task_id'], store=store,
                                                         **json.loads(row['context']))
            except NotFound:
                # The request is registered before its report exists; check it on a later pass.
                with self._connect() as db:
                    db.execute('UPDATE notifications SET lease_until=0, available_at=? '
                               'WHERE task_id=? AND request_id=?', (claim_time + 1, *identity))
                continue
            except Exception as exc:
                result = self._error(exc)
            attempts = row['attempts'] + 1
            done = result.get('status') in ('sent', 'already_sent', 'skipped')
            finished = time.time() if now is None else now
            retry_at = finished + min(300, 2 ** min(attempts, 9))
            with self._connect() as db:
                db.execute('UPDATE notifications SET state=?, attempts=?, available_at=?, lease_until=0, receipt=? '
                           'WHERE task_id=? AND request_id=?',
                           ('done' if done else 'pending', attempts, retry_at, json.dumps(result), *identity))
            receipts.append(result)
        return receipts

    def wake(self):
        self._wake.set()

    def start(self):
        if not self.enabled or (self._thread and self._thread.is_alive()):
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._work, name='lab-discord-outbox', daemon=True)
        self._thread.start()

    def _work(self):
        while not self._stop.is_set():
            self._wake.clear()
            try:
                self.process_pending()
            except Exception as exc:
                print(f'Discord outbox: {self._error(exc)["error"]}', file=sys.stderr)
            self._wake.wait(1.0)

    def close(self):
        self._stop.set()
        self.wake()
        if self._thread:
            self._thread.join(timeout=1.0)

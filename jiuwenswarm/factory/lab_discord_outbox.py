"""Durable, independently drained notification intents for trusted Lab requests."""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import sys
import threading
import time

from .lab_discord import DiscordReportNotifier, redact_webhook_url, stored_report
from .store import NotFound, Store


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
            yield db
        finally:
            db.close()

    @staticmethod
    def _error(exc):
        return {'status': 'failed', 'error': redact_webhook_url(str(exc))}

    def register(self, task_id: str, request_id: str, **context) -> dict:
        """Persist trusted request identity before any report is ingested; no HTTP calls."""
        if not self.enabled:
            return {'status': 'disabled'}
        try:
            with self._connect() as db:
                db.execute('INSERT OR IGNORE INTO notifications(task_id, request_id, context) VALUES (?, ?, ?)',
                           (task_id, request_id, json.dumps(context)))
                row = db.execute('SELECT * FROM notifications WHERE task_id=? AND request_id=?',
                                 (task_id, request_id)).fetchone()
            self.wake()
            return self._receipt(row)
        except (OSError, ValueError, sqlite3.Error) as exc:
            return self._error(exc)

    @staticmethod
    def _receipt(row) -> dict:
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
                row = db.execute('SELECT * FROM notifications WHERE task_id=? AND request_id=?',
                                 (task_id, request_id)).fetchone()
            return self._receipt(row) if row else None
        except (OSError, ValueError, sqlite3.Error) as exc:
            return self._error(exc)

    def cancel(self, task_id: str, request_id: str) -> None:
        if not self.enabled:
            return
        try:
            with self._connect() as db:
                db.execute("UPDATE notifications SET state='done', receipt=? WHERE task_id=? AND request_id=?",
                           (json.dumps({'status': 'skipped', 'reason': 'terminal_without_report'}), task_id, request_id))
        except (OSError, sqlite3.Error) as exc:
            print(f'Discord outbox: {self._error(exc)["error"]}', file=sys.stderr)

    def process_pending(self, *, now: float | None = None, limit: int = 32) -> list[dict]:
        """One bounded worker pass. Persisted leases recover work after a worker exits."""
        if not self.enabled:
            return []
        current = time.time() if now is None else now
        with self._connect() as db:
            rows = db.execute("SELECT * FROM notifications WHERE state='pending' AND available_at<=? "
                              'AND lease_until<=? ORDER BY available_at, rowid LIMIT ?',
                              (current, current, limit)).fetchall()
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

"""Durable Lab Manager dispatch order and exclusive target and GPU ownership."""
from contextlib import closing, contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3
import time


class QueueFull(ValueError):
    """No room for another nonterminal delivery."""


_UNOWNED = object()
_PENDING = "state NOT IN ('completed', 'failed', 'cancelled')"
_LEASED = "state IN ('reserved', 'publishing', 'active', 'fencing')"


def _text(value, field):
    if not isinstance(value, str) or not value.strip() or value.strip() != value:
        raise ValueError(f"Invalid {field}")
    return value


def _decode(row):
    if row is None:
        return None
    return dict(row, payload=json.loads(row["payload"]), fenced_targets=json.loads(row["fenced_targets"]),
                payload_sha256=hashlib.sha256(row["payload"].encode()).hexdigest())


class DeviceQueue:
    """The scheduler selects compatible jobs from pending() in sequence order.

    A reservation generation survives restart and never resets on manual resume.
    No time limit releases ownership. After publication the receiver must confirm
    completion or fence the unstarted request before the device can be reassigned.
    """

    def __init__(self, path, *, capacity=128, max_attempts=3, clock=time.time):
        if any(type(n) is not int or n < 1 for n in (capacity, max_attempts)):
            raise ValueError("Queue capacity and max_attempts must be positive integers")
        self.capacity, self.max_attempts, self.clock = capacity, max_attempts, clock
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS jobs (
                    sequence INTEGER PRIMARY KEY, request_id TEXT UNIQUE NOT NULL, payload TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'queued', target_id TEXT, gpu_uuid TEXT COLLATE NOCASE,
                    generation INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
                    reason TEXT, next_attempt_at REAL NOT NULL DEFAULT 0, last_target_id TEXT,
                    fenced_targets TEXT NOT NULL DEFAULT '[]'
                )""")
            db.execute(f"CREATE INDEX IF NOT EXISTS pending_jobs ON jobs(sequence) WHERE {_PENDING}")
            db.execute("""CREATE TABLE IF NOT EXISTS cancellations (
                request_id TEXT PRIMARY KEY REFERENCES jobs(request_id), body TEXT NOT NULL
            )""")
            for field in ("target_id", "gpu_uuid"):
                db.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS owner_{field} ON jobs({field}) WHERE {_LEASED}")

    @contextmanager
    def _db(self, *, write=True):
        with closing(sqlite3.connect(self.path, timeout=30)) as db, db:
            db.row_factory = sqlite3.Row
            if write:
                # Acquire SQLite's writer lock before checking capacity, state or ownership.
                db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def _find(db, request_id):
        return db.execute("SELECT * FROM jobs WHERE request_id = ?", (request_id,)).fetchone()

    def _update(self, db, request_id, **fields):
        changes = ", ".join(f"{key}=?" for key in fields)
        db.execute(f"UPDATE jobs SET {changes} WHERE request_id=?", (*fields.values(), request_id))
        return _decode(self._find(db, request_id))

    def get(self, request_id):
        with self._db(write=False) as db:
            return _decode(self._find(db, request_id))

    def pending(self):
        with self._db(write=False) as db:
            return [_decode(row) for row in db.execute(f"SELECT * FROM jobs WHERE {_PENDING} ORDER BY sequence")]

    def enqueue(self, request_id, payload):
        _text(request_id, "request_id")
        if not isinstance(payload, dict):
            raise ValueError("Delivery payload must be an object")
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        with self._db() as db:
            existing = self._find(db, request_id)
            if existing is not None:
                if existing["payload"] != encoded:
                    raise ValueError("Request ID already names a different payload")
                return _decode(existing)
            if db.execute(f"SELECT count(*) FROM jobs WHERE {_PENDING}").fetchone()[0] >= self.capacity:
                raise QueueFull("Lab device queue is full")
            db.execute("INSERT INTO jobs(request_id, payload) VALUES (?, ?)", (request_id, encoded))
            return _decode(self._find(db, request_id))

    def defer(self, request_id, reason):
        """Explain a pending eligibility decision without spending an attempt."""
        _text(reason, "deferral reason")
        with self._db() as db:
            db.execute("""
                UPDATE jobs SET reason=? WHERE request_id=? AND state='queued'
                    AND next_attempt_at<=? AND reason IS NOT ?
                """, (reason, request_id, self.clock(), reason))
            return _decode(self._find(db, request_id))

    def reserve(self, request_id, target_id, gpu_uuid):
        """Only the caller that acquired both leases gets a row."""
        _text(target_id, "target_id")
        _text(gpu_uuid, "gpu_uuid")
        with self._db() as db:
            row = self._find(db, request_id)
            if row is None or row["state"] != "queued" or row["next_attempt_at"] > self.clock():
                return None
            if target_id in json.loads(row["fenced_targets"]):
                self._update(db, request_id, reason="target_fenced")
                return None
            # Either unique index can refuse this reservation without spending an attempt.
            changed = db.execute("""
                UPDATE OR IGNORE jobs SET state='reserved', target_id=?, gpu_uuid=?, generation=generation+1,
                    attempts=attempts+1, next_attempt_at=0, reason=NULL WHERE request_id=?
                """, (target_id, gpu_uuid, request_id))
            if not changed.rowcount:
                self._update(db, request_id, reason="target_or_gpu_busy")
                return None
            return _decode(self._find(db, request_id))

    @contextmanager
    def _guard(self, request_id, allowed, *, generation=_UNOWNED):
        with self._db() as db:
            row = self._find(db, request_id)
            if row is None:
                raise ValueError("Unknown request ID")
            if generation is not _UNOWNED and (type(generation) is not int or generation != row["generation"]):
                raise ValueError("Stale reservation generation")
            if row["state"] not in allowed:
                raise ValueError(f"Cannot update a {row['state']} delivery")
            yield db, row

    def _transition(self, request_id, state, allowed, *, generation=_UNOWNED, reason=None, **fields):
        with self._guard(request_id, (*allowed, state), generation=generation) as (db, row):
            if row["state"] == state:
                return _decode(row)
            return self._update(db, request_id, state=state, reason=reason, next_attempt_at=0, **fields)

    def publishing(self, request_id, *, generation):
        return self._transition(request_id, "publishing", ("reserved",), generation=generation)

    def activate(self, request_id, *, generation):
        """Confirm publication, including an acceptance that raced with fencing."""
        return self._transition(request_id, "active", ("publishing", "fencing"), generation=generation)

    def fencing(self, request_id, *, generation):
        """Record intent before closing either a visible or an in-flight request."""
        return self._transition(request_id, "fencing", ("publishing", "active"), generation=generation)

    def retry_post(self, request_id, *, generation):
        """Budget retries of an absent publication without releasing either lease."""
        with self._guard(request_id, ("publishing",), generation=generation) as (db, row):
            if row["attempts"] >= self.max_attempts:
                if row["reason"] != "publication_retry_exhausted":
                    self._update(db, request_id, reason="publication_retry_exhausted")
                return None
            if row["next_attempt_at"] > self.clock():
                return None
            delay = min(60, 2 ** min(6, row["attempts"]))
            return self._update(db, request_id, attempts=row["attempts"] + 1,
                                next_attempt_at=self.clock() + delay, reason=None)

    def note(self, request_id, reason, *, generation):
        """Expose an uncertain publication or result while retaining both leases."""
        with self._guard(request_id, ("publishing", "active", "fencing"), generation=generation) as (db, row):
            if reason is not None:
                _text(reason, "reason")
            if row["reason"] == reason:
                return _decode(row)
            return self._update(db, request_id, reason=reason)

    def _requeue(self, request_id, reason, generation, *, fenced):
        allowed = ("fencing",) if fenced else ("reserved",)
        with self._guard(request_id, allowed, generation=generation) as (db, row):
            blocked = row["attempts"] >= self.max_attempts
            delay = min(60, 2 ** min(6, row["attempts"] - 1))
            targets = json.loads(row["fenced_targets"])
            if fenced:
                targets.append(row["target_id"])
            return self._update(db, request_id, state="blocked" if blocked else "queued",
                                last_target_id=row["target_id"], target_id=None, gpu_uuid=None,
                                reason=_text(reason, "retry reason"), fenced_targets=json.dumps(targets),
                                next_attempt_at=0 if blocked else self.clock() + delay)

    def retry(self, request_id, reason, *, generation):
        """Release a failed preflight before any publication."""
        return self._requeue(request_id, reason, generation, fenced=False)

    def requeue_unstarted(self, request_id, reason, *, generation):
        """Caller has confirmed the receiver fenced this delivery before acceptance."""
        return self._requeue(request_id, reason, generation, fenced=True)

    def resume(self, request_id):
        with self._guard(request_id, ("queued", "blocked", "publishing")) as (db, row):
            if row["state"] == "queued":
                return _decode(row)
            if row["state"] == "publishing":
                if row["reason"] != "publication_retry_exhausted":
                    raise ValueError("Publication is still in progress")
                # Only retry the exact same receiver. Its original POST might yet arrive.
                return self._update(db, request_id, attempts=0, next_attempt_at=0, reason=None)
            return self._update(db, request_id, state="queued", attempts=0, next_attempt_at=0, reason=None)

    def cancel(self, request_id, reason=None, *, body=None):
        """Commit the cancellation and the intent to write its local receipt together."""
        with self._guard(request_id, ("queued", "blocked", "cancelled")) as (db, row):
            if row["target_id"] is not None:
                raise ValueError("Only an unassigned job can be cancelled locally")
            if row["state"] == "cancelled":
                return _decode(row)
            db.execute("INSERT INTO cancellations VALUES (?, ?)",
                       (request_id, json.dumps(body or {}, allow_nan=False)))
            return self._update(db, request_id, state="cancelled", next_attempt_at=0, reason=reason)

    def pending_cancellations(self):
        with self._db(write=False) as db:
            return [(rid, json.loads(body)) for rid, body in db.execute("SELECT request_id, body FROM cancellations")]

    def acknowledge_cancellation(self, request_id):
        with self._db() as db:
            db.execute("DELETE FROM cancellations WHERE request_id=?", (request_id,))

    def finish(self, request_id, state="completed", reason=None, *, generation):
        """The caller confirms safe release. Keep the final assignment for audit."""
        if state not in ("completed", "failed", "cancelled"):
            raise ValueError("Expected a terminal state")
        allowed = ("publishing", "active", "fencing")
        if state != "cancelled":
            allowed += ("reserved",)
        return self._transition(request_id, state, allowed, generation=generation, reason=reason)

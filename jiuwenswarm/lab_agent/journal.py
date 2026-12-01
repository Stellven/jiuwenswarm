"""Durable, single-target Spark journal. Each modifying operation is one transaction."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

SCHEMA_VERSION = 3
_HEX = re.compile(r"[a-f0-9]{64}\Z")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")

_SCHEMA = """
CREATE TABLE jobs(
 attempt_id TEXT PRIMARY KEY, request_id TEXT NOT NULL, idempotency_key TEXT UNIQUE NOT NULL,
 target TEXT NOT NULL, request TEXT NOT NULL, payload_sha256 TEXT NOT NULL, stage TEXT NOT NULL,
 generation INTEGER, cancel_requested INTEGER NOT NULL DEFAULT 0, manifest_sha256 TEXT,
 execution_outcome TEXT, report_validity TEXT, cleanup_status TEXT, machine_readiness TEXT, receipt_sha256 TEXT,
 event_ack INTEGER NOT NULL DEFAULT 0, offered_seq INTEGER NOT NULL DEFAULT 0,
 transfer_state TEXT NOT NULL DEFAULT 'pending', retry_of TEXT REFERENCES jobs(attempt_id)
);
CREATE INDEX by_request ON jobs(request_id);
CREATE TABLE machine(
 id INTEGER PRIMARY KEY CHECK(id=1), instance_id TEXT UNIQUE NOT NULL, target TEXT NOT NULL,
 generation INTEGER NOT NULL DEFAULT 0, owner TEXT REFERENCES jobs(attempt_id), quarantine TEXT
);
CREATE TABLE machine_audit(utc_ns INTEGER NOT NULL, generation INTEGER NOT NULL, action TEXT NOT NULL, reason TEXT NOT NULL);
CREATE TABLE events(
 attempt_id TEXT NOT NULL REFERENCES jobs(attempt_id), seq INTEGER NOT NULL, kind TEXT NOT NULL,
 utc_ns INTEGER NOT NULL, monotonic_ns INTEGER NOT NULL, body TEXT NOT NULL,
 PRIMARY KEY(attempt_id,seq)
);
CREATE TABLE resources(
 attempt_id TEXT NOT NULL REFERENCES jobs(attempt_id), generation INTEGER NOT NULL, kind TEXT NOT NULL,
 name TEXT NOT NULL, object_id TEXT, state TEXT NOT NULL, PRIMARY KEY(attempt_id,kind,name)
);
"""

_TRANSFERS = """
CREATE TABLE transfers(
 attempt_id TEXT NOT NULL REFERENCES jobs(attempt_id), name TEXT NOT NULL,
 manifest_sha256 TEXT NOT NULL, size INTEGER NOT NULL CHECK(size>=0),
 connections INTEGER NOT NULL DEFAULT 1, closed_connections INTEGER NOT NULL DEFAULT 0,
 socket_bytes INTEGER NOT NULL DEFAULT 0, max_written_end INTEGER NOT NULL DEFAULT 0,
 first_utc_ns INTEGER NOT NULL, first_monotonic_ns INTEGER NOT NULL,
 last_start_utc_ns INTEGER NOT NULL, last_start_monotonic_ns INTEGER NOT NULL,
 last_end_utc_ns INTEGER, last_end_monotonic_ns INTEGER, last_result TEXT,
 PRIMARY KEY(attempt_id,name)
)"""

_UNSTARTED = """
CREATE TABLE unstarted_requests(
 request_id TEXT PRIMARY KEY, attempt_id TEXT NOT NULL, package_sha256 TEXT NOT NULL
)"""


def canonical(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def check_digest(value):
    if not isinstance(value, str) or not _HEX.fullmatch(value):
        raise ValueError("expected lowercase SHA-256")
    return value


def check_name(value):
    if not isinstance(value, str) or not _NAME.fullmatch(value):
        raise ValueError("invalid identifier")
    return value


def verify_local_filesystem(path):
    """WAL requires local locking. Reject known remote mounts on Linux."""
    if Path("/proc/self/mountinfo").exists():
        resolved = path.resolve()
        found = []
        for line in Path("/proc/self/mountinfo").read_text().splitlines():
            left, right = line.split(" - ", 1)
            mount = Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), left.split()[4]))
            if resolved.is_relative_to(mount):
                found.append((len(mount.parts), right.split()[0]))
        if found and max(found)[1] in {"nfs", "nfs4", "cifs", "smb3", "sshfs", "fuse.sshfs", "9p"}:
            raise ValueError("journal requires host-local durable storage")


def _sync_dir(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Journal:
    @classmethod
    def initialize(cls, db_path, target):
        """Explicit offline provisioning; only create on a confirmed empty host."""
        path = Path(db_path).absolute()
        check_name(target)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        verify_local_filesystem(path)
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        db = sqlite3.connect(path)
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA foreign_keys=ON")
            db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)
            db.execute(_TRANSFERS)
            db.execute(_UNSTARTED)
            db.execute("INSERT INTO machine(id,instance_id,target) VALUES(1,?,?)", (uuid.uuid4().hex, target))
            db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            db.commit()
        finally:
            db.close()
        _sync_dir(path.parent)
        return cls(path, target)

    def __init__(self, db_path, target):
        self.path = Path(db_path).absolute()
        self.target = target
        verify_local_filesystem(self.path)
        if self.path.is_symlink() or not self.path.is_file():
            raise ValueError("journal missing or ambiguous; operator recovery required")
        with self._db(write=False) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (1, 2, SCHEMA_VERSION) or db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ValueError("unknown or corrupt journal; operator recovery required")
            row = db.execute("SELECT target,instance_id FROM machine WHERE id=1").fetchone()
            if not row or row["target"] != target:
                raise ValueError("target does not match the provisioned journal")
            self.instance_id = row["instance_id"]
        if version < SCHEMA_VERSION:
            # Serialize additive migrations with concurrent openers.
            with self._db() as db:
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version == 1:
                    db.execute(_TRANSFERS)
                if version < SCHEMA_VERSION:
                    db.execute(_UNSTARTED)
                    db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    @contextmanager
    def _db(self, *, write=True):
        db = sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=5, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA busy_timeout=5000")
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA wal_autocheckpoint=256")
            if db.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                raise ValueError("journal WAL disabled; inspect host before proceeding")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        finally:
            db.close()

    @staticmethod
    def _emit(db, attempt, kind, body):
        encoded = canonical(body)
        if len(encoded) > 65536:
            raise ValueError("event body too large; put evidence in spool")
        db.execute(
            """INSERT INTO events(attempt_id,seq,kind,utc_ns,monotonic_ns,body)
            SELECT ?,COALESCE(MAX(seq),0)+1,?,?,?,? FROM events WHERE attempt_id=?""",
            (attempt, kind, time.time_ns(), time.monotonic_ns(), encoded.decode(), attempt),
        )

    @staticmethod
    def _job(db, attempt):
        row = db.execute("SELECT * FROM jobs WHERE attempt_id=?", (attempt,)).fetchone()
        if row is None:
            raise KeyError(attempt)
        result = dict(row)
        result["request"] = json.loads(result["request"])
        result["cancel_requested"] = bool(result["cancel_requested"])
        return result

    def submit(self, request, *, retry_of=None):
        attempt, req, key = (check_name(request[k]) for k in ("attempt_id", "request_id", "idempotency_key"))
        encoded = canonical(request)
        if request["target"] != self.target or len(encoded) > 1024 * 1024:
            raise ValueError("invalid target or oversized package")
        digest = hashlib.sha256(encoded).hexdigest()
        with self._db() as db:
            if db.execute("SELECT 1 FROM unstarted_requests WHERE request_id=?", (req,)).fetchone():
                raise ValueError("factory request closed before native admission")
            prior = db.execute(
                "SELECT attempt_id,payload_sha256 FROM jobs WHERE attempt_id=? OR idempotency_key=?",
                (attempt, key),
            ).fetchall()
            if prior:
                if (
                    len(prior) == 1
                    and prior[0]["attempt_id"] == attempt
                    and prior[0]["payload_sha256"] == digest
                ):
                    return self._job(db, attempt)
                raise ValueError("conflicting attempt or idempotency key")
            if db.execute("SELECT quarantine FROM machine").fetchone()[0] is not None:
                raise ValueError("target quarantined")
            old = db.execute(
                """SELECT attempt_id,machine_readiness,manifest_sha256 FROM jobs
                                WHERE request_id=? ORDER BY rowid DESC LIMIT 1""",
                (req,),
            ).fetchone()
            if old or retry_of is not None:
                if (
                    not old
                    or retry_of != old["attempt_id"]
                    or not old["manifest_sha256"]
                    or old["machine_readiness"] != "ready"
                ):
                    raise ValueError("new attempt requires an explicit retry of the finished predecessor")
            db.execute(
                """INSERT INTO jobs(attempt_id,request_id,idempotency_key,target,request,payload_sha256,stage,retry_of)
                          VALUES(?,?,?,?,?,?,'queued',?)""",
                (attempt, req, key, self.target, encoded.decode(), digest, retry_of),
            )
            self._emit(db, attempt, "accepted", {"payload_sha256": digest})
            return self._job(db, attempt)

    def get(self, attempt):
        with self._db(write=False) as db:
            return self._job(db, attempt)

    def close_unstarted(self, request_id, attempt_id, package_sha256):
        """Serialize closing a never-submitted mailbox request with native submission."""
        identity = (check_name(request_id), check_name(attempt_id), check_digest(package_sha256))
        with self._db() as db:
            if db.execute(
                "SELECT 1 FROM jobs WHERE request_id=? OR attempt_id=? LIMIT 1", identity[:2]
            ).fetchone():
                return False
            db.execute("INSERT OR IGNORE INTO unstarted_requests VALUES(?,?,?)", identity)
            stored = db.execute("SELECT * FROM unstarted_requests WHERE request_id=?", (request_id,)).fetchone()
            return tuple(stored) == identity

    def idle_for_unstarted(self, request_id, attempt_id, package_sha256):
        """Read the cancellation fence and all native admission state in one snapshot."""
        with self._db(write=False) as db:
            return db.execute(
                """SELECT 1 FROM machine, unstarted_requests
                   WHERE owner IS NULL AND quarantine IS NULL
                     AND request_id=? AND attempt_id=? AND package_sha256=?
                     AND NOT EXISTS (SELECT 1 FROM jobs WHERE stage='queued')
                     AND NOT EXISTS (SELECT 1 FROM resources WHERE state!='removed')""",
                (request_id, attempt_id, package_sha256),
            ).fetchone() is not None

    def admitted_at(self, attempt):
        with self._db(write=False) as db:
            row = db.execute(
                "SELECT utc_ns FROM events WHERE attempt_id=? AND seq=1 AND kind='accepted'", (attempt,)
            ).fetchone()
            if row is None:
                raise KeyError(attempt)
            return row[0] / 1e9

    def next_job(self):
        with self._db() as db:
            machine = db.execute("SELECT * FROM machine").fetchone()
            if machine["owner"] or machine["quarantine"]:
                return None
            row = db.execute(
                "SELECT attempt_id FROM jobs WHERE stage='queued' ORDER BY rowid LIMIT 1"
            ).fetchone()
            if not row:
                return None
            attempt = row[0]
            generation = machine["generation"] + 1
            db.execute("UPDATE machine SET generation=?, owner=? WHERE id=1", (generation, attempt))
            db.execute(
                "UPDATE jobs SET generation=?,stage='claimed' WHERE attempt_id=?", (generation, attempt)
            )
            self._emit(db, attempt, "claimed", {"generation": generation})
            return self._job(db, attempt)

    def active(self):
        with self._db(write=False) as db:
            row = db.execute("""SELECT owner FROM machine JOIN jobs ON owner=attempt_id
                                WHERE manifest_sha256 IS NULL""").fetchone()
            return self._job(db, row[0]) if row else None

    def readiness(self):
        with self._db(write=False) as db:
            row = db.execute("SELECT * FROM machine").fetchone()
            state = "quarantined" if row["quarantine"] else "busy" if row["owner"] else "ready"
            return dict(
                ready=state == "ready",
                state=state,
                reason=row["quarantine"],
                generation=row["generation"],
                attempt_id=row["owner"],
            )

    def quarantine(self, reason):
        if not reason:
            raise ValueError("quarantine reason required")
        with self._db() as db:
            db.execute("UPDATE machine SET quarantine=COALESCE(quarantine,?)", (reason,))
            db.execute(
                "INSERT INTO machine_audit SELECT ?,generation,'quarantine',? FROM machine",
                (time.time_ns(), reason),
            )
            owner = db.execute("SELECT owner FROM machine").fetchone()[0]
            if owner:
                self._emit(db, owner, "quarantined", {"reason": reason})

    def release_quarantine(self, expected_generation, reason, *, verified_absent=(), release_pins=None):
        """Offline only. Operator must hold the host lock and independently verify live inventory and readiness."""
        if type(expected_generation) is not int or not isinstance(reason, str) or not reason.strip():
            raise ValueError("expected generation and reconciliation record required")
        with self._db() as db:
            row = db.execute("SELECT * FROM machine").fetchone()
            if not row["quarantine"] or row["generation"] != expected_generation:
                raise ValueError("target quarantine or generation changed")
            if row["owner"] and not self._job(db, row["owner"])["manifest_sha256"]:
                raise ValueError("active or unsealed attempt")
            outstanding = db.execute("SELECT * FROM resources WHERE state!='removed' ORDER BY rowid").fetchall()
            if [dict(r) for r in outstanding] != list(verified_absent) or any(
                r["attempt_id"] != row["owner"] or r["generation"] != expected_generation for r in outstanding
            ):
                raise ValueError("journal still contains unreconciled objects")
            if outstanding:
                db.execute(
                    "UPDATE resources SET state='removed' WHERE attempt_id=? AND generation=? AND state!='removed'",
                    (row["owner"], expected_generation),
                )
                self._emit(db, row["owner"], "resources_reconciled",
                           {"reason": reason, "verified_absent": [dict(r) for r in outstanding]})
            # Pin release is idempotent. A failed or interrupted recovery must leave the
            # machine quarantined so the operator can retry both stores under the host lock.
            if release_pins is not None and row["owner"]:
                release_pins(row["owner"])
            db.execute(
                "INSERT INTO machine_audit VALUES(?,?,'reconciled',?)",
                (time.time_ns(), expected_generation, reason),
            )
            db.execute("UPDATE machine SET owner=NULL,quarantine=NULL")

    def verify_idle_generation(self, expected_generation):
        """Confirm an already-ready target under the offline host lock, without changing its state."""
        with self._db(write=False) as db:
            idle = db.execute(
                """SELECT 1 FROM machine WHERE generation=? AND owner IS NULL AND quarantine IS NULL
                     AND NOT EXISTS (SELECT 1 FROM jobs WHERE manifest_sha256 IS NULL)
                     AND NOT EXISTS (SELECT 1 FROM resources WHERE state!='removed')""",
                (expected_generation,),
            ).fetchone()
            if idle is None:
                raise ValueError("Target generation changed or unfinished work still requires reconciliation")

    @staticmethod
    def _owner(db, attempt):
        row = db.execute(
            """SELECT machine.generation FROM machine JOIN jobs ON jobs.attempt_id=machine.owner
                            WHERE machine.owner=? AND machine.generation=jobs.generation AND jobs.manifest_sha256 IS NULL""",
            (attempt,),
        ).fetchone()
        if not row:
            raise ValueError("stale or unowned attempt")
        return row[0]

    def advance(self, attempt, stage):
        if not stage or stage in ("queued", "claimed", "reported"):
            raise ValueError("invalid progress stage")
        with self._db() as db:
            self._owner(db, attempt)
            db.execute("UPDATE jobs SET stage=? WHERE attempt_id=?", (stage, attempt))
            self._emit(db, attempt, "progress", {"stage": stage})

    def event(self, attempt, kind, body):
        with self._db() as db:
            self._job(db, attempt)
            self._emit(db, attempt, kind, body)

    def begin_finalization(self, attempt):
        """A cancel committed before this cutoff wins. Later cancels leave the result unchanged."""
        with self._db() as db:
            self._owner(db, attempt)
            job = self._job(db, attempt)
            if job["stage"] != "finalizing":
                db.execute("UPDATE jobs SET stage='finalizing' WHERE attempt_id=?", (attempt,))
                self._emit(db, attempt, "finalizing", {"cancel_requested": job["cancel_requested"]})
            return self._job(db, attempt)

    def cancel(self, attempt):
        with self._db() as db:
            job = self._job(db, attempt)
            if not job["manifest_sha256"] and job["stage"] != "finalizing" and not job["cancel_requested"]:
                db.execute("UPDATE jobs SET cancel_requested=1 WHERE attempt_id=?", (attempt,))
                self._emit(db, attempt, "cancel_requested", {})
            return self._job(db, attempt)

    def events(self, attempt, after=0, limit=100):
        if type(after) is not int or after < 0 or type(limit) is not int or not 1 <= limit <= 512:
            raise ValueError("invalid outbox cursor or page size")
        with self._db() as db:
            job = self._job(db, attempt)
            if after > job["offered_seq"]:
                raise ValueError("event cursor skips unoffered events")
            rows = db.execute(
                "SELECT * FROM events WHERE attempt_id=? AND seq>? ORDER BY seq LIMIT ?",
                (attempt, after, limit),
            ).fetchall()
            if rows:
                db.execute(
                    "UPDATE jobs SET offered_seq=MAX(offered_seq,?) WHERE attempt_id=?",
                    (rows[-1]["seq"], attempt),
                )
            return [dict(dict(r), body=json.loads(r["body"])) for r in rows]

    def ack_events(self, attempt, seq):
        with self._db() as db:
            job = self._job(db, attempt)
            if type(seq) is not int or not 0 <= seq <= job["offered_seq"]:
                raise ValueError("event ACK exceeds delivered high-watermark")
            db.execute("UPDATE jobs SET event_ack=MAX(event_ack,?) WHERE attempt_id=?", (seq, attempt))

    def intent(self, attempt, kind, name):
        with self._db() as db:
            gen = self._owner(db, attempt)
            db.execute(
                """INSERT INTO resources(attempt_id,generation,kind,name,state) VALUES(?,?,?,?,'create_intent')""",
                (attempt, gen, kind, name),
            )
            self._emit(db, attempt, "create_intent", dict(kind=kind, name=name, generation=gen))

    def _resource(self, attempt, kind, name, state, previous, object_id=None):
        with self._db() as db:
            generation = self._owner(db, attempt)
            row = db.execute(
                "SELECT * FROM resources WHERE attempt_id=? AND generation=? AND kind=? AND name=?",
                (attempt, generation, kind, name),
            ).fetchone()
            if not row or (object_id and row["object_id"] not in (None, object_id)):
                raise ValueError("unknown resource or changed external identity")
            if row["state"] == state:
                if state == "start_intent":
                    raise ValueError("ambiguous duplicate start; reconcile first")
                return
            if row["state"] not in previous:
                raise ValueError("invalid resource lifecycle transition")
            db.execute(
                "UPDATE resources SET state=?,object_id=COALESCE(object_id,?) WHERE attempt_id=? AND kind=? AND name=?",
                (state, object_id, attempt, kind, name),
            )
            self._emit(
                db, attempt, state, dict(kind=kind, name=name, object_id=object_id or row["object_id"])
            )

    def obtained(self, attempt, kind, name, object_id):
        if not object_id:
            raise ValueError("missing runtime ID")
        self._resource(attempt, kind, name, "created", ("create_intent",), object_id)

    created = obtained

    def start_intent(self, attempt, kind, name):
        self._resource(attempt, kind, name, "start_intent", ("created",))

    def started(self, attempt, kind, name):
        self._resource(attempt, kind, name, "started", ("start_intent",))

    def cleaned(self, attempt, kind, name):
        self._resource(
            attempt, kind, name, "removed", ("create_intent", "created", "start_intent", "started")
        )

    removed = cleaned

    def resources(self, attempt):
        with self._db(write=False) as db:
            return [
                dict(r)
                for r in db.execute("SELECT * FROM resources WHERE attempt_id=? ORDER BY rowid", (attempt,))
            ]

    def begin_transfer(self, attempt, name, manifest_sha256, size):
        """Record an authorized artifact stream before its headers or bytes reach the socket."""
        if type(size) is not int or size < 0:
            raise ValueError("invalid artifact size")
        utc, mono = time.time_ns(), time.monotonic_ns()
        with self._db() as db:
            job = self._job(db, attempt)
            if not job["manifest_sha256"] or job["manifest_sha256"] != manifest_sha256:
                raise ValueError("attempt has no matching seal")
            if job["transfer_state"] in ("retiring", "retired"):
                raise ValueError("evidence retired")
            # Callers supply only names and sizes in the immutable, bounded manifest.
            db.execute(
                """INSERT INTO transfers(attempt_id,name,manifest_sha256,size,first_utc_ns,
                       first_monotonic_ns,last_start_utc_ns,last_start_monotonic_ns) VALUES(?,?,?,?,?,?,?,?)
                       ON CONFLICT(attempt_id,name) DO UPDATE SET connections=connections+1,
                       last_start_utc_ns=excluded.last_start_utc_ns,last_start_monotonic_ns=excluded.last_start_monotonic_ns""",
                (attempt, name, manifest_sha256, size, utc, mono, utc, mono),
            )

    def transfer_progress(self, attempt, name, socket_bytes, end_offset, *, result=None):
        """Checkpoint successful socket writes. The receiver's verified ACK establishes custody."""
        if (
            type(socket_bytes) is not int
            or type(end_offset) is not int
            or not 0 <= socket_bytes <= end_offset
            or result not in (None, "served", "interrupted", "deadline")
        ):
            raise ValueError("invalid transfer progress")
        with self._db() as db:
            update = db.execute(
                """UPDATE transfers SET socket_bytes=socket_bytes+?,
                                max_written_end=MAX(max_written_end,?),closed_connections=closed_connections+?,
                                last_end_utc_ns=COALESCE(?,last_end_utc_ns),
                                last_end_monotonic_ns=COALESCE(?,last_end_monotonic_ns),
                                last_result=COALESCE(?,last_result)
                                WHERE attempt_id=? AND name=? AND ?<=size AND closed_connections<connections""",
                (
                    socket_bytes,
                    end_offset if socket_bytes else 0,
                    int(result is not None),
                    time.time_ns() if result else None,
                    time.monotonic_ns() if result else None,
                    result,
                    attempt,
                    name,
                    end_offset,
                ),
            )
            if update.rowcount != 1:
                raise ValueError("unknown, closed or out-of-bounds transfer")

    def transfers(self, attempt):
        with self._db(write=False) as db:
            job = self._job(db, attempt)
            ack = db.execute(
                """SELECT utc_ns,monotonic_ns FROM events WHERE attempt_id=?
                                AND kind='acknowledged' ORDER BY seq LIMIT 1""",
                (attempt,),
            ).fetchone()
            rows = db.execute("SELECT * FROM transfers WHERE attempt_id=? ORDER BY name", (attempt,))
            return dict(
                manifest_sha256=job["manifest_sha256"],
                receipt_sha256=job["receipt_sha256"],
                acknowledged_at=dict(ack) if ack else None,
                artifacts=[dict(r) for r in rows],
            )

    def seal(self, attempt, manifest_sha256, outcome, cleanup_status, ready, *, validity="unverified"):
        check_digest(manifest_sha256)
        if type(ready) is not bool:
            raise ValueError("readiness must be boolean")
        with self._db() as db:
            job = self._job(db, attempt)
            if job["manifest_sha256"]:
                if job["manifest_sha256"] != manifest_sha256:
                    raise ValueError("conflicting sealed manifest")
                return job
            self._owner(db, attempt)
            if (
                ready
                and db.execute(
                    "SELECT 1 FROM resources WHERE attempt_id=? AND state!='removed' LIMIT 1", (attempt,)
                ).fetchone()
            ):
                raise ValueError("cannot release reservation with unreconciled resources")
            quarantine = db.execute("SELECT quarantine FROM machine").fetchone()[0]
            ready = ready and quarantine is None
            db.execute(
                """UPDATE jobs SET stage='reported',manifest_sha256=?,execution_outcome=?,report_validity=?,cleanup_status=?,
                          machine_readiness=?,transfer_state='sealed' WHERE attempt_id=?""",
                (
                    manifest_sha256,
                    outcome,
                    validity,
                    cleanup_status,
                    "ready" if ready else "quarantined",
                    attempt,
                ),
            )
            if ready:
                db.execute("UPDATE machine SET owner=NULL WHERE owner=?", (attempt,))
            else:
                db.execute("UPDATE machine SET quarantine=COALESCE(quarantine,'cleanup/readiness uncertain')")
            admitted_ns = db.execute(
                "SELECT utc_ns FROM events WHERE attempt_id=? AND seq=1", (attempt,)
            ).fetchone()[0]
            wall_s = (time.time_ns() - admitted_ns) / 1e9
            total_budget = job["request"].get("budgets", {}).get("total_s")
            self._emit(
                db,
                attempt,
                "reported",
                {
                    "manifest_sha256": manifest_sha256,
                    "outcome": outcome,
                    "ready": ready,
                    "admission_to_seal_wall_s": wall_s,
                    "total_budget_s": total_budget,
                    "overrun_s": max(0, wall_s - total_budget) if total_budget is not None else None,
                },
            )
            return self._job(db, attempt)

    def ack(self, attempt, manifest_sha256, receipt_sha256):
        check_digest(receipt_sha256)
        check_digest(manifest_sha256)
        with self._db() as db:
            job = self._job(db, attempt)
            if job["report_validity"] != "valid":
                raise ValueError("cannot acknowledge an invalid or unverified report")
            if job["manifest_sha256"] != manifest_sha256 or job["receipt_sha256"] not in (
                None,
                receipt_sha256,
            ):
                raise ValueError("mismatched manifest or receipt")
            if not job["receipt_sha256"]:
                db.execute(
                    """UPDATE jobs SET receipt_sha256=?,transfer_state='acknowledged' WHERE attempt_id=?""",
                    (receipt_sha256, attempt),
                )
                self._emit(db, attempt, "acknowledged", dict(receipt_sha256=receipt_sha256))
            return self._job(db, attempt)

    def retirement(self, attempt, *, complete=False):
        """Persist intent before explicit post-ACK spool garbage collection."""
        with self._db() as db:
            job = self._job(db, attempt)
            if not job["receipt_sha256"] or job["report_validity"] != "valid":
                raise ValueError("evidence is retained until a verified receipt")
            if job["transfer_state"] == "retired":
                return job
            state = "retired" if complete else "retiring"
            if complete and job["transfer_state"] != "retiring":
                raise ValueError("missing retention intent")
            if job["transfer_state"] != state:
                db.execute("UPDATE jobs SET transfer_state=? WHERE attempt_id=?", (state, attempt))
                self._emit(db, attempt, state, {"manifest_sha256": job["manifest_sha256"]})
            return self._job(db, attempt)

    def retained_manifests(self):
        with self._db(write=False) as db:
            return dict(
                db.execute("""SELECT attempt_id,manifest_sha256 FROM jobs WHERE manifest_sha256 IS NOT NULL
                                      AND transfer_state IN ('sealed','acknowledged')""").fetchall()
            )

    def record_loss(self, attempt, *, operator, reason):
        """Offline operator attestation of emergency evidence loss. Never deletes bytes or synthesizes an ACK."""
        if not operator.strip() or not reason.strip():
            raise ValueError("loss requires attributed reason")
        with self._db() as db:
            job = self._job(db, attempt)
            if not job["manifest_sha256"] or job["receipt_sha256"]:
                raise ValueError("expected an unacknowledged sealed attempt")
            self._emit(
                db,
                attempt,
                "operator_attested_evidence_loss",
                {"operator": operator, "reason": reason, "manifest_sha256": job["manifest_sha256"]},
            )
            db.execute("UPDATE jobs SET transfer_state='loss_reported' WHERE attempt_id=?", (attempt,))

    def backup(self, destination):
        """Publish a complete WAL-aware snapshot atomically, without replacing any prior backup."""
        dest = Path(destination).absolute()
        verify_local_filesystem(dest)
        with tempfile.TemporaryDirectory(prefix=".journal-backup-", dir=dest.parent) as directory:
            staged = Path(directory) / "snapshot"
            fd = os.open(staged, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with self._db(write=False) as source:
                    target = sqlite3.connect(staged)
                    try:
                        source.backup(target)
                    finally:
                        target.close()
                os.fsync(fd)
                os.link(staged, dest)
                _sync_dir(dest.parent)
            finally:
                os.close(fd)

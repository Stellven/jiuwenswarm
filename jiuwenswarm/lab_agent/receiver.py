"""Fixture receiver for parallel Manager development. No central service or database credentials."""

import contextlib
import fcntl
import hashlib
import json
import os
import sqlite3
import stat
from pathlib import Path

from .evidence import CHUNK, MAX_METADATA, manifest_digest, validate_manifest
from .journal import _sync_dir, verify_local_filesystem, canonical, check_name


class FixtureReceiver:
    """A single-host receiver with immutable files and a transactional receipt outbox.

    The caller validates coverage against its own approved request via verify_report
    (raise or return False to reject). A failed check on a structurally valid report
    may be archived. A retry following a lost ACK returns the same receipt.
    """

    def __init__(self, root, *, max_bytes=4 * 1024**3):
        self.root = Path(root).absolute()
        self.objects = self.root / "objects"
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.objects.mkdir(exist_ok=True, mode=0o700)
        if self.root.is_symlink() or self.objects.is_symlink():
            raise ValueError("receiver requires real private storage directories")
        self.max_bytes = max_bytes
        verify_local_filesystem(self.root)
        with self._db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS reports(
                attempt TEXT PRIMARY KEY, manifest_digest TEXT NOT NULL, manifest TEXT NOT NULL, report TEXT NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS receipts(
                attempt TEXT PRIMARY KEY REFERENCES reports(attempt), receipt TEXT NOT NULL, digest TEXT UNIQUE NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS ack_outbox(
                attempt TEXT PRIMARY KEY REFERENCES receipts(attempt), ack TEXT NOT NULL, delivered INTEGER DEFAULT 0
            )""")
        _sync_dir(self.root)

    @contextlib.contextmanager
    def _db(self):
        db = sqlite3.connect(self.root / "receiver.sqlite3", timeout=5)
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA busy_timeout=5000")
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                yield db
        finally:
            db.close()

    def _fetch(self, attempt, item, open_artifact):
        digest, size = item["sha256"], item["size"]
        obj = self.objects / digest
        partial = self.objects / (digest + ".partial")
        if obj.exists():
            fd = os.open(obj, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as file:
                info = os.fstat(fd)
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_nlink != 1
                    or info.st_size != size
                    or hashlib.file_digest(file, "sha256").hexdigest() != digest
                ):
                    raise ValueError("receiver content store corruption")
                if info.st_mode & 0o222:
                    os.fchmod(fd, 0o400)
                    os.fsync(fd)
            return
        fd = os.open(partial, os.O_RDWR | os.O_NOFOLLOW | os.O_CREAT | os.O_NONBLOCK, 0o600)
        with os.fdopen(fd, "r+b") as local:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("receiver partial must be a private file")
            offset = local.seek(0, os.SEEK_END)
            if offset > size:
                raise ValueError("corrupt receiver partial")
            if offset < size:
                # Closing a broken transfer preserves the prefix. The final digest covers the whole file.
                with open_artifact(attempt, item["name"], offset) as remote:
                    while offset < size:
                        chunk = remote.read(min(CHUNK, size - offset))
                        if not chunk:
                            raise IOError("incomplete evidence transfer")
                        if len(chunk) > size - offset:
                            raise ValueError("artifact exceeds sealed size")
                        local.write(chunk)
                        offset += len(chunk)
                    if remote.read(1):
                        raise ValueError("artifact exceeds sealed size")
            local.flush()
            local.seek(0)
            if hashlib.file_digest(local, "sha256").hexdigest() != digest:
                partial.unlink()
                raise ValueError("retrieved evidence hash mismatch; partial discarded")
            os.fsync(fd)
            os.replace(partial, obj)
            os.fchmod(fd, 0o400)
            os.fsync(fd)
        _sync_dir(self.objects)

    def receive(self, attempt_id, manifest, open_artifact, *, verify_report):
        attempt = check_name(attempt_id)
        files = validate_manifest(manifest, attempt)
        if len(canonical(manifest)) > MAX_METADATA or sum(r["size"] for r in files.values()) > self.max_bytes:
            raise ValueError("receiver evidence budget exceeded")
        if not callable(verify_report):
            raise ValueError("receiver requires a request coverage validator")
        expected = manifest_digest(manifest)
        with (self.root / "transfer.lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self._db() as db:
                existing = db.execute(
                    "SELECT manifest_digest FROM reports WHERE attempt=?", (attempt,)
                ).fetchone()
            if existing and existing[0] != expected:
                raise ValueError("different manifest already committed for attempt")
            for r in files.values():
                self._fetch(attempt, r, open_artifact)
            # Retry can find content already renamed immediately before a crash.
            # Establish durable directory entries even on the existing-object path.
            _sync_dir(self.objects)
            report_sha = files["report.json"]["sha256"]
            report = json.loads((self.objects / report_sha).read_bytes())
            if (
                report.get("schema") != "spark-agent.report/1"
                or report.get("attempt_id") != attempt
                or report.get("report_validity") != "valid"
                or verify_report(report) is False
            ):
                raise ValueError("report failed receiver validation")
            receipt = dict(
                schema="spark-agent.fixture-receipt/1",
                attempt_id=attempt,
                manifest_sha256=expected,
                report_sha256=report_sha,
            )
            receipt_sha = hashlib.sha256(canonical(receipt)).hexdigest()
            ack = dict(
                schema="spark-agent.ack/1",
                attempt_id=attempt,
                manifest_sha256=expected,
                receipt_sha256=receipt_sha,
            )
            with self._db() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "INSERT OR IGNORE INTO reports VALUES(?,?,?,?)",
                    (attempt, expected, canonical(manifest).decode(), canonical(report).decode()),
                )
                db.execute(
                    "INSERT OR IGNORE INTO receipts VALUES(?,?,?)",
                    (attempt, canonical(receipt).decode(), receipt_sha),
                )
                db.execute(
                    "INSERT OR IGNORE INTO ack_outbox(attempt,ack) VALUES(?,?)",
                    (attempt, canonical(ack).decode()),
                )
            return ack

    def pending_acks(self):
        with self._db() as db:
            return [
                json.loads(r[0])
                for r in db.execute("SELECT ack FROM ack_outbox WHERE delivered=0 ORDER BY rowid")
            ]

    def mark_delivered(self, ack):
        with self._db() as db:
            updated = db.execute(
                "UPDATE ack_outbox SET delivered=1 WHERE attempt=? AND ack=?",
                (ack["attempt_id"], canonical(ack).decode()),
            )
            if not updated.rowcount:
                raise ValueError("unrecognized fixture ACK")

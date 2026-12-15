#!/usr/bin/env python3
"""Observe the public M2 ref and serialize the installed Bluezone release check."""

import argparse
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import time
import uuid

REPOSITORY = "Stellven/Inferece-Engine-SW-Factory"
REMOTE = f"https://github.com/{REPOSITORY}.git"
REF = "refs/heads/M2"
STATE_DIR = Path("/var/lib/ai4r-m2-release-check")
BROWSER_COMMAND = Path("/opt/ai4r/m2-release-check/bin/browser-release-check")
RECEIPT_SCHEMA = "ai4r.m2-release-check/2"
LEGACY_RECEIPT_SCHEMA = "ai4r.m2-release-check/1"
TERMINAL_STATUSES = {"passed", "failed", "cancelled", "missing_evidence"}
POLL_SECONDS = 30
RECEIPT_LIMIT = 64 * 1024
APP_ID = 0x4D32012B
STATE_VERSION = 1

SCHEMA = """
CREATE TABLE observations (
    id INTEGER PRIMARY KEY,
    sha TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN (
        'pending', 'superseded', 'already_dispatched', 'active', 'completed'
    )),
    related_observation INTEGER REFERENCES observations(id),
    campaign_id TEXT UNIQUE,
    dispatch_at TEXT,
    runner_command TEXT,
    runner_status TEXT,
    result TEXT,
    runner_exit_code INTEGER,
    receipt_sha256 TEXT,
    detail TEXT
);
CREATE UNIQUE INDEX one_active ON observations(status) WHERE status = 'active';
CREATE UNIQUE INDEX one_dispatch_per_sha ON observations(sha) WHERE campaign_id IS NOT NULL;
"""


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def observe_ref():
    # No checkout, local Git configuration, credentials, or redirects.
    result = subprocess.run(
        ["/usr/bin/git", "-c", "http.followRedirects=false", "ls-remote",
         "--exit-code", "--refs", REMOTE, REF],
        cwd="/",
        env={
            "PATH": "/usr/bin:/bin",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_ALLOW_PROTOCOL": "https",
            "GIT_TERMINAL_PROMPT": "0",
        },
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        check=True, timeout=15,
    )
    match = re.fullmatch(rb"([0-9a-f]{40})\t" + REF.encode("ascii") + rb"\n", result.stdout)
    if match is None or match[1] == b"0" * 40:
        raise ValueError("canonical M2 observation did not contain one full SHA")
    return match[1].decode("ascii")


@contextmanager
def poller_lock(state_dir):
    fd = os.open(state_dir / "poller.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("another poller owns this state directory") from exc
        yield
    finally:
        os.close(fd)


def initialize(state_dir):
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with poller_lock(state_dir):
        if (state_dir / "campaigns").exists():
            raise RuntimeError("campaign history is present; restore the existing state database")
        path = state_dir / "state.sqlite3"
        # Reinitialization would lose dispatch fences. Reserve the file exclusively.
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        with closing(sqlite3.connect(path)) as db:
            db.executescript(f"""BEGIN IMMEDIATE;
                {SCHEMA}
                PRAGMA application_id = {APP_ID};
                PRAGMA user_version = {STATE_VERSION};
                COMMIT;
            """)
        directory_fd = os.open(state_dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)


@contextmanager
def open_state(state_dir, *, readonly=False):
    uri = (state_dir / "state.sqlite3").as_uri()
    mode = "ro" if readonly else "rw"
    with closing(sqlite3.connect(f"{uri}?mode={mode}", uri=True)) as db:
        db.row_factory = sqlite3.Row
        if (db.execute("PRAGMA application_id").fetchone()[0] != APP_ID
                or db.execute("PRAGMA user_version").fetchone()[0] != STATE_VERSION):
            raise RuntimeError("unrecognized M2 release-check state")
        if not readonly:
            db.execute("PRAGMA synchronous = FULL")
            db.execute("PRAGMA foreign_keys = ON")
        yield db


def save_observation(db, sha):
    if not re.fullmatch("[0-9a-f]{40}", sha) or sha == "0" * 40:
        raise ValueError("invalid observed SHA")
    latest = db.execute("SELECT id, sha, status FROM observations ORDER BY id DESC LIMIT 1").fetchone()
    if latest is not None and latest["sha"] == sha:
        return
    existing = db.execute(
        "SELECT id FROM observations WHERE sha = ? AND campaign_id IS NOT NULL", (sha,)
    ).fetchone()
    timestamp = now()
    with db:
        inserted = db.execute(
            """INSERT INTO observations (sha, observed_at, updated_at, status, related_observation)
               VALUES (?, ?, ?, ?, ?)""",
            (sha, timestamp, timestamp, "pending" if existing is None else "already_dispatched",
             None if existing is None else existing["id"]),
        )
        if latest is not None and latest["status"] == "pending":
            db.execute(
                """UPDATE observations SET status = 'superseded', related_observation = ?, updated_at = ?
                   WHERE id = ?""",
                (inserted.lastrowid, timestamp, latest["id"]),
            )
    logging.info("observed %s at %s", sha, REF)


def receipt_path(state_dir, campaign_id):
    if not re.fullmatch("[0-9a-f]{32}", campaign_id):
        raise RuntimeError("invalid campaign ID in M2 release-check state")
    return state_dir / "campaigns" / campaign_id / "receipt.json"


def read_receipt(path, active):
    # The adapter writes one terminal receipt atomically. Keep opaque evidence out of logs.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return None, "invalid_terminal_receipt"
            raw = stream.read(RECEIPT_LIMIT + 1)
    except FileNotFoundError:
        return None, "missing_terminal_receipt"
    except OSError:
        return None, "unreadable_terminal_receipt"
    if len(raw) > RECEIPT_LIMIT:
        return None, "invalid_terminal_receipt"
    try:
        receipt = json.loads(raw)
    except (ValueError, RecursionError):
        return None, "invalid_terminal_receipt"
    expected = {
        "repository": REPOSITORY,
        "ref": REF,
        "sha": active["sha"],
        "campaign_id": active["campaign_id"],
    }
    if not isinstance(receipt, dict) or any(receipt.get(key) != value for key, value in expected.items()):
        return None, "receipt_identity_mismatch"
    status = receipt.get("status")
    if not isinstance(status, str) or status not in TERMINAL_STATUSES:
        return None, "invalid_terminal_status"
    if receipt.get("schema") != RECEIPT_SCHEMA:
        if receipt.get("schema") != LEGACY_RECEIPT_SCHEMA or status == "passed":
            return None, "unsupported_terminal_receipt_schema"
    return (status, hashlib.sha256(raw).hexdigest()), None


class Poller:
    def __init__(self, state_dir, db, *, browser_command=BROWSER_COMMAND, observe=observe_ref):
        self.state_dir = state_dir
        self.db = db
        self.browser_command = browser_command
        self.observe = observe
        self.child = None

    def reconcile(self):
        active = self.db.execute("SELECT * FROM observations WHERE status = 'active'").fetchone()
        if active is None:
            return False
        exit_code = active["runner_exit_code"]
        if self.child is not None:
            exit_code = self.child.poll()
            if exit_code is None:
                return True
            self.child = None
        path = receipt_path(self.state_dir, active["campaign_id"])
        receipt, detail = read_receipt(path, active)
        if receipt is None:
            if active["detail"] == "browser_launch_failed" and detail == "missing_terminal_receipt":
                return True
            if active["detail"] != detail or active["runner_exit_code"] != exit_code:
                with self.db:
                    self.db.execute(
                        """UPDATE observations SET detail = ?, runner_exit_code = ?, updated_at = ?
                           WHERE id = ?""",
                        (detail, exit_code, now(), active["id"]),
                    )
                logging.warning("campaign %s for %s blocked: %s", active["campaign_id"], active["sha"], detail)
            return True
        status, digest = receipt
        result = status
        detail = None
        if status == "passed" and exit_code not in (0, None):
            result = "runner_error"
            detail = "passed_receipt_with_nonzero_exit"
        elif exit_code is None:
            detail = "recovered_from_terminal_receipt"
        with self.db:
            self.db.execute(
                """UPDATE observations SET status = 'completed', runner_status = ?, result = ?,
                   runner_exit_code = ?, receipt_sha256 = ?, detail = ?, updated_at = ? WHERE id = ?""",
                (status, result, exit_code, digest, detail, now(), active["id"]),
            )
        logging.info("campaign %s for %s settled: %s (exit %s, detail %s)",
                     active["campaign_id"], active["sha"], result, exit_code, detail)
        return False

    def dispatch(self, pending):
        if not self.browser_command.is_file() or not os.access(self.browser_command, os.X_OK):
            logging.error("installed browser command is missing or not executable")
            return
        campaign_id = uuid.uuid4().hex
        path = receipt_path(self.state_dir, campaign_id)
        path.parent.mkdir(mode=0o700, parents=True)
        timestamp = now()
        # Commit the dispatch fence before starting any process. A crash here may
        # require reconciliation, but will never justify repeating the request.
        with self.db:
            self.db.execute(
                """UPDATE observations SET status = 'active', campaign_id = ?, dispatch_at = ?,
                   runner_command = ?, updated_at = ?, detail = 'dispatch_reserved' WHERE id = ?""",
                (campaign_id, timestamp, str(self.browser_command), timestamp, pending["id"]),
            )
        try:
            self.child = subprocess.Popen(
                [str(self.browser_command)], cwd=path.parent, stdin=subprocess.DEVNULL,
                env={
                    "PATH": "/usr/bin:/bin",
                    "HOME": str(self.state_dir),
                    "M2_RELEASE_REPOSITORY": REPOSITORY,
                    "M2_RELEASE_REF": REF,
                    "M2_RELEASE_SHA": pending["sha"],
                    "M2_RELEASE_CAMPAIGN_ID": campaign_id,
                    "M2_RELEASE_RECEIPT": str(path),
                },
            )
        except OSError:
            with self.db:
                self.db.execute(
                    """UPDATE observations SET detail = 'browser_launch_failed', updated_at = ?
                       WHERE id = ?""",
                    (now(), pending["id"]),
                )
            logging.error("browser launch failed for reserved campaign %s", campaign_id)
            return
        with self.db:
            self.db.execute(
                "UPDATE observations SET detail = 'browser_running', updated_at = ? WHERE id = ?",
                (now(), pending["id"]),
            )
        logging.info("launched campaign %s for %s", campaign_id, pending["sha"])

    def tick(self):
        occupied = self.reconcile()
        try:
            save_observation(self.db, self.observe())
        except (OSError, ValueError, subprocess.SubprocessError):
            logging.warning("canonical M2 observation unavailable; waiting for a fresh observation")
            return
        if not occupied:
            pending = self.db.execute(
                """SELECT * FROM observations WHERE id = (SELECT MAX(id) FROM observations)
                   AND status = 'pending'"""
            ).fetchone()
            if pending is not None:
                self.dispatch(pending)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, default=STATE_DIR)
    parser.add_argument("action", choices=("init", "status", "run"))
    args = parser.parse_args()
    state_dir = args.state_dir.resolve()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        if args.action == "init":
            initialize(state_dir)
        elif args.action == "status":
            with open_state(state_dir, readonly=True) as db:
                rows = db.execute("SELECT * FROM observations ORDER BY id").fetchall()
                observations = []
                for row in rows:
                    entry = dict(row)
                    if row["campaign_id"] is not None:
                        entry["receipt_path"] = str(receipt_path(state_dir, row["campaign_id"]))
                    observations.append(entry)
                print(json.dumps({
                    "repository": REPOSITORY, "ref": REF, "observations": observations,
                }, indent=2))
        else:
            with poller_lock(state_dir), open_state(state_dir) as db:
                poller = Poller(state_dir, db)
                while True:
                    poller.tick()
                    time.sleep(POLL_SECONDS)
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        logging.error("%s", exc)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

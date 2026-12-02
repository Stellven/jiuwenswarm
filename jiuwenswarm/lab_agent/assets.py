"""Immutable, operator-owned SSD cache. Workloads receive read-only bind mounts."""

from __future__ import annotations

from contextlib import closing, contextmanager
from contextvars import ContextVar
from datetime import datetime
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import time

from .journal import verify_local_filesystem


SHA = re.compile(r"[0-9a-f]{64}")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
MIB = 1024 * 1024


def canonical_bytes(value):
    """spark.lab-*/1 canonical representation, independently versioned from factory."""
    return json.dumps(
        value, allow_nan=False, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def digest(value):
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def require(value, message):
    if not value:
        raise ValueError(message)


def exact(obj, fields, where, optional=()):
    required = set(fields.split())
    require(
        isinstance(obj, dict) and required <= obj.keys() <= required | set(optional),
        f"Invalid fields in {where}",
    )


def text_field(value, size=1024):
    return isinstance(value, str) and 0 < len(value) <= size and "\x00" not in value


def valid_id(value):
    return isinstance(value, str) and NAME.fullmatch(value) is not None


def sha(value):
    return isinstance(value, str) and SHA.fullmatch(value) is not None


def instant(value):
    require(text_field(value), "Expected timezone-aware ISO time")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        require(parsed.tzinfo is not None, "Missing timezone")
        return parsed.timestamp()
    except (ValueError, OverflowError) as exc:
        raise ValueError("Invalid timezone-aware ISO time") from exc


def validate_manifest(doc):
    exact(
        doc,
        "schema asset_id kind revision format creator created_at source parents transform "
        "license sensitivity retention selection files metadata",
        "asset manifest",
    )
    require(doc["schema"] == "spark.lab-asset/1" and valid_id(doc["asset_id"]), "Unsupported asset")
    require(
        doc["kind"] in ("model", "tokenizer", "chat_template", "dataset", "corpus", "tool", "scorer"),
        "Unsupported asset kind",
    )
    for k in ("revision", "format", "creator", "license", "sensitivity", "retention"):
        require(text_field(doc[k]), f"Missing asset {k}")
    instant(doc["created_at"])
    source = doc["source"]
    exact(source, "kind snapshot retrieved_at", "source")
    require(valid_id(source["kind"]) and text_field(source["snapshot"]), "Invalid source identity")
    instant(source["retrieved_at"])
    parents = doc["parents"]
    require(
        isinstance(parents, list) and len(parents) <= 1024 and all(map(sha, parents)),
        "Invalid parent digests",
    )
    transform = doc["transform"]
    if transform is not None:
        exact(transform, "source_sha256 runtime_sha256 config_sha256 seed", "transform")
        require(
            all(sha(transform[k]) for k in ("source_sha256", "runtime_sha256", "config_sha256"))
            and type(transform["seed"]) is int,
            "Invalid transform lineage",
        )
    selection = doc["selection"]
    if selection is not None:
        exact(selection, "split ordered_ids rule membership_sha256 exclusions", "selection")
        require(text_field(selection["split"]) and text_field(selection["rule"]), "Invalid selection")
        ids = selection["ordered_ids"]
        excluded = selection["exclusions"]
        for group in (ids, excluded):
            require(
                isinstance(group, list)
                and all(text_field(x) for x in group)
                and len(set(group)) == len(group),
                "Invalid selection identifiers",
            )
        require(
            not set(ids).intersection(excluded) and selection["membership_sha256"] == digest(ids),
            "Selection membership mismatch",
        )
    elif doc["kind"] in ("dataset", "corpus"):
        raise ValueError("Dataset/corpus needs explicit selection provenance")
    require(isinstance(doc["metadata"], dict), "Missing asset metadata")
    if doc["kind"] == "model":
        require(text_field(doc["metadata"].get("quantization")), "Missing model quantization")
    files = doc["files"]
    require(isinstance(files, list) and 0 < len(files) <= 4096, "Invalid file count")
    names = set()
    for row in files:
        exact(row, "name size sha256", "asset file")
        # Only plain files. No archive extraction or traversal at any layer of this cache.
        name = row["name"]
        require(valid_id(name) and name not in names, "Invalid or duplicate asset filename")
        names.add(name)
        require(
            type(row["size"]) is int and row["size"] > 0 and sha(row["sha256"]), "Invalid asset file identity"
        )
    require(len(canonical_bytes(doc)) <= 4 * MIB, "Manifest too large")
    return digest(doc)


def _sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fingerprint(path):
    s = path.lstat()
    require(stat.S_ISREG(s.st_mode) and not s.st_mode & 0o222, "Unexpected writable/non-file asset")
    return [s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns]


class AssetCache:
    """Trusted root and approved source root must be on local operator-controlled storage.

    Imported files are copied and hashed, fsynced and atomically published. On
    reuse, read-only mode and recorded inode/size/mtime/ctime are checked. This
    trusts the host operator and filesystem, never a workload-writable mount.
    """

    def __init__(self, root, source_root):
        self._deadline = ContextVar("agent_cache_deadline", default=None)
        self.root = Path(root).absolute()
        self.source_root = Path(source_root).absolute()
        require(not self.root.is_symlink() and not self.source_root.is_symlink(), "Symlink cache/source root")
        verify_local_filesystem(self.root)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.objects = self.root / "objects"
        self.objects.mkdir(exist_ok=True, mode=0o700)
        self.db = self.root / "cache.sqlite"
        with self.deadline(time.monotonic() + 10), (self.root / ".lock").open("ab") as lock:
            self._acquire_file_lock(lock)
            require(not self.objects.is_symlink() and not self.db.is_symlink(), "Invalid cache storage")
            if not self.db.exists():
                require(
                    not any(self.objects.iterdir()) and not any(self.root.glob("cache.sqlite-*")),
                    "Cache index lost with existing state; restore and reconcile",
                )
            with closing(self._connect()) as db:
                mode = db.execute("PRAGMA journal_mode=WAL").fetchone()[0]
                require(mode.lower() == "wal", "Cache WAL unavailable")
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version == 0:
                    require(
                        not db.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone(),
                        "Unknown cache schema",
                    )
                    db.executescript("""
                        BEGIN IMMEDIATE;
                        CREATE TABLE assets(
                          digest TEXT PRIMARY KEY, doc BLOB NOT NULL, stats BLOB NOT NULL,
                          verified_utc REAL NOT NULL, stage_seconds REAL NOT NULL);
                        CREATE TABLE pins(
                          attempt TEXT NOT NULL, digest TEXT NOT NULL REFERENCES assets(digest),
                          PRIMARY KEY(attempt,digest));
                        PRAGMA user_version=1;
                        COMMIT;
                    """)
                else:
                    require(version == 1, "Unsupported cache index version")

    @contextmanager
    def deadline(self, when_monotonic):
        """Bound cache contention for this operation. Nested scopes can only shorten the deadline."""
        require(
            isinstance(when_monotonic, (float, int)) and math.isfinite(when_monotonic),
            "Invalid cache deadline",
        )
        outer = self._deadline.get()
        token = self._deadline.set(min(outer, when_monotonic) if outer is not None else when_monotonic)
        try:
            self._remaining()
            yield
        finally:
            self._deadline.reset(token)

    def _remaining(self):
        when = self._deadline.get()
        if when is None:
            return 10.0  # Default SQLite busy timeout for administrative calls.
        remaining = when - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Asset cache deadline expired")
        return remaining

    def _acquire_file_lock(self, lock):
        if self._deadline.get() is None:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return
        while True:
            self._remaining()
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                time.sleep(min(0.02, self._remaining()))

    def _connect(self):
        timeout = min(10.0, self._remaining())
        db = sqlite3.connect(self.db, timeout=timeout)
        try:
            db.execute(f"PRAGMA busy_timeout={int(timeout * 1000)}")
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA wal_autocheckpoint=256")
        except BaseException:
            db.close()
            raise
        return db

    @contextmanager
    def _locked(self):
        with (self.root / ".lock").open("ab") as lock:
            self._acquire_file_lock(lock)
            try:
                with closing(self._connect()) as db, db:
                    # Claim the index write slot before lengthy staging. No external
                    # SQLite writer can consume a new busy timeout at publication.
                    db.execute("BEGIN IMMEDIATE")
                    self._remaining()
                    yield db
                    self._remaining()
            except sqlite3.OperationalError as exc:
                if (
                    exc.sqlite_errorcode & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
                    and self._deadline.get() is not None
                ):
                    raise TimeoutError("Asset cache index lock timeout") from exc
                raise

    def _verified(self, db, key):
        require(sha(key), "Invalid asset digest")
        item = db.execute("SELECT doc,stats FROM assets WHERE digest=?", (key,)).fetchone()
        require(item is not None, f"Asset not staged: {key}")
        doc = json.loads(item[0])
        require(digest(doc) == key, "Cache manifest mismatch")
        obj = self.objects / key
        require(obj.is_dir() and not obj.is_symlink(), "Invalid cached directory")
        try:
            files = {}
            for x in obj.iterdir():
                self._remaining()
                files[x.name] = _fingerprint(x)
        except FileNotFoundError as exc:
            raise ValueError("Staged asset file missing") from exc
        require(files == json.loads(item[1]), f"Asset changed after verification: {key}")
        return doc

    def stage(self, manifest, *, max_bytes, timeout_seconds=600, min_free_bytes=0):
        """Only explicit operator staging consumes this separate copy/hash budget."""
        start = time.monotonic()
        key = validate_manifest(manifest)
        total = sum(x["size"] for x in manifest["files"])
        require(
            type(max_bytes) is int
            and max_bytes >= total
            and type(min_free_bytes) is int
            and min_free_bytes >= 0
            and math.isfinite(timeout_seconds)
            and timeout_seconds > 0,
            "Staging budget exceeded",
        )
        with self.deadline(start + timeout_seconds), self._locked() as db:
            if db.execute("SELECT 1 FROM assets WHERE digest=?", (key,)).fetchone():
                self._verified(db, key)
                return key
            require(shutil.disk_usage(self.objects).free >= total + min_free_bytes, "Cache headroom")
            dest = self.objects / key
            # A crash between rename and SQLite commit can leave an unregistered
            # object. No attempt could have pinned it. Recopy from approved source.
            if dest.exists():
                require(dest.is_dir() and not dest.is_symlink(), "Invalid orphan cache object")
                shutil.rmtree(dest)
            # Only this key's staging directory is ever recovered under the
            # exclusive publication lock. An interrupted copy is never visible as ready.
            partial = self.objects / (".partial-" + key)
            if partial.exists():
                require(partial.is_dir() and not partial.is_symlink(), "Invalid partial cache object")
                shutil.rmtree(partial)
            partial.mkdir(mode=0o700)
            try:
                source_fd = os.open(self.source_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    for row in manifest["files"]:
                        name = row["name"]
                        h = hashlib.sha256()
                        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=source_fd)
                        with os.fdopen(fd, "rb") as src, (partial / name).open("xb") as dst:
                            st = os.fstat(src.fileno())
                            require(
                                stat.S_ISREG(st.st_mode) and st.st_size == row["size"],
                                f"Wrong asset type or size: {name}",
                            )
                            remaining = row["size"]
                            while remaining:
                                self._remaining()
                                chunk = src.read(min(MIB, remaining))
                                require(chunk, "Truncated asset")
                                dst.write(chunk)
                                h.update(chunk)
                                remaining -= len(chunk)
                            require(
                                not src.read(1) and h.hexdigest() == row["sha256"], f"Wrong digest: {name}"
                            )
                            dst.flush()
                            os.fchmod(dst.fileno(), 0o444)
                            os.fsync(dst.fileno())
                finally:
                    os.close(source_fd)
                _sync_dir(partial)
                self._remaining()
                partial.rename(dest)
                _sync_dir(self.objects)
                stats = {x.name: _fingerprint(x) for x in dest.iterdir()}
                db.execute(
                    "INSERT INTO assets VALUES(?,?,?,?,?)",
                    (
                        key,
                        canonical_bytes(manifest),
                        canonical_bytes(stats),
                        time.time(),
                        time.monotonic() - start,
                    ),
                )
            finally:
                if partial.exists():
                    shutil.rmtree(partial)
        return key

    def manifest(self, key):
        with self._locked() as db:
            return self._verified(db, key)

    def verification(self, key):
        with self._locked() as db:
            self._verified(db, key)
            verified, elapsed = db.execute(
                "SELECT verified_utc,stage_seconds FROM assets WHERE digest=?", (key,)
            ).fetchone()
            return {
                "manifest_sha256": key,
                "cache_state": "verified",
                "verified_utc_epoch_s": verified,
                "stage_elapsed_s": elapsed,
                "reuse_check": "same immutable regular files; device/inode/size/mtime/ctime",
            }

    def path(self, key):
        self.manifest(key)
        return self.objects / key

    def pin(self, attempt, digests):
        require(valid_id(attempt), "Invalid attempt ID")
        with self._locked() as db:
            for key in set(digests):
                self._verified(db, key)
                db.execute("INSERT OR IGNORE INTO pins VALUES(?,?)", (attempt, key))

    def release(self, attempt):
        with self._locked() as db:
            db.execute("DELETE FROM pins WHERE attempt=?", (attempt,))

    def pin_owners(self):
        """Enumerate durable pins so the fenced service can reconcile journal owners."""
        with self._locked() as db:
            return [row[0] for row in db.execute("SELECT DISTINCT attempt FROM pins ORDER BY attempt")]

    def evict(self, key):
        require(sha(key), "Invalid asset digest")
        with self._locked() as db:
            require(not db.execute("SELECT 1 FROM pins WHERE digest=?", (key,)).fetchone(), "Asset pinned")
            if not db.execute("DELETE FROM assets WHERE digest=?", (key,)).rowcount:
                return False
            db.commit()
            shutil.rmtree(self.objects / key)
            _sync_dir(self.objects)
            return True

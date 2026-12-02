"""Local SSD evidence spool. Publication and lookup use versioned canonical JSON."""

import hashlib
import json
import os
import stat
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

from .journal import canonical, check_digest, check_name, _sync_dir

CHUNK = 256 * 1024
MAX_ENTRIES = 4096
MAX_METADATA = 2 * 1024 * 1024
MANIFEST = "manifest.json"


def model_report_reserve(cases):
    """Bytes retained for sealing after collecting model outputs and cleanup logs."""
    outputs = sum(len(case.get(group, ())) for case in cases for group in ("metrics", "checks", "artifacts"))
    # A native observation or missing-result row includes repeated request/case
    # identities and provenance. Each case may also carry a separate 1,024-char
    # diagnostic (up to 6 KiB JSON-escaped) and a verified input reference.
    # Preserve the existing 64 KiB reserve for small plans.
    return max(64 << 10, (16 + 8 * len(cases) + 2 * outputs) << 10)


def manifest_digest(manifest):
    return hashlib.sha256(canonical(manifest)).hexdigest()


def relative_name(name):
    if not isinstance(name, str) or not name or len(name.encode()) > 512 or "\\" in name:
        raise ValueError("invalid evidence name")
    path = PurePosixPath(name)
    if path.is_absolute() or path.as_posix() != name or len(path.parts) > 12 or not path.parts:
        raise ValueError("invalid evidence path")
    for part in path.parts:
        check_name(part)
    return name


def validate_manifest(manifest, attempt):
    if manifest.get("schema") != "spark-agent.manifest/1" or manifest.get("attempt_id") != attempt:
        raise ValueError("manifest version or attempt mismatch")
    files = manifest.get("artifacts")
    if not isinstance(files, list) or not 1 <= len(files) <= MAX_ENTRIES:
        raise ValueError("invalid manifest inventory")
    names = set()
    for row in files:
        name = relative_name(row["name"])
        if name in names or name == MANIFEST or type(row["size"]) is not int or row["size"] < 0:
            raise ValueError("duplicate or invalid artifact")
        if name == "report.json" and row["size"] > MAX_METADATA:
            raise ValueError("oversized report")
        check_digest(row["sha256"])
        names.add(name)
    if "report.json" not in names:
        raise ValueError("manifest has no report")
    return {r["name"]: r for r in files}


@contextmanager
def _dirfd(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
    try:
        yield fd
    finally:
        os.close(fd)


def _open(root, name):
    parts = PurePosixPath(relative_name(name)).parts
    with _dirfd(root) as root_fd:
        fd = os.dup(root_fd)
        try:
            for part in parts[:-1]:
                child = os.open(part, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=fd)
                os.close(fd)
                fd = child
            file_fd = os.open(parts[-1], os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=fd)
        finally:
            os.close(fd)
    stream = os.fdopen(file_fd, "rb")
    info = os.fstat(file_fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        stream.close()
        raise ValueError("artifact must be a private regular file")
    return stream


def _read_metadata(root, name):
    with _open(root, name) as stream:
        data = stream.read(MAX_METADATA + 1)
    if len(data) > MAX_METADATA:
        raise ValueError("oversized metadata")
    return json.loads(data)


def _publish(root, name, data):
    """Publish a complete file. Recovery reuses one deterministic temporary name per seal."""
    target = root / name
    partial = root.parent / (f".seal-{root.name}-{name}.partial")
    if target.exists():
        with _open(root, name) as stream:
            if stream.read(len(data) + 1) != data:
                raise ValueError(f"conflicting immutable {name}")
        return
    # Only the host-lock owner writes this attempt. Unlink the exact staging entry
    # first; an interrupted seal must never leave permanently unwritable partials.
    partial.unlink(missing_ok=True)
    fd = os.open(partial, os.O_WRONLY | os.O_EXCL | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as temp:
        try:
            temp.write(data)
            temp.flush()
            os.fchmod(temp.fileno(), 0o400)
            os.fsync(temp.fileno())
            os.replace(partial, target)
        finally:
            partial.unlink(missing_ok=True)
    _sync_dir(root)
    _sync_dir(root.parent)


def _raise_walk_error(error):
    raise error


class Evidence:
    def __init__(self, spool_dir):
        self.root = Path(spool_dir).absolute()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.root.is_symlink():
            raise ValueError("evidence root must be a real directory")

    def directory(self, attempt_id):
        path = self.root / check_name(attempt_id)
        path.mkdir(exist_ok=True, mode=0o700)
        with _dirfd(path):
            pass
        _sync_dir(self.root)
        return path

    def pending_report(self, attempt_id):
        return _read_metadata(self.root / check_name(attempt_id), "report.json")

    def manifest(self, attempt_id):
        path = self.root / check_name(attempt_id)
        manifest = _read_metadata(path, MANIFEST)
        validate_manifest(manifest, attempt_id)
        return manifest

    def seal(self, attempt_id, report, *, max_bytes):
        directory = self.directory(attempt_id)
        if report.get("attempt_id") != attempt_id:
            raise ValueError("report attempt mismatch")
        data = canonical(report)
        if len(data) > min(max_bytes, MAX_METADATA):
            raise ValueError("oversized report")
        _publish(directory, "report.json", data)
        inventory = []
        total = 0
        for base, dirs, names in os.walk(directory, followlinks=False, onerror=_raise_walk_error):
            here = Path(base)
            if any((here / d).is_symlink() for d in dirs):
                raise ValueError("symlink directory in evidence")
            for name in sorted(names):
                rel = (here / name).relative_to(directory).as_posix()
                if rel == MANIFEST:
                    continue
                if len(inventory) >= MAX_ENTRIES:
                    raise ValueError("too many evidence files")
                with _open(directory, rel) as stream:
                    before = os.fstat(stream.fileno())
                    total += before.st_size
                    if total > max_bytes:
                        raise ValueError("evidence budget exceeded")
                    digest = hashlib.sha256()
                    size = 0
                    while chunk := stream.read(CHUNK):
                        size += len(chunk)
                        if size > before.st_size:
                            raise ValueError("artifact changed during seal")
                        digest.update(chunk)
                    after = os.fstat(stream.fileno())
                    if size != before.st_size or after.st_mtime_ns != before.st_mtime_ns:
                        raise ValueError("artifact changed during seal")
                    os.fchmod(stream.fileno(), 0o400)
                    os.fsync(stream.fileno())
                inventory.append(dict(name=rel, size=size, sha256=digest.hexdigest()))
            _sync_dir(here)
        manifest = dict(
            schema="spark-agent.manifest/1",
            attempt_id=attempt_id,
            artifacts=sorted(inventory, key=lambda r: r["name"]),
        )
        validate_manifest(manifest, attempt_id)
        encoded = canonical(manifest)
        if len(encoded) > MAX_METADATA:
            raise ValueError("oversized manifest")
        _publish(directory, MANIFEST, encoded)
        return manifest

    def open_artifact(self, attempt_id, name, offset=0):
        files = validate_manifest(self.manifest(attempt_id), attempt_id)
        entry = files.get(relative_name(name))
        if not entry or type(offset) is not int or not 0 <= offset <= entry["size"]:
            raise ValueError("unknown artifact or invalid transfer offset")
        stream = _open(self.root / attempt_id, name)
        try:
            if os.fstat(stream.fileno()).st_size != entry["size"]:
                raise ValueError("sealed artifact size mismatch")
            stream.seek(offset)
            return stream
        except BaseException:
            stream.close()
            raise

    def retire(self, journal, attempt_id):
        """Explicit, repeatable post-ACK deletion. Entries outside the authenticated inventory are retained."""
        attempt = check_name(attempt_id)
        job = journal.retirement(attempt)
        if job["transfer_state"] == "retired":
            return
        source = self.root / attempt
        retiring = self.root / (".retiring-" + attempt)
        if source.exists():
            if retiring.exists() or manifest_digest(self.manifest(attempt)) != job["manifest_sha256"]:
                raise ValueError("retirement path or manifest conflict")
            source.rename(retiring)
            _sync_dir(self.root)
        if retiring.exists():
            with _dirfd(retiring):
                pass
            metadata = retiring / MANIFEST
            if metadata.exists():
                manifest = _read_metadata(retiring, MANIFEST)
                if manifest_digest(manifest) != job["manifest_sha256"]:
                    raise ValueError("retirement manifest mismatch")
                for name in validate_manifest(manifest, attempt):
                    path = retiring / name
                    try:
                        with _open(retiring, name):
                            pass
                    except FileNotFoundError:
                        continue
                    path.unlink()
                for base, dirs, files in os.walk(retiring, topdown=False, onerror=_raise_walk_error):
                    for d in dirs:
                        (Path(base) / d).rmdir()
                if set(retiring.iterdir()) != {metadata}:
                    raise ValueError("unexpected evidence in retiring directory")
                metadata.unlink()
            retiring.rmdir()
            _sync_dir(self.root)
        journal.retirement(attempt, complete=True)

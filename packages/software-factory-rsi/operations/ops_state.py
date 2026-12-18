"""File primitives for the independent RSI operations workspace."""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time

try:
    import fcntl
except ImportError:  # Windows uses the streaming copy path.
    fcntl = None


def operations_dir():
    value = os.environ.get("RSI_OPERATIONS_DIR")
    if not value:
        raise ValueError("Set RSI_OPERATIONS_DIR to the RSI state directory.")
    return Path(value).expanduser().resolve()


def stamp():
    return datetime.now(timezone.utc).isoformat()


def fresh(timestamp, seconds):
    try:
        at = datetime.fromisoformat(timestamp)
        return at.tzinfo is not None and -5 <= time.time() - at.timestamp() <= seconds
    except (TypeError, ValueError, OverflowError):
        return False


def read_json(file, limit=2_000_000):
    with file.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("JSON exceeds the read limit")
    return json.loads(data)


def atomic_json(file, value):
    file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=file.parent, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(value, stream, separators=(",", ":"), allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(file)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _database_file_stamp(file, *, size_limit):
    try:
        info = file.stat()
    except FileNotFoundError:
        return None
    if not file.is_file() or file.is_symlink() or (size_limit is not None and info.st_size > size_limit):
        raise ValueError("Unsupported database source")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def database_file_stamp(file):
    return _database_file_stamp(file, size_limit=128 * 1024 * 1024)


def _clone_or_copy(source, target):
    if fcntl is not None and os.name == "posix":
        with source.open("rb") as incoming, target.open("wb") as outgoing:
            try:
                # FICLONE preserves independent copy-on-write contents on supported Linux filesystems.
                fcntl.ioctl(outgoing.fileno(), 0x40049409, incoming.fileno())
                return
            except OSError:
                pass
    shutil.copyfile(source, target)


def database_snapshot(file):
    """Keep provider database copies bounded."""
    return _database_snapshot(file, database_file_stamp, shutil.copyfile)


def controller_snapshot(ops):
    """Read only the owned controller journal without the provider file-size ceiling."""
    root = ops.resolve() / "controller"
    if root.is_symlink():
        raise ValueError("Unsupported controller directory")
    return _database_snapshot(root / "journal.sqlite",
                              lambda file: _database_file_stamp(file, size_limit=None), _clone_or_copy)


@contextmanager
def _database_snapshot(file, file_stamp, copy_file):
    """SQLite may create WAL sidecars. Open only a private, stable base and committed WAL copy."""
    sources = (file, file.with_name(file.name + "-wal"))
    with tempfile.TemporaryDirectory(prefix="rsi-operations-read-") as temp:
        target = Path(temp) / file.name
        for _ in range(4):
            before = tuple(map(file_stamp, sources))
            if not before[0]:
                raise FileNotFoundError(file)
            try:
                for source, info in zip(sources, before):
                    copy = target.with_name(source.name)
                    if info:
                        copy_file(source, copy)
                    else:
                        copy.unlink(missing_ok=True)
                if before == tuple(map(file_stamp, sources)):
                    break
            except FileNotFoundError:
                continue
        else:
            raise ValueError("Database changed while copying")
        with closing(sqlite3.connect(target.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            yield db

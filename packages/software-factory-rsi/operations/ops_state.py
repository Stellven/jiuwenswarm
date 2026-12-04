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


def database_file_stamp(file):
    try:
        info = file.stat()
    except FileNotFoundError:
        return None
    if not file.is_file() or file.is_symlink() or info.st_size > 128 * 1024 * 1024:
        raise ValueError("Unsupported database source")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@contextmanager
def database_snapshot(file):
    """SQLite can create WAL sidecars in mode=ro. Open only a private, stable copy."""
    sources = (file, file.with_name(file.name + "-wal"))
    with tempfile.TemporaryDirectory(prefix="rsi-operations-read-") as temp:
        target = Path(temp) / file.name
        for _ in range(4):
            before = tuple(map(database_file_stamp, sources))
            if not before[0]:
                raise FileNotFoundError(file)
            try:
                for source, info in zip(sources, before):
                    copy = target.with_name(source.name)
                    if info:
                        shutil.copyfile(source, copy)
                    else:
                        copy.unlink(missing_ok=True)
                if before == tuple(map(database_file_stamp, sources)):
                    break
            except FileNotFoundError:
                continue
        else:
            raise ValueError("Database changed while copying")
        with closing(sqlite3.connect(target.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            yield db

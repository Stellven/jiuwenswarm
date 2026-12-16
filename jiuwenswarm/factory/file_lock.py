"""Exclusive advisory locks for dedicated Factory lock files."""
from contextlib import contextmanager
import errno
import os
from pathlib import Path
import time


@contextmanager
def exclusive_file_lock(path: str | Path, *, blocking: bool = True):
    """Hold a lock until the context exits. A busy nonblocking lock raises BlockingIOError."""
    with open(path, 'a+b') as lock:
        fd = lock.fileno()
        if os.name == 'nt':
            import msvcrt

            # Windows can lock a byte beyond EOF, so the lock file can stay empty.
            lock.seek(0)
            while True:
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno not in {errno.EACCES, errno.EAGAIN}:
                        raise
                    if not blocking:
                        raise BlockingIOError(errno.EAGAIN, 'File lock is busy', path) from exc
                    time.sleep(0.05)
            # Closing the handle releases its byte-range lock.
        else:
            import fcntl

            flags = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
            fcntl.flock(fd, flags)
        yield

"""A digest-addressed, verified blob cache, and the transfers that fill it.

One cache per lab manager (or per lab agent, or per factory worker), shared by every
request. A blob is installed under its SHA-256 only after the whole content hashed to it,
so whatever is in ``sha256/`` is good, and a repeated or overlapping delivery never moves
the same bytes twice::

    <root>/sha256/<hex>          verified, read-only, immutable
    <root>/partial/<hex>         an upload or download in progress (resumable)
    <root>/views/<name>/...      read-only directories of hard links (a pack with its file names)
    <root>/pins/<name>.json      retention pins: blobs and views that cleanup never removes

Bytes are hashed while they arrive. The hash state of each partial blob stays in memory
while it grows, so a sequential transfer is verified without reading the file again; a
resumed transfer (new process) rehashes only the prefix already on disk, once.

``negotiate`` asks a peer which digests it lacks before anything is sent; ``push`` and
``pull`` then move only those, with bounded parallelism across blobs, ranged chunks that
resume after a broken connection, and verification on both sides.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import errno
import hashlib
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import tempfile
import threading

SHA256 = re.compile(r'^[a-f0-9]{64}$')
PART = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._+-]{0,127}$')
BLOCK = 1 << 20
PARALLEL = int(os.environ.get('FACTORY_BLOB_PARALLEL', '4'))


class BlobError(ValueError):
    pass


def check_digest(sha256):
    if not isinstance(sha256, str) or not SHA256.fullmatch(sha256):
        raise BlobError('Invalid blob digest')
    return sha256


def safe_relative(name):
    """A relative POSIX file name inside a view: no root, no ``..``, plain parts only."""
    if not isinstance(name, str) or not name or '\\' in name or name.startswith('/'):
        raise BlobError(f'Unsafe file name {name!r}')
    parts = PurePosixPath(name).parts
    if len(parts) > 8 or any(not PART.fullmatch(part) for part in parts):
        raise BlobError(f'Unsafe file name {name!r}')
    return '/'.join(parts)


def hash_file(path):
    digest, size = hashlib.sha256(), 0
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(BLOCK), b''):
            digest.update(block)
            size += len(block)
    return digest.hexdigest(), size


def _fsync_dir(path):
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


class BlobStore:
    def __init__(self, root):
        self.root = Path(root).expanduser()
        self._hashers = {}            # sha -> (offset, hasher) for partial blobs growing in this process
        self._guard = threading.Lock()
        self._locks = {}

    # ---- layout ---------------------------------------------------------------------------
    def path(self, sha256):
        return self.root / 'sha256' / check_digest(sha256)

    def _partial(self, sha256):
        return self.root / 'partial' / check_digest(sha256)

    def lock(self, sha256):
        with self._guard:
            return self._locks.setdefault(sha256, threading.Lock())

    @contextmanager
    def download_lock(self, sha256):
        """Serialize a partial download across clients that share this cache."""
        lock = self.root / 'download-locks' / check_digest(sha256)
        lock.parent.mkdir(parents=True, exist_ok=True)
        # Keep the file in place so waiting and arriving processes lock the same inode.
        with lock.open('a+b') as handle:
            if os.name == 'nt':
                import msvcrt

                while True:
                    try:
                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                        break
                    except OSError as exc:
                        if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                            raise
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX)
            yield

    def size(self, sha256):
        """Size of a verified blob, or None."""
        path = self.path(sha256)
        return path.stat().st_size if path.is_file() else None

    def has(self, sha256, size=None):
        found = self.size(sha256)
        return found is not None and (size is None or found == size)

    def partial_size(self, sha256):
        path = self._partial(sha256)
        return path.stat().st_size if path.is_file() else 0

    def missing(self, wanted):
        """Descriptors (``sha256``, ``size``) not in the cache, each with the bytes already staged."""
        rows = []
        for item in wanted:
            sha, size = check_digest(item['sha256']), int(item['size'])
            if not self.has(sha, size):
                rows.append(dict(sha256=sha, size=size, partial=min(self.partial_size(sha), size)))
        return rows

    # ---- writing --------------------------------------------------------------------------
    def _promote(self, partial, sha256):
        target = self.path(sha256)
        target.parent.mkdir(parents=True, exist_ok=True)
        if os.name == 'nt':
            if target.exists():
                partial.unlink(missing_ok=True)
            else:
                os.replace(partial, target)
            os.chmod(target, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
            return
        os.chmod(partial, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
        try:
            os.link(partial, target)      # atomic: never replaces an installed blob
        except FileExistsError:
            pass
        except OSError:                   # a filesystem without hard links
            if not target.exists():
                os.replace(partial, target)
        partial.unlink(missing_ok=True)
        _fsync_dir(target.parent)
        return target

    def install_complete_partial(self, sha256, size):
        """Recover bytes left on disk by a downloader interrupted before promotion."""
        partial = self._partial(sha256)
        try:
            actual = hash_file(partial)
        except FileNotFoundError:
            return False
        with self._guard:
            self._hashers.pop(sha256, None)
        if actual == (sha256, size):
            self._promote(partial, sha256)
            return True
        partial.unlink()
        return False

    def receive(self, sha256, size, offset, stream, length):
        """Append ``length`` bytes at ``offset`` of blob ``sha256``; install it once complete.

        Returns the bytes staged so far (``size`` once installed). The bytes are hashed as they
        arrive; a blob that does not hash to its name is discarded, never installed.
        """
        check_digest(sha256)
        if not isinstance(size, int) or size < 0:
            raise BlobError('Blob size is missing')
        if self.has(sha256, size):
            return size
        partial = self._partial(sha256)
        partial.parent.mkdir(parents=True, exist_ok=True)
        have = partial.stat().st_size if partial.is_file() else 0
        if offset != have or length < 0 or offset + length > size:
            raise BlobError(f'Offset {offset} does not continue the {have} bytes staged')
        if have == size and partial.is_file():
            if self.install_complete_partial(sha256, size):
                return size
            raise BlobError(f'Content does not match its digest {sha256[:16]}; discarded')
        with self._guard:
            known = self._hashers.get(sha256)
        if known is None or known[0] != have:
            hasher = hashlib.sha256()
            if have:
                with partial.open('rb') as old:
                    for block in iter(lambda: old.read(BLOCK), b''):
                        hasher.update(block)
        else:
            hasher = known[1]
        written = 0
        try:
            with partial.open('ab') as output:
                left = length
                while left:
                    block = stream.read(min(BLOCK, left))
                    if not block:
                        raise BlobError('Transfer ended early')
                    output.write(block)
                    hasher.update(block)
                    left -= len(block)
                    written += len(block)
                output.flush()
                os.fsync(output.fileno())
        except BaseException:
            with self._guard:
                self._hashers.pop(sha256, None)
            raise
        have += written
        if have < size:
            with self._guard:
                self._hashers[sha256] = (have, hasher)
            return have
        with self._guard:
            self._hashers.pop(sha256, None)
        if hasher.hexdigest() != sha256:
            partial.unlink(missing_ok=True)
            raise BlobError(f'Content does not match its digest {sha256[:16]}; discarded')
        self._promote(partial, sha256)
        return size

    def put_file(self, source, sha256=None, link=False):
        """Install a local file; return (sha256, size). One pass: copied and hashed together.

        ``link`` hard-links instead of copying (no extra bytes on disk). Use it only for a file
        the caller will never change again: the blob shares its inode and becomes read-only.
        """
        from .pack_parts import Slice  # a byte range of a file (a shard part) is installed like a file
        sliced = isinstance(source, Slice)
        if not sliced:
            source = Path(source)
        if sha256 and self.has(sha256, source.stat().st_size):
            return sha256, source.stat().st_size
        staging = self.root / 'partial'
        staging.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(dir=staging, prefix='.put-')
        temporary = Path(temporary)
        try:
            if link and not sliced:
                os.close(fd)
                temporary.unlink()
                os.link(source, temporary)
                digest, size = hash_file(temporary)
            else:
                hasher, size = hashlib.sha256(), 0
                with os.fdopen(fd, 'wb') as output, source.open('rb') as stream:
                    for block in iter(lambda: stream.read(BLOCK), b''):
                        output.write(block)
                        hasher.update(block)
                        size += len(block)
                    output.flush()
                    os.fsync(output.fileno())
                digest = hasher.hexdigest()
            if sha256 and digest != sha256:
                raise BlobError(f'{source.name}: content is not {sha256[:16]}')
            if not self.has(digest, size):
                self._promote(temporary, digest)
        finally:
            temporary.unlink(missing_ok=True)
        return digest, size

    def verify(self, sha256, size=None):
        """Rehash an installed blob. Returns True when it still matches its name."""
        path = self.path(sha256)
        if not path.is_file():
            return False
        digest, got = hash_file(path)
        return digest == sha256 and (size is None or got == size)

    # ---- views ------------------------------------------------------------------------------
    def view(self, name, members, verify=False):
        """A read-only directory of ``members`` (``name``, ``sha256``, ``size``) under their names.

        The directory appears (atomic rename) only after every member is present, has its size,
        and (``verify``) rehashes to its digest. An existing complete view is reused.
        """
        if not PART.fullmatch(name):
            raise BlobError('Invalid view name')
        target = self.root / 'views' / name
        if (target / '.complete').is_file():
            return target
        problems = []
        names = set()
        for member in members:
            rel = safe_relative(member['name'])
            if rel in names:
                problems.append(f'{rel}: listed twice')
            names.add(rel)
            if not self.has(member['sha256'], member['size']):
                problems.append(f'{rel}: blob {member["sha256"][:16]} is missing')
            elif verify and not self.verify(member['sha256'], member['size']):
                problems.append(f'{rel}: blob {member["sha256"][:16]} no longer matches its digest')
        if problems:
            raise BlobError('Cannot expose the view: ' + '; '.join(problems[:10]))
        target.parent.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(dir=target.parent, prefix='.staging-'))
        try:
            for member in members:
                rel = safe_relative(member['name'])
                destination = staging / rel
                destination.parent.mkdir(parents=True, exist_ok=True)
                try:
                    os.link(self.path(member['sha256']), destination)
                except OSError:
                    os.symlink(self.path(member['sha256']), destination)
            (staging / '.complete').write_text('\n'.join(sorted(names)) + '\n')
            for directory, _, _ in os.walk(staging):
                os.chmod(directory, 0o555)
            try:
                os.rename(staging, target)
            except OSError:
                if not (target / '.complete').is_file():
                    raise
        finally:
            if staging.exists():
                for directory, _, _ in os.walk(staging):
                    os.chmod(directory, 0o755)
                shutil.rmtree(staging, ignore_errors=True)
        return target


    def drop_view(self, name):
        """Remove a view (its directories are read-only by design); the blobs stay in the cache."""
        target = self.root / 'views' / name
        if not PART.fullmatch(name) or not target.is_dir():
            return False
        for directory, _, _ in os.walk(target):
            os.chmod(directory, 0o755)
        shutil.rmtree(target)
        return True

    # ---- retention (pins and LRU collection; see cleanup.py) -------------------------------------
    def pin(self, name, digests=(), views=(), note=''):
        """Keep ``digests`` and ``views`` (e.g. a pinned release or pack) out of every collection."""
        import json
        import time
        if not PART.fullmatch(name or ''):
            raise BlobError('Invalid pin name')
        digests = sorted({check_digest(d) for d in digests})
        views = sorted(set(views))
        if any(not PART.fullmatch(v) for v in views):
            raise BlobError('Invalid view name')
        directory = self.root / 'pins'
        directory.mkdir(parents=True, exist_ok=True)
        temp = directory / f'.{name}.json.tmp'
        temp.write_text(json.dumps(dict(name=name, blobs=digests, views=views, note=note, created=time.time()),
                                   indent=2) + '\n')
        os.replace(temp, directory / f'{name}.json')
        return directory / f'{name}.json'

    def unpin(self, name):
        if not PART.fullmatch(name or ''):
            raise BlobError('Invalid pin name')
        path = self.root / 'pins' / f'{name}.json'
        if path.is_file():
            path.unlink()
            return True
        return False

    def pins(self):
        """Every pin record. An unreadable pin file raises: collection must not run on a partial pin set."""
        import json
        directory = self.root / 'pins'
        if not directory.is_dir():
            return []
        return [json.loads(path.read_text()) for path in sorted(directory.glob('*.json'))]

    def pinned(self):
        """(pinned blob digests, pinned view names)."""
        blobs, views = set(), set()
        for record in self.pins():
            blobs.update(record.get('blobs', []))
            views.update(record.get('views', []))
        return blobs, views

    def blobs(self):
        """Installed blobs as (sha256, size, last_used) with last_used = max(atime, mtime)."""
        base = self.root / 'sha256'
        if not base.is_dir():
            return []
        rows = []
        for path in base.iterdir():
            if SHA256.fullmatch(path.name) and path.is_file():
                info = path.stat()
                rows.append((path.name, info.st_size, max(info.st_atime, info.st_mtime)))
        return rows

    def collectable(self, keep_bytes=None, older_than=None, protect=(), now=None):
        """The blobs an LRU collection removes, least recently used first, as (sha256, size, last_used).

        Pinned blobs, blobs linked from a pinned view and ``protect`` are never chosen. With
        ``older_than`` (seconds) only blobs unused for that long qualify; with ``keep_bytes`` the
        collection stops once every remaining blob (kept ones included) fits in that many bytes.
        """
        import time
        now = time.time() if now is None else now
        pinned, views = self.pinned()
        kept = set(protect) | pinned
        for view in views:
            kept |= self.view_digests(view)
        rows = sorted(self.blobs(), key=lambda row: row[2])
        total = sum(size for _, size, _ in rows)
        chosen = []
        for sha, size, used in rows:
            if keep_bytes is not None and total <= keep_bytes:
                break
            if sha in kept or (older_than is not None and now - used < older_than):
                continue
            chosen.append((sha, size, used))
            total -= size
        return chosen

    def view_digests(self, name):
        """Digests of the blobs a view links (by inode), empty for a missing view."""
        target = self.root / 'views' / name
        if not PART.fullmatch(name) or not target.is_dir():
            return set()
        inodes = set()
        for directory, _, files in os.walk(target):
            for file in files:
                try:
                    info = os.stat(os.path.join(directory, file))
                except OSError:
                    continue
                inodes.add((info.st_dev, info.st_ino))
        return {sha for sha, _, _ in self.blobs()
                if (lambda i: (i.st_dev, i.st_ino))(self.path(sha).stat()) in inodes}

    def remove(self, sha256):
        """Delete one installed blob (links from requests or views keep their own bytes alive)."""
        path = self.path(sha256)
        if path.is_file():
            path.unlink()
            return True
        return False


# ---- transfers ------------------------------------------------------------------------------
def _bounded(function, items, parallel):
    """Run ``function`` on every item with at most ``parallel`` at a time; raise the first error."""
    items = list(items)
    if not items:
        return []
    if parallel <= 1 or len(items) == 1:
        return [function(item) for item in items]
    with ThreadPoolExecutor(max_workers=min(parallel, len(items))) as pool:
        return list(pool.map(function, items))


def push(remote, request_id, items, parallel=None, progress=None):
    """Send local blobs a peer lacks. ``items`` are (descriptor, local path).

    Asks the peer first (one round trip), then uploads only what is missing, resuming from the
    bytes it already staged. Returns ``dict(sent_bytes, skipped, sent)``.
    """
    from .pack_parts import Slice
    items = [(dict(sha256=d['sha256'], size=d['size'], name=d.get('name') or d['sha256'][:16]),
              p if isinstance(p, Slice) else Path(p)) for d, p in items]
    by_sha = {d['sha256']: (d, p) for d, p in items}
    missing = remote.blobs_missing(request_id, [d for d, _ in by_sha.values()])
    sent = []

    def one(row):
        descriptor, path = by_sha[row['sha256']]
        moved = remote.blob_upload(request_id, descriptor, path, progress=progress)
        sent.append(dict(sha256=row['sha256'], name=descriptor['name'], bytes=moved))
        return moved

    moved = _bounded(one, missing, parallel or PARALLEL)
    return dict(sent_bytes=sum(moved), sent=sent, skipped=len(by_sha) - len(missing), blobs=len(by_sha))


def pull(remote, request_id, descriptors, store, parallel=None, progress=None):
    """Fetch the blobs ``store`` lacks from a peer. Returns ``dict(received_bytes, skipped)``."""
    unique = {d['sha256']: d for d in descriptors}
    wanted = store.missing(unique.values())

    def one(row):
        return remote.blob_download(request_id, unique[row['sha256']], store, progress=progress)

    received = _bounded(one, wanted, parallel or PARALLEL)
    return dict(received_bytes=sum(received), skipped=len(unique) - len(wanted), blobs=len(unique))

"""Quantized packs on the wire: shard parts, reassembly and the delta plan.

A quantized pack is a set of GGUF shards (``llama-quantize --keep-split`` keeps the source sharding, so a recipe
that changes some layers rewrites only the shards that hold them). Every shard of a split pack carries the whole
metadata block in its header, so a change of metadata alone (file type, imatrix names, a quantizer version) gives
every shard new bytes even where its tensor data did not change. To keep such a change cheap, a shard can travel
as two parts:

* ``gguf-header``: bytes ``[0, data_offset)``: magic, metadata, tensor table and alignment padding (small);
* ``gguf-data``: bytes ``[data_offset, end)``: the tensor data (almost all of the bytes).

The release names the shard by its whole SHA-256 and lists the parts (``pack.members[].parts``). The factory
sends only the parts the lab manager lacks; the lab manager concatenates them, checks the whole digest and only
then installs the shard (``assemble``), so nothing unverified is ever admitted. A shard the lab already holds whole
moves no bytes at all. Each part is an ordinary blob, so a dropped connection resumes from the staged offset like
any other blob (blobstore.py).

``plan`` tells both sides, before anything moves, what a new pack costs against what the lab holds: per shard
``have`` (no bytes), ``header`` (header part only), ``data``/``new`` (the data part or the whole shard), with the
reason read from the headers (which tensors changed).
"""
import hashlib
import os
from pathlib import Path
import struct
import tempfile

PARTS_FORMAT = 'gguf-parts/1'
BLOCK = 8 << 20
GGUF_MAGIC = b'GGUF'
# GGUF value types: size in bytes for the fixed ones; 8 = string, 9 = array.
_FIXED = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}
_FORMAT = {0: '<B', 1: '<b', 2: '<H', 3: '<h', 4: '<I', 5: '<i', 6: '<f', 7: '<?', 10: '<Q', 11: '<q', 12: '<d'}


class PackError(ValueError):
    pass


# ---- GGUF header -----------------------------------------------------------------------------
class _Reader:
    def __init__(self, stream):
        self.stream = stream

    def take(self, n):
        data = self.stream.read(n)
        if len(data) != n:
            raise PackError('truncated GGUF header')
        return data

    def u32(self):
        return struct.unpack('<I', self.take(4))[0]

    def u64(self):
        return struct.unpack('<Q', self.take(8))[0]

    def string(self):
        n = self.u64()
        if n > 1 << 24:
            raise PackError('GGUF string too long')
        return self.take(n).decode('utf-8', 'replace')

    def value(self, kind):
        if kind in _FIXED:
            return struct.unpack(_FORMAT[kind], self.take(_FIXED[kind]))[0]
        if kind == 8:
            return self.string()
        if kind == 9:
            inner, count = self.u32(), self.u64()
            if inner in _FIXED:  # skip fixed-size arrays without decoding them
                self.take(_FIXED[inner] * count)
                return f'<array {count}>'
            return [self.value(inner) for _ in range(count)]
        raise PackError(f'unknown GGUF value type {kind}')


def header(path):
    """``dict(version, metadata, tensors, alignment, data_offset, size)`` of one GGUF file, from its header only.
    ``tensors`` is ``[(name, type id, shape, offset in the data section)]`` in file order."""
    path = Path(path)
    with path.open('rb') as stream:
        reader = _Reader(stream)
        if reader.take(4) != GGUF_MAGIC:
            raise PackError(f'{path.name}: not a GGUF file')
        version = reader.u32()
        if version < 2:
            raise PackError(f'{path.name}: GGUF version {version} is not supported')
        n_tensors, n_kv = reader.u64(), reader.u64()
        metadata = {}
        for _ in range(n_kv):
            key = reader.string()
            metadata[key] = reader.value(reader.u32())
        tensors = []
        for _ in range(n_tensors):
            name = reader.string()
            dims = reader.u32()
            shape = [reader.u64() for _ in range(dims)]
            kind, offset = reader.u32(), reader.u64()
            tensors.append((name, kind, shape, offset))
        alignment = int(metadata.get('general.alignment', 32))
        end = stream.tell()
    data_offset = (end + alignment - 1) // alignment * alignment
    size = path.stat().st_size
    if data_offset > size:
        raise PackError(f'{path.name}: data section starts past the end of the file')
    return dict(version=version, metadata=metadata, tensors=tensors, alignment=alignment, data_offset=data_offset,
                size=size)


def is_gguf(path):
    try:
        with Path(path).open('rb') as stream:
            return stream.read(4) == GGUF_MAGIC
    except OSError:
        return False


# ---- parts -----------------------------------------------------------------------------------
def parts_of(path):
    """One read of a GGUF shard: its whole SHA-256 and its two parts.
    Returns ``dict(sha256, size, parts=[{role, sha256, size, offset}, ...])``."""
    path = Path(path)
    split = header(path)['data_offset']
    whole, head, data = hashlib.sha256(), hashlib.sha256(), hashlib.sha256()
    done = 0
    with path.open('rb') as stream:
        while True:
            block = stream.read(BLOCK)
            if not block:
                break
            whole.update(block)
            if done < split:
                cut = min(len(block), split - done)
                head.update(block[:cut])
                data.update(block[cut:])
            else:
                data.update(block)
            done += len(block)
    return dict(sha256=whole.hexdigest(), size=done, parts=[
        dict(role='gguf-header', sha256=head.hexdigest(), size=split, offset=0),
        dict(role='gguf-data', sha256=data.hexdigest(), size=done - split, offset=split)])


class Slice:
    """A byte range of a file used as a blob source: ``open('rb')`` returns a reader of just that range (its own
    offsets start at 0), so the resumable uploads of blobstore and lab_http send a part without copying it."""

    def __init__(self, path, offset, length):
        self.path, self.offset, self.length = Path(path), int(offset), int(length)

    @property
    def name(self):
        return f'{self.path.name}[{self.offset}:+{self.length}]'

    def __fspath__(self):
        return str(self.path)

    def __repr__(self):
        return f'Slice({self.path.name}, {self.offset}, {self.length})'

    def open(self, mode='rb'):
        if mode != 'rb':
            raise ValueError('a Slice is read-only')
        return _SliceReader(self.path.open('rb'), self.offset, self.length)

    def stat(self):
        return os.stat_result((0, 0, 0, 0, 0, 0, self.length, 0, 0, 0))


class _SliceReader:
    def __init__(self, stream, offset, length):
        self.stream, self.offset, self.length, self.position = stream, offset, length, 0
        stream.seek(offset)

    def read(self, n=-1):
        left = self.length - self.position
        if n is None or n < 0 or n > left:
            n = left
        data = self.stream.read(n)
        self.position += len(data)
        return data

    def seek(self, position, whence=0):
        target = position if whence == 0 else self.position + position if whence == 1 else self.length + position
        self.position = max(0, min(self.length, target))
        self.stream.seek(self.offset + self.position)
        return self.position

    def tell(self):
        return self.position

    def close(self):
        self.stream.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def open_source(source):
    """A readable binary stream for a blob source (a path or a Slice)."""
    return source.open('rb') if isinstance(source, Slice) else Path(source).open('rb')


def assemble(store, member):
    """Lab side: install a shard from its parts once every part is in ``store`` (a BlobStore). The concatenation
    is hashed and installed only when it matches the member's whole SHA-256; a mismatch installs nothing.
    Returns True when the shard is (now) present, False while a part is still missing."""
    if store.has(member['sha256'], member['size']):
        return True
    parts = member.get('parts') or []
    if not parts or not all(store.has(p['sha256'], p['size']) for p in parts):
        return False
    if sum(p['size'] for p in parts) != member['size']:
        raise PackError(f'{member["name"]}: the parts do not add up to the shard size')
    staging = Path(store.root) / 'partial'
    staging.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f'.assemble-{member["sha256"][:16]}-', dir=staging)
    digest = hashlib.sha256()
    try:
        with os.fdopen(fd, 'wb') as out:
            for part in sorted(parts, key=lambda p: p['offset']):
                with store.path(part['sha256']).open('rb') as stream:
                    while True:
                        block = stream.read(BLOCK)
                        if not block:
                            break
                        digest.update(block)
                        out.write(block)
            out.flush()
            os.fsync(out.fileno())
        if digest.hexdigest() != member['sha256']:
            raise PackError(f'{member["name"]}: the assembled parts do not hash to the shard digest; nothing installed')
        store.put_file(name, member['sha256'], link=True)  # our own staged file: link it, no second copy
        return True
    finally:
        Path(name).unlink(missing_ok=True)


# ---- the delta plan --------------------------------------------------------------------------
def plan(members, have, old_headers=None, new_headers=None):
    """What sending ``members`` (release pack members, with or without parts) costs against the digests the lab
    holds (``have``: a set of sha256). Per shard: ``have`` (nothing moves), ``header`` (only the header part),
    ``data`` (only the data part), ``new`` (every part, or the whole shard). With ``old_headers``/``new_headers``
    ({name: header()}) each changed shard names the tensors whose type or shape changed and whether its metadata
    changed. Returns ``dict(shards=[...], bytes_to_send, bytes_total, shards_to_send)``."""
    have = set(have)
    rows, to_send = [], 0
    for member in members:
        if member['sha256'] in have:
            status, cost = 'have', 0
        else:
            parts = member.get('parts') or []
            missing = [p for p in parts if p['sha256'] not in have]
            if parts and len(missing) < len(parts):
                status = 'header' if all(p['role'] == 'gguf-header' for p in missing) else 'data'
                cost = sum(p['size'] for p in missing)
            else:
                status, cost = 'new', member['size']
        row = dict(name=member['name'], status=status, bytes=cost, size=member['size'])
        if status != 'have' and old_headers and new_headers and member['name'] in old_headers \
                and member['name'] in new_headers:
            row.update(why(old_headers[member['name']], new_headers[member['name']]))
        rows.append(row)
        to_send += cost
    return dict(shards=rows, bytes_to_send=to_send, bytes_total=sum(m['size'] for m in members),
                shards_to_send=sum(r['status'] != 'have' for r in rows))


def why(old, new, limit=20):
    """Why a shard changed, from two headers: tensors added, removed, retyped or reshaped, and metadata keys that
    differ (values of large arrays are compared by their length only)."""
    a = {name: (kind, shape) for name, kind, shape, _ in old['tensors']}
    b = {name: (kind, shape) for name, kind, shape, _ in new['tensors']}
    changed = sorted(n for n in a.keys() & b.keys() if a[n] != b[n])
    keys = sorted(k for k in old['metadata'].keys() | new['metadata'].keys()
                  if old['metadata'].get(k) != new['metadata'].get(k))
    return dict(tensors_changed=changed[:limit], tensors_changed_count=len(changed),
                tensors_added=sorted(b.keys() - a.keys())[:limit], tensors_removed=sorted(a.keys() - b.keys())[:limit],
                metadata_changed=keys[:limit],
                same_layout=[n for n, *_ in old['tensors']] == [n for n, *_ in new['tensors']])

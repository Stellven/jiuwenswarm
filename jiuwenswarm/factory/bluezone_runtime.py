"""Engine executable and library pins for the fresh Bluezone Lab."""
import hashlib
import os
from pathlib import Path
import re

from .lab_build import sha256_file


LIBRARY = re.compile(r'[A-Za-z0-9_+.-]+\.so(?:\.[A-Za-z0-9_+.-]+)?')
EXECUTABLE = '@executable'


def library_manifest(binary):
    """Pin loader-visible shared objects, including their local SONAME aliases."""
    app = binary.parent.resolve(strict=True)
    manifest = {}
    digests = {}
    for path in sorted(app.iterdir()):
        if not LIBRARY.fullmatch(path.name):
            continue
        target = path.resolve(strict=True)
        if target.parent != app or not target.is_file():
            raise ValueError('Bluezone runtime library must resolve within its app directory')
        if target not in digests:
            digests[target] = sha256_file(target)
        manifest[path.name] = digests[target]
    return manifest


def engine_libraries(binary):
    """Native compiled deliveries can keep app libraries alongside the executable or in lib/."""
    result = library_manifest(binary)
    subdir = binary.parent / 'lib'
    if subdir.is_dir():
        if subdir.is_symlink():
            raise ValueError('Native runtime library directory must belong to its build')
        result.update({'lib/' + name: sha for name, sha in library_manifest(subdir / binary.name).items()})
    return result


def verify_libraries(binary, expected, *, include_lib=False):
    observed = engine_libraries(binary) if include_lib else library_manifest(binary)
    if observed != expected:
        raise ValueError('Bluezone runtime libraries differ from the admitted manifest')


def _cuda_search_directory(root):
    search = root / 'lib64'
    if not search.exists() and not search.is_symlink():
        return None
    directory = search.resolve(strict=True)
    if not directory.is_relative_to(root):
        raise ValueError('Bluezone CUDA lib64 must resolve within the configured toolkit')
    return directory


def cuda_library_manifest(cuda):
    """Pin the configured loader directory, including aliases and their mapping targets."""
    root = cuda.resolve(strict=True)
    directory = _cuda_search_directory(root)
    if directory is None:
        return {}
    manifest, digests = {}, {}
    for path in sorted(directory.iterdir()):
        if not LIBRARY.fullmatch(path.name):
            continue
        target = path.resolve(strict=True)
        if not target.is_relative_to(root) or not target.is_file():
            raise ValueError('Bluezone CUDA runtime library must resolve within the configured toolkit')
        if target not in digests:
            digests[target] = sha256_file(target)
        manifest[f'cuda/lib64/{path.name}'] = digests[target]
        manifest[f'cuda/{target.relative_to(root)}'] = digests[target]
    return manifest


def verify_trace(trace, libraries, executable_sha256):
    expected = {**libraries, EXECUTABLE: executable_sha256}
    if (not isinstance(trace, dict) or trace.get(EXECUTABLE) != executable_sha256
            or any(key not in expected or expected[key] != digest for key, digest in trace.items())):
        raise ValueError('Bluezone runtime mapping lacks the admitted executable or contains unpinned code')


def _mapped_digest(path, identity, digests):
    with path.open('rb') as source:
        stat = os.fstat(source.fileno())
        if (os.major(stat.st_dev), os.minor(stat.st_dev), stat.st_ino) != identity:
            raise ValueError('Bluezone runtime library or executable was replaced while mapped')
        key = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        if key not in digests:
            digests[key] = hashlib.file_digest(source, 'sha256').hexdigest()
            after = os.fstat(source.fileno())
            if (after.st_size, after.st_mtime_ns, after.st_ctime_ns) != key[2:]:
                raise ValueError('Bluezone mapped code changed while it was being verified')
    return digests[key]


def loaded_libraries(pid, binary, cuda, expected, *, digests=None):
    """Verify mapped toolkit and app code against the admitted bytes and mapped inode."""
    binary = binary.resolve(strict=True)
    app = binary.parent.resolve(strict=True)
    cuda = cuda.resolve(strict=True)
    cuda_search = _cuda_search_directory(cuda)
    system = (Path('/usr/lib'), Path('/usr/lib64'), Path('/lib'), Path('/lib64'))
    if digests is None:
        digests = {}
    loaded = {}
    for line in Path(f'/proc/{pid}/maps').read_text().splitlines():
        fields = line.split(maxsplit=5)
        if len(fields) != 6 or 'x' not in fields[1] or not fields[5].startswith('/'):
            continue
        path = Path(fields[5])
        if path == binary:
            key = EXECUTABLE
        elif path.parent == app:
            key = path.name
        elif path.parent == app / 'lib':
            key = f'lib/{path.name}'
        elif path.is_relative_to(cuda) and ((cuda_search and path.is_relative_to(cuda_search))
                                           or f'cuda/{path.relative_to(cuda)}' in expected):
            key = f'cuda/{path.relative_to(cuda)}'
        elif any(path.is_relative_to(root) for root in system):
            continue
        else:
            raise ValueError('Bluezone engine mapped code outside its verified runtime directories')
        if not path.is_file():
            raise ValueError('Bluezone mapped code is no longer available at its recorded path')
        major, minor = (int(value, 16) for value in fields[3].split(':'))
        digest = _mapped_digest(path, (major, minor, int(fields[4])), digests)
        if key != EXECUTABLE and digest != expected.get(key):
            raise ValueError('Bluezone loaded a runtime library outside its admitted manifest')
        if key in loaded and loaded[key] != digest:
            raise ValueError('Bluezone mappings disagree on the identity of loaded code')
        loaded[key] = digest
    if EXECUTABLE not in loaded:
        raise ValueError('Bluezone runtime mapping did not contain the measured executable')
    return loaded

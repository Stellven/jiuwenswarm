"""Host isolation and exclusive device leases for Bluezone lab processes."""
from contextlib import ExitStack, contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import sysconfig


GPU_UUID = re.compile(r'GPU-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}')


class _GpuLease:
    def __init__(self, gpus):
        self.gpus = frozenset(gpus)
        self.active = True


@contextmanager
def file_lease(path, conflict, *, create=False):
    """Use the incumbent lock inode. Recovery never provisions an ownership lock."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(path, flags | (os.O_CREAT if create else 0), 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError('Ownership lock must be a regular file')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError(conflict) from None
        yield fd
    finally:
        os.close(fd)


@contextmanager
def gpu_locks(gpus):
    gpus = frozenset(gpus)
    root = os.environ.get('FACTORY_GPU_LOCK_DIR')
    if not root:
        raise RuntimeError('FACTORY_GPU_LOCK_DIR must name the shared GPU lock directory')
    with ExitStack() as stack:
        try:
            directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, directory)
            for gpu in sorted(set(gpus)):
                if not GPU_UUID.fullmatch(gpu):
                    raise ValueError('GPU locks require NVIDIA GPU UUIDs')
                fd = os.open(f'{gpu}.lock', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                stack.callback(os.close, fd)
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise ValueError('GPU lock must be a regular file')
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(f'Bluezone GPU is already reserved ({gpu})') from exc
        except OSError as exc:
            raise RuntimeError('Bluezone GPU lock directory or provisioned lock file is unavailable') from exc
        lease = _GpuLease(gpus)
        try:
            yield lease
        finally:
            lease.active = False


@contextmanager
def measurement_lease(gpus, existing=None):
    """A nested Lab stage may use the campaign's still-open physical lease."""
    if existing is None:
        with gpu_locks(gpus):
            yield
    else:
        if not isinstance(existing, _GpuLease) or not existing.active or not set(gpus) <= existing.gpus:
            raise ValueError('Measurement does not own the requested physical GPU lease')
        yield


def sandbox(*, readonly=(), writable=(), devices=()):
    launcher = shutil.which('bwrap')
    if launcher is None:
        raise RuntimeError('Bluezone lab requires bubblewrap isolation')
    args = [launcher, '--unshare-all', '--unshare-user', '--die-with-parent', '--new-session', '--disable-userns',
            '--cap-drop', 'ALL', '--clearenv', '--proc', '/proc', '--dev', '/dev', '--tmpfs', '/tmp',
            '--setenv', 'PATH', '/usr/bin:/bin', '--setenv', 'HOME', '/tmp',
            '--setenv', 'PYTHONDONTWRITEBYTECODE', '1', '--setenv', 'GIT_ALLOW_PROTOCOL', 'file']
    for path in ('/usr', '/bin', '/lib', '/lib64', '/etc/ld.so.cache', '/etc/alternatives'):
        args.extend(('--ro-bind-try', path, path))
    if devices:
        args.extend(('--ro-bind', '/sys', '/sys'))
        for device in devices:
            args.extend(('--dev-bind', device, device))
    for option, paths in (('--ro-bind', readonly), ('--bind', writable)):
        for path in paths:
            args.extend((option, str(path), str(path)))
    return args


def check_isolation():
    result = subprocess.run([*sandbox(), '--', '/usr/bin/true'], capture_output=True, timeout=10)
    if result.returncode:
        raise RuntimeError('Bluezone lab could not start the required isolated process')


def lab_python(module, arguments, *, readonly=(), writable=(), devices=(), timeout):
    package = Path(__file__).resolve().parents[1]
    runtime = {Path(sys.base_prefix), Path(sys.prefix)}
    mounts = [package, *sorted(path for path in runtime if not path.is_relative_to('/usr')), *readonly]
    args = sandbox(readonly=mounts, writable=writable, devices=devices)
    result = subprocess.run(
        [*args, '--setenv', 'PYTHONPATH', os.pathsep.join((str(package.parent), sysconfig.get_path('purelib'))),
         '--', str(Path(sys.executable).resolve()),
         '-m', module, *map(str, arguments)],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout,
    )
    if result.returncode:
        raise RuntimeError(f'Isolated lab process failed: {result.stderr[-600:].strip()}')
    return json.loads(result.stdout)

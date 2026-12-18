"""Host isolation and exclusive device leases for Bluezone lab processes."""
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import sysconfig

try:
    import fcntl
except ImportError:
    fcntl = None


GPU_UUID = re.compile(r'GPU-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}')
_shared_leases = ContextVar('bluezone_shared_leases', default={})


class GpuLeaseBusy(RuntimeError):
    def __init__(self, gpu):
        self.gpu = gpu
        super().__init__(f'Bluezone GPU is already reserved ({gpu})')


@contextmanager
def gpu_locks(gpus, *, lock_dir=None):
    if fcntl is None:
        raise RuntimeError('Bluezone GPU leases require a POSIX lab host')
    root = lock_dir or os.environ.get('FACTORY_GPU_LOCK_DIR')
    if not root:
        raise RuntimeError('FACTORY_GPU_LOCK_DIR must name the shared GPU lock directory')
    root = Path(root).absolute()
    leased = _shared_leases.get()
    leases = []
    with ExitStack() as stack:
        try:
            directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, directory)
            for gpu in sorted(set(gpus)):
                if not GPU_UUID.fullmatch(gpu):
                    raise ValueError('GPU locks require NVIDIA GPU UUIDs')
                if (root, gpu) in leased:
                    leases.append(leased[root, gpu])
                    continue
                fd = os.open(f'{gpu}.lock', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                stack.callback(os.close, fd)
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise ValueError('GPU lock must be a regular file')
                # A queued Bluezone child inherits the worker's open file description.
                # Check it against the provisioned UUID file and still require flock.
                inherited = os.environ.pop('FACTORY_LAB_BLUEZONE_LEASE_FD', None)
                if inherited is not None:
                    candidate = int(inherited)
                    if not (2 < candidate < 2**31 and os.get_inheritable(candidate)
                            and os.path.sameopenfile(fd, candidate)):
                        raise ValueError('Inherited GPU lease does not match the provisioned UUID lock')
                    fd = candidate
                    os.set_inheritable(fd, False)
                    stack.callback(os.close, fd)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                leases.append(fd)
        except BlockingIOError as exc:
            raise GpuLeaseBusy(gpu) from exc
        except OSError as exc:
            raise RuntimeError('Bluezone GPU lock directory or provisioned lock file is unavailable') from exc
        # Inherit the same open file descriptions in supervised native children.
        yield tuple(leases)


@contextmanager
def share_gpu_locks(gpus, *, lock_dir=None):
    """Allow a synchronous runner to reuse its already-held Bluezone locks."""
    root = lock_dir or os.environ.get('FACTORY_GPU_LOCK_DIR')
    gpus = sorted(set(gpus))
    with gpu_locks(gpus, lock_dir=root) as leases:
        root = Path(root).absolute()
        token = _shared_leases.set({**_shared_leases.get(), **{(root, gpu): fd for gpu, fd in zip(gpus, leases)}})
        try:
            yield leases
        finally:
            _shared_leases.reset(token)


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


def lab_command(module, arguments, *, readonly=(), writable=(), devices=()):
    package = Path(__file__).resolve().parents[1]
    runtime = {Path(sys.base_prefix), Path(sys.prefix)}
    mounts = [package, *sorted(path for path in runtime if not path.is_relative_to('/usr')), *readonly]
    args = sandbox(readonly=mounts, writable=writable, devices=devices)
    return [*args, '--setenv', 'PYTHONPATH', os.pathsep.join((str(package.parent), sysconfig.get_path('purelib'))),
            '--', str(Path(sys.executable).resolve()), '-m', module, *map(str, arguments)]


def lab_python(module, arguments, *, readonly=(), writable=(), devices=(), timeout, stderr_path=None):
    # Give the process a log descriptor without mounting the host evidence directory.
    with stderr_path.open('x+b') if stderr_path else nullcontext(subprocess.PIPE) as stderr:
        result = subprocess.run(
            lab_command(module, arguments, readonly=readonly, writable=writable, devices=devices),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=stderr, text=True, timeout=timeout,
        )
        if result.returncode:
            detail = result.stderr
            if stderr_path:
                stderr.seek(max(0, stderr.tell() - 600))
                detail = stderr.read(600).decode(errors='replace')
            raise RuntimeError(f'Isolated lab process failed: {detail[-600:].strip()}')
    return json.loads(result.stdout)

"""Filesystem and process boundary for host-toolchain builds of candidate source."""
from pathlib import Path

COMPILE_ENV = {'CC', 'CXX', 'CUDAHOSTCXX', 'CUDACXX', 'CUDA_HOME', 'CUDA_PATH',
               'CFLAGS', 'CXXFLAGS', 'LDFLAGS', 'LD_LIBRARY_PATH'}
SYSTEM_PATH = '/usr/local/cuda/bin:/usr/local/bin:/usr/bin:/bin'


def command(argv, source, output, env, *, readonly=(), toolchain_env=None):
    """Expose only the toolchain, frozen inputs and one writable build directory."""
    sandbox = ['/usr/bin/bwrap', '--unshare-all', '--unshare-user', '--disable-userns',
               '--die-with-parent', '--new-session', '--cap-drop', 'ALL', '--clearenv',
               '--proc', '/proc', '--dev', '/dev', '--tmpfs', '/tmp']
    for name in ('/usr', '/bin', '/lib', '/lib64', '/etc/alternatives', '/etc/ld.so.cache'):
        if Path(name).exists():
            sandbox.extend(('--ro-bind', name, name))
    if output is not None:
        output.mkdir(parents=True, exist_ok=True)
        sandbox.extend(('--bind', str(output), str(output)))
    for path in (source, *readonly):
        if path is not None:
            sandbox.extend(('--ro-bind', str(path), str(path)))
    settings = {key: env[key] for key in COMPILE_ENV if key in env}
    settings.update(toolchain_env or {})
    settings.update(PATH=SYSTEM_PATH, HOME='/tmp', TMPDIR='/tmp', LC_ALL='C')
    for key, value in settings.items():
        sandbox.extend(('--setenv', key, value))
    return [*sandbox, '--chdir', str(output or '/tmp'), '--', *map(str, argv)]


def output_file(path, output):
    """Resolve a regular compiler output without following links outside its mount."""
    resolved = path.resolve(strict=True)
    if not resolved.is_relative_to(output) or not resolved.is_file():
        raise ValueError(f'Build output is not a regular file inside the build directory: {path.name}')
    return resolved

"""Filesystem and process boundary for host-toolchain builds of candidate source."""
from pathlib import Path

COMPILE_ENV = {'CC', 'CXX', 'CUDAHOSTCXX', 'CUDACXX', 'CUDA_HOME', 'CUDA_PATH',
               'CFLAGS', 'CXXFLAGS', 'LDFLAGS', 'LD_LIBRARY_PATH'}
SYSTEM_PATH = '/usr/local/cuda/bin:/usr/local/bin:/usr/bin:/bin'
BUILD_MOUNT = Path('/factory-native/build')
SOURCE_MOUNT = BUILD_MOUNT.with_name('source')
CACHE_MOUNT = BUILD_MOUNT.with_name('compiler-cache')


def command(argv, source, output, env, *, readonly=(), toolchain_env=None,
            stable_paths=False, compiler_cache=None, launcher=None):
    """Expose only the toolchain, frozen inputs and one writable build directory."""
    sandbox = ['/usr/bin/bwrap', '--unshare-all', '--unshare-user', '--disable-userns',
               '--die-with-parent', '--new-session', '--cap-drop', 'ALL', '--clearenv',
               '--proc', '/proc', '--dev', '/dev', '--tmpfs', '/tmp']
    for name in ('/usr', '/bin', '/lib', '/lib64', '/etc/alternatives', '/etc/ld.so.cache'):
        if Path(name).exists():
            sandbox.extend(('--ro-bind', name, name))
    build_path = BUILD_MOUNT if stable_paths else output
    if output is not None:
        output.mkdir(parents=True, exist_ok=True)
        sandbox.extend(('--bind', str(output), str(build_path)))
    if source is not None:
        sandbox.extend(('--ro-bind', str(source), str(SOURCE_MOUNT if stable_paths else source)))
    for path in readonly:
        sandbox.extend(('--ro-bind', str(path), str(path)))
    settings = {key: env[key] for key in COMPILE_ENV if key in env}
    settings.update(toolchain_env or {})
    settings.update(PATH=SYSTEM_PATH, HOME='/tmp', TMPDIR='/tmp', LC_ALL='C')
    if compiler_cache is not None:
        sandbox.extend(('--bind', str(compiler_cache), str(CACHE_MOUNT)))
        if launcher == 'ccache':
            settings.update(CCACHE_DIR=str(CACHE_MOUNT), CCACHE_CONFIGPATH='/dev/null',
                            CCACHE_COMPILERCHECK='content', CCACHE_BASEDIR=str(SOURCE_MOUNT))
        elif launcher == 'sccache':
            settings.update(SCCACHE_DIR=str(CACHE_MOUNT))
    for key, value in settings.items():
        sandbox.extend(('--setenv', key, value))
    return [*sandbox, '--chdir', str(build_path or '/tmp'), '--', *map(str, argv)]


def output_file(path, output):
    """Resolve a regular compiler output without following links outside its mount."""
    resolved = path.resolve(strict=True)
    if not resolved.is_relative_to(output) or not resolved.is_file():
        raise ValueError(f'Build output is not a regular file inside the build directory: {path.name}')
    return resolved

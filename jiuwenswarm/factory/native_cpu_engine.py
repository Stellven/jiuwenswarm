"""Build an immutable llama.cpp checkout into native x86-64 applications."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import platform
import subprocess
import tarfile
import time

FLAGS = (
    '-DCMAKE_BUILD_TYPE=Release', '-DCMAKE_BUILD_RPATH_USE_ORIGIN=ON',
    '-DGGML_NATIVE=OFF', '-DGGML_CUDA=OFF',
    '-DLLAMA_BUILD_TESTS=OFF', '-DLLAMA_BUILD_EXAMPLES=OFF', '-DLLAMA_BUILD_SERVER=ON',
    '-DLLAMA_OPENSSL=OFF', '-DLLAMA_CURL=OFF', '-DLLAMA_BUILD_UI=OFF',
    '-DLLAMA_USE_PREBUILT_UI=OFF',
)


def recipe_sha256():
    return hashlib.sha256('\n'.join(FLAGS).encode()).hexdigest()


def build(request, out):
    out.mkdir(parents=True, exist_ok=True)
    record = dict(status='failed', delivery='native', source=dict(request['source']),
                  seconds={}, toolchain={}, jobs=0, flags=list(FLAGS))
    source = out / 'source'
    directory = out / 'cmake'
    checkout = request['source']
    started = time.monotonic()

    def run(phase, args, *, capture=False, isolated=False):
        record['failure_stage'] = phase
        begin = time.monotonic()
        env = {'PATH': os.defpath, 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null'}
        if isolated:
            args = native_sandbox.command(args, source, directory, request.get('env', {}))
            env = {}
        with (out / f'{phase}.log').open('w') as log:
            done = subprocess.run(args, check=False, text=True, stdout=subprocess.PIPE if capture else log,
                                  stderr=log, stdin=subprocess.DEVNULL, env=env)
            if capture:
                log.write(done.stdout)
        record['seconds'][phase] = time.monotonic() - begin
        if done.returncode:
            raise ValueError(f'{phase} failed with status {done.returncode}')
        return done.stdout.strip() if capture else None

    from . import native_sandbox

    try:
        if platform.machine() not in {'x86_64', 'amd64'}:
            raise ValueError('x86-64 CPU compilation requires an x86-64 worker')
        jobs = int(request.get('env', {}).get('BUILD_JOBS', 8))
        if not 1 <= jobs <= 64:
            raise ValueError('BUILD_JOBS must be between 1 and 64')
        record['jobs'] = jobs
        run('snapshot', ['git', 'clone', '--quiet', '--shared', '--no-checkout', '--', checkout['path'], str(source)])
        run('checkout', ['git', '-C', str(source), 'checkout', '--quiet', '--detach', checkout['commit']])
        tree = run('source-tree', ['git', '-C', str(source), 'rev-parse', 'HEAD^{tree}'], capture=True)
        if tree != checkout['tree']:
            raise ValueError('The build snapshot differs from the admitted source tree')
        record['toolchain'] = {
            'cmake': run('cmake-version', ['cmake', '--version'], capture=True, isolated=True).splitlines()[0],
            'cxx': run('cxx-version', ['c++', '--version'], capture=True, isolated=True).splitlines()[0],
        }
        run('configure', ['cmake', '-S', str(source), '-B', str(directory), *FLAGS], isolated=True)
        run('compile', ['cmake', '--build', str(directory), '--target', 'llama-server', '--parallel', str(jobs)],
            isolated=True)
        executable = directory / 'bin/llama-server'
        native_sandbox.output_file(executable, directory)
        header = run('verify-elf', ['readelf', '-h', str(executable)], capture=True, isolated=True)
        if 'Advanced Micro Devices X86-64' not in header:
            raise ValueError('The compiled binary does not have the x86-64 ABI')
        members = [executable, *sorted(executable.parent.glob('*.so*'))]
        files = {}
        for member in members:
            with native_sandbox.output_file(member, directory).open('rb') as stream:
                files[member.name] = hashlib.file_digest(stream, 'sha256').hexdigest()
        record.update(status='success', failure_stage=None, runtime_files=files,
                      executable={'path': str(executable), 'sha256': files[executable.name]})
    except (OSError, ValueError) as exc:
        record['error'] = str(exc)
    record['build_wall_seconds'] = time.monotonic() - started
    return record



def bundle(record, out):
    """Archive the exact emitted executable and runtime libraries with their provenance."""
    if record.get('status') != 'success':
        raise ValueError('Only successful native CPU builds can be bundled')
    executable = Path(record['executable']['path'])
    archive = out / 'compiled-engine.tar'
    manifest = dict(
        schema='factory.compiled-engine/1', target='x86-64-cpu', platform='linux/amd64',
        source={k: record['source'][k] for k in ('commit', 'tree')},
        executable=executable.name, files=record['runtime_files'],
        flags=record['flags'], toolchain=record['toolchain'],
    )
    manifest_path = out / 'compiled-engine.json'
    manifest_path.write_text(json.dumps(manifest, sort_keys=True) + '\n')
    with tarfile.open(archive, 'w', dereference=True) as tar:
        for name, digest in manifest['files'].items():
            if Path(name).name != name:
                raise ValueError('Invalid runtime library name')
            path = executable.parent / name
            if not path.resolve().is_relative_to(executable.parent.resolve()):
                raise ValueError('Runtime file resolves outside the build artifact')
            with path.open('rb') as stream:
                if hashlib.file_digest(stream, 'sha256').hexdigest() != digest:
                    raise ValueError(f'Runtime file changed after compilation: {name}')
                stream.seek(0)
                info = tar.gettarinfo(str(path), arcname='bin/' + name)
                info.uid = info.gid = info.mtime = 0
                info.uname = info.gname = ''
                tar.addfile(info, stream)
        info = tar.gettarinfo(str(manifest_path), arcname='manifest.json')
        info.uid = info.gid = info.mtime = 0
        info.uname = info.gname = ''
        with manifest_path.open('rb') as stream:
            tar.addfile(info, stream)
    return archive

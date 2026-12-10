"""Build an immutable llama.cpp checkout into a standalone CPU or Spark application."""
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


def _sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def cross_inputs():
    """Resolve the operator-provisioned CUDA 13 and Noble ARM64 toolchain."""
    value = os.environ.get('FACTORY_LLAMA_CROSS_ROOT')
    if not value:
        raise ValueError('Set operator FACTORY_LLAMA_CROSS_ROOT to the provisioned CUDA13 cross toolchain')
    root = Path(value).expanduser().resolve(strict=True)
    cache_file = Path(__file__).with_name('labkit') / 'cross' / 'aarch64-cuda13.toolchain.cmake'
    files = [root / part for part in (
        'tc/usr/bin/aarch64-linux-gnu-gcc', 'tc/usr/bin/aarch64-linux-gnu-g++',
        'cuda-13.0/bin/nvcc', 'cuda-13.0/bin/cuobjdump', 'redistrib_13.0.2.json',
    )]
    try:
        pins = {str(path.relative_to(root)): _sha(path) for path in files}
    except OSError as exc:
        raise ValueError('The operator CUDA13 cross toolchain is incomplete') from exc
    return dict(root=str(root), cmake_toolchain_sha256=_sha(cache_file), files=pins)


def recipe_sha256(cross=None):
    return hashlib.sha256(json.dumps([FLAGS, cross], sort_keys=True).encode()).hexdigest()


def _cross_settings(cross, compile_env):
    root = Path(cross['root'])
    toolchain = Path(__file__).with_name('labkit') / 'cross' / 'aarch64-cuda13.toolchain.cmake'
    if _sha(toolchain) != cross['cmake_toolchain_sha256'] or any(
            _sha(root / name) != digest for name, digest in cross['files'].items()):
        raise ValueError('The pinned ARM64 cross toolchain changed after dispatch')
    sysroot = root / 'tc'
    cuda = root / 'cuda-13.0'
    env = dict(CROSS_TOOLCHAIN_BIN=str(sysroot/'usr/bin'), CROSS_SYSROOT=str(sysroot),
               CUDA_TOOLKIT_ROOT=str(cuda))
    ld_dirs = [str(sysroot/'usr/lib/x86_64-linux-gnu'), compile_env.get('LD_LIBRARY_PATH', '')]
    env['LD_LIBRARY_PATH'] = ':'.join(path for path in ld_dirs if path)
    flags = [f'-DCMAKE_TOOLCHAIN_FILE={toolchain}', '-DGGML_CUDA=ON', '-DGGML_OPENMP=OFF',
             '-DCMAKE_CUDA_ARCHITECTURES=121-real', '-DGGML_CPU_ARM_ARCH=armv8.2-a+dotprod+fp16+i8mm',
             f'-DCMAKE_CUDA_FLAGS=--target-directory=sbsa-linux -Xcompiler=--sysroot={sysroot} '
             f'-I{cuda}/targets/sbsa-linux/include']
    return env, flags, (toolchain, sysroot, cuda)



def build(request, out):
    out.mkdir(parents=True, exist_ok=True)
    record = dict(status='failed', delivery='native', source=dict(request['source']),
                  seconds={}, toolchain={}, jobs=0, flags=list(FLAGS))
    source = out / 'source'
    directory = out / 'cmake'
    checkout = request['source']
    started = time.monotonic()
    compile_env = request.get('env', {})
    cross = request.get('cross_toolchain')
    toolchain_env, readonly = {}, ()

    def run(phase, args, *, capture=False, isolated=False):
        record['failure_stage'] = phase
        begin = time.monotonic()
        env = {'PATH': os.defpath, 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null'}
        if isolated:
            args = native_sandbox.command(args, source, directory, compile_env, readonly=readonly,
                                          toolchain_env=toolchain_env)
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
        if cross:
            record['failure_stage'] = 'toolchain'
            toolchain_env, extra, readonly = _cross_settings(cross, compile_env)
            record['flags'] = [flag for flag in FLAGS if flag != '-DGGML_CUDA=OFF'] + extra
        record['toolchain'] = {
            'cmake': run('cmake-version', ['cmake', '--version'], capture=True, isolated=True).splitlines()[0],
            'cxx': run('cxx-version', ['c++', '--version'], capture=True, isolated=True).splitlines()[0],
        }
        if cross:
            record['toolchain']['nvcc'] = run(
                'nvcc-version', [toolchain_env['CUDA_TOOLKIT_ROOT'] + '/bin/nvcc', '--version'],
                capture=True, isolated=True)
            record['toolchain']['cross_cxx'] = run(
                'cross-cxx-version', [toolchain_env['CROSS_TOOLCHAIN_BIN'] + '/aarch64-linux-gnu-g++', '--version'],
                capture=True, isolated=True).splitlines()[0]
        run('configure', ['cmake', '-S', str(source), '-B', str(directory), *record['flags']], isolated=True)
        run('compile', ['cmake', '--build', str(directory), '--target', 'llama-server', '--parallel', str(jobs)],
            isolated=True)
        executable = directory / 'bin/llama-server'
        native_sandbox.output_file(executable, directory)
        header = run('verify-elf', ['readelf', '-h', str(executable)], capture=True, isolated=True)
        machine = 'AArch64' if cross else 'Advanced Micro Devices X86-64'
        if machine not in header:
            raise ValueError(f'The compiled binary does not have the {machine} ABI')
        if cross:
            images = run('verify-cuda', [toolchain_env['CUDA_TOOLKIT_ROOT'] + '/bin/cuobjdump', '--list-elf',
                                        str(executable.parent / 'libggml-cuda.so')], capture=True, isolated=True)
            if 'sm_121' not in images:
                raise ValueError('The compiled CUDA library does not contain SM121 code')
            from .lab_build import SPARK_RUNTIME

            record.update(target='spark-gb10', platform='linux/arm64', sm='121', base_image=SPARK_RUNTIME)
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
        schema='factory.compiled-engine/1', target=record.get('target', 'x86-64-cpu'),
        platform=record.get('platform', 'linux/amd64'),
        source={k: record['source'][k] for k in ('commit', 'tree')},
        executable=executable.name, files=record['runtime_files'],
        flags=record['flags'], toolchain=record['toolchain'],
    )
    if record.get('sm'):
        manifest.update(sm=record['sm'], base_image=record['base_image'])
    files = manifest['files']
    if any(Path(name).name != name for name in files):
        raise ValueError('Invalid runtime library name')
    manifest['files'] = {'bin/' + name: digest for name, digest in sorted(files.items())}
    manifest_path = out / 'compiled-engine.json'
    manifest_path.write_text(json.dumps(manifest, sort_keys=True) + '\n')
    with tarfile.open(archive, 'w', dereference=True) as tar:
        for name, digest in manifest['files'].items():
            path = executable.parent / Path(name).name
            if not path.resolve().is_relative_to(executable.parent.resolve()):
                raise ValueError('Runtime file resolves outside the build artifact')
            with path.open('rb') as stream:
                if hashlib.file_digest(stream, 'sha256').hexdigest() != digest:
                    raise ValueError(f'Runtime file changed after compilation: {name}')
                stream.seek(0)
                info = tar.gettarinfo(str(path), arcname=name)
                info.uid = info.gid = info.mtime = 0
                info.uname = info.gname = ''
                tar.addfile(info, stream)
        info = tar.gettarinfo(str(manifest_path), arcname='manifest.json')
        info.uid = info.gid = info.mtime = 0
        info.uname = info.gname = ''
        with manifest_path.open('rb') as stream:
            tar.addfile(info, stream)
    return archive

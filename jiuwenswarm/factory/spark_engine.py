"""CUDA 13/SM121 Strata and llama-server builder; no development image or model access.

The builder and the target are separate: the build runs natively on an arm64 host, or on an
x86-64 host with the CUDA 13 cross toolchain (``$FACTORY_CROSS_TOOLCHAIN``, the CMake toolchain
file in ``labkit/cross``). Target GPU checks (other compute on the GPU, free memory) run only when
the builder is the target itself (an arm64 host with ``nvidia-smi``); a build server never
needs a GPU. The image uses the one runtime layout of ``lab_build`` (``layers/toolkit``,
``layers/ggml``, ``layers/engine``, ``layers/bin``), so an unchanged library is an unchanged layer.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import re
import time
import platform

BASE = 'ghcr.io/ggml-org/llama.cpp@sha256:695214dcb4d4062014335702caee98836bbf92c5974b78331c70e152176cbf08'
FLAGS = ['-DCMAKE_BUILD_TYPE=Release', '-DSTRATA_BUILD_DSV41=ON', '-DSTRATA_ENABLE_CUDA=ON',
         '-DSTRATA_BUILD_TESTS=OFF', '-DSTRATA_PORTABLE=ON',
         '-DSTRATA_ARM64_ARCH=armv8.2-a+dotprod+fp16+i8mm',
         '-DCMAKE_CUDA_ARCHITECTURES=121-real;121-virtual', '-DGGML_NATIVE=OFF',
         '-DGGML_CPU_ARM_ARCH=armv8.2-a+dotprod+fp16+i8mm', '-DGGML_OPENMP=OFF']

LLAMA_FLAGS = ['-DCMAKE_BUILD_TYPE=Release', '-DGGML_CUDA=ON',
    '-DCMAKE_CUDA_ARCHITECTURES=121-real;121-virtual', '-DGGML_NATIVE=OFF',
    '-DGGML_CPU_ARM_ARCH=armv8.2-a+dotprod+fp16+i8mm', '-DGGML_OPENMP=OFF',
    '-DLLAMA_BUILD_TESTS=OFF', '-DLLAMA_BUILD_EXAMPLES=OFF', '-DLLAMA_BUILD_TOOLS=ON',
    '-DLLAMA_BUILD_SERVER=ON', '-DLLAMA_OPENSSL=OFF',
    '-DLLAMA_BUILD_UI=OFF', '-DLLAMA_USE_PREBUILT_UI=OFF']


def build_flags(target, dependency):
    return list(LLAMA_FLAGS) if target == 'llama-server' else [*FLAGS, '-DSTRATA_GGML_DIR='+str(dependency)]


def image_build_flags(run, source, commit):
    # A Git archive has no repository metadata for llama.cpp's CMake detection.
    build_number = run('git-build-number', ['git', '-C', source, 'rev-list', '--count', commit])
    if not re.fullmatch(r'[0-9a-f]{40}', commit) or not re.fullmatch(r'[1-9][0-9]*', build_number):
        raise ValueError('Invalid llama-server build identity')
    return [f'-DLLAMA_BUILD_NUMBER={build_number}', f'-DLLAMA_BUILD_COMMIT={commit}'], int(build_number)


def verify_delivery_image(run, out, record, build_number):
    from jiuwenswarm.factory.lab_lifecycle import OwnedContainerGuard
    from jiuwenswarm.factory.targets import validate_image

    image = record['image']
    image_id = image['Id']
    commit = record['source']['commit']
    validate_image('spark-gb10', image)
    if (image['Config']['Labels'].get('factory.source') != commit
            or not re.fullmatch(r'sha256:[0-9a-f]{64}', image_id)):
        raise ValueError('Packaged image does not match the pinned build identity')

    # The CUDA backend links libcuda.so.1 with VMM enabled. Give the dynamic
    # loader the driver library without passing a device or using a GPU runtime.
    libraries = run('image-driver', ['ldconfig', '-p'])
    driver = None
    for line in libraries.splitlines():
        identity, separator, path = line.partition('=>')
        if separator and identity.split()[:1] == ['libcuda.so.1']:
            driver = Path(path.strip()).resolve(strict=True)
            break
    if driver is None or not driver.is_file() or ',' in str(driver):
        raise ValueError('Host CUDA driver shared library is unavailable for the GPU-free image check')

    executable = '/opt/llamacpp/llama-server'
    driver_dir = '/run/factory-driver'
    owner_dir = out / 'image-check-owner'
    with OwnedContainerGuard(owner_dir, image_id, timeout_s=30) as guard:
        argv = ['docker', 'run', '--pull=never', '--runtime=runc', '--network=none', '--read-only',
                '--cap-drop=ALL', '--security-opt=no-new-privileges', '--pids-limit=64',
                '--env', 'NVIDIA_VISIBLE_DEVICES=void', '--env', 'CUDA_VISIBLE_DEVICES=',
                '--env', f'LD_LIBRARY_PATH={driver_dir}:/opt/llamacpp:/usr/local/cuda/lib64',
                '--mount', f'type=bind,src={driver},dst={driver_dir}/libcuda.so.1,readonly',
                '--name', guard.name]
        for key, value in sorted(guard.labels.items()):
            argv.extend(['--label', f'{key}={value}'])
        argv.extend(['--entrypoint', '/bin/sh', image_id, '-ec',
                     '/usr/bin/sha256sum "$1"; exec "$1" --version', 'image-check', executable])
        output = run('image-check', argv, timeout=30)

    inspection = json.loads((owner_dir / 'inspect-final.json').read_text())
    cleanup = json.loads((owner_dir / 'report.json').read_text())
    host_config = inspection['HostConfig']
    mounts = [(mount['Type'], mount['Source'], mount['Destination'], mount['RW']) for mount in inspection['Mounts']]
    if (not cleanup['container_removed'] or inspection['Image'] != image_id or host_config['Runtime'] != 'runc'
            or host_config['NetworkMode'] != 'none' or not host_config['ReadonlyRootfs']
            or any(host_config.get(key) for key in ('Privileged', 'Devices', 'DeviceRequests'))
            or mounts != [('bind', str(driver), f'{driver_dir}/libcuda.so.1', False)]):
        raise ValueError('Image-check container isolation or cleanup is unverified')

    hashes = re.findall(r'^([0-9a-f]{64})  ' + re.escape(executable) + r'$', output, re.M)
    versions = re.findall(r'^version: ([^\r\n]+) \(build ([0-9]+), commit ([0-9a-f]{40})\)$', output, re.M)
    if hashes != [record['executable_sha256']]:
        raise ValueError('Packaged llama-server SHA-256 differs from the built executable')
    if len(versions) != 1 or int(versions[0][1]) != build_number or versions[0][2] != commit:
        raise ValueError('Packaged llama-server version does not name the pinned build commit and number')
    with driver.open('rb') as stream:
        driver_digest = hashlib.file_digest(stream, 'sha256').hexdigest()
    return dict(format='factory.image-check/1', status='passed', image_id=image_id,
                source_commit=commit, build_number=build_number, version=versions[0][0],
                executable=executable, executable_sha256=hashes[0], argv=[executable, '--version'],
                container_argv=argv, network='none', gpu_devices=[], model_mounts=[],
                driver_sha256=driver_digest, output=output)


def native_recipe(cache):
    """Use the retained stock generator/toolchain/options, without its source/build paths."""
    values = {}
    for line in Path(cache).read_text().splitlines():
        if not line or line.startswith(('#', '//')) or '=' not in line or ':' not in line.split('=', 1)[0]:
            continue
        key_type, value = line.split('=', 1)
        key, kind = key_type.split(':', 1)
        values[key] = (kind, value)
    generator = values.get('CMAKE_GENERATOR', ('', ''))[1]
    if generator not in {'Unix Makefiles', 'Ninja'}:
        raise ValueError('Unsupported retained stock build generator')
    selected = {'CMAKE_BUILD_TYPE', 'CMAKE_CUDA_ARCHITECTURES', 'CMAKE_C_COMPILER', 'CMAKE_CXX_COMPILER', 'CMAKE_CUDA_COMPILER',
                'CMAKE_C_FLAGS', 'CMAKE_CXX_FLAGS', 'CMAKE_CUDA_FLAGS', 'CMAKE_C_FLAGS_RELEASE', 'CMAKE_CXX_FLAGS_RELEASE',
                'CMAKE_CUDA_FLAGS_RELEASE', 'CMAKE_EXE_LINKER_FLAGS', 'CMAKE_SHARED_LINKER_FLAGS'}
    flags = [f'-D{key}={value}' for key, (kind, value) in sorted(values.items())
             if kind != 'INTERNAL' and (key in selected or key.startswith(('GGML_', 'LLAMA_')))]
    for key, expected in {'CMAKE_BUILD_TYPE': 'Release', 'GGML_CUDA': 'ON'}.items():
        if values.get(key, ('', ''))[1] != expected:
            raise ValueError('Retained stock cache differs: ' + key)
    if '121' not in values.get('CMAKE_CUDA_ARCHITECTURES', ('', ''))[1]:
        raise ValueError('Retained stock cache must target SM121')
    return generator, flags


def native_ui_archive(cache):
    archive = Path(cache).parent / 'ui/apps/chat/dist.tar.gz'
    return archive if archive.is_file() else None


NATIVE_COMPILE = r'''
import hashlib,json,os,pathlib,shutil,subprocess,sys,time,platform
if platform.machine() not in ("aarch64", "arm64"):raise ValueError("Native ARM64 compilation required")
source,build,app,receipt,flags,target=sys.argv[1:]
flags=json.loads(flags);app=pathlib.Path(app);app.mkdir(parents=True,exist_ok=True)
tools={t:subprocess.check_output([t,'--version'],text=True) for t in ('nvcc','gcc','cmake','ninja')}
if 'release 13.' not in tools['nvcc']:raise ValueError('CUDA13 required')
configure_started=time.monotonic()
subprocess.run(['cmake','-G','Ninja','-S',source,'-B',build,*flags],check=True)
configure_seconds=time.monotonic()-configure_started
compile_started=time.monotonic()
subprocess.run(['cmake','--build',build,'--parallel','8','--target',target],check=True)
compile_seconds=time.monotonic()-compile_started
executable=pathlib.Path(build)/('bin/'+target if target=='llama-server' else target);shutil.copy2(executable,app/executable.name)
linked=subprocess.check_output(['ldd',str(executable)],text=True)
for line in linked.splitlines():
 if '=>' in line:
  path=pathlib.Path(line.split('=>',1)[1].strip().split()[0])
  if path.is_file() and (str(path).startswith('/usr/local/cuda') or path.is_relative_to(build)):
   shutil.copy2(path,app/path.name)
with executable.open('rb') as stream:digest=hashlib.file_digest(stream,'sha256').hexdigest()
pathlib.Path(receipt).write_text(json.dumps(dict(toolchain=tools,linked_libraries=linked,compile_host_architecture=platform.machine(),
 configure_seconds=configure_seconds,compile_seconds=compile_seconds,
 executable_sha256=digest,toolchain_manifest_sha256=hashlib.sha256(pathlib.Path('/opt/toolchain/toolchain.json').read_bytes()).hexdigest()),indent=2))
'''


def native_compile_argv(image, source, dependency, build, out, flags, *, name=None, labels=None, build_target="strata-dsv41"):
    """No GPU, network, socket or writable source in the native builder."""
    if not re.fullmatch(r'sha256:[a-f0-9]{64}', image):
        raise ValueError('Native builder requires an immutable image ID')
    mounts = [(source, True), (dependency, True), (build, False), (out, False)]
    argv = ['docker', 'run', '--rm', '--pull=never', '--network=none', '--read-only',
            '--user', f'{os.getuid()}:{os.getgid()}', '--cap-drop=ALL',
            '--security-opt=no-new-privileges', '--pids-limit=512', '--cpus=8',
            '--memory=16g', '--memory-swap=16g', '--tmpfs', '/tmp:rw,nosuid,nodev,size=4g']
    for path, readonly in mounts:
        if any(c in str(path) for c in (',', '\n', '\0')):
            raise ValueError('Invalid builder mount')
        argv += ['--mount', f'type=bind,src={path},dst={path}' + (',readonly' if readonly else '')]
    if name:
        argv += ['--name', name]
    from jiuwenswarm.factory.cleanup import docker_labels
    for key, value in sorted({**docker_labels(), **(labels or {})}.items()):
        argv += ['--label', key + '=' + value]
    for key in ('CFLAGS', 'CXXFLAGS', 'LDFLAGS'):
        if key in os.environ:
            argv += ['--env', key + '=' + os.environ[key]]
    return [*argv, '--entrypoint', '/usr/bin/python3', image, '-c', NATIVE_COMPILE,
            str(source), str(build), str(out/'image/app'), str(out/'native-compile.json'), json.dumps(flags), build_target]

def needed_libraries(executable, search_dirs, readelf=None):
    """Shared libraries an ELF needs (DT_NEEDED, transitively) found in ``search_dirs``.

    Uses ``readelf``, so it works for a cross-built arm64 binary on an x86-64 builder, where
    ``ldd`` cannot run the target loader.
    """
    readelf = readelf or os.environ.get('FACTORY_READELF') or shutil.which('readelf') or 'readelf'
    found, queue, seen = [], [Path(executable)], set()
    while queue:
        current = queue.pop()
        dynamic = subprocess.run([readelf, '-d', str(current)], capture_output=True, text=True).stdout
        for name in re.findall(r'\(NEEDED\)\s+Shared library: \[([^\]]+)\]', dynamic):
            if name in seen:
                continue
            seen.add(name)
            for directory in search_dirs:
                candidate = Path(directory) / name
                if candidate.is_file():
                    found.append(candidate)
                    queue.append(candidate.resolve())
                    break
    return found


def builder_route(machine=None):
    """``native`` on arm64, ``cross`` on x86-64 with a configured cross toolchain, else refused."""
    machine = machine or platform.machine()
    if machine in ('aarch64', 'arm64'):
        return 'native', None
    toolchain = os.environ.get('FACTORY_CROSS_TOOLCHAIN')
    if machine in ('x86_64', 'amd64') and toolchain:
        if not Path(toolchain).is_file():
            raise ValueError('FACTORY_CROSS_TOOLCHAIN does not name a CMake toolchain file')
        return 'cross', toolchain
    raise ValueError('Spark builds need a native ARM64 host or a cross toolchain ($FACTORY_CROSS_TOOLCHAIN); '
                     'emulation is not admitted')


def builder_is_target():
    """The build runs on the target machine (an arm64 host with an NVIDIA GPU): apply its GPU admission."""
    if os.environ.get('FACTORY_BUILD_ON_TARGET') in {'0', '1'}:
        return os.environ['FACTORY_BUILD_ON_TARGET'] == '1'
    return platform.machine() in ('aarch64', 'arm64') and shutil.which('nvidia-smi') is not None


def stage_image(out, app, executable_name):
    """Split the staged app into the runtime layers (``lab_build.stage_runtime``); return them."""
    from jiuwenswarm.factory.lab_build import stage_runtime
    context = out / 'image'
    layers = stage_runtime(context, sorted(p for p in app.iterdir() if p.is_file()), {executable_name})
    (context / '.dockerignore').write_text('app/\n')
    return layers


def owner_native_overlap(a, gpu, available):
    role = os.getenv('SPARK_OWNER_BUILD')
    allowed = {
        'placement-tier': ('spark-owner-c2-cpu.service', 'factory/llamacpp:star-placement-tier-'),
        'combined-d': ('spark-owner-d-cpu.service', 'factory/llamacpp:star-combined-d-'),
    }
    if not role:
        return None
    if role not in allowed or a.delivery != 'native' or a.build_target != 'llama-server':
        raise ValueError('Owner overlap is limited to the two approved native llama-server builds')
    unit, tag = allowed[role]
    group = Path('/proc/self/cgroup').read_text().strip().removeprefix('0::')
    cpus = sorted(os.sched_getaffinity(0))
    nice = os.getpriority(os.PRIO_PROCESS, 0)
    io = subprocess.check_output(['/usr/bin/ionice', '-p', str(os.getpid())], text=True).strip()
    limit = (Path('/sys/fs/cgroup') / group.lstrip('/') / 'memory.max').read_text().strip()
    if (Path(group).name != unit or not a.tag.startswith(tag) or cpus != list(range(12, 20)) or nice != 19 or
            io != 'idle' or not limit.isdigit() or int(limit) > 6 * 1024**3 or available < 21 * 1024**2):
        raise ValueError('Owner overlap requires the exact build unit, CPU and I/O limits, and sufficient host headroom')
    # The one capped control run allowed to keep a compute context during the build (config.py).
    watched = Path(os.environ['FACTORY_OVERLAP_WATCH_RUN']).expanduser() if os.environ.get('FACTORY_OVERLAP_WATCH_RUN') else None
    if gpu:
        if watched is None:
            raise ValueError('Owner overlap found a busy GPU; set FACTORY_OVERLAP_WATCH_RUN to the capped control run directory')
        start = json.loads((watched / 'start.json').read_bytes())
        scope = json.loads((watched / 'scope.json').read_bytes())
        pids = {int(row.split(',', 1)[0]) for row in gpu.splitlines()}
        if (start['arm'] != 'A+' or start['cpus'] != '0-7' or (watched / 'result.json').exists() or
                pids != {scope['pid']}):
            raise ValueError('Owner overlap permits only the capped A+60 control to hold a compute context')
    return dict(role=role, unit=unit, cpu_affinity=cpus, nice=nice, io_priority=io,
                memory_max_bytes=int(limit), compiler_jobs=4, observed_scope=str(watched) if gpu else None)


def main():
    p = argparse.ArgumentParser()
    for name in ('target','source','commit','tag','out','dependency','dependency-commit'):
        p.add_argument('--'+name, required=True)
    p.add_argument('--build-target', default='strata-dsv41')
    p.add_argument('--delivery', choices=['image', 'native'], default='image')
    p.add_argument('--verify-image', action='store_true')
    p.add_argument('--native-cmake-cache')
    p.add_argument('--compile-env', type=json.loads)
    p.add_argument('--native-cmake-cache-sha256')
    p.add_argument('--native-ui-archive-sha256')
    a = p.parse_args()
    if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,100}',a.build_target):
        raise ValueError('Invalid build target')
    if a.delivery == 'native' and a.build_target != 'llama-server':
        raise ValueError('Native delivery is limited to llama-server')
    if a.verify_image and (a.build_target, a.delivery) != ('llama-server', 'image'):
        raise ValueError('Image verification requires llama-server image delivery')
    if a.target != 'spark-gb10':
        raise ValueError('Spark worker target mismatch')
    source, out = Path(a.source), Path(a.out)
    out.mkdir(parents=True, exist_ok=False)
    record = dict(status='failed', target=a.target, source={'commit': a.commit}, flags=FLAGS, build_target=a.build_target,
                  host_architecture=platform.machine(), phase_seconds={})
    start = time.monotonic()
    compile_env = os.environ if a.compile_env is None else a.compile_env
    def run(name, argv, *, timeout=5400):
        phase_started = time.monotonic()
        try:
            from jiuwenswarm.factory.experiment_jobs import bounded_run
            streams=out/(name+'-streams');streams.mkdir()
            result=bounded_run(list(map(str,argv)),streams,timeout,16*1024*1024,
                               env={} if argv[0] == '/usr/bin/bwrap' else None)
            (out/(name+'.log')).write_bytes((streams/'stdout').read_bytes()+(streams/'stderr').read_bytes())
            if result['stop_reason']:
                raise ValueError('Build phase stopped: '+result['stop_reason'])
            if result['returncode']:
                raise subprocess.CalledProcessError(result['returncode'],argv)
        finally:
            record['phase_seconds'][name] = time.monotonic() - phase_started
        return (out/(name+'.log')).read_text().strip()
    try:
        route, toolchain = builder_route()
        record['builder'] = dict(route=route, host_architecture=platform.machine(), target_platform='linux/arm64')
        if route == 'cross' and (a.verify_image or a.delivery == 'native'):
            raise ValueError('The image check and native delivery run on the target; build them there')
        if run('head',['git','-C',source,'rev-parse','HEAD']) != a.commit or run('clean',['git','-C',source,'status','--porcelain','--untracked-files=all']):
            raise ValueError('Source changed')
        dependency = Path(a.dependency)
        if run('dependency-head',['git','-C',dependency,'rev-parse','HEAD']) != a.dependency_commit or run('dependency-clean',['git','-C',dependency,'status','--porcelain','--untracked-files=all']):
            raise ValueError('Dependency changed')
        generator = 'Ninja'
        flags = build_flags(a.build_target, dependency)
        if a.delivery == 'native':
            cache = Path(a.native_cmake_cache or '')
            if hashlib.sha256(cache.read_bytes()).hexdigest() != a.native_cmake_cache_sha256:
                raise ValueError('Retained stock CMake cache changed')
            generator, flags = native_recipe(cache)
            record['native_cmake_cache'] = dict(path=str(cache), sha256=a.native_cmake_cache_sha256)
            record['generator'] = generator
        record['flags'] = flags
        record['dependency'] = dict(path=str(dependency), commit=a.dependency_commit)
        record['source']['tree'] = run('tree',['git','-C',source,'rev-parse','HEAD^{tree}'])
        if a.verify_image:
            metadata_flags, build_number = image_build_flags(run, source, a.commit)
        # Compile immutable committed trees, never the editable worktrees.
        import tarfile
        def snapshot(repository, revision, name):
            archive = out / (name + '.tar')
            with archive.open('wb') as stream:
                subprocess.run(['git','-C',str(repository),'archive','--format=tar',revision],
                    stdin=subprocess.DEVNULL,stdout=stream,check=True)
            destination = out / name
            destination.mkdir()
            with tarfile.open(archive) as tree:
                tree.extractall(destination, filter='data')
            from jiuwenswarm.factory.execution_binding import inventory, digest
            record[name + '_sha256'] = digest(inventory(destination))
            return destination
        source = snapshot(source,a.commit,'frozen-source')
        dependency = snapshot(dependency,a.dependency_commit,'frozen-dependency')
        if a.delivery == 'native' and a.native_ui_archive_sha256:
            archive = native_ui_archive(cache)
            if archive is None or hashlib.sha256(archive.read_bytes()).hexdigest() != a.native_ui_archive_sha256:
                raise ValueError('Retained stock UI archive changed')
            # git archive omits build-number metadata that selects the stock UI release.
            dist = source / 'ui/apps/chat/dist'
            dist.mkdir()
            with tarfile.open(archive) as assets:
                assets.extractall(dist, filter='data')
            record['native_ui_archive'] = dict(path=str(archive), sha256=a.native_ui_archive_sha256)
        if a.delivery != 'native':
            flags = build_flags(a.build_target, dependency)
        if a.verify_image:
            flags.extend(metadata_flags)
        if route == 'cross':
            flags = [*flags, '-DCMAKE_TOOLCHAIN_FILE=' + toolchain, '-DCMAKE_BUILD_RPATH_USE_ORIGIN=ON']
        record['flags'] = flags
        builder_image = os.environ.get('FACTORY_NATIVE_BUILDER_IMAGE')
        if a.delivery == 'native' and builder_image:
            raise ValueError('Stock-matched native delivery requires the host toolchain')
        from jiuwenswarm.factory import native_sandbox

        def compiler(argv, output=None):
            return native_sandbox.command(argv, source, output, compile_env, readonly=(dependency, *compile_inputs))

        compile_inputs = (Path(toolchain),) if route == 'cross' else ()
        if builder_image:
            builder_info = json.loads(run('builder-image', ['docker','image','inspect',builder_image]))[0]
            if builder_info['Id'] != builder_image or builder_info['Architecture'] != 'arm64':
                raise ValueError('Native ARM64 builder identity mismatch')
            record['toolchain'] = dict(native_builder_image=builder_image)
        else:
            record['toolchain'] = {t:run(t,compiler([t,'--version'])) for t in ('nvcc','gcc','cmake', 'make' if generator == 'Unix Makefiles' else 'ninja')}
            if 'release 13.' not in record['toolchain']['nvcc']:
                raise ValueError('CUDA 13 compiler required')
        # Host compute admission supplements shared queue exclusivity, when the builder is the target.
        overlap = None
        if builder_is_target():
            gpu = run('gpu-admission',['nvidia-smi','--query-compute-apps=pid,process_name','--format=csv,noheader'])
            available = int(next(l.split()[1] for l in Path('/proc/meminfo').read_text().splitlines() if l.startswith('MemAvailable:')))
            record['admission'] = dict(gpu_processes=gpu, available_kib=available)
            overlap = owner_native_overlap(a, gpu, available)
            if overlap:
                record['admission']['owner_overlap'] = overlap
            elif gpu or available < 16*1024**2:
                raise ValueError('Unrelated compute or insufficient available memory')
        else:
            record['admission'] = dict(skipped='the builder is not the target; target GPU checks run at target execution')
        identity = dict(build_target=a.build_target, source=record['source'], toolchain=record['toolchain'], flags=flags, dependency=record['dependency'],
                        environment={k:compile_env.get(k) for k in ('CC','CXX','CUDAHOSTCXX','CUDACXX','CFLAGS','CXXFLAGS','LDFLAGS','LD_LIBRARY_PATH')},
                        recipe_sha256=hashlib.sha256((Path(__file__).resolve().parents[2]/'deploy/spark/Runtime.Dockerfile').read_bytes()).hexdigest(),
                        builder_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
        if a.native_ui_archive_sha256:
            identity['native_ui_archive_sha256'] = a.native_ui_archive_sha256
        key = hashlib.sha256(json.dumps(identity,sort_keys=True).encode()).hexdigest()
        build = (Path(os.environ['FACTORY_HOME']).parent/'cache'/('deepseek-'+key[:24])
                 if builder_image else out/'cmake')
        record['cache_path'], record['configuration_sha256'] = str(build), key
        record['build_cache_present'] = (build/'CMakeCache.txt').is_file()
        # Presence is not a hit: Ninja may still rebuild; retain compile timing/logs.
        app = out/'image/app'
        if builder_image:
            build.mkdir(parents=True, exist_ok=True)
            from jiuwenswarm.factory.lab_lifecycle import OwnedContainerGuard
            with OwnedContainerGuard(out/'native-owner', builder_image,
                    lease_root=Path(os.environ['FACTORY_HOME']).parent/'lab-lease',
                    kind='build', timeout_s=5400) as guard:
                run('native-compile', native_compile_argv(builder_image, source, dependency, build, out, flags,
                                                         name=guard.name, labels=guard.labels, build_target=a.build_target))
            record.update(json.loads((out/'native-compile.json').read_text()), native_builder_image=builder_image)
            record['toolchain']['native_builder_image'] = builder_image
        else:
            run('configure', compiler(['cmake','-G',generator,'-S',source,'-B',build,*flags], build))
            jobs = str(overlap['compiler_jobs']) if overlap else '8'
            run('compile', compiler(['cmake','--build',build,'--parallel',jobs,'--target',a.build_target], build))
            app.mkdir(parents=True)
            executable = build/('bin/'+a.build_target if a.build_target=='llama-server' else a.build_target)
            shutil.copy2(native_sandbox.output_file(executable, build), app/executable.name)
            # Include non-system shared dependencies resolved by the actual executable.
            if route == 'cross':
                cuda = Path(os.environ.get('CUDA_TOOLKIT_ROOT', '/usr/local/cuda'))
                libraries = needed_libraries(executable, [build / 'bin', cuda / 'targets/sbsa-linux/lib'])
                record['linked_libraries'] = '\n'.join(str(p) for p in libraries)
                for path in libraries:
                    shutil.copy2(path, app / path.name)
            else:
                ldd = run('ldd', compiler(['ldd', executable], build))
                record['linked_libraries'] = ldd
                for line in ldd.splitlines():
                    if '=>' in line:
                        path = Path(line.split('=>',1)[1].strip().split()[0])
                        if path.is_relative_to(build):
                            shutil.copy2(native_sandbox.output_file(path, build), app/path.name)
                        elif str(path).startswith('/usr/local/cuda') and path.is_file():
                            shutil.copy2(path, app/path.name)
            record['executable_sha256'] = hashlib.sha256(executable.read_bytes()).hexdigest()
        if a.delivery == 'native':
            executable = app / 'llama-server'
            record.update(delivery='native', executable=dict(path=str(executable.resolve()),
                sha256=hashlib.sha256(executable.read_bytes()).hexdigest(), size=executable.stat().st_size),
                status='success')
            return
        recipe = Path(__file__).resolve().parents[2]/'deploy/spark/Runtime.Dockerfile'
        recipe_text = recipe.read_text()
        if a.build_target == 'llama-server':
            recipe_text = recipe_text.replace('/opt/strata','/opt/llamacpp').replace('strata-dsv41','llama-server')
        (out/'image/Dockerfile').write_text(recipe_text)
        record['layers'] = stage_image(out, app, 'llama-server' if a.build_target == 'llama-server' else a.build_target)
        argv = ['docker','build','--platform','linux/arm64','--network=none','--pull=false','-t',a.tag]
        from jiuwenswarm.factory.targets import labels
        for k,v in labels(a.target).items():
            argv += ['--label',k+'='+v]
        from jiuwenswarm.factory.cleanup import label_argv
        argv += label_argv(created=False)
        argv += ['--label','factory.source='+a.commit,'--label','factory.owner=cc-dgx-spark',out/'image']
        run('package',argv)
        record['image'] = json.loads(run('image',['docker','image','inspect',a.tag]))[0]
        if a.verify_image:
            record['failure_stage'] = 'image_check'
            record['image_check'] = verify_delivery_image(run, out, record, build_number)
            record.pop('failure_stage')
        immutable_tag=('factory/llamacpp:artifact-' if a.build_target=='llama-server' else 'factory/strata:artifact-')+record['image']['Id'].split(':',1)[1]
        run('retain-image',['docker','tag',record['image']['Id'],immutable_tag])
        record['retention_tag']=immutable_tag
        record['status'] = 'success'
    finally:
        record['build_wall_seconds'] = time.monotonic()-start
        (out/'build-record.json').write_text(json.dumps(record,indent=2))

if __name__ == '__main__':
    main()

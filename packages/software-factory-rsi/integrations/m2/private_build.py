"""Build one reviewed Factory patch in a private, kernel-capped Spark cross-build."""

from __future__ import annotations

from datetime import datetime
import gzip
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import select
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import time


CPU_COUNT = 14
MEMORY_BYTES = 32_000_000_000
SHA = re.compile(r'[a-f0-9]{64}')
COMMIT = re.compile(r'[a-f0-9]{40}')
RECIPE_DIR = 'jiuwenswarm/factory/labkit/cross'
RECIPE = RECIPE_DIR + '/build-llama-server.sh'
RECIPE_PATHS = frozenset((RECIPE, RECIPE_DIR + '/aarch64-cuda13.toolchain.cmake'))
REQUEST_FIELDS = ('base_revision', 'source_revision', 'patch', 'patch_sha256', 'allowed_paths', 'target_arch',
                  'docker_socket', 'docker_data_root', 'build_image', 'runtime_manifest_digest', 'timeout_s',
                  'deadline', 'cgroup_parent')
APP = '/opt/llamacpp'
EXECUTABLE = APP + '/llama-server'
OCI_MANIFEST = 'application/vnd.oci.image.manifest.v1+json'
OCI_CONFIG = 'application/vnd.oci.image.config.v1+json'
OCI_LAYER = 'application/vnd.oci.image.layer.v1.tar+gzip'
MAX_PATCH = 1 << 20
MAX_APP_ARCHIVE = 2 << 30
MAX_JSON = 4 << 20
GATE_SCRIPT = '''#!/bin/sh
set -eu
while [ ! -f /rsi/gate/ready ]; do /bin/sleep 0.1; done
/bin/mkdir -p "$HOME"
remaining=$((RSI_DEADLINE_EPOCH - $(/bin/date +%s) - 11))
[ "$remaining" -gt 0 ] || exit 124
if [ "$remaining" -gt "$RSI_BUILD_TIMEOUT" ]; then remaining=$RSI_BUILD_TIMEOUT; fi
status=0
/usr/bin/timeout --kill-after=10s "$remaining" /bin/bash \
  /rsi/factory/jiuwenswarm/factory/labkit/cross/build-llama-server.sh \
  --src /rsi/source --build /rsi/build/work --out /rsi/build/app --cross \
  --archs '121-real;121-virtual' --no-ccache --jobs 14 \
  -DLLAMA_BUILD_UI=OFF -DLLAMA_USE_PREBUILT_UI=OFF \
  "-DLLAMA_BUILD_COMMIT=$RSI_SOURCE_REVISION" || status=$?
printf '%s\n' "$status" > /rsi/build/.status-new
/bin/mv /rsi/build/.status-new /rsi/build/status
while [ ! -f /rsi/gate/done ]; do /bin/sleep 0.1; done
exit "$status"
'''


class BuildError(ValueError):
    """A build cannot proceed with the pinned inputs or isolation available."""


class BuildUncertain(BuildError):
    """The attempt may have run but has no safely replayable result."""


def require(condition, message):
    if not condition:
        raise BuildError(message)


def pinned(data, name, pattern):
    value = data.get(name)
    require(isinstance(value, str) and re.fullmatch(pattern, value), f'Invalid {name}')
    return value


def valid_digest(value):
    return isinstance(value, str) and value.startswith('sha256:') and bool(SHA.fullmatch(value[7:]))


def is_under(path, root):
    return path == root or root in path.parents


def absolute(data, key):
    value = data.get(key)
    require(isinstance(value, str) and Path(value).is_absolute() and '\0' not in value,
            f'Expected an absolute {key} path')
    return Path(value)


def directory(data, key):
    path = absolute(data, key).resolve(strict=True)
    require(path.is_dir(), f'Expected a directory for {key}')
    return path


def file_digest(path):
    digest = hashlib.sha256()
    total = 0
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b''):
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest(), total


def command(argv, env, *, cwd=None, timeout=120, check=True, limit=MAX_JSON):
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
        try:
            result = subprocess.run(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                    stdout=output, stderr=errors, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise BuildError(f'{Path(argv[0]).name} {argv[1]} unavailable or timed out') from exc
        if check and result.returncode:
            errors.seek(0)
            detail = errors.read(2048).decode('utf-8', 'replace').strip()
            raise BuildError(f'{Path(argv[0]).name} {argv[1]} exited {result.returncode}: {detail}')
        require(output.tell() <= limit, 'Build command returned too much data')
        output.seek(0)
        return result.returncode, output.read()


def git_environment(home):
    env = {key: os.environ[key] for key in ('SYSTEMROOT', 'WINDIR', 'PATHEXT', 'PATH') if key in os.environ}
    env.update(HOME=str(home), USERPROFILE=str(home), XDG_CONFIG_HOME=str(home),
               GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT='0',
               GIT_OPTIONAL_LOCKS='0', GIT_PROTOCOL_FROM_USER='0', GIT_ALLOW_PROTOCOL='file',
               GIT_NO_LAZY_FETCH='1', GIT_LFS_SKIP_SMUDGE='1', LC_ALL='C')
    return env


def git(env, repo, *arguments):
    return command(['git', '-c', 'core.hooksPath=' + os.devnull, '-c', 'core.autocrlf=false',
                    '-C', str(repo), *arguments], env)[1]


def verify_checkout(original, pinned_commit, env):
    top = Path(os.fsdecode(git(env, original, 'rev-parse', '--show-toplevel').rstrip(b'\r\n'))).resolve()
    require(top == original, 'Pinned repository path must be the checkout root')
    require(git(env, original, 'rev-parse', '--verify', pinned_commit + '^{commit}').strip().decode() == pinned_commit,
            'Pinned object is missing or is not a commit')


def private_checkout(original, pinned_commit, destination, env, template):
    verify_checkout(original, pinned_commit, env)
    destination.mkdir()
    git(env, destination, 'init', '--quiet', '--template=' + str(template))
    git(env, destination, '-c', 'protocol.file.allow=always', 'fetch', '--no-tags', '--no-recurse-submodules',
        '--depth=1', '--', original.as_uri(), pinned_commit)
    require(git(env, destination, 'rev-parse', 'FETCH_HEAD').strip().decode() == pinned_commit,
            'Private fetch did not produce the pinned commit')
    require(not any(row.startswith(b'160000 ') for row in
                    git(env, destination, 'ls-tree', '-r', '-z', pinned_commit).split(b'\0')),
            'Source pins with unmaterialized submodules are unsupported')
    git(env, destination, 'checkout', '--quiet', '--detach', pinned_commit)


def apply_reviewed_patch(checkout, base, patch, allowed_paths, env):
    require(isinstance(allowed_paths, list) and allowed_paths and
            all(isinstance(path, str) and path in RECIPE_PATHS for path in allowed_paths),
            'Allowed Factory paths must be executed stock cross-build recipe files')
    require(len(set(allowed_paths)) == len(allowed_paths), 'Duplicate patch scope path')
    allowed = {path.encode() for path in allowed_paths}
    numstat = git(env, checkout, 'apply', '--numstat', '-z', '--', str(patch))
    require(numstat.endswith(b'\0'), 'Expected one nonempty textual unified diff')
    paths = set()
    for row in numstat[:-1].split(b'\0'):
        inserted, sep, rest = row.partition(b'\t')
        deleted, next_sep, path = rest.partition(b'\t')
        require(sep and next_sep and inserted.isdigit() and deleted.isdigit() and path in allowed
                and path not in paths, 'The diff contains an unapproved, duplicate or nontextual change')
        paths.add(path)
    git(env, checkout, 'apply', '--cached', '--check', '--', str(patch))
    git(env, checkout, 'apply', '--cached', '--', str(patch))
    raw = git(env, checkout, 'diff', '--cached', '--raw', '--no-renames', '-z').split(b'\0')
    metadata, changed_paths = raw[:-1:2], raw[1:-1:2]
    require(set(changed_paths) == paths and len(changed_paths) == len(paths), 'The applied patch has unexpected paths')
    for change in metadata:
        old_mode, new_mode, _, _, status = change.split()
        require(status == b'M' and old_mode in (b':100644', b':100755') and old_mode[1:] == new_mode,
                'Only in-place changes to regular Factory recipe files are allowed')
    tree = git(env, checkout, 'write-tree').strip().decode()
    parent_date = git(env, checkout, 'show', '-s', '--format=%cI', base).strip().decode()
    identity = dict(env, GIT_AUTHOR_NAME='RSI private build', GIT_AUTHOR_EMAIL='rsi@localhost',
                    GIT_COMMITTER_NAME='RSI private build', GIT_COMMITTER_EMAIL='rsi@localhost',
                    GIT_AUTHOR_DATE=parent_date, GIT_COMMITTER_DATE=parent_date)
    result = git(identity, checkout, 'commit-tree', tree, '-p', base, '-m', 'Apply reviewed Factory patch').strip().decode()
    git(env, checkout, 'reset', '--quiet', '--hard', result)
    return result, tree


def cgroup_path(pid, proc):
    found = [line[3:] for line in (proc / str(pid) / 'cgroup').read_text().splitlines() if line.startswith('0::')]
    require(len(found) == 1, 'Expected a unified cgroup v2 process membership')
    path = PurePosixPath(found[0])
    require(path.is_absolute() and '..' not in path.parts, 'Process cgroup is outside the visible hierarchy')
    return path


def capped_ancestor(pids, proc=Path('/proc'), hierarchy=Path('/sys/fs/cgroup')):
    mounted = any(line.split(' - ', 1)[1].startswith('cgroup2 ') and
                  line.split()[3:5] == ['/', str(hierarchy)]
                  for line in (proc / 'self' / 'mountinfo').read_text().splitlines() if ' - ' in line)
    require(mounted, 'Expected the kernel cgroup v2 hierarchy mounted at its root')
    groups = [cgroup_path(pid, proc) for pid in pids]
    for pid, group in zip(pids, groups):
        members = hierarchy.joinpath(*group.parts[1:], 'cgroup.procs').read_text().split()
        require(str(pid) in members, 'Kernel cgroup membership is inconsistent')
    for group in (groups[0], *groups[0].parents):
        if not all(is_under(member, group) for member in groups):
            continue
        local = hierarchy.joinpath(*group.parts[1:])
        cpu_file, memory_file = local / 'cpu.max', local / 'memory.max'
        if not cpu_file.is_file() or not memory_file.is_file():
            continue
        quota, period = cpu_file.read_text().split()
        memory = memory_file.read_text().strip()
        if (quota.isdigit() and period.isdigit() and int(period) > 0 and
                int(quota) == CPU_COUNT * int(period) and memory == str(MEMORY_BYTES)):
            return dict(cgroup=str(group), cpu_quota_us=int(quota), cpu_period_us=int(period),
                        memory_limit_bytes=MEMORY_BYTES)
    raise BuildError('Worker, private daemon, and build must share a 14 CPU / 32000000000 byte kernel cgroup')


def docker_peer(path):
    require(stat.S_ISSOCK(path.stat().st_mode) and path.stat().st_uid == os.getuid(),
            'Private Docker socket must belong to the RSI user')
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(5)
        client.connect(str(path))
        peer, uid, _ = struct.unpack('3i', client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    require(uid == os.getuid() and peer > 1, 'Docker daemon must run as the RSI user')
    return peer


def build_deadline(data):
    stamp = data.get('deadline')
    require(isinstance(stamp, str) and stamp.endswith('Z'), 'Expected a frozen UTC build deadline')
    return int(datetime.fromisoformat(stamp[:-1] + '+00:00').timestamp())


def safe_mount(source, destination):
    require(not any(mark in str(source) for mark in (',', '\n', '\r', '"')), 'Unsupported character in private mount path')
    return ['--mount', f'type=bind,src={source},dst={destination},readonly,bind-recursive=disabled']


def stream_archive(argv, env, path, seconds):
    deadline = time.monotonic() + seconds
    total = 0
    with subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as process, path.open('xb') as target:
        try:
            while True:
                remaining = deadline - time.monotonic()
                require(remaining > 0 and select.select([process.stdout], [], [], remaining)[0],
                        'Timed out reading candidate build output')
                chunk = os.read(process.stdout.fileno(), 1 << 20)
                if not chunk:
                    break
                total += len(chunk)
                require(total <= MAX_APP_ARCHIVE, 'Candidate build output exceeded its size bound')
                target.write(chunk)
            require(process.wait(timeout=max(0.001, deadline - time.monotonic())) == 0,
                    'Candidate build archive could not be read')
        finally:
            if process.poll() is None:
                process.kill()


def approved_daemon(data, cli_home):
    require(sys.platform == 'linux' and os.getuid() != 0, 'Private builds require a non-root Linux producer')
    docker_socket = absolute(data, 'docker_socket').resolve(strict=True)
    docker_data = directory(data, 'docker_data_root')
    require(not is_under(docker_socket, docker_data), 'Private Docker socket must be outside the daemon data directory')
    protected = [directory(data, key) for key in ('factory_checkout', 'source_checkout', 'runtime_oci_layout')]
    if data.get('attempt_root'):
        protected.append(absolute(data, 'attempt_root').resolve())
    require(not any(is_under(path, docker_data) or is_under(docker_data, path)
                    for path in protected),
            'Private Docker data must be separate from builds and source inputs')
    daemon = docker_peer(docker_socket)
    processes = (os.getpid(), daemon)
    limits = capped_ancestor(processes)
    image = pinned(data, 'build_image', r'sha256:[a-f0-9]{64}')
    env = dict(PATH=os.defpath, HOME=str(cli_home), DOCKER_CONFIG=str(cli_home), LC_ALL='C')
    prefix = ['docker', '--host', f'unix://{docker_socket}']

    def docker(*args, check=True, seconds=20):
        return command([*prefix, *args], env, timeout=seconds, check=check)[1].strip()

    info = json.loads(docker('info', '--format', '{{json .}}'))
    require(info.get('CgroupVersion') == '2' and info.get('CgroupDriver') == 'systemd' and
            any('name=rootless' in item.split(',') for item in info.get('SecurityOptions', [])) and
            Path(info.get('DockerRootDir', '')).resolve() == docker_data,
            'Docker must be the dedicated rootless cgroup v2 daemon')
    image_info = json.loads(docker('image', 'inspect', image))
    require(len(image_info) == 1 and image_info[0].get('Id') == image
            and image_info[0].get('Os') == 'linux' and image_info[0].get('Architecture') == 'amd64'
            and platform.machine() in ('x86_64', 'amd64'), 'A local immutable Linux amd64 cross-toolchain image is required')
    require(not image_info[0].get('Config', {}).get('Volumes'), 'Cross-toolchain image must declare no persistent volumes')
    require(docker_peer(docker_socket) == daemon and capped_ancestor(processes) == limits,
            'Private Docker daemon or worker resource cap changed')
    return docker, prefix, env, docker_socket, processes, image, limits


def run_container(data, factory, source, attempt, source_revision):
    timeout = data.get('timeout_s')
    require(type(timeout) is int and 1 <= timeout <= 86400, 'Expected timeout_s between 1 and 86400 seconds')
    epoch = build_deadline(data)
    cli_home, gate = attempt / 'docker-cli-home', attempt / 'gate'
    cli_home.mkdir(mode=0o700)
    gate.mkdir(mode=0o700)
    (gate / 'start.sh').write_text(GATE_SCRIPT, encoding='utf-8')
    docker, prefix, env, docker_socket, processes, image, _ = approved_daemon(data, cli_home)
    name = 'rsi-pr07-' + hashlib.sha256(os.fsencode(attempt)).hexdigest()[:32]
    options = []
    if data.get('cgroup_parent') is not None:
        cgroup_parent = pinned(data, 'cgroup_parent', r'[A-Za-z0-9/_\-.]+')
        require('..' not in PurePosixPath(cgroup_parent).parts, 'Invalid cgroup_parent')
        options = ['--cgroup-parent', cgroup_parent]
    archive = attempt / 'compiler-output.tar'
    lifetime = min(timeout, epoch - int(time.time()) - 11)
    require(lifetime > 0, 'Private build deadline has expired')
    try:
        container = docker('create', '--name', name, '--pull=never', '--runtime=runc', '--network=none', '--workdir=/',
                           '--read-only', '--cap-drop=ALL', '--security-opt=no-new-privileges=true',
                           '--cgroupns=private', '--ipc=none', '--no-healthcheck', '--user=0:0', '--pids-limit=512',
                           '--log-driver=local', '--log-opt=max-size=8m', '--log-opt=max-file=1',
                           '--tmpfs', '/rsi/build:rw,exec,nosuid,nodev,size=24g,mode=0700',
                           '--tmpfs', '/tmp:rw,nosuid,nodev,size=512m,mode=1777',
                           '--env', 'HOME=/rsi/build/home', '--env', 'FACTORY_HOME=/rsi/build/home',
                           '--env', 'NVIDIA_VISIBLE_DEVICES=void',
                           '--env', 'CUDA_VISIBLE_DEVICES=', '--env', 'GIT_CONFIG_COUNT=1',
                           '--env', 'GIT_CONFIG_KEY_0=safe.directory', '--env', 'GIT_CONFIG_VALUE_0=/rsi/source',
                           '--env', 'RSI_SOURCE_REVISION=' + source_revision,
                           '--env', f'RSI_DEADLINE_EPOCH={epoch}', '--env', f'RSI_BUILD_TIMEOUT={timeout}',
                           *safe_mount(factory, '/rsi/factory'), *safe_mount(source, '/rsi/source'),
                           *safe_mount(gate, '/rsi/gate'), *options, '--entrypoint', '/usr/bin/timeout',
                           image, '--kill-after=10s', str(lifetime), '/bin/sh', '/rsi/gate/start.sh').decode()
        require(SHA.fullmatch(container), 'Docker did not return a private container ID')
        docker('start', container)
        inspected = json.loads(docker('inspect', container))[0]
        config = inspected['HostConfig']
        mounts = {(item['Type'], item['Source'], item['Destination'], item['RW'])
                  for item in inspected['Mounts'] if item['Type'] != 'tmpfs'}
        require(inspected['Id'] == container and inspected['Image'] == image and
                mounts == {('bind', str(path), target, False) for path, target in
                           ((factory, '/rsi/factory'), (source, '/rsi/source'), (gate, '/rsi/gate'))} and
                config['ReadonlyRootfs'] and config['NetworkMode'] == 'none' and config['Runtime'] == 'runc'
                and set(config['CapDrop']) == {'ALL'} and not config.get('CapAdd')
                and config['CgroupnsMode'] == 'private' and config['IpcMode'] == 'none'
                and set(config['SecurityOpt'] or []) in ({'no-new-privileges=true'}, {'no-new-privileges'})
                and not any(config.get(key) for key in ('Privileged', 'Devices', 'DeviceRequests')),
                'Private build container isolation could not be verified')
        pid = inspected['State']['Pid']
        require(type(pid) is int and pid > 1 and docker_peer(docker_socket) == processes[1],
                'Private build PID or daemon identity changed')
        build_processes = (*processes, pid)
        limits = capped_ancestor(build_processes)
        require(epoch - time.time() > 11, 'Private build deadline has expired')
        (gate / 'ready').touch(exist_ok=False)
        deadline = time.monotonic() + min(timeout, epoch - time.time())
        while True:
            remaining = deadline - time.monotonic()
            require(remaining > 0, 'Private build timed out')
            require(capped_ancestor(build_processes) == limits, 'Private build resource cap changed')
            status = docker('exec', container, '/bin/cat', '/rsi/build/status', check=False, seconds=min(20, remaining))
            if status:
                require(status == b'0', 'Private Factory compiler reported failure')
                break
            time.sleep(min(0.5, remaining))
        stream_archive([*prefix, 'exec', container, '/bin/tar', '--sort=name', '-C', '/rsi/build/app', '-cf', '-', '.'],
                       env, archive, max(0, deadline - time.monotonic()))
        require(capped_ancestor(build_processes) == limits, 'Private build resource cap changed')
        (gate / 'done').touch(exist_ok=False)
        require(docker('wait', container) == b'0', 'Private Factory builder exited unsuccessfully')
    finally:
        # The name is unique to this attempt, including if create returned ambiguously.
        try:
            command([*prefix, 'rm', '--force', name], env, timeout=20, check=False)
            remaining = docker('ps', '-a', '--filter', 'name=^/' + name + '$', '--format', '{{.ID}}')
            require(not remaining, 'Private build container removal could not be verified')
        except (OSError, ValueError) as exc:
            raise BuildUncertain('Private build container cleanup could not be verified') from exc
    return archive, limits


def write_json(path, value):
    path.write_text(json.dumps(value, sort_keys=True, separators=(',', ':')) + '\n', encoding='utf-8')


def sync_directory(directory):
    if sys.platform == 'linux':
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def publish_receipt(attempt, receipt):
    pending = attempt / 'build-receipt.pending'
    with pending.open('x', encoding='utf-8') as stream:
        json.dump(receipt, stream, sort_keys=True)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())
    pending.replace(attempt / 'build-receipt.json')
    sync_directory(attempt)


def check_intent(attempt, identity):
    try:
        recorded = read_json(real_file(attempt, 'build-intent.json'))
    except FileNotFoundError:
        return False
    except (OSError, ValueError) as exc:
        raise BuildUncertain('Private build attempt already has an incomplete intent') from exc
    require(recorded == identity, 'Private build attempt is bound to different reviewed inputs')
    return True


def claim_attempt(attempt, identity):
    intent = attempt / 'build-intent.json'
    try:
        with intent.open('x', encoding='utf-8') as stream:
            json.dump(identity, stream, sort_keys=True)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError:
        if not check_intent(attempt, identity):
            raise BuildUncertain('Private build intent disappeared during receipt lookup')
        return False
    require({entry.name for entry in attempt.iterdir()} == {intent.name}, 'A new build attempt root must be empty')
    sync_directory(attempt)
    return True


def read_json(path):
    with path.open('rb') as stream:
        contents = stream.read(MAX_JSON + 1)
    require(len(contents) <= MAX_JSON, 'OCI metadata exceeds its size bound')
    value = json.loads(contents)
    require(isinstance(value, dict), 'Expected an OCI metadata object')
    return value


def real_file(root, *parts):
    path = root
    for part in parts[:-1]:
        path /= part
        require(stat.S_ISDIR(path.lstat().st_mode), 'OCI input directory is not a real directory')
    path /= parts[-1]
    require(stat.S_ISREG(path.lstat().st_mode), 'OCI input is not a regular file')
    return path


def checked_blob(layout, descriptor):
    require(isinstance(descriptor, dict), 'Expected OCI blob descriptor')
    digest, size = descriptor.get('digest'), descriptor.get('size')
    require(valid_digest(digest) and type(size) is int and size > 0, 'Malformed OCI blob descriptor')
    source = real_file(layout, 'blobs', 'sha256', digest[7:])
    require(source.stat().st_size == size and file_digest(source) == (digest[7:], size),
            f'Pinned OCI blob content differs for {digest}')
    return source


def validate_runtime(layout, manifest_digest, *, check_layer_contents=True):
    index = read_json(real_file(layout, 'index.json'))
    layout_version = read_json(real_file(layout, 'oci-layout'))
    require(index.get('schemaVersion') == 2 and layout_version.get('imageLayoutVersion') == '1.0.0',
            'Runtime is not an OCI 1.0 image layout')
    manifests = index.get('manifests')
    require(isinstance(manifests, list) and all(isinstance(row, dict) for row in manifests),
            'Malformed OCI runtime manifest index')
    entries = [row for row in manifests if row.get('digest') == manifest_digest]
    require(len(entries) == 1 and entries[0].get('mediaType') == OCI_MANIFEST,
            'Pinned runtime manifest is missing or ambiguous')
    manifest = read_json(checked_blob(layout, entries[0]))
    require(manifest.get('schemaVersion') == 2 and isinstance(manifest.get('config'), dict) and
            manifest['config'].get('mediaType') == OCI_CONFIG,
            'Expected a runtime OCI image manifest and config')
    config = read_json(checked_blob(layout, manifest['config']))
    require(config.get('os') == 'linux' and config.get('architecture') == 'arm64',
            'Pinned runtime does not target Linux arm64')
    layers, rootfs = manifest.get('layers'), config.get('rootfs')
    require(isinstance(layers, list) and layers and isinstance(rootfs, dict) and rootfs.get('type') == 'layers'
            and isinstance(rootfs.get('diff_ids'), list) and len(rootfs['diff_ids']) == len(layers)
            and all(valid_digest(digest) for digest in rootfs['diff_ids']), 'Malformed pinned OCI runtime layer chain')
    for layer in layers:
        require(isinstance(layer, dict) and layer.get('mediaType') in (OCI_LAYER, 'application/vnd.oci.image.layer.v1.tar'),
                'Pinned runtime layers must use OCI gzip or uncompressed layer media types')
        if check_layer_contents:
            checked_blob(layout, layer)
        else:
            digest, size = layer.get('digest'), layer.get('size')
            require(valid_digest(digest) and type(size) is int and size > 0 and
                    real_file(layout, 'blobs', 'sha256', digest[7:]).stat().st_size == size,
                    'Pinned runtime layer is missing or its size differs')
    return manifest, config


def validate_elf(stream, name, mode):
    header = stream.read(64)
    require(len(header) == 64 and header[:7] == b'\x7fELF\x02\x01\x01' and
            struct.unpack_from('<H', header, 18)[0] == 183, f'{name} is not a Linux arm64 ELF')
    elf_type = struct.unpack_from('<H', header, 16)[0]
    executable = name == 'llama-server'
    require(elf_type in ((2, 3) if executable else (3,)) and (not executable or mode & 0o111),
            f'{name} has an invalid ELF type or execute mode')
    stream.seek(0)


def compiler_payload(archive_path, layer_path):
    executable = None
    installed = set()
    with tarfile.open(archive_path, 'r:') as source, tarfile.open(layer_path, 'x', format=tarfile.PAX_FORMAT) as layer:
        for member in source:
            name = member.name.removeprefix('./')
            if name in ('', '.') and member.isdir():
                continue
            require(name not in installed and len(installed) < 256 and member.isfile() and member.size > 0,
                    'Compiler output must contain unique regular files')
            installed.add(name)
            if name == 'build.json':
                require(member.size <= MAX_JSON, 'Compiler metadata exceeds its size bound')
                continue
            require(name == 'llama-server' or re.fullmatch(r'lib[A-Za-z0-9_+.-]+\.so(?:\.[A-Za-z0-9_+.-]+)?', name),
                    'Unexpected path in compiler output')
            with source.extractfile(member) as stream:
                validate_elf(stream, name, member.mode)
                if name == 'llama-server':
                    digest = hashlib.sha256()
                    for chunk in iter(lambda: stream.read(1 << 20), b''):
                        digest.update(chunk)
                    executable = dict(sha256=digest.hexdigest(), size=member.size)
                    stream.seek(0)
                info = tarfile.TarInfo(f'{APP.lstrip("/")}/{name}')
                info.mode = 0o755 if name == 'llama-server' else 0o644
                info.size = member.size
                layer.addfile(info, stream)
    require(executable is not None, 'Compiler did not produce llama-server')
    return executable


def copy_blob(source, blobs, media_type, expected=None):
    digest, size = file_digest(source)
    if expected is not None:
        require(expected == ('sha256:' + digest, size), 'Runtime layer changed during private packaging')
    dest = blobs / digest
    if not dest.exists():
        with source.open('rb') as original, dest.open('xb') as target:
            shutil.copyfileobj(original, target, length=1 << 20)
        require(file_digest(dest) == (digest, size), 'OCI blob changed during copy')
    return dict(digest='sha256:' + digest, size=size, mediaType=media_type)


def package_oci(path, archive, runtime, manifest, config, receipt):
    path.mkdir(mode=0o700)
    blobs = path / 'blobs' / 'sha256'
    blobs.mkdir(parents=True)
    with tempfile.TemporaryDirectory(prefix='package-', dir=path.parent) as temporary:
        staging = Path(temporary)
        layer_tar, layer_gzip = staging / 'engine.tar', staging / 'engine.tar.gz'
        executable = compiler_payload(archive, layer_tar)
        layer_digest, _ = file_digest(layer_tar)
        with layer_tar.open('rb') as source, layer_gzip.open('wb') as output:
            with gzip.GzipFile(filename='', mode='wb', fileobj=output, mtime=0) as target:
                shutil.copyfileobj(source, target, length=1 << 20)
        layers = []
        for layer in manifest['layers']:
            digest = layer['digest']
            layers.append(copy_blob(real_file(runtime, 'blobs', 'sha256', digest[7:]), blobs,
                                    layer['mediaType'], expected=(digest, layer['size'])))
        layers.append(copy_blob(layer_gzip, blobs, OCI_LAYER))
        config['rootfs']['diff_ids'].append('sha256:' + layer_digest)
        config.setdefault('history', []).append(dict(created_by='RSI private Factory build'))
        image_config = config.setdefault('config', {})
        image_config['Entrypoint'] = [EXECUTABLE]
        image_config['Cmd'] = []
        image_config['WorkingDir'] = APP
        members = image_config.get('Env', []) or []
        library_path = next((entry.partition('=')[2] for entry in members if entry.startswith('LD_LIBRARY_PATH=')), '')
        image_config['Env'] = [entry for entry in members if not entry.startswith('LD_LIBRARY_PATH=')]
        image_config['Env'].append('LD_LIBRARY_PATH=' + ':'.join(filter(None, (APP, library_path, '/usr/local/cuda/lib64'))))
        image_config['Labels'] = {**(image_config.get('Labels') or {}),
                                  'org.opencontainers.image.revision': receipt['result_revision'],
                                  'factory.engine.source': receipt['source_revision'],
                                  'factory.rsi.patch.sha256': receipt['patch_sha256'],
                                  'factory.rsi.runtime.manifest': receipt['runtime_manifest_digest']}
        write_json(staging / 'config.json', config)
        config_descriptor = copy_blob(staging / 'config.json', blobs, OCI_CONFIG)
        write_json(staging / 'manifest.json', dict(schemaVersion=2, mediaType=OCI_MANIFEST,
                                                   config=config_descriptor, layers=layers))
        descriptor = copy_blob(staging / 'manifest.json', blobs, OCI_MANIFEST)
    descriptor['platform'] = dict(os='linux', architecture='arm64')
    write_json(path / 'index.json', dict(schemaVersion=2, manifests=[descriptor]))
    write_json(path / 'oci-layout', dict(imageLayoutVersion='1.0.0'))
    return dict(oci_layout=str(path), executable=EXECUTABLE, entrypoint=[EXECUTABLE],
                manifest_digest=descriptor['digest'], config_digest=config_descriptor['digest'], **executable)


def replay_receipt(attempt, identity):
    try:
        receipt = read_json(real_file(attempt, 'build-receipt.json'))
    except (OSError, ValueError) as exc:
        raise BuildUncertain('Private build intent exists without a committed receipt') from exc
    reason = receipt.get('error')
    if isinstance(reason, str):
        if receipt.get('status') == 'failed':
            raise BuildError(reason)
        if receipt.get('status') == 'uncertain':
            raise BuildUncertain(reason)
    try:
        require(receipt.get('status') == 'succeeded' and receipt.get('artifact_root') == str(attempt)
                and all(receipt.get(key) == identity[key] for key in
                        ('base_revision', 'source_revision', 'patch_sha256', 'target_arch', 'runtime_manifest_digest', 'build_image')),
                'Private build receipt does not match the reviewed inputs')
        engine = receipt['engine']
        layout = attempt / 'engine-oci'
        require(engine['oci_layout'] == str(layout) and stat.S_ISDIR(layout.lstat().st_mode)
                and engine['executable'] == EXECUTABLE and engine['entrypoint'] == [EXECUTABLE],
                'Private build receipt has invalid engine paths')
        manifest, config = validate_runtime(layout, engine['manifest_digest'])
        require(manifest['config']['digest'] == engine['config_digest'] and
                config['config']['Entrypoint'] == engine['entrypoint'], 'Retained engine config changed')
        labels = config['config']['Labels']
        require(labels['org.opencontainers.image.revision'] == receipt['result_revision'] and
                labels['factory.engine.source'] == identity['source_revision'] and
                labels['factory.rsi.patch.sha256'] == identity['patch_sha256'] and
                labels['factory.rsi.runtime.manifest'] == identity['runtime_manifest_digest'],
                'Retained engine provenance changed')
        top = layout / 'blobs' / 'sha256' / manifest['layers'][-1]['digest'][7:]
        with tarfile.open(top) as layer:
            member = layer.getmember(EXECUTABLE.lstrip('/'))
            require(member.isfile() and member.size == engine['size'], 'Retained engine executable size changed')
            with layer.extractfile(member) as executable:
                validate_elf(executable, 'llama-server', member.mode)
                digest = hashlib.sha256()
                for chunk in iter(lambda: executable.read(1 << 20), b''):
                    digest.update(chunk)
                require(digest.hexdigest() == engine['sha256'], 'Retained engine executable digest changed')
    except (OSError, ValueError, KeyError, TypeError, tarfile.TarError) as exc:
        raise BuildUncertain(f'Unable to verify the retained private build: {exc}') from exc
    return receipt


def preflight(data):
    """Check approved inputs and worker placement without starting a build."""
    base = pinned(data, 'base_revision', COMMIT)
    source_revision = pinned(data, 'source_revision', COMMIT)
    runtime_digest = pinned(data, 'runtime_manifest_digest', r'sha256:[a-f0-9]{64}')
    require(data.get('target_arch') == 'arm64', 'Private Factory Spark builds target arm64')
    if 'deadline' in data:
        require(build_deadline(data) > time.time(), 'Private build deadline has expired')
    empty_home = Path('/proc/self/nonexistent-rsi-config')
    *_, image, resources = approved_daemon(data, empty_home)
    env = git_environment(empty_home)
    verify_checkout(directory(data, 'factory_checkout'), base, env)
    verify_checkout(directory(data, 'source_checkout'), source_revision, env)
    validate_runtime(directory(data, 'runtime_oci_layout'), runtime_digest, check_layer_contents=False)
    return dict(status='ready', base_revision=base, source_revision=source_revision, build_image=image,
                runtime_manifest_digest=runtime_digest, resources=resources, target_arch='arm64')


def run_private_build(data, *, lookup=False):
    require(isinstance(data, dict), 'Expected private build input object')
    base = pinned(data, 'base_revision', COMMIT)
    source_revision = pinned(data, 'source_revision', COMMIT)
    patch_sha = pinned(data, 'patch_sha256', SHA)
    runtime_digest = pinned(data, 'runtime_manifest_digest', r'sha256:[a-f0-9]{64}')
    require(data.get('target_arch') == 'arm64', 'Private Factory Spark builds target arm64')
    build_deadline(data)
    factory_origin, source_origin, runtime, attempt_root = (absolute(data, key).resolve() for key in
        ('factory_checkout', 'source_checkout', 'runtime_oci_layout', 'attempt_root'))
    try:
        info = attempt_root.stat()
    except FileNotFoundError:
        if lookup:
            return dict(status='not_found')
        raise
    require(stat.S_ISDIR(info.st_mode), 'Expected a directory for attempt_root')
    if sys.platform == 'linux':
        require(info.st_uid == os.getuid() and info.st_mode & 0o077 == 0,
                'Private build root must be owner-only')
    require(all(not is_under(attempt_root, root) and not is_under(root, attempt_root)
                for root in (factory_origin, source_origin, runtime)),
            'Private build root must be separate from pinned inputs')
    patch = absolute(data, 'patch')
    identity = {key: data.get(key) for key in REQUEST_FIELDS}
    identity.update(factory_checkout=str(factory_origin), source_checkout=str(source_origin),
                    runtime_oci_layout=str(runtime), attempt_root=str(attempt_root))
    if lookup:
        return replay_receipt(attempt_root, identity) if check_intent(attempt_root, identity) else dict(status='not_found')
    require(all(root.is_dir() for root in (factory_origin, source_origin, runtime)),
            'Pinned Factory, engine source, and runtime inputs must be directories')
    if not claim_attempt(attempt_root, identity):
        return replay_receipt(attempt_root, identity)
    attempt = attempt_root
    receipt = dict(artifact_root=str(attempt), base_revision=base, source_revision=source_revision,
                   patch_sha256=patch_sha, target_arch='arm64', runtime_manifest_digest=runtime_digest)
    try:
        return execute_attempt(data, attempt, factory_origin, source_origin, runtime, patch, receipt)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, tarfile.TarError, subprocess.SubprocessError) as exc:
        failure = BuildUncertain if isinstance(exc, BuildUncertain) else BuildError
        message = f'Private build failed in {attempt}: {exc}'
        try:
            publish_receipt(attempt, dict(receipt, status='uncertain' if failure is BuildUncertain else 'failed', error=message))
        except OSError as publish_error:
            raise BuildUncertain('Private build receipt could not be committed') from publish_error
        raise failure(message) from exc


def execute_attempt(data, attempt, factory_origin, source_origin, runtime, patch, receipt):
    base, source_revision, patch_sha = (receipt[key] for key in ('base_revision', 'source_revision', 'patch_sha256'))
    require(stat.S_ISREG(patch.lstat().st_mode), 'Expected a regular reviewed patch file')
    with patch.open('rb') as stream:
        contents = stream.read(MAX_PATCH + 1)
    require(0 < len(contents) <= MAX_PATCH and b'\0' not in contents and
            hashlib.sha256(contents).hexdigest() == patch_sha, 'Reviewed patch bytes do not match their pin')
    manifest, config = validate_runtime(runtime, receipt['runtime_manifest_digest'])
    factory, source, home, template = (attempt / name for name in ('factory', 'source', 'factory-home', 'git-template'))
    home.mkdir(mode=0o700)
    template.mkdir()
    private_patch = attempt / 'reviewed.patch'
    private_patch.write_bytes(contents)
    env = git_environment(home)
    private_checkout(factory_origin, base, factory, env, template)
    candidate, tree = apply_reviewed_patch(factory, base, private_patch, data.get('allowed_paths'), env)
    receipt.update(result_revision=candidate, result_tree=tree)
    private_checkout(source_origin, source_revision, source, env, template)
    archive, resources = run_container(data, factory, source, attempt, source_revision)
    receipt.update(resources=resources, build_image=data['build_image'])
    receipt['engine'] = package_oci(attempt / 'engine-oci', archive, runtime, manifest, config, receipt)
    receipt['status'] = 'succeeded'
    publish_receipt(attempt, receipt)
    return receipt


def main():
    try:
        data = sys.stdin.buffer.read(MAX_JSON + 1)
        require(len(data) <= MAX_JSON, 'Private build input exceeds its size bound')
        payload = json.loads(data)
        require(isinstance(payload, dict), 'Expected private build input object')
        operation = payload.get('operation', 'build')
        require(operation in ('build', 'preflight', 'lookup'), 'Unknown private build operation')
        result = preflight(payload) if operation == 'preflight' else run_private_build(payload, lookup=operation == 'lookup')
        print(json.dumps(result, sort_keys=True))
    except (OSError, ValueError, TypeError, tarfile.TarError) as exc:
        status = 'uncertain' if isinstance(exc, BuildUncertain) else 'failed'
        print(json.dumps(dict(status=status, error=str(exc))), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

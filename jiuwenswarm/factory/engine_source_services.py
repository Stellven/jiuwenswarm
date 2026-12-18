"""Run a private candidate's native Lab services on operator-selected loopback ports."""

import argparse
from http.client import HTTPConnection, HTTPException
import os
from pathlib import Path
import secrets
import select
import shlex
import signal
import socket
import stat
import subprocess
import sys
import time

from . import engine_experiment as worker
from . import engine_source_candidate as source
from .engine_experiment_delivery import PROFILE
from .lab_lifecycle import process_identity, process_matches


HOST = '127.0.0.1'
TARGET = 'bluezone-isolated'


def _private_file(path, flags):
    fd = os.open(path, os.O_NOFOLLOW | os.O_NONBLOCK | flags, 0o600)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        os.close(fd)
        raise ValueError(f'Isolated Lab state requires an owner-only regular file: {path.name}')
    return fd


def _token_file(path):
    try:
        fd = _private_file(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        pass
    else:
        with os.fdopen(fd, 'w') as stream:
            stream.write(secrets.token_hex(32) + '\n')
            stream.flush()
            os.fsync(stream.fileno())
    with os.fdopen(_private_file(path, os.O_RDONLY)) as stream:
        token = stream.read(129).strip()
    if not worker.valid_digest(token):
        raise ValueError('An isolated Lab token file is invalid')
    return token


def _candidate(directory, executable, runtime_pin=None):
    if not worker.valid_digest(executable):
        raise ValueError('Expected a pinned executable SHA-256')
    if runtime_pin is None:
        receipt = worker.object_json((directory / source.RECEIPT_FILE).read_bytes())
        if receipt.get('schema') != source.RECEIPT_SCHEMA:
            raise ValueError('Expected a sealed Factory source candidate')
    elif not worker.valid_digest(runtime_pin) or (directory / source.RECEIPT_FILE).exists():
        raise ValueError('Runtime enrollment requires a dedicated pinned parent configuration')
    config_path = directory / source.CONFIG_FILE
    metadata = worker.object_json(config_path.read_bytes())
    config = worker.load_config(config_path, {
        'config_sha256': runtime_pin or receipt['config_sha256'],
        'case_id': metadata.get('case_id'),
        'factory_id': metadata.get('factory_id'),
    })
    if runtime_pin is None and (config['head_tree'] != receipt['head_tree']
                                or config['bundle_sha256'] != receipt['bundle_sha256']
                                or Path(config['bundle']) != directory / source.BUNDLE_FILE):
        raise ValueError('Source candidate differs from its sealed receipt')
    if (not config.get('case_id') or not config.get('factory_id') or Path(config['root']) != directory / 'worker'
            or Path(config['cache']) != directory / 'cache'):
        raise ValueError('Candidate worker configuration differs from its isolated enrollment')
    build = (worker.pinned_build(config, Path(config['cache'])) if 'prebuilt_sha256' in config
             else worker.object_json((directory / 'build.json').read_bytes()))
    if build.get('executable_sha256') != executable:
        raise ValueError('Candidate executable differs from the expected build')
    worker.verify_inputs(config, worker.INPUTS)
    worker.verify_build(build, config, Path(config['cache']))
    return config


def _matrix_policy(path):
    with os.fdopen(_private_file(path, os.O_RDONLY), 'rb') as stream:
        manifest = worker.object_json(stream.read())
    directory = path.parent
    configs = manifest['worker_configs']
    if not isinstance(configs, dict) or not configs or len(configs) > 256:
        raise ValueError('Matrix enrollment needs a bounded worker configuration map')
    common = None
    for digest, name in configs.items():
        config_path = Path(name).resolve(strict=True)
        if not config_path.is_relative_to(directory):
            raise ValueError('Matrix worker configuration escaped private enrollment')
        with os.fdopen(_private_file(config_path, os.O_RDONLY), 'rb') as stream:
            metadata = worker.object_json(stream.read())
        config = worker.load_config(config_path, {
            'config_sha256': digest,
            'case_id': manifest['case_id'],
            'factory_id': manifest['factory_id'],
        })
        fields = ('root', 'gpu_uuid', 'gpu_index', 'lock_dir', 'cuda', 'case_id', 'factory_id')
        bindings = {key: config[key] for key in fields}
        if (not metadata.get('case_id') or not metadata.get('factory_id')
                or config['root'] != str(directory / 'worker')
                or not Path(config['cache']).is_relative_to(directory)
                or (common is not None and common != bindings)):
            raise ValueError('Matrix worker configurations differ in enrolled case, GPU or isolation')
        common = bindings
    return common, {'worker_configs': configs, 'target_id': TARGET}


def _manager_config(settings, work, mailbox_url, manager_url, paths):
    return {
        'factory_home': str(work / 'factory'), 'factory_token_file': paths['factory_token_file'],
        'rsi_token_file': paths['rsi_token_file'], 'allow_spillover': False, 'discord': {'enabled': False},
        'targets': [{
            'target_id': TARGET, 'team_id': TARGET, 'profile': PROFILE, 'enabled': True,
            'mailbox_url': mailbox_url, **paths,
        }],
        'engine_experiment': settings,
        # Pin both addresses so restarts cannot silently select a different gateway.
        'isolated_lab_url': manager_url,
    }


def _check(processes):
    for name, process in processes:
        if process.poll() is not None:
            raise RuntimeError(f'Isolated Lab {name} exited with status {process.returncode}. See its private log.')


def _health(port, token):
    connection = HTTPConnection(HOST, port, timeout=2)
    try:
        connection.request('GET', '/v1/health', headers={'Authorization': f'Bearer {token}'})
        response = connection.getresponse()
        return worker.object_json(response.read(65536)) if response.status == 200 else {}
    finally:
        connection.close()


def _wait_ready(processes, port, token, *, manager=False):
    deadline = time.monotonic() + 35
    while time.monotonic() < deadline:
        _check(processes)
        try:
            status = _health(port, token)
        except (OSError, HTTPException, ValueError):
            status = {}
        if status.get('role') == 'factory':
            if not manager or (status.get('enabled_targets') == [TARGET]
                               and status.get('targets_readiness', {}).get(TARGET, {}).get('reachable')):
                return
        time.sleep(0.25)
    raise RuntimeError('Isolated Lab did not report authenticated readiness')


def _launch(processes, root, env, name, args):
    with os.fdopen(_private_file(root / f'{name}.log', os.O_CREAT | os.O_WRONLY | os.O_APPEND), 'a') as log:
        process = subprocess.Popen(
            [sys.executable, '-B', '-m', *map(str, args)], env=env, stdin=subprocess.DEVNULL,
            stdout=log, stderr=log, start_new_session=True,
        )
    processes.append((name, process))


def _adapter_sessions(agent_pid):
    # A running Lab command has its own session. Once the Agent is stopped it
    # cannot start another command while we identify its current children.
    try:
        pids = (Path('/proc') / str(agent_pid) / 'task' / str(agent_pid) / 'children').read_text().split()
    except OSError:
        return []
    owned = []
    for pid in map(int, pids):
        try:
            identity = process_identity(pid)
            if identity and os.getpgid(pid) == pid:
                owned.append(identity)
        except ProcessLookupError:
            pass
    return owned


def _stop(processes):
    for name, process in reversed(processes):
        if process.poll() is not None:
            continue
        try:
            if name == 'agent':
                process.send_signal(signal.SIGSTOP)
                _, status = os.waitpid(process.pid, os.WUNTRACED)
                if not os.WIFSTOPPED(status):
                    process.returncode = os.waitstatus_to_exitcode(status)
                    continue
                for identity in _adapter_sessions(process.pid):
                    if process_matches(identity):
                        try:
                            os.killpg(identity['pid'], signal.SIGTERM)
                        except ProcessLookupError:
                            pass
                process.send_signal(signal.SIGTERM)
                process.send_signal(signal.SIGCONT)
            else:
                os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()


def _serve(config_path, config, settings, mailbox_port, manager_port):
    work = Path(config['root'])
    for path in (work, work / 'home', work / 'tmp', work / 'logs'):
        worker.private_directory(path)
    for port in (mailbox_port, manager_port):
        with socket.socket() as check:
            check.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            check.bind((HOST, port))
    paths, tokens = {}, {}
    for role in ('factory', 'rsi', 'lab'):
        path = work / f'{role}.token'
        tokens[role] = _token_file(path)
        paths[f'{role}_token_file'] = str(path)
    if len(set(tokens.values())) != len(tokens):
        raise ValueError('Isolated Lab service tokens must be distinct')
    mailbox_url = f'http://{HOST}:{mailbox_port}'
    manager_url = f'http://{HOST}:{manager_port}'
    manager_path = config_path.parent / 'manager.json'
    manager = _manager_config(settings, work, mailbox_url, manager_url, paths)
    if manager_path.exists():
        with os.fdopen(_private_file(manager_path, os.O_RDONLY), 'rb') as stream:
            if worker.object_json(stream.read()) != manager:
                raise ValueError('Isolated Manager restart must preserve the enrolled ports and candidate')
    else:
        worker.atomic_json(manager_path, manager)

    # Only explicit private state and native Lab settings are inherited by the daemons.
    env = {name: os.environ[name] for name in ('PATH', 'LANG', 'LC_ALL') if name in os.environ}
    env.update(HOME=str(work / 'home'), TMPDIR=str(work / 'tmp'), FACTORY_HOME=manager['factory_home'])
    agent_env = {
        **env, 'FACTORY_LAB_TOKEN_FILE': paths['lab_token_file'], 'FACTORY_LAB_PROFILE': PROFILE,
        'FACTORY_LAB_ENGINE_EXPERIMENT_CONFIG': str(config_path), 'FACTORY_LAB_EXECUTION_MODE': 'native_x86_64',
        'FACTORY_LAB_NATIVE_GPU_DEVICE': config['gpu_uuid'], 'FACTORY_GPU_LOCK_DIR': config['lock_dir'],
        'FACTORY_LAB_NATIVE_CUDA_LIBRARY_PATH': str(Path(config['cuda']) / 'lib64'),
    }
    processes = []
    try:
        _launch(processes, work / 'logs', env, 'mailbox', [
            'jiuwenswarm.factory.lab_http', '--mailbox', work / 'mailbox', '--host', HOST, '--port', mailbox_port,
            '--factory-token-file', paths['factory_token_file'], '--lab-token-file', paths['lab_token_file'],
            '--rsi-token-file', paths['rsi_token_file'],
        ])
        _wait_ready(processes, mailbox_port, tokens['factory'])
        _launch(processes, work / 'logs', env, 'manager', [
            'deploy.lab_agent.lab_loop_manager', '--config', manager_path, '--host', HOST, '--port', manager_port,
        ])
        _wait_ready(processes, manager_port, tokens['factory'], manager=True)
        adapter = shlex.join([sys.executable, '-B', '-m', 'deploy.lab_agent.spark_command_adapter',
                              '{package}', '{output}'])
        preflight = shlex.join([sys.executable, '-B', '-m', 'deploy.lab_agent.spark_command_adapter',
                                '--preflight', '{package}'])
        mailbox_log = work / 'logs/mailbox.log'
        log_offset = mailbox_log.stat().st_size
        _launch(processes, work / 'logs', agent_env, 'agent', [
            'jiuwenswarm.factory.lab_agent', '--mailbox', mailbox_url, '--state', work / 'agent', '--lab', TARGET,
            '--profile', PROFILE, '--cache', work / 'blobs', 'serve', '--interval', '1',
            '--adapter', 'command', '--command', adapter, '--preflight-command', preflight, '--verify-blobs',
        ])
        _wait_agent(processes, mailbox_log, log_offset)
        print(worker.compact_json({
            'lab_url': manager_url, 'factory_home': manager['factory_home'], 'manager_config': str(manager_path),
        }), flush=True)
        while True:
            _check(processes)
            ready, _, _ = select.select([sys.stdin.fileno()], [], [], 0.5)
            if ready and not os.read(sys.stdin.fileno(), 4096):
                break
    finally:
        _stop(processes)


def _wait_agent(processes, mailbox_log, offset):
    # This is the mail request used by the Agent's polling loop. The Manager
    # authenticates but does not poll this endpoint on the isolated mailbox.
    deadline = time.monotonic() + 15
    with mailbox_log.open('r') as stream:
        stream.seek(offset)
        while time.monotonic() < deadline:
            _check(processes)
            if any('"GET /v1/queue HTTP/' in line and '" 200 ' in line for line in stream):
                return
            time.sleep(0.25)
    raise RuntimeError('Isolated Lab Agent did not begin polling')


def _port(value):
    try:
        port = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError('Choose an unprivileged loopback port') from None
    if not 1024 <= port <= 65535 or port == 5175:
        raise argparse.ArgumentTypeError('Choose an unprivileged loopback port outside the benchmark endpoint')
    return port


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('candidate_directory', type=Path)
    parser.add_argument('executable_sha256', nargs='?')
    parser.add_argument('mailbox_port', type=_port)
    parser.add_argument('manager_port', type=_port)
    parser.add_argument('--runtime-config-sha256')
    parser.add_argument('--matrix-manifest', type=Path)
    args = parser.parse_args()
    if args.mailbox_port == args.manager_port:
        parser.error('Mailbox and Manager need distinct loopback ports')
    os.umask(0o077)
    directory = args.candidate_directory.resolve(strict=True)
    worker.private_directory(directory)
    signal.signal(signal.SIGTERM, _interrupt)
    try:
        with worker.lock(directory / '.source-services.lock'):
            if args.matrix_manifest:
                config_path = args.matrix_manifest.resolve(strict=True)
                if (args.executable_sha256 or args.runtime_config_sha256 or config_path.parent != directory):
                    parser.error('Matrix service expects a manifest in the private enrollment directory')
                config, settings = _matrix_policy(config_path)
            else:
                config = _candidate(directory, args.executable_sha256, args.runtime_config_sha256)
                config_path = directory / source.CONFIG_FILE
                settings = {'worker_config': str(config_path), 'target_id': TARGET,
                            'executable_sha256': args.executable_sha256}
            _serve(config_path, config, settings, args.mailbox_port, args.manager_port)
    except KeyboardInterrupt:
        return 0
    return 0


def _interrupt(*_):
    raise KeyboardInterrupt


if __name__ == '__main__':
    raise SystemExit(main())

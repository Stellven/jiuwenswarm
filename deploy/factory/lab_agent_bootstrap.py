"""Provision and run the existing Lab mailbox and command worker."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import stat
import subprocess
import sys
from tempfile import NamedTemporaryFile
from threading import Thread

from jiuwenswarm.factory import lab_http
from jiuwenswarm.factory.file_lock import exclusive_file_lock
from jiuwenswarm.factory.gui_wave_isolation import GPU_UUID

REPO_ROOT = Path(__file__).resolve().parents[2]
ROLES = ('factory', 'lab', 'rsi')
VALID_TARGET_PROFILES = ('bluezone-sm89', 'spark-gb10', 'cpu-only')
BLUEZONE_SETTINGS = (
    'FACTORY_LAB_NATIVE_GPU_DEVICE', 'FACTORY_LAB_NATIVE_CUDA_LIBRARY_PATH',
    'FACTORY_LAB_EXECUTION_MODE', 'FACTORY_LAB_STOCK_BINARY', 'FACTORY_LAB_NATIVE_BINARY',
)


def _validated_native_env(raw: object) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError('Invalid saved Bluezone native configuration: native_env must be a JSON object')
    validated: dict[str, str] = {}
    for key, value in raw.items():
        if key not in BLUEZONE_SETTINGS:
            raise ValueError(f'Unsupported saved Bluezone native setting: {key!r}')
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f'Invalid saved Bluezone native setting: {key!r}')
        validated[key] = value
    return validated


def _validate_bluezone_native_values(native_env: dict[str, str], devices: list[str]) -> None:
    selected = native_env.get('FACTORY_LAB_NATIVE_GPU_DEVICE')
    if selected is not None and selected not in devices:
        raise ValueError('Set FACTORY_LAB_NATIVE_GPU_DEVICE to one detected GPU UUID: ' + ', '.join(devices))
    mode = native_env.get('FACTORY_LAB_EXECUTION_MODE')
    if mode is not None and mode != 'native_x86_64':
        raise ValueError('Bluezone requires FACTORY_LAB_EXECUTION_MODE=native_x86_64')
    cuda_path = native_env.get('FACTORY_LAB_NATIVE_CUDA_LIBRARY_PATH')
    if cuda_path is not None and not Path(cuda_path).is_absolute():
        raise ValueError('FACTORY_LAB_NATIVE_CUDA_LIBRARY_PATH must pin an absolute CUDA library directory')


def _read_saved_bluezone_env(state: Path, target_profile: str) -> dict[str, str]:
    if target_profile != 'bluezone-sm89':
        return {}
    config_path = state / 'config.json'
    if not config_path.exists():
        return {}
    _regular_file(config_path)
    existing = json.loads(config_path.read_text(encoding='utf-8'))
    if not isinstance(existing, dict):
        raise ValueError('Invalid Lab config. Run --init --reset-native-env to regenerate it.')
    existing_profile = 'cpu-only' if existing.get('cpu_only') else (existing.get('target_profile') or 'bluezone-sm89')
    if existing_profile != target_profile:
        return {}
    return _validated_native_env(existing.get('native_env'))


@contextmanager
def _worker_settings(config):
    """Probe the same native settings the worker inherits, without reserving a busy GPU."""
    if config['cpu_only'] or config.get('target_profile', 'bluezone-sm89') != 'bluezone-sm89':
        yield
        return
    from deploy.lab_agent.spark_command_adapter import _native_bluezone_gpu

    saved = _validated_native_env(config.get('native_env'))
    devices = config['gpu_uuids']
    defaults = {'FACTORY_LAB_EXECUTION_MODE': 'native_x86_64'}
    if len(devices) == 1:
        defaults['FACTORY_LAB_NATIVE_GPU_DEVICE'] = devices[0]
    previous: dict[str, str | None] = {}
    try:
        for key in BLUEZONE_SETTINGS:
            value = saved.get(key) or defaults.get(key)
            if value and not os.environ.get(key):
                previous[key] = os.environ.get(key)
                os.environ[key] = value
        if os.environ.get('FACTORY_LAB_NATIVE_GPU_DEVICE') not in devices:
            raise ValueError('Set FACTORY_LAB_NATIVE_GPU_DEVICE to one detected GPU UUID: ' + ', '.join(devices))
        if os.environ['FACTORY_LAB_EXECUTION_MODE'] != 'native_x86_64':
            raise ValueError('Bluezone requires FACTORY_LAB_EXECUTION_MODE=native_x86_64')
        try:
            _native_bluezone_gpu()
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError(f'Check nvidia-smi and FACTORY_LAB_NATIVE_CUDA_LIBRARY_PATH (libcudart.so): {exc}') from exc
        yield
    finally:
        for key, prior in previous.items():
            if prior is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = prior


def _default_shared_gpu_lock_dir() -> Path:
    configured = os.environ.get('FACTORY_GPU_LOCK_DIR', '').strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return (Path.home() / '.local' / 'share' / 'lab-loop' / 'gpu-locks').resolve()


def _resolve_gpu_lock_dir(state: Path, config: dict) -> Path:
    raw = str(config.get('gpu_lock_dir') or '').strip()
    if raw:
        return Path(raw).expanduser().resolve()
    configured = os.environ.get('FACTORY_GPU_LOCK_DIR', '').strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return (state / 'gpu-locks').resolve()


def _validate_target_profile(profile: str, *, cpu_only: bool) -> str:
    value = (profile or '').strip()
    if cpu_only:
        if value and value != 'cpu-only':
            raise ValueError('Cannot combine --cpu-only with a GPU target profile')
        return 'cpu-only'
    if not value:
        return 'bluezone-sm89'
    if value not in VALID_TARGET_PROFILES or value == 'cpu-only':
        allowed = ', '.join(p for p in VALID_TARGET_PROFILES if p != 'cpu-only')
        raise ValueError(f'Unsupported target profile {value!r}; expected one of: {allowed}')
    return value


def detect_gpus() -> list[str]:
    try:
        result = subprocess.run(
            ['nvidia-smi', '--query-gpu=uuid', '--format=csv,noheader'],
            check=True, capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError('Cannot query NVIDIA GPUs. Install the NVIDIA driver and put nvidia-smi on PATH, '
                         'or use --cpu-only for a mailbox without GPU execution.') from exc
    uuids = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if not uuids:
        raise ValueError('nvidia-smi found no NVIDIA GPUs. Check the driver or use --cpu-only.')
    if any(not GPU_UUID.fullmatch(uuid) for uuid in uuids):
        raise ValueError('nvidia-smi returned an invalid GPU UUID.')
    return sorted(set(uuids))


def _write_private_file(path: Path, value: str) -> None:
    with NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as temporary:
        staged = Path(temporary.name)
        try:
            if hasattr(os, 'fchmod'):
                os.fchmod(temporary.fileno(), 0o600)
            temporary.write(value)
            temporary.close()
            staged.replace(path)
        finally:
            staged.unlink(missing_ok=True)


def _regular_file(path: Path) -> int:
    mode = path.lstat().st_mode
    if not stat.S_ISREG(mode):
        raise ValueError(f'{path} must be a regular file')
    return stat.S_IMODE(mode)


def _read_tokens(state: Path) -> dict[str, str]:
    tokens = {}
    for role in ROLES:
        path = state / 'tokens' / f'{role}.token'
        if _regular_file(path) != 0o600:
            raise ValueError(f'{path} must have mode 0600')
        token = lab_http.read_token(path=path)
        if not token or not re.fullmatch(r'[!-~]+', token):
            raise ValueError(f'{path} must contain a nonempty bearer token')
        tokens[role] = token
    if len(set(tokens.values())) != len(tokens):
        raise ValueError('Lab mailbox role tokens must differ')
    return tokens


def provision(state: Path, config: dict, *, reset_native_env: bool = False) -> None:
    state.mkdir(parents=True, mode=0o700, exist_ok=True)
    lock_dir = _resolve_gpu_lock_dir(state, config)
    with exclusive_file_lock(state / '.provision.lock'):
        final_config = dict(config)
        if not final_config.get('cpu_only') and final_config.get('target_profile', 'bluezone-sm89') == 'bluezone-sm89':
            previous = {} if reset_native_env else _read_saved_bluezone_env(state, 'bluezone-sm89')
            replacements = _validated_native_env(final_config.get('native_env'))
            merged = {**previous, **replacements}
            _validate_bluezone_native_values(merged, final_config['gpu_uuids'])
            final_config['native_env'] = merged
        for directory in ('tokens', 'mailbox'):
            (state / directory).mkdir(mode=0o700, exist_ok=True)
        lock_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        (state / 'tokens').chmod(0o700)
        for uuid in final_config['gpu_uuids']:
            path = lock_dir / f'{uuid}.lock'
            try:
                path.touch(mode=0o600, exist_ok=False)
            except FileExistsError:
                _regular_file(path)  # Preserve the inode used by active workers.
        for role in ROLES:
            path = state / 'tokens' / f'{role}.token'
            try:
                _regular_file(path)
            except FileNotFoundError:
                _write_private_file(path, secrets.token_urlsafe(32) + '\n')
            else:
                path.chmod(0o600)
        _read_tokens(state)
        _write_private_file(state / 'config.json', json.dumps(final_config, indent=2) + '\n')


def check(state: Path, config: dict) -> dict[str, str]:
    if not isinstance(config, dict) or not isinstance(config.get('cpu_only'), bool):
        raise ValueError('Invalid Lab config. Run the installer again to regenerate it.')
    _validate_address(config.get('host'), config.get('port'))
    _validate_address(config.get('connect_host'), config['port'])
    profile = _validate_target_profile(str(config.get('target_profile') or ''), cpu_only=config['cpu_only'])
    if profile == 'bluezone-sm89':
        _validated_native_env(config.get('native_env'))
    detected = [] if config['cpu_only'] else detect_gpus()
    if config.get('gpu_uuids') != detected:
        raise ValueError('The NVIDIA GPU inventory changed. Re-run --init to provision the current UUIDs.')
    lock_dir = _resolve_gpu_lock_dir(state, config)
    if not stat.S_ISDIR(lock_dir.lstat().st_mode):
        raise ValueError('The GPU lock directory must be a real directory')
    for uuid in detected:
        path = lock_dir / f'{uuid}.lock'
        _regular_file(path)
        with path.open('rb'):
            pass
    if not os.access(state / 'mailbox', os.W_OK | os.X_OK):
        raise ValueError(f'Lab mailbox is not writable at {state / "mailbox"}')
    return _read_tokens(state)


def connect_command(config: dict) -> str:
    if not isinstance(config, dict):
        raise ValueError('Invalid Lab config. Run --init to regenerate it.')
    host, port = config.get('connect_host'), config.get('port')
    _validate_address(host, port)
    return f'factory-cockpit --lab-url http://{host}:{port}'


def _validate_address(host: str, port: int) -> None:
    if not isinstance(host, str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9.-]*', host):
        raise ValueError('Use an IPv4 address or hostname for the Lab host')
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError('Lab port must be between 1 and 65535')


def run_agent(state: Path, config: dict, tokens: dict[str, str]) -> int:
    host, port = config['host'], config['port']
    worker_host = '127.0.0.1' if host == '0.0.0.0' else host
    lock_dir = _resolve_gpu_lock_dir(state, config)
    env = {**os.environ,
           'PYTHONPATH': '.',
           'FACTORY_GPU_LOCK_DIR': str(lock_dir),
           'FACTORY_LAB_TOKEN_FILE': str(state / 'tokens' / 'lab.token'),
           'FACTORY_LAB_BLOB_CACHE': str(state / 'mailbox' / 'blobs')}
    profile = _validate_target_profile(str(config.get('target_profile') or ''), cpu_only=config['cpu_only'])
    worker = [sys.executable, '-u', '-m', 'jiuwenswarm.factory.lab_agent',
              '--mailbox', f'http://{worker_host}:{port}', '--lab', profile,
              '--profile', profile, '--state', str(state / 'agent'), '--cache', str(state / 'agent-cache'),
              'serve', '--interval', '3']
    if not config['cpu_only']:
        adapter = [sys.executable, '-m', 'deploy.lab_agent.spark_benchmark_router']
        worker += ['--adapter', 'command',
                   '--command', shlex.join([*adapter, '{package}', '{output}', '{payloads}']),
                   '--recover-command', shlex.join([*adapter, '--recover', '{request_id}']),
                   '--preflight-command', shlex.join([*adapter, '--preflight', '{package}'])]

    with lab_http.serve(state / 'mailbox', host, port, factory_token=tokens['factory'],
                        lab_token=tokens['lab'], rsi_token=tokens['rsi'], log=None) as server:
        http = Thread(target=server.serve_forever, daemon=True)
        http.start()
        try:
            with subprocess.Popen(worker, cwd=REPO_ROOT, env=env) as process:
                print(f'Lab mailbox and {profile} agent listening on http://{host}:{port}', flush=True)
                try:
                    return process.wait()
                except KeyboardInterrupt:
                    try:
                        process.wait(timeout=5)  # The foreground worker also receives Ctrl+C.
                    except subprocess.TimeoutExpired:
                        process.terminate()
                        try:
                            process.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            process.kill()
                    return 0
        finally:
            server.shutdown()
            http.join()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state-dir', type=Path, default=Path('~/.local/state/factory-lab-agent'))
    parser.add_argument('--host', help='Mailbox bind address for --init (default: 127.0.0.1).')
    parser.add_argument('--port', type=int, help='Mailbox port for --init (default: 8790).')
    parser.add_argument('--connect-host', help='Address to advertise for --init when it differs from --host.')
    parser.add_argument('--target-profile', help='Target Lab profile for --init (e.g. bluezone-sm89 or spark-gb10).')
    parser.add_argument('--gpu-lock-dir', type=Path, help='Shared GPU lock directory for --init (defaults to FACTORY_GPU_LOCK_DIR or ~/.local/share/lab-loop/gpu-locks).')
    parser.add_argument('--cpu-only', action='store_true', help='Initialize without GPU execution.')
    parser.add_argument('--reset-native-env', action='store_true',
                        help='Clear previously saved Bluezone native settings during --init.')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--init', action='store_true', help='Provision the state directory without starting.')
    mode.add_argument('--check', action='store_true', help='Check installed state and GPU inventory without starting.')
    mode.add_argument('--print-connect-cmd', action='store_true', help='Print the laptop launcher command.')
    parser.add_argument('--show-token', action='store_true', help='Also print the Factory bearer token with the connect command.')
    args = parser.parse_args(argv)
    if os.name == 'nt':
        parser.error('lab_agent_bootstrap requires a POSIX/Linux target GPU host.')
    if not args.init and (
        args.host is not None or args.port is not None or args.connect_host is not None
        or args.cpu_only or args.target_profile is not None or args.gpu_lock_dir is not None
        or args.reset_native_env
    ):
        parser.error('--host, --port, --connect-host, --target-profile, --gpu-lock-dir, --cpu-only and --reset-native-env are install settings. Use --init.')
    if args.show_token and not args.print_connect_cmd:
        parser.error('--show-token requires --print-connect-cmd')
    state = args.state_dir.expanduser().resolve()
    try:
        if args.init:
            host = args.host if args.host is not None else '127.0.0.1'
            port = args.port if args.port is not None else 8790
            connect_host = args.connect_host if args.connect_host is not None else host
            _validate_address(host, port)
            _validate_address(connect_host, port)
            if connect_host == '0.0.0.0':
                raise ValueError('Supply a laptop-reachable address with --connect-host')
            target_profile = _validate_target_profile(args.target_profile or '', cpu_only=args.cpu_only)
            gpu_lock_dir = (
                args.gpu_lock_dir.expanduser().resolve()
                if args.gpu_lock_dir is not None
                else _default_shared_gpu_lock_dir()
            )
            gpus = [] if args.cpu_only else detect_gpus()
            config = dict(
                host=host,
                port=port,
                connect_host=connect_host,
                cpu_only=args.cpu_only,
                target_profile=target_profile,
                gpu_lock_dir=str(gpu_lock_dir),
                gpu_uuids=gpus,
            )
            if target_profile == 'bluezone-sm89':
                replacements = {
                    key: value
                    for key in BLUEZONE_SETTINGS
                    if (value := os.environ.get(key, '').strip())
                }
                _validate_bluezone_native_values(replacements, gpus)
                config['native_env'] = replacements
            provision(state, config, reset_native_env=args.reset_native_env)
            print(f'Lab Agent initialized at {state}')
            start = shlex.join([sys.executable, '-m', 'deploy.factory.lab_agent_bootstrap', '--state-dir', str(state)])
            print(f'\nStart the Lab Agent\ncd -- {shlex.quote(str(REPO_ROOT))} && {start}')
            print(f'\nConnect from your laptop\n{connect_command(config)}')
            return 0

        path = state / 'config.json'
        if not path.is_file():
            raise ValueError(f'Lab config is missing at {path}. Run the installer or --init first.')
        config = json.loads(path.read_text(encoding='utf-8'))
        if args.print_connect_cmd:
            print(connect_command(config))
            if args.show_token:
                print(_read_tokens(state)['factory'])
            return 0
        tokens = check(state, config)
        with _worker_settings(config):
            if args.check:
                device_summary = 'CPU-only' if config['cpu_only'] else f'{len(config["gpu_uuids"])} NVIDIA GPU(s)'
                print(f'Lab preflight passed at {state} ({device_summary})')
                return 0
            try:
                with exclusive_file_lock(state / '.agent.lock', blocking=False):
                    return run_agent(state, config, tokens)
            except BlockingIOError:
                parser.error(f'A Lab Agent is already running at {state}')
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    raise SystemExit(main())

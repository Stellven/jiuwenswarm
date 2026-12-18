"""Installation state and desktop write authorization."""
import asyncio
import json
import os
import stat
import subprocess
from unittest.mock import Mock

import httpx
import pytest

from deploy.factory import cockpit_desktop, lab_agent_bootstrap


GPU_UUID = 'GPU-12345678-1234-5678-9abc-123456789abc'
POSIX_ONLY = pytest.mark.skipif(os.name == 'nt', reason='POSIX-only Lab Agent bootstrap')


@POSIX_ONLY
def test_init_gpu_state_and_check(tmp_path, monkeypatch, capsys):
    shared_locks = tmp_path / 'shared-gpu-locks'
    monkeypatch.setenv('FACTORY_GPU_LOCK_DIR', str(shared_locks))
    detect = Mock(return_value=subprocess.CompletedProcess([], 0, stdout=f'{GPU_UUID}\n'))
    monkeypatch.setattr(lab_agent_bootstrap.subprocess, 'run', detect)
    main = lab_agent_bootstrap.main
    args = [
        '--state-dir', str(tmp_path / 'state'),
        '--host', '0.0.0.0', '--connect-host', 'lab.example', '--port', '8791',
        '--target-profile', 'spark-gb10',
    ]

    assert main(['--init', *args]) == 0
    detect.assert_called_once_with(
        ['nvidia-smi', '--query-gpu=uuid', '--format=csv,noheader'],
        check=True, capture_output=True, text=True, timeout=10,
    )
    lock = shared_locks / f'{GPU_UUID}.lock'
    assert lock.is_file()
    state = tmp_path / 'state'
    config = json.loads((state / 'config.json').read_text())
    assert config == {
        'host': '0.0.0.0', 'connect_host': 'lab.example', 'port': 8791,
        'cpu_only': False, 'target_profile': 'spark-gb10',
        'gpu_lock_dir': str(shared_locks.resolve()), 'gpu_uuids': [GPU_UUID],
    }
    tokens = {}
    for role in ('factory', 'lab', 'rsi'):
        path = state / 'tokens' / f'{role}.token'
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        tokens[path] = path.read_text().strip()
        assert len(tokens[path]) >= 32
    assert len(set(tokens.values())) == 3
    init_output = capsys.readouterr().out
    assert all(token not in init_output for token in tokens.values())

    inode = lock.stat().st_ino
    assert main(['--init', *args]) == 0
    assert lock.stat().st_ino == inode
    assert all(path.read_text().strip() == token for path, token in tokens.items())
    state_args = ['--state-dir', str(state)]
    assert main(['--check', *state_args]) == 0
    assert 'Lab preflight passed' in capsys.readouterr().out
    assert main(['--print-connect-cmd', *state_args]) == 0
    assert capsys.readouterr().out == 'factory-cockpit --lab-url http://lab.example:8791\n'
    assert main(['--print-connect-cmd', '--show-token', *state_args]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == tokens[state / 'tokens' / 'factory.token']


@POSIX_ONLY
def test_bluezone_preflight_and_worker_use_installed_settings(tmp_path, monkeypatch, capsys):
    from deploy.lab_agent import spark_command_adapter

    state = tmp_path / 'state'
    devices = [GPU_UUID, GPU_UUID[:-1] + 'd']
    monkeypatch.setattr(lab_agent_bootstrap, 'detect_gpus', lambda: devices)
    native = {
        'FACTORY_LAB_NATIVE_GPU_DEVICE': devices[1],
        'FACTORY_LAB_NATIVE_CUDA_LIBRARY_PATH': str(tmp_path / 'cuda'),
        'FACTORY_LAB_STOCK_BINARY': str(tmp_path / 'stock'),
        'FACTORY_LAB_NATIVE_BINARY': str(tmp_path / 'variant'),
    }
    args = ['--state-dir', str(state)]
    lock_dir = state / 'gpu-locks'
    main = lab_agent_bootstrap.main
    for key, value in native.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv('FACTORY_LAB_TOKEN', 'secret-token-must-not-persist')
    monkeypatch.setenv('UNRELATED_ENV_VAR', 'must-not-persist')
    monkeypatch.delenv('FACTORY_LAB_EXECUTION_MODE', raising=False)
    assert main([*args, '--init', '--gpu-lock-dir', str(lock_dir)]) == 0
    for key in (*native, 'FACTORY_LAB_TOKEN', 'UNRELATED_ENV_VAR'):
        monkeypatch.delenv(key, raising=False)

    saved_config = json.loads((state / 'config.json').read_text(encoding='utf-8'))
    assert saved_config['native_env'] == native

    expected = dict(native)

    def check_settings(*_args):
        assert {key: os.environ.get(key) for key in expected} == expected
        assert os.environ['FACTORY_LAB_EXECUTION_MODE'] == 'native_x86_64'
        return 0

    probe = Mock(side_effect=check_settings)
    monkeypatch.setattr(spark_command_adapter, '_native_bluezone_gpu', probe)
    monkeypatch.setattr(lab_agent_bootstrap, 'run_agent', check_settings)
    assert main([*args, '--check']) == 0
    probe.assert_called_once()
    assert main(args) == 0
    assert 'FACTORY_LAB_NATIVE_GPU_DEVICE' not in os.environ

    # Repeated --init from a clean shell preserves saved native settings, tokens, and lock inodes.
    tokens_before = {
        role: (state / 'tokens' / f'{role}.token').read_text(encoding='utf-8')
        for role in lab_agent_bootstrap.ROLES
    }
    inodes_before = {uuid: (lock_dir / f'{uuid}.lock').stat().st_ino for uuid in devices}
    assert main([*args, '--init', '--gpu-lock-dir', str(lock_dir)]) == 0
    assert json.loads((state / 'config.json').read_text(encoding='utf-8'))['native_env'] == native
    assert {
        role: (state / 'tokens' / f'{role}.token').read_text(encoding='utf-8')
        for role in lab_agent_bootstrap.ROLES
    } == tokens_before
    assert {uuid: (lock_dir / f'{uuid}.lock').stat().st_ino for uuid in devices} == inodes_before
    assert main([*args, '--check']) == 0

    # Replacing one setting updates only that key; replacing GPU UUID updates to the new valid UUID.
    new_variant = str(tmp_path / 'variant-v2')
    monkeypatch.setenv('FACTORY_LAB_NATIVE_BINARY', new_variant)
    assert main([*args, '--init', '--gpu-lock-dir', str(lock_dir)]) == 0
    monkeypatch.delenv('FACTORY_LAB_NATIVE_BINARY')
    expected['FACTORY_LAB_NATIVE_BINARY'] = new_variant
    assert json.loads((state / 'config.json').read_text(encoding='utf-8'))['native_env'] == expected
    assert main([*args, '--check']) == 0

    monkeypatch.setenv('FACTORY_LAB_NATIVE_GPU_DEVICE', devices[0])
    assert main([*args, '--init', '--gpu-lock-dir', str(lock_dir)]) == 0
    monkeypatch.delenv('FACTORY_LAB_NATIVE_GPU_DEVICE')
    expected['FACTORY_LAB_NATIVE_GPU_DEVICE'] = devices[0]
    assert json.loads((state / 'config.json').read_text(encoding='utf-8'))['native_env'] == expected
    assert main([*args, '--check']) == 0

    # Failed replacement leaves the existing valid config untouched.
    before_failed = (state / 'config.json').read_text(encoding='utf-8')
    monkeypatch.setenv('FACTORY_LAB_NATIVE_GPU_DEVICE', GPU_UUID[:-1] + 'f')
    with pytest.raises(SystemExit) as exc:
        main([*args, '--init', '--gpu-lock-dir', str(lock_dir)])
    assert exc.value.code == 2
    assert 'FACTORY_LAB_NATIVE_GPU_DEVICE' in capsys.readouterr().err
    monkeypatch.delenv('FACTORY_LAB_NATIVE_GPU_DEVICE')
    assert (state / 'config.json').read_text(encoding='utf-8') == before_failed

    # Explicit reset clears saved native settings.
    assert main([*args, '--init', '--reset-native-env', '--gpu-lock-dir', str(lock_dir)]) == 0
    assert json.loads((state / 'config.json').read_text(encoding='utf-8'))['native_env'] == {}
    with pytest.raises(SystemExit) as exc:
        main([*args, '--check'])
    assert exc.value.code == 2
    assert 'FACTORY_LAB_NATIVE_GPU_DEVICE' in capsys.readouterr().err


@POSIX_ONLY
def test_fresh_multi_gpu_bluezone_without_device_selection_fails_check(tmp_path, monkeypatch, capsys):
    state = tmp_path / 'fresh-state'
    devices = [GPU_UUID, GPU_UUID[:-1] + 'd']
    monkeypatch.setattr(lab_agent_bootstrap, 'detect_gpus', lambda: devices)
    for key in lab_agent_bootstrap.BLUEZONE_SETTINGS:
        monkeypatch.delenv(key, raising=False)
    args = ['--state-dir', str(state)]
    assert lab_agent_bootstrap.main([*args, '--init', '--gpu-lock-dir', str(state / 'gpu-locks')]) == 0
    with pytest.raises(SystemExit) as exc:
        lab_agent_bootstrap.main([*args, '--check'])
    assert exc.value.code == 2
    assert 'FACTORY_LAB_NATIVE_GPU_DEVICE' in capsys.readouterr().err


@POSIX_ONLY
def test_bluezone_detects_missing_gpu_invalid_cuda_and_malformed_saved_native_env(tmp_path, monkeypatch, capsys):
    state = tmp_path / 'state'
    devices = [GPU_UUID, GPU_UUID[:-1] + 'd']
    current_devices = list(devices)
    monkeypatch.setattr(lab_agent_bootstrap, 'detect_gpus', lambda: list(current_devices))
    for key in lab_agent_bootstrap.BLUEZONE_SETTINGS:
        monkeypatch.delenv(key, raising=False)
    args = ['--state-dir', str(state)]
    lock_dir = state / 'gpu-locks'
    main = lab_agent_bootstrap.main

    # Invalid CUDA runtime directory fails --check with an actionable error.
    monkeypatch.setenv('FACTORY_LAB_NATIVE_GPU_DEVICE', devices[1])
    monkeypatch.setenv('FACTORY_LAB_NATIVE_CUDA_LIBRARY_PATH', str(tmp_path / 'missing-cuda'))
    assert main([*args, '--init', '--gpu-lock-dir', str(lock_dir)]) == 0
    monkeypatch.delenv('FACTORY_LAB_NATIVE_GPU_DEVICE')
    monkeypatch.delenv('FACTORY_LAB_NATIVE_CUDA_LIBRARY_PATH')
    with pytest.raises(SystemExit) as exc:
        main([*args, '--check'])
    assert exc.value.code == 2
    assert 'FACTORY_LAB_NATIVE_CUDA_LIBRARY_PATH' in capsys.readouterr().err

    # Previously selected GPU disappears from host inventory.
    replacement_gpu = GPU_UUID[:-1] + 'e'
    current_devices[:] = [devices[0], replacement_gpu]
    with pytest.raises(SystemExit) as exc:
        main([*args, '--check'])
    assert exc.value.code == 2
    assert 'GPU inventory changed' in capsys.readouterr().err

    before_stale = (state / 'config.json').read_text(encoding='utf-8')
    with pytest.raises(SystemExit) as exc:
        main([*args, '--init', '--gpu-lock-dir', str(lock_dir)])
    assert exc.value.code == 2
    assert 'FACTORY_LAB_NATIVE_GPU_DEVICE' in capsys.readouterr().err
    assert (state / 'config.json').read_text(encoding='utf-8') == before_stale

    monkeypatch.setenv('FACTORY_LAB_NATIVE_GPU_DEVICE', replacement_gpu)
    assert main([*args, '--init', '--gpu-lock-dir', str(lock_dir)]) == 0
    monkeypatch.delenv('FACTORY_LAB_NATIVE_GPU_DEVICE')
    assert json.loads((state / 'config.json').read_text(encoding='utf-8'))['native_env'] == {
        'FACTORY_LAB_NATIVE_GPU_DEVICE': replacement_gpu,
        'FACTORY_LAB_NATIVE_CUDA_LIBRARY_PATH': str(tmp_path / 'missing-cuda'),
    }

    # Malformed saved native_env produces a controlled configuration error and can be reset explicitly.
    for malformed in ('not-a-dict', {'UNSUPPORTED': 'value'}, {'FACTORY_LAB_NATIVE_GPU_DEVICE': 123}):
        raw = json.loads((state / 'config.json').read_text(encoding='utf-8'))
        raw['native_env'] = malformed
        (state / 'config.json').write_text(json.dumps(raw), encoding='utf-8')
        for cmd in ([*args, '--check'], [*args, '--init', '--gpu-lock-dir', str(lock_dir)]):
            with pytest.raises(SystemExit) as exc:
                main(cmd)
            assert exc.value.code == 2
            assert 'native' in capsys.readouterr().err.lower()

    assert main([*args, '--init', '--reset-native-env', '--gpu-lock-dir', str(lock_dir)]) == 0
    assert json.loads((state / 'config.json').read_text(encoding='utf-8'))['native_env'] == {}


@POSIX_ONLY
@pytest.mark.parametrize('switch_flags', [['--target-profile', 'spark-gb10'], ['--cpu-only']])
def test_bluezone_native_settings_do_not_carry_into_spark_or_cpu_only(tmp_path, monkeypatch, switch_flags):
    state = tmp_path / 'state'
    devices = [GPU_UUID]
    monkeypatch.setattr(lab_agent_bootstrap, 'detect_gpus', lambda: devices)
    for key in lab_agent_bootstrap.BLUEZONE_SETTINGS:
        monkeypatch.delenv(key, raising=False)
    args = ['--state-dir', str(state)]
    lock_dir = state / 'gpu-locks'
    main = lab_agent_bootstrap.main

    monkeypatch.setenv('FACTORY_LAB_NATIVE_GPU_DEVICE', devices[0])
    monkeypatch.setenv('FACTORY_LAB_NATIVE_CUDA_LIBRARY_PATH', str(tmp_path / 'cuda'))
    assert main([*args, '--init', '--gpu-lock-dir', str(lock_dir)]) == 0
    monkeypatch.delenv('FACTORY_LAB_NATIVE_GPU_DEVICE')
    monkeypatch.delenv('FACTORY_LAB_NATIVE_CUDA_LIBRARY_PATH')

    assert main([*args, '--init', *switch_flags, '--gpu-lock-dir', str(lock_dir)]) == 0
    config = json.loads((state / 'config.json').read_text(encoding='utf-8'))
    assert 'native_env' not in config
    assert main([*args, '--check']) == 0
    assert 'FACTORY_LAB_NATIVE_GPU_DEVICE' not in os.environ
    assert 'FACTORY_LAB_NATIVE_CUDA_LIBRARY_PATH' not in os.environ


@POSIX_ONLY
def test_invalid_gpu_uuid_is_rejected_before_provisioning(tmp_path, monkeypatch, capsys):
    shared_locks = tmp_path / 'shared-gpu-locks'
    monkeypatch.setenv('FACTORY_GPU_LOCK_DIR', str(shared_locks))
    monkeypatch.setattr(lab_agent_bootstrap.subprocess, 'run',
                        Mock(return_value=subprocess.CompletedProcess([], 0, stdout='GPU-../../not-a-uuid\n')))
    with pytest.raises(SystemExit) as exc:
        lab_agent_bootstrap.main(['--state-dir', str(tmp_path / 'state'), '--init'])
    assert exc.value.code == 2
    assert 'invalid GPU UUID' in capsys.readouterr().err
    assert not (tmp_path / 'state' / 'config.json').exists()
    assert not shared_locks.exists()


@POSIX_ONLY
def test_missing_nvidia_smi_requires_explicit_cpu_only(tmp_path, monkeypatch, capsys):
    shared_locks = tmp_path / 'shared-gpu-locks'
    monkeypatch.setenv('FACTORY_GPU_LOCK_DIR', str(shared_locks))
    detect = Mock(side_effect=FileNotFoundError('nvidia-smi'))
    monkeypatch.setattr(lab_agent_bootstrap.subprocess, 'run', detect)
    main = lab_agent_bootstrap.main
    state = tmp_path / 'state'
    args = ['--state-dir', str(state)]

    with pytest.raises(SystemExit) as exc:
        main(['--init', *args])
    assert exc.value.code == 2
    message = capsys.readouterr().err
    assert 'nvidia-smi' in message and '--cpu-only' in message
    assert not (state / 'config.json').exists()
    assert not shared_locks.exists()
    assert main(['--init', '--cpu-only', *args]) == 0
    assert not list(shared_locks.iterdir())
    assert main(['--check', *args]) == 0
    assert 'CPU-only' in capsys.readouterr().out
    assert detect.call_count == 1


@pytest.mark.parametrize('allow_writes', [False, True])
def test_desktop_write_requires_valid_launch_cookie(tmp_path, monkeypatch, allow_writes):
    monkeypatch.setenv('JIUWENSWARM_HOME', str(tmp_path / 'home'))
    monkeypatch.setenv('COCKPIT_OPERATOR_TOKEN_FILE', str(tmp_path / 'unused.token'))
    from jiuwenswarm.gateway.channel_manager.web.factory_cockpit_http import (
        FactoryCockpitService,
        FRESH_BLUEZONE_ROUTE,
    )

    start = Mock(return_value={'accepted': True})

    async def call_inline(fn, *args):
        return fn(*args)

    monkeypatch.setattr(asyncio, 'to_thread', call_inline)
    monkeypatch.setattr(FactoryCockpitService, 'start_fresh_bluezone', start)
    (tmp_path / 'index.html').write_text('<html><head></head></html>', encoding='utf-8')
    app = cockpit_desktop.create_desktop_app(
        dist_dir=tmp_path, lab_url='https://lab.test' if not allow_writes else None,
        allow_writes=allow_writes,
    )
    origin = 'http://127.0.0.1:5175'

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=origin) as client:
            assert (await client.post(FRESH_BLUEZONE_ROUTE)).status_code == 401
            token = app.state.desktop_launch_token
            response = await client.get('/', params={'launch_token': token})
            assert response.status_code == 303
            cookie_name = next(iter(client.cookies.keys()))
            client.cookies.clear()
            client.cookies.set(cookie_name, 'forged')
            assert (await client.post(FRESH_BLUEZONE_ROUTE, params={'launch_token': token})).status_code == 401
            client.cookies.clear()
            await client.get('/', params={'launch_token': token})
            assert (await client.post(FRESH_BLUEZONE_ROUTE, headers={
                'Origin': 'http://127.0.0.1:5176', 'Sec-Fetch-Site': 'same-site',
            })).status_code == 403
            assert not start.called
            response = await client.post(FRESH_BLUEZONE_ROUTE, json={'prompt': 'First wave'}, headers={'Origin': origin})
            if allow_writes:
                assert response.status_code == 200
                assert response.json() == {'accepted': True}
                start.assert_called_once_with({'prompt': 'First wave'})
            else:
                assert response.status_code == 403
                start.assert_not_called()

    asyncio.run(check())

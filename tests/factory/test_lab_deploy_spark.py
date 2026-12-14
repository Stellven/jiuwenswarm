"""Exercise Spark provisioning with an isolated home and no service mutation."""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import time

import pytest


grp = pytest.importorskip('grp')
SCRIPT = Path(__file__).resolve().parents[2] / 'deploy/lab_agent/deploy-spark-node.sh'
pytestmark = pytest.mark.skipif(not shutil.which('bash'), reason='Spark provisioning requires bash')


@pytest.fixture
def provision(tmp_path):
    scratch_home = tmp_path / "test home '%h$"
    scratch_home.mkdir()
    checkout = tmp_path / 'Spark: "checkout" %s $name'
    adapter = checkout / 'deploy/lab_agent/spark_command_adapter.py'
    adapter.parent.mkdir(parents=True)
    adapter.touch()
    fake_bin = tmp_path / 'bin'
    fake_bin.mkdir()
    (fake_bin / 'sitecustomize.py').write_text(
        '''import http.client
import os
from pathlib import Path
import socket
import time

Path.home = classmethod(lambda cls: cls(os.environ['LAB_PROVISION_TEST_HOME']))
replace = Path.replace

def pause_after_mailbox_replace(self, target):
    result = replace(self, target)
    marker = os.environ.get('LAB_PROVISION_TEST_PAUSE')
    if marker and Path(target).name == 'lab-loop-mailbox.service':
        Path(marker).touch()
        time.sleep(1)
    return result

Path.replace = pause_after_mailbox_replace

class FakeMailboxConnection:
    def __init__(self, host, port, timeout):
        self.address = f"{host}:{port}"

    def request(self, method, path, headers):
        assert method == "GET" and path == "/v1/health"
        assert headers["Authorization"].startswith("Bearer ")
        with Path(os.environ["LAB_PROVISION_TEST_CONTROL"]).open("a") as log:
            log.write(f"mailbox health {self.address}\\n")

    def getresponse(self):
        return self

    status = 200

    def read(self, size):
        return b'{"format":"factory.lab-mailbox/1","role":"factory"}'

    def close(self):
        pass

http.client.HTTPConnection = FakeMailboxConnection
if os.environ.get("LAB_PROVISION_TEST_MOCK_BIND"):
    socket.socket.bind = lambda self, address: None
if os.environ.get("LAB_PROVISION_TEST_NO_LISTENER") or os.environ.get("LAB_PROVISION_TEST_FOREIGN_LISTENER"):
    monotonic = time.monotonic
    time.monotonic = lambda: monotonic() * 100
'''
    )
    systemctl = fake_bin / 'systemctl'
    systemctl.write_text(f'#!{sys.executable}\n' + '''import json
import os
from pathlib import Path
import shlex
import socket
import sys

state = Path(os.environ["LAB_PROVISION_TEST_SERVICE_STATE"])
home = Path.home()
if Path(sys.argv[0]).name == "ss":
    port = int(sys.argv[-1].rsplit(":", 1)[1])
    for marker in state.glob("active-lab-loop-mailbox*.service"):
        listener = json.loads(marker.read_text())
        if listener["port"] == port and not os.environ.get("LAB_PROVISION_TEST_NO_LISTENER"):
            pid = listener["pid"]
            if os.environ.get("LAB_PROVISION_TEST_FOREIGN_LISTENER"):
                pid += 1
            print(f'LISTEN 0 128 {listener["address"]}:{port} 0.0.0.0:* users:(("python",pid={pid},fd=5))')
    sys.exit(0)

with Path(os.environ["LAB_PROVISION_TEST_CONTROL"]).open("a") as log:
    log.write(" ".join(sys.argv[1:]) + "\\n")
verb, *args = sys.argv[2:]
unit = args[-1] if args else ""
active = state / ("active-" + unit)
if verb == "is-enabled":
    sys.exit(0 if (state / ("enabled-" + unit)).exists() else 1)
if verb == "show":
    if "--property=MainPID" in args:
        print(json.loads(active.read_text())["pid"] if active.is_file() else 0)
    else:
        status = os.environ.get("LAB_PROVISION_TEST_ACTIVE_STATE", "active" if active.is_file() else "inactive")
        print(f"ActiveState={status}")
        print(f'Job={os.environ.get("LAB_PROVISION_TEST_PENDING_JOB", "")}')
if verb == "start":
    if os.environ.get("LAB_PROVISION_TEST_FAIL_START") == unit:
        sys.exit(1)
    listener = {"pid": os.getpid()}
    if "mailbox" in unit:
        unit_path = home / ".config/systemd/user" / unit
        line = next(line for line in unit_path.read_text().splitlines() if line.startswith("ExecStart="))
        command = shlex.split(line)
        listener["address"] = socket.gethostbyname(command[command.index("--host") + 1])
        listener["port"] = int(command[command.index("--port") + 1])
    active.write_text(json.dumps(listener))
if verb == "stop":
    active.unlink(missing_ok=True)
if verb in {"enable", "disable"}:
    for item in args:
        marker = state / ("enabled-" + item)
        if verb == "enable":
            marker.touch()
            if os.environ.get("LAB_PROVISION_TEST_FAIL_ENABLE"):
                sys.exit(1)
        else:
            marker.unlink(missing_ok=True)
''')
    systemctl.chmod(0o700)
    (fake_bin / 'ss').symlink_to(systemctl)
    log = tmp_path / 'systemctl.log'
    services = tmp_path / 'services'
    services.mkdir()
    env = {key: value for key, value in os.environ.items() if not key.startswith('FACTORY_LAB_')}
    env.update(PATH=os.pathsep.join((str(fake_bin), env['PATH'])), PYTHONPATH=str(fake_bin),
               LAB_PROVISION_TEST_HOME=str(scratch_home), LAB_PROVISION_TEST_CONTROL=str(log),
               LAB_PROVISION_TEST_SERVICE_STATE=str(services),
               FACTORY_LAB_WORKER_GROUP='')

    def run(bind='127.0.0.1', port='', *, target='test-spark', **settings):
        return subprocess.run(['bash', str(SCRIPT), target, bind, port, str(checkout), sys.executable],
                              env=dict(env, **settings), capture_output=True, text=True, timeout=25)

    return run, scratch_home, checkout, log


def _argv(unit):
    text = unit.read_text()
    line = next(line for line in text.splitlines() if line.startswith('ExecStart='))
    assert line.startswith('ExecStart=:/usr/bin/env -- ')
    return shlex.split(line.removeprefix('ExecStart=:/usr/bin/env -- ').replace('%%', '%'))


def test_provision_uses_pin_router_for_preflight_and_execution(provision):
    run, scratch_home, checkout, _ = provision
    router = checkout / 'deploy/lab_agent/spark_benchmark_router.py'
    router.touch()
    result = run(port='5175', LAB_PROVISION_TEST_MOCK_BIND='1')
    assert result.returncode == 0, result.stderr
    worker_args = _argv(scratch_home / '.config/systemd/user/lab-loop-agent.service')
    for flag, args in [('--preflight-command', ['--preflight', '{package}']),
                       ('--command', ['{package}', '{output}', '{payloads}'])]:
        assert shlex.split(worker_args[worker_args.index(flag) + 1]) == [sys.executable, str(router), *args]


def test_provision_uses_distinct_tokens_and_keeps_them_on_local_reconfigure(provision, tmp_path):
    run, scratch_home, checkout, calls = provision
    config = scratch_home / '.config/lab-loop'
    units = scratch_home / '.config/systemd/user'
    mailbox = units / 'lab-loop-mailbox.service'
    worker = units / 'lab-loop-agent.service'
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(('0.0.0.0', 0))
        port = str(probe.getsockname()[1])
    first = run(bind='0.0.0.0', port=port)
    assert first.returncode == 0, first.stderr
    files = list(config.glob('*.token'))
    tokens = {entry.name: entry.read_bytes() for entry in files}
    assert len(tokens) == len(set(tokens.values())) == 3
    assert all(re.fullmatch(rb'[a-f0-9]{64}\n', token) for token in tokens.values())
    assert all(stat.S_IMODE(entry.stat().st_mode) == 0o600 for entry in files)
    mailbox_args = _argv(mailbox)
    assert mailbox_args[mailbox_args.index('--host') + 1] == '0.0.0.0'
    assert mailbox_args[mailbox_args.index('--port') + 1] == port
    worker_args = _argv(worker)
    assert worker_args[worker_args.index('--mailbox') + 1] == f'http://127.0.0.1:{port}'

    shared = tmp_path / 'worker shared mailbox %n'
    settings = dict(FACTORY_LAB_WORKER_MAILBOX=str(shared), FACTORY_LAB_PROFILE='custom-profile')
    refused = run(bind='0.0.0.0', port=port, **settings)
    assert refused.returncode != 0
    assert 'Stop the idle' in refused.stderr
    assert 'Register test-spark' not in refused.stdout
    assert _argv(worker) == worker_args

    for active in (tmp_path / 'services').glob('active-*'):
        active.unlink()
    updated = run(port='24567', **settings)
    assert updated.returncode == 0, updated.stderr
    assert {entry.name: entry.read_bytes() for entry in files} == tokens
    worker_args = _argv(worker)
    assert worker_args[worker_args.index('--mailbox') + 1] == str(shared)
    assert worker_args[worker_args.index('--profile') + 1] == 'custom-profile'
    assert f'FACTORY_LAB_BLOB_CACHE={shared / "blobs"}' in worker.read_text().replace('%%', '%')
    command = shlex.split(worker_args[worker_args.index('--command') + 1])
    assert command[1] == str(checkout / 'deploy/lab_agent/spark_command_adapter.py')
    assert command[2:] == ['{package}', '{output}', '{payloads}']
    assert all('restart ' not in call for call in calls.read_text().splitlines())


def test_provision_supports_existing_group_and_distinct_worker_url(provision):
    if not shutil.which('sg'):
        pytest.skip('Selecting an existing worker group requires sg')
    run, scratch_home, checkout, _ = provision
    group = grp.getgrgid(os.getgid()).gr_name
    url = 'https://[::1]:9443/mailbox'
    result = run(FACTORY_LAB_WORKER_MAILBOX=url, FACTORY_LAB_WORKER_GROUP=group)
    assert result.returncode == 0, result.stderr
    worker = scratch_home / '.config/systemd/user/lab-loop-agent.service'
    wrapper = _argv(worker)
    assert wrapper[:3] == [shutil.which('sg'), group, '-c']
    assert shlex.split(wrapper[3])[:2] == ['exec', sys.executable]
    assert url in shlex.split(wrapper[3])
    assert str(checkout / 'deploy/lab_agent/spark_command_adapter.py') in wrapper[3]


def test_generated_adapter_imports_from_checkout_with_literal_path_separator(provision):
    run, scratch_home, checkout, _ = provision
    (checkout / 'provision_import_probe.py').write_text('VALUE = 42\n')
    (checkout / 'deploy/lab_agent/spark_command_adapter.py').write_text(
        'from provision_import_probe import VALUE\nassert VALUE == 42\n'
    )
    result = run()
    assert result.returncode == 0, result.stderr
    worker = scratch_home / '.config/systemd/user/lab-loop-agent.service'
    args = _argv(worker)
    command = shlex.split(args[args.index('--command') + 1])
    line = next(line for line in worker.read_text().splitlines() if line.startswith('Environment='))
    settings = shlex.split(line.removeprefix('Environment=').replace('%%', '%'))
    env = dict(os.environ, **dict(setting.split('=', 1) for setting in settings))
    adapter = subprocess.run(command, cwd=checkout, env=env, capture_output=True, text=True, timeout=10)
    assert adapter.returncode == 0, adapter.stderr


def test_parallel_provisioning_preserves_three_complete_role_tokens(provision):
    run, scratch_home, _, _ = provision
    with ThreadPoolExecutor(max_workers=6) as executor:
        results = list(executor.map(lambda _: run(), range(12)))
    assert all(result.returncode == 0 for result in results), [result.stderr for result in results]
    config = scratch_home / '.config/lab-loop'
    tokens = [entry.read_bytes() for entry in config.glob('*.token')]
    assert len(tokens) == len(set(tokens)) == 3
    assert all(re.fullmatch(rb'[a-f0-9]{64}\n', token) for token in tokens)


def test_conflicting_reprovisioning_keeps_listener_and_worker_on_same_port(provision, tmp_path):
    run, scratch_home, _, _ = provision
    paused = tmp_path / 'first-mailbox-written'
    with ThreadPoolExecutor(max_workers=1) as executor:
        first = executor.submit(run, port='23175', LAB_PROVISION_TEST_PAUSE=str(paused))
        deadline = time.monotonic() + 5
        while not paused.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert paused.exists()
        second = run(port='23176')
        earlier = first.result()
    assert earlier.returncode == 0, earlier.stderr
    assert second.returncode != 0
    assert 'Stop the idle' in second.stderr
    units = scratch_home / '.config/systemd/user'
    mailbox = _argv(units / 'lab-loop-mailbox.service')
    worker = _argv(units / 'lab-loop-agent.service')
    assert mailbox[mailbox.index('--port') + 1] == '23175'
    assert worker[worker.index('--mailbox') + 1] == 'http://127.0.0.1:23175'


def test_named_workers_keep_independent_mailboxes_and_worker_settings(provision, tmp_path):
    run, scratch_home, _, calls = provision
    legacy = run()
    assert legacy.returncode == 0, legacy.stderr
    unit_dir = scratch_home / '.config/systemd/user'
    config_root = scratch_home / '.config/lab-loop'
    state_root = scratch_home / '.local/state/lab-loop'
    legacy_unit = (unit_dir / 'lab-loop-agent.service').read_bytes()
    all_tokens = []
    for instance, port in [('bluezone-gpu0', '23175'), ('bluezone-gpu1', '23176')]:
        target = f'{instance}-target'
        config = config_root / 'instances' / instance
        state = state_root / 'instances' / instance
        mailbox_name = f'lab-loop-mailbox@{instance}.service'
        worker_name = f'lab-loop-agent@{instance}.service'
        result = run(port=port, target=target, FACTORY_LAB_INSTANCE=instance, FACTORY_LAB_PROFILE='bluezone-sm89')
        assert result.returncode == 0, result.stderr
        assert str(config) in result.stdout and f'http://127.0.0.1:{port}' in result.stdout
        mailbox = _argv(unit_dir / mailbox_name)
        worker_path = unit_dir / worker_name
        worker = _argv(worker_path)
        assert mailbox[mailbox.index('--mailbox') + 1] == str(state / 'mailbox')
        assert mailbox[mailbox.index('--port') + 1] == port
        assert worker[worker.index('--mailbox') + 1] == f'http://127.0.0.1:{port}'
        assert worker[worker.index('--state') + 1] == str(state / 'agent')
        assert worker[worker.index('--lab') + 1] == target
        assert worker[worker.index('--profile') + 1] == 'bluezone-sm89'
        unit_text = worker_path.read_text().replace('%%', '%')
        assert f'After={mailbox_name}' in unit_text
        assert f'EnvironmentFile=-{config / "worker.env"}' in unit_text
        assert f'FACTORY_LAB_TOKEN_FILE={config / "lab.token"}' in unit_text
        assert f'FACTORY_LAB_BLOB_CACHE={state / "blobs"}' in unit_text
        for role in ('factory', 'lab', 'rsi'):
            token_path = config / f'{role}.token'
            assert mailbox[mailbox.index(f'--{role}-token-file') + 1] == str(token_path)
            assert stat.S_IMODE(token_path.stat().st_mode) == 0o600
            all_tokens.append(token_path.read_bytes())
        commands = calls.read_text().splitlines()
        assert commands.index(f'--user start {mailbox_name}') < commands.index(f'mailbox health 127.0.0.1:{port}')
        assert commands.index(f'mailbox health 127.0.0.1:{port}') < commands.index(f'--user start {worker_name}')
        assert f'--user enable {mailbox_name} {worker_name}' in commands
        for unit in mailbox_name, worker_name:
            (tmp_path / 'services' / ('active-' + unit)).unlink()
        direct = run(port=port, target=target, FACTORY_LAB_INSTANCE=instance, FACTORY_LAB_PROFILE='bluezone-sm89',
                     FACTORY_LAB_WORKER_MAILBOX=str(state / 'mailbox'))
        assert direct.returncode == 0, direct.stderr
        worker = _argv(worker_path)
        assert worker[worker.index('--mailbox') + 1] == str(state / 'mailbox')
        assert [path.read_bytes() for path in (config / 'factory.token', config / 'lab.token', config / 'rsi.token')
                ] == all_tokens[-3:]
    assert len(set(all_tokens)) == 6
    assert (unit_dir / 'lab-loop-agent.service').read_bytes() == legacy_unit


def test_named_workers_cannot_reserve_same_mailbox_port(provision):
    run, scratch_home, _, calls = provision
    legacy = run()
    assert legacy.returncode == 0, legacy.stderr
    collision = run(port='15175', target='bluezone-legacy-collision', FACTORY_LAB_INSTANCE='bluezone-legacy-collision')
    assert collision.returncode != 0
    assert 'already configured for lab-loop-mailbox.service' in collision.stderr
    instances = ['bluezone-gpu0', 'bluezone-gpu1']
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda instance: run(port='23175', target=instance, FACTORY_LAB_INSTANCE=instance),
                                    instances))
    assert sorted(result.returncode for result in results) == [0, 1]
    winner = instances[next(index for index, result in enumerate(results) if result.returncode == 0)]
    loser = instances[next(index for index, result in enumerate(results) if result.returncode != 0)]
    assert f'already configured for lab-loop-mailbox@{winner}.service' in results[instances.index(loser)].stderr
    assert loser not in calls.read_text()
    assert not (scratch_home / '.config/lab-loop/instances' / loser).exists()
    duplicate = run(port='23176', target=winner, FACTORY_LAB_INSTANCE=loser)
    assert duplicate.returncode != 0
    assert f'Lab target {winner} is already configured' in duplicate.stderr
    assert loser not in calls.read_text()


def test_named_worker_reserves_ports_from_historical_units(provision):
    run, scratch_home, _, calls = provision
    units = scratch_home / '.config/systemd/user'
    units.mkdir(parents=True)
    legacy = units / 'lab-loop-mailbox.service'
    legacy.write_text(
        'Description=Lab Loop HTTP Mailbox Server (old-spark)\n'
        'ExecStart=/usr/bin/python3 -u -m jiuwenswarm.factory.lab_http '
        '--host 127.0.0.1 --port=23175 --mailbox %h/.local/state/lab-loop/mailbox\n'
    )
    result = run(port='23175', target='bluezone-gpu0', FACTORY_LAB_INSTANCE='bluezone-gpu0')
    assert result.returncode != 0
    assert 'already configured for lab-loop-mailbox.service' in result.stderr
    assert not calls.exists()


def test_busy_port_fails_before_writing_worker_files(provision):
    run, scratch_home, _, calls = provision
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as occupied:
        occupied.bind(('127.0.0.1', 0))
        occupied.listen()
        port = str(occupied.getsockname()[1])
        result = run(port=port, target='bluezone-gpu0', FACTORY_LAB_INSTANCE='bluezone-gpu0')
    assert result.returncode != 0
    assert f'Cannot bind mailbox 127.0.0.1:{port}' in result.stderr
    assert not (scratch_home / '.config/lab-loop/instances/bluezone-gpu0').exists()
    assert '--user start' not in calls.read_text()


@pytest.mark.parametrize('fault', ['LAB_PROVISION_TEST_NO_LISTENER', 'LAB_PROVISION_TEST_FOREIGN_LISTENER'])
def test_mailbox_must_own_listener_before_starting_worker(provision, tmp_path, fault):
    run, scratch_home, _, calls = provision
    result = run(port='23175', target='bluezone-gpu0', FACTORY_LAB_INSTANCE='bluezone-gpu0', **{fault: '1'})
    assert result.returncode != 0
    assert 'did not serve authenticated mailbox health' in result.stderr
    assert 'Register' not in result.stdout
    commands = calls.read_text()
    assert '--user start lab-loop-agent@bluezone-gpu0.service' not in commands
    assert 'mailbox health' not in commands
    assert '--user stop lab-loop-mailbox@bluezone-gpu0.service' in commands
    assert not list((scratch_home / '.config/systemd/user').glob('*.service'))
    assert not list((tmp_path / 'services').glob('active-*'))


def test_idle_reprovision_restores_old_units_if_new_workflow_fails(provision, tmp_path):
    run, scratch_home, _, calls = provision
    settings = dict(target='bluezone-gpu0', FACTORY_LAB_INSTANCE='bluezone-gpu0')
    first = run(port='23175', **settings)
    assert first.returncode == 0, first.stderr
    units = scratch_home / '.config/systemd/user'
    previous = {unit.name: unit.read_bytes() for unit in units.glob('*.service')}
    services = tmp_path / 'services'
    for active in services.glob('active-*'):
        active.unlink()

    failed = run(port='23176', LAB_PROVISION_TEST_FAIL_START='lab-loop-agent@bluezone-gpu0.service', **settings)
    assert failed.returncode != 0
    assert 'Lab provisioning failed' in failed.stderr
    assert 'Register' not in failed.stdout
    assert {unit.name: unit.read_bytes() for unit in units.glob('*.service')} == previous
    assert not list(services.glob('active-*'))
    assert len(list(services.glob('enabled-*'))) == 2
    assert '--user stop lab-loop-mailbox@bluezone-gpu0.service' in calls.read_text()

    retry = run(port='23176', **settings)
    assert retry.returncode == 0, retry.stderr
    worker = _argv(units / 'lab-loop-agent@bluezone-gpu0.service')
    assert worker[worker.index('--mailbox') + 1] == 'http://127.0.0.1:23176'


def test_partial_enable_is_rolled_back(provision, tmp_path):
    run, scratch_home, _, _ = provision
    result = run(port='23175', target='bluezone-gpu0', FACTORY_LAB_INSTANCE='bluezone-gpu0',
                 LAB_PROVISION_TEST_FAIL_ENABLE='1')
    assert result.returncode != 0
    assert 'Lab provisioning failed' in result.stderr
    assert 'Register' not in result.stdout
    assert not list((scratch_home / '.config/systemd/user').glob('*.service'))
    assert not list((tmp_path / 'services').iterdir())


@pytest.mark.parametrize('settings', [
    {'LAB_PROVISION_TEST_ACTIVE_STATE': 'activating'},
    {'LAB_PROVISION_TEST_ACTIVE_STATE': 'deactivating'},
    {'LAB_PROVISION_TEST_PENDING_JOB': '17'},
])
def test_reprovision_rejects_transitional_service_state(provision, settings):
    run, scratch_home, _, calls = provision
    initial = run(port='23175')
    assert initial.returncode == 0, initial.stderr
    units = scratch_home / '.config/systemd/user'
    previous = {unit.name: unit.read_bytes() for unit in units.glob('*.service')}
    calls.write_text('')
    refused = run(port='23176', **settings)
    assert refused.returncode != 0
    assert 'pending job or is changing state' in refused.stderr
    assert '--user daemon-reload' not in calls.read_text()
    assert {unit.name: unit.read_bytes() for unit in units.glob('*.service')} == previous


@pytest.mark.parametrize(('bind', 'port', 'settings', 'diagnostic'), [
    ('192.0.2.999', '', {}, 'IPv4'),
    ('127.0.0.1', '65536', {}, 'mailbox port'),
    ('127.0.0.1', '', {'FACTORY_LAB_WORKER_GROUP': 'missing-lab-deploy-test-group'}, 'worker group'),
    ('127.0.0.1', '', {'FACTORY_LAB_WORKER_MAILBOX': 'https://user@localhost'}, 'HTTP(S) URL'),
    ('127.0.0.1', '', {'FACTORY_LAB_INSTANCE': '../bluezone'}, 'Invalid FACTORY_LAB_INSTANCE'),
    ('127.0.0.1', '', {'FACTORY_LAB_INSTANCE': 'bluezone-gpu0'}, 'explicit mailbox port'),
    ('127.0.0.1', '23175', {'FACTORY_LAB_INSTANCE': 'bluezone-gpu0',
                            'FACTORY_LAB_WORKER_MAILBOX': 'http://127.0.0.1:15175'}, 'own provisioned mailbox'),
])
def test_provision_rejects_invalid_settings_before_systemctl(provision, bind, port, settings, diagnostic):
    run, scratch_home, _, calls = provision
    result = run(bind, port, **settings)
    assert result.returncode != 0
    assert diagnostic.casefold() in result.stderr.casefold()
    assert not calls.exists()
    assert not (scratch_home / '.config/systemd/user').exists()


@pytest.mark.parametrize('problem', ['empty', 'duplicate', 'directory'])
def test_provision_rejects_unusable_existing_role_tokens(provision, problem):
    run, scratch_home, _, calls = provision
    config = scratch_home / '.config/lab-loop'
    config.mkdir(parents=True)
    factory = config / 'factory.token'
    if problem == 'directory':
        factory.mkdir()
    elif problem == 'empty':
        factory.touch()
    else:
        factory.write_text('same-role-token\n')
        (config / 'lab.token').write_text('same-role-token\n')
    result = run()
    assert result.returncode != 0
    assert 'token' in result.stderr.casefold()
    assert 'same-role-token' not in result.stderr
    assert all(command.startswith('--user show ') for command in calls.read_text().splitlines())


def test_provision_detects_noninteractive_group_access_before_enabling_units(provision):
    run, _, _, calls = provision
    sg = shutil.which('sg')
    if not sg or os.getuid() == 0 or 0 in os.getgroups():
        pytest.skip('Requires an existing group unavailable to the unprivileged test user')
    group = grp.getgrgid(0).gr_name
    result = run(FACTORY_LAB_WORKER_GROUP=group)
    assert result.returncode != 0
    assert 'worker cannot use group' in result.stderr
    assert not calls.exists()

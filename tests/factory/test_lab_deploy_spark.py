"""Exercise Spark provisioning with an isolated home and no service mutation."""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import re
import shlex
import shutil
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
        '''import os
from pathlib import Path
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
'''
    )
    systemctl = fake_bin / 'systemctl'
    systemctl.write_text(
        '#!/bin/sh\n'
        'printf "%s\\n" "$*" >> "$LAB_PROVISION_TEST_CONTROL"\n'
        'if [ "$2" = is-active ]; then exit "${LAB_PROVISION_TEST_ACTIVE:-1}"; fi\n'
    )
    systemctl.chmod(0o700)
    log = tmp_path / 'systemctl.log'
    env = {key: value for key, value in os.environ.items() if not key.startswith('FACTORY_LAB_')}
    env.update(PATH=os.pathsep.join((str(fake_bin), env['PATH'])), PYTHONPATH=str(fake_bin),
               LAB_PROVISION_TEST_HOME=str(scratch_home), LAB_PROVISION_TEST_CONTROL=str(log),
               FACTORY_LAB_WORKER_GROUP='')

    def run(bind='127.0.0.1', port='', **settings):
        return subprocess.run(['bash', str(SCRIPT), 'test-spark', bind, port, str(checkout), sys.executable],
                              env=dict(env, **settings), capture_output=True, text=True, timeout=10)

    return run, scratch_home, checkout, log


def _argv(unit):
    text = unit.read_text()
    line = next(line for line in text.splitlines() if line.startswith('ExecStart='))
    assert line.startswith('ExecStart=:/usr/bin/env -- ')
    return shlex.split(line.removeprefix('ExecStart=:/usr/bin/env -- ').replace('%%', '%'))


def test_provision_uses_distinct_tokens_and_keeps_them_on_local_reconfigure(provision, tmp_path):
    run, scratch_home, checkout, calls = provision
    config = scratch_home / '.config/lab-loop'
    units = scratch_home / '.config/systemd/user'
    mailbox = units / 'lab-loop-mailbox.service'
    worker = units / 'lab-loop-agent.service'
    first = run(bind='0.0.0.0')
    assert first.returncode == 0, first.stderr
    files = list(config.glob('*.token'))
    tokens = {entry.name: entry.read_bytes() for entry in files}
    assert len(tokens) == len(set(tokens.values())) == 3
    assert all(re.fullmatch(rb'[a-f0-9]{64}\n', token) for token in tokens.values())
    assert all(stat.S_IMODE(entry.stat().st_mode) == 0o600 for entry in files)
    mailbox_args = _argv(mailbox)
    assert mailbox_args[mailbox_args.index('--host') + 1] == '0.0.0.0'
    assert mailbox_args[mailbox_args.index('--port') + 1] == '15175'
    worker_args = _argv(worker)
    assert worker_args[worker_args.index('--mailbox') + 1] == 'http://127.0.0.1:15175'

    shared = tmp_path / 'worker shared mailbox %n'
    updated = run(port='24567', FACTORY_LAB_WORKER_MAILBOX=str(shared), FACTORY_LAB_PROFILE='custom-profile',
                  LAB_PROVISION_TEST_ACTIVE='0')
    assert updated.returncode == 0, updated.stderr
    assert 'idle restart' in updated.stdout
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
    assert second.returncode == 0, second.stderr
    units = scratch_home / '.config/systemd/user'
    mailbox = _argv(units / 'lab-loop-mailbox.service')
    worker = _argv(units / 'lab-loop-agent.service')
    assert mailbox[mailbox.index('--port') + 1] == '23176'
    assert worker[worker.index('--mailbox') + 1] == 'http://127.0.0.1:23176'


@pytest.mark.parametrize(('bind', 'port', 'settings', 'diagnostic'), [
    ('192.0.2.999', '', {}, 'IPv4'),
    ('127.0.0.1', '65536', {}, 'mailbox port'),
    ('127.0.0.1', '', {'FACTORY_LAB_WORKER_GROUP': 'missing-lab-deploy-test-group'}, 'worker group'),
    ('127.0.0.1', '', {'FACTORY_LAB_WORKER_MAILBOX': 'https://user@localhost'}, 'HTTP(S) URL'),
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
    assert not calls.exists()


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

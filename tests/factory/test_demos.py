"""The operator's offline demos run the same checks under pytest and at the CLI."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.factory import demos


@pytest.mark.parametrize('name', demos.OFFLINE)
def test_offline_demo(name, monkeypatch):
    monkeypatch.setenv('FACTORY_PLANNER', 'site_planner:plan')
    result = demos.run_demo(name)
    if name == 'repair':
        assert result['revision'] == 2
        assert result['failed_check'] and result['passed_check'] != result['failed_check']


def test_cli_reports_every_selected_result_and_isolates_homes(monkeypatch, capsys, tmp_path):
    homes = []

    def visit(scratch):
        home = Path(os.environ['FACTORY_HOME'])
        assert home.is_relative_to(scratch)
        homes.append(home)
        if len(homes) == 1:
            raise ValueError('injected failure')

    monkeypatch.setenv('FACTORY_HOME', str(tmp_path))
    monkeypatch.setitem(demos.OFFLINE, 'scheduler', visit)
    monkeypatch.setitem(demos.OFFLINE, 'repair', visit)
    assert demos.main(['--only', 'scheduler,repair']) == 1
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 2
    assert lines[0].startswith('FAIL scheduler ') and 'injected failure' in lines[0]
    assert lines[1].startswith('PASS repair ') and lines[1].endswith('s')
    assert len(set(homes)) == 2 and all(not home.exists() for home in homes)
    assert os.environ['FACTORY_HOME'] == str(tmp_path)


def test_live_requires_scheduler_model_api_settings(monkeypatch, capsys):
    monkeypatch.delenv('FACTORY_AGENT_OPENAI_BASE_URL', raising=False)
    monkeypatch.delenv('FACTORY_SCHEDULER_MODEL', raising=False)
    assert demos.main(['--live', '--only', 'repair-live']) == 1
    output = capsys.readouterr().out
    assert output.startswith('FAIL repair-live ') and 'FACTORY_SCHEDULER_MODEL' in output


def test_live_demo_inherits_its_model_api_settings(monkeypatch):
    settings = {'FACTORY_AGENT_OPENAI_BASE_URL': 'http://127.0.0.1:8000/v1',
                'FACTORY_SCHEDULER_MODEL': 'scheduler-model', 'FACTORY_AGENT_API_KEY': 'test-key'}
    for key, value in settings.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv('FACTORY_PLANNER', 'site_planner:plan')

    def probe(scratch):
        assert {key: os.environ.get(key) for key in settings} == settings
        assert 'FACTORY_PLANNER' not in os.environ

    monkeypatch.setitem(demos.LIVE, 'probe', probe)
    demos.run_demo('probe')


def test_demo_discards_host_configuration(monkeypatch):
    inherited = {'FACTORY_PLANNER': 'site_planner:plan', 'JIUWENSWARM_BACKEND': 'host',
                 'CCV2_STORE': '/host/store', 'JOBQ_RUN_OP': 'host-runner', 'FACTORY_AGENT_API_KEY': 'test-key'}
    for key, value in inherited.items():
        monkeypatch.setenv(key, value)

    def probe(scratch):
        assert inherited.keys().isdisjoint(os.environ)
        assert Path(os.environ['FACTORY_HOME']).is_relative_to(scratch)
        assert Path(os.environ['JOBQ_DIR']).is_relative_to(scratch)

    monkeypatch.setitem(demos.OFFLINE, 'probe', probe)
    demos.run_demo('probe')
    assert all(os.environ[key] == value for key, value in inherited.items())


def test_cli_isolated_before_factory_imports(tmp_path):
    env = dict(os.environ, FACTORY_BLOB_PARALLEL='invalid-site-value', FACTORY_PLANNER='site_planner:plan')
    result = subprocess.run([sys.executable, demos.__file__, '--only', 'pack-resend'], cwd=tmp_path, env=env,
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr + result.stdout
    assert result.stdout.startswith('PASS pack-resend ')

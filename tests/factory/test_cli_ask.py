import json
from types import SimpleNamespace

import pytest

from jiuwenswarm.factory.cli import ask_task


def args(**kw):
    base = dict(instruction='integrate expert_fill and build once', template=None, branch=None,
                max_turns=None, wall_clock=None, dry_run=False)
    base.update(kw)
    return SimpleNamespace(**base)


def test_ask_builds_task_from_default_template(tmp_path):
    path, task = ask_task(args(), tmp_path)
    assert task['objective'] == 'integrate expert_fill and build once'
    assert task['constraints']['engine_slice'] == 'expert_weight_readiness'
    assert task['contract_id'] == 'qwen36-quick-v1'
    branch = task['source']['branch']
    assert branch.startswith('direct-') and branch == branch.lower()
    assert json.loads(path.read_text()) == task and path.parent == tmp_path / 'tasks'


def test_ask_overrides_and_dry_run_writes_nothing(tmp_path):
    path, task = ask_task(args(branch='proof-1', max_turns=4, wall_clock=600, dry_run=True), tmp_path)
    assert task['source']['branch'] == 'proof-1'
    assert task['budget'] == {'max_turns': 4, 'wall_clock_s': 600}
    assert not path.exists()


def test_ask_rejects_empty_instruction(tmp_path):
    with pytest.raises(ValueError):
        ask_task(args(instruction='   '), tmp_path)


@pytest.mark.parametrize(('argv', 'profile'), [
    (['auth-status'], '.jiuwenswarm-factory'),
    (['--home', '~/status-profile', 'auth-status'], 'status-profile'),
    (['login', '--home', '~/login-profile'], 'login-profile'),
])
def test_auth_uses_factory_home(argv, profile, tmp_path, monkeypatch, capsys):
    from jiuwenswarm.factory import cli
    from jiuwenswarm.server.runtime.codex_subscription.service import AppServerTransport

    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('JIUWENSWARM_DATA_DIR', str(tmp_path / 'global-profile'))
    monkeypatch.delenv('FACTORY_HOME', raising=False)
    monkeypatch.delenv('JIUWENSWARM_M1_PROFILE', raising=False)
    account_root = tmp_path / profile / 'agent-data' / 'subscription'
    requests = []

    async def start(transport):
        assert transport.root == account_root

    async def request(transport, method, params):
        assert transport.home == account_root / 'codex-home'
        requests.append(method)
        if method == 'account/login/start':
            return dict(type='chatgpt', authUrl='https://auth.openai.com/fixture', loginId='fixture')
        transport.listeners.copy().pop()('account/login/completed', {'loginId': 'fixture', 'success': True})
        return dict(account=dict(type='chatgpt', planType='fixture'))

    async def close(transport):
        requests.append('close')

    async def sleep(_):
        pass

    monkeypatch.setattr(AppServerTransport, 'start', start)
    monkeypatch.setattr(AppServerTransport, 'request', request)
    monkeypatch.setattr(AppServerTransport, 'close', close)
    monkeypatch.setattr(cli.asyncio, 'sleep', sleep)
    cli.main(argv)
    assert requests == (['account/login/start'] if 'login' in argv else []) + ['account/read', 'close']
    assert '"state": "ready"' in capsys.readouterr().out

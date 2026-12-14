import json
import subprocess

import pytest

from jiuwenswarm.factory import operator_entrypoint as operator


def receipt(capsys):
    return json.loads(capsys.readouterr().out)


@pytest.fixture(autouse=True)
def clean_config(monkeypatch):
    for name in list(operator.os.environ):
        if name.startswith(('FACTORY_', 'COCKPIT_')):
            monkeypatch.delenv(name)


def test_missing_model_route_fails_without_network(capsys, monkeypatch):
    monkeypatch.setattr(operator, '_curl', lambda *a, **kw: pytest.fail('unexpected network'))
    assert operator.main(['check', 'bluezone-worker', 'actor']) == 69
    result = receipt(capsys)
    assert result['schema'] == 'factory.operator-receipt/1'
    assert {problem['code'] for problem in result['problems']} == {'model_endpoint_missing', 'model_missing'}


def test_cockpit_reports_worker_role_environment_and_keeps_auth_separate(capsys, monkeypatch, tmp_path):
    from jiuwenswarm.factory.gui_wave_executor import worker_environment

    key_file = tmp_path / 'review-key-private-path'
    key_file.write_text('private-file-credential')
    monkeypatch.setenv('COCKPIT_OPERATOR_TOKEN', 'private-cockpit-token')
    monkeypatch.setenv('FACTORY_AGENT_OPENAI_BASE_URL', 'https://worker.example/v1')
    monkeypatch.setenv('FACTORY_ACTOR_MODEL', 'parent-actor')
    monkeypatch.setenv('FACTORY_REVIEW_OPENAI_BASE_URL', 'https://review.example/private-route/v1')
    monkeypatch.setenv('FACTORY_REVIEW_MODEL', 'independent-review')
    monkeypatch.setenv('FACTORY_REVIEW_API_KEY_FILE', str(key_file))
    env = worker_environment(operator.os.environ)
    assert 'COCKPIT_OPERATOR_TOKEN' not in env
    assert env['FACTORY_REVIEW_API_KEY_FILE'] == str(key_file)
    assert operator.main(['check', 'cockpit', 'actor']) == 0
    actor = receipt(capsys)
    assert actor['model'] == env['FACTORY_ACTOR_MODEL']
    assert actor['model_tool_contract'] == 'scoped_cc_tools'
    assert actor['native_tool_call'] == 'not_run'

    assert operator.main(['check', 'cockpit', 'checker', '--require-auth']) == 0
    reviewer = receipt(capsys)
    assert reviewer['model'] == 'independent-review'
    assert reviewer['model_tool_contract'] == 'host_runs_checker_tools'
    assert reviewer['auth'] == 'key_file'
    assert all(value not in json.dumps(reviewer) for value in (
        'private-file-credential', str(key_file), 'private-route', 'private-cockpit-token'))


@pytest.mark.parametrize('tool_calls, code, observed', [
    (None, 69, 'missing'),
    ([{'id': 'fixture-call', 'type': 'function', 'function': {
        'name': 'factory_operator_probe', 'arguments': '{"challenge":"fixture"}'}}], 0, 'observed'),
])
def test_smoke_requires_native_tool_call(capsys, monkeypatch, tool_calls, code, observed):
    monkeypatch.setenv('FACTORY_AGENT_OPENAI_BASE_URL', 'http://localhost:5175/v1')
    monkeypatch.setenv('FACTORY_ACTOR_MODEL', 'actor-model')
    monkeypatch.setattr(operator, '_challenge', lambda: 'fixture')

    def probe(url, **kwargs):
        payload = kwargs['body']
        assert url.endswith('/v1/chat/completions')
        assert payload['model'] == 'actor-model'
        assert payload['max_tokens'] == 64
        assert payload['tools'][0]['function']['name'] == 'factory_operator_probe'
        return 200, {'choices': [{'message': {'content': '{"tool":"factory_operator_probe"}',
                                             'tool_calls': tool_calls}}]}

    monkeypatch.setattr(operator, '_curl', probe)
    assert operator.main(['smoke', 'studio', 'actor']) == code
    output = receipt(capsys)
    assert output['native_tool_call'] == observed
    assert output['verification'] == 'openai_wire'


def test_model_auth_error_has_no_provider_message(capsys, monkeypatch):
    monkeypatch.setenv('FACTORY_REVIEW_OPENAI_BASE_URL', 'https://review.example/v1')
    monkeypatch.setenv('FACTORY_REVIEW_MODEL', 'review')
    monkeypatch.setattr(operator, '_curl', lambda *a, **kw: (401, {'error': 'secret upstream body'}))
    assert operator.main(['smoke', 'studio', 'node-verifier']) == 69
    output = receipt(capsys)
    assert output['problems'][0]['code'] == 'model_auth_rejected'
    assert 'secret upstream body' not in json.dumps(output)


def test_cockpit_access_reports_failed_tailnet(capsys, monkeypatch):
    def unreachable(*args, **kwargs):
        raise operator.ProbeError('route_unreachable')
    monkeypatch.setattr(operator, '_curl', unreachable)
    assert operator.main(['smoke', 'cockpit', 'access', '--url', 'http://100.64.0.1:19210']) == 69
    assert receipt(capsys)['problems'][0]['code'] == 'tailnet_or_cockpit_unreachable'


def test_studio_access_uses_managed_socket_and_projects_readiness(capsys, monkeypatch):
    from jiuwenswarm import production_studio_client

    monkeypatch.setattr(production_studio_client, 'settings', lambda: {'socket': '/studio.sock'})
    monkeypatch.setattr(operator.Path, 'is_socket', lambda path: str(path) == '/studio.sock')

    def probe(url, *, basic, unix_socket):
        assert url == 'http://localhost/api/factory/scheduler/environment'
        assert unix_socket == '/studio.sock'
        assert basic is None
        return 200, {'ready_for_live': True, 'custom_runner_injected': True, 'private': '/studio-home'}

    monkeypatch.setattr(operator, '_curl', probe)
    assert operator.main(['smoke', 'studio', 'access']) == 0
    result = receipt(capsys)
    assert result['auth'] == 'unix_account'
    assert not result['scheduler_configured']
    assert '/studio-home' not in json.dumps(result)


def test_launch_delegates_governed_factory_cli_without_changing_options(monkeypatch):
    monkeypatch.setenv('COCKPIT_OPERATOR_TOKEN', 'ui-token')
    monkeypatch.setenv('COCKPIT_OPERATOR_TOKEN_FILE', '/private/token')
    monkeypatch.setenv('FACTORY_REVIEW_API_KEY_FILE', '/review/key')

    def execve(executable, argv, env):
        assert executable == operator.sys.executable
        assert argv[1:] == ['-m', 'jiuwenswarm.factory.cli', '--home', '/factory', 'run', 'task',
                             '--grant', 'workspace.read']
        assert 'COCKPIT_OPERATOR_TOKEN' not in env
        assert 'COCKPIT_OPERATOR_TOKEN_FILE' not in env
        assert env['FACTORY_REVIEW_API_KEY_FILE'] == '/review/key'
        raise SystemExit(17)

    monkeypatch.setattr(operator.os, 'execve', execve)
    with pytest.raises(SystemExit, match='17'):
        operator.main(['launch', 'bluezone-worker', '--', '--home', '/factory', 'run', 'task',
                       '--grant', 'workspace.read'])


def test_curl_keeps_auth_out_of_argv_and_does_not_return_failure_body(monkeypatch):
    def curl(args, **kwargs):
        assert 'private-key' not in str(args)
        assert 'Authorization: Bearer private-key' in kwargs['input']
        assert args[1] == '-q'
        return subprocess.CompletedProcess(args, 0, '{"error":"private-upstream-body"}\n403', '')
    monkeypatch.setattr(operator.subprocess, 'run', curl)
    assert operator._curl('https://review.example/v1/chat/completions', bearer='private-key') == (403, {})


def test_cockpit_disabled_worker_cannot_pass_model_probe(capsys, monkeypatch):
    monkeypatch.setenv('FACTORY_CONTINUOUS_RUN_MOCK', '1')
    monkeypatch.setattr(operator, '_curl', lambda *a, **kw: pytest.fail('unexpected network'))
    assert operator.main(['smoke', 'cockpit', 'actor']) == 69
    assert receipt(capsys)['problems'][0]['code'] == 'cockpit_worker_unavailable'


def test_review_uses_separate_route_and_text_challenge(capsys, monkeypatch):
    monkeypatch.setenv('FACTORY_AGENT_OPENAI_BASE_URL', 'https://actor.example/v1')
    monkeypatch.setenv('FACTORY_AGENT_API_KEY', 'actor-key')
    monkeypatch.setenv('FACTORY_REVIEW_OPENAI_BASE_URL', 'https://reviewer.example/v1')
    monkeypatch.setenv('FACTORY_REVIEW_MODEL', 'review-model')
    monkeypatch.setenv('FACTORY_REVIEW_API_KEY', 'review-key')
    monkeypatch.setattr(operator, '_challenge', lambda: 'fixture')

    def probe(url, *, body, bearer):
        assert url == 'https://reviewer.example/v1/chat/completions'
        assert bearer == 'review-key'
        assert body['model'] == 'review-model'
        assert 'tools' not in body
        return 200, {'choices': [{'message': {'content': 'fixture'}}]}

    monkeypatch.setattr(operator, '_curl', probe)
    assert operator.main(['smoke', 'bluezone-worker', 'checker', '--require-auth']) == 0
    result = receipt(capsys)
    assert result['native_tool_call'] == 'not_applicable'
    assert result['model_tool_contract'] == 'host_runs_checker_tools'


@pytest.mark.parametrize('anonymous_status, expected', [(200, 69), (401, 0)])
def test_protected_cockpit_smoke_verifies_auth_boundary(capsys, monkeypatch, anonymous_status, expected):
    monkeypatch.setenv('COCKPIT_OPERATOR_TOKEN', 'private-token')
    calls = []

    def probe(url, *, basic=None, unix_socket=None):
        assert url.endswith('/api/factory/cockpit/slots')
        assert unix_socket is None
        calls.append(basic)
        return (200, {'slots': []}) if basic else (anonymous_status, {})

    monkeypatch.setattr(operator, '_curl', probe)
    assert operator.main(['smoke', 'cockpit', 'access', '--url', 'https://cockpit.example',
                          '--require-auth']) == expected
    result = receipt(capsys)
    assert calls[0] is None
    if expected == 0:
        assert len(calls) == 2 and result['credential_protected_read']
    else:
        assert len(calls) == 1 and result['problems'][0]['code'] == 'cockpit_auth_boundary_unverified'

import json
import subprocess

import pytest

from jiuwenswarm.factory import operator_entrypoint as operator
from jiuwenswarm.factory.operator_http import MODEL_DEADLINE, ProbeResponse


def receipt(capsys):
    return json.loads(capsys.readouterr().out)


@pytest.fixture(autouse=True)
def clean_config(monkeypatch):
    for name in list(operator.os.environ):
        if name.startswith(('FACTORY_', 'COCKPIT_')):
            monkeypatch.delenv(name)


def test_missing_model_route_fails_without_network(capsys, monkeypatch):
    monkeypatch.setattr(operator, '_request', lambda *a, **kw: pytest.fail('unexpected network'))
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
    assert actor['wire_function_proposal'] == 'not_run'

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
def test_smoke_requires_matching_function_proposal(capsys, monkeypatch, tool_calls, code, observed):
    monkeypatch.setenv('FACTORY_AGENT_OPENAI_BASE_URL', 'http://localhost:5175/v1')
    monkeypatch.setenv('FACTORY_ACTOR_MODEL', 'actor-model')
    monkeypatch.setattr(operator, '_challenge', lambda: 'fixture')

    def probe(url, **kwargs):
        payload = kwargs['body']
        assert url.endswith('/v1/chat/completions')
        assert payload['model'] == 'actor-model'
        assert payload['max_tokens'] == 64
        assert payload['tools'][0]['function']['name'] == 'factory_operator_probe'
        assert payload['tool_choice']['function']['name'] == 'factory_operator_probe'
        assert kwargs['deadline'] == MODEL_DEADLINE
        return ProbeResponse(200, {'model': 'actor-model', 'choices': [
            {'message': {'content': '{"tool":"factory_operator_probe"}', 'tool_calls': tool_calls}},
        ]})

    monkeypatch.setattr(operator, '_request', probe)
    assert operator.main(['smoke', 'studio', 'actor']) == code
    output = receipt(capsys)
    assert output['wire_function_proposal'] == observed
    assert output['jiuwen_tool_execution'] == 'not_run'
    assert output['completion_token_limit_enforcement'] == 'unverified'
    assert output['verification'] == 'openai_wire'


def test_model_auth_error_has_no_provider_message(capsys, monkeypatch):
    monkeypatch.setenv('FACTORY_REVIEW_OPENAI_BASE_URL', 'https://review.example/v1')
    monkeypatch.setenv('FACTORY_REVIEW_MODEL', 'review')
    monkeypatch.setattr(operator, '_request', lambda *a, **kw: ProbeResponse(401, {'error': 'secret upstream body'}))
    assert operator.main(['smoke', 'studio', 'node-verifier']) == 69
    output = receipt(capsys)
    assert output['problems'][0]['code'] == 'model_auth_rejected'
    assert 'secret upstream body' not in json.dumps(output)


def test_cockpit_access_reports_failed_tailnet(capsys, monkeypatch):
    def unreachable(*args, **kwargs):
        raise operator.ProbeError('route_unreachable')
    monkeypatch.setattr(operator, '_request', unreachable)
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
        return ProbeResponse(200, {'ready_for_live': True, 'custom_runner_injected': True, 'private': '/studio-home'},
                             service='studio.scheduler')

    monkeypatch.setattr(operator, '_request', probe)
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
        assert env['FACTORY_OPERATOR_LAUNCH_ENVIRONMENT'] == 'bluezone-worker'
        raise SystemExit(17)

    monkeypatch.setattr(operator.os, 'execve', execve)
    with pytest.raises(SystemExit, match='17'):
        operator.main(['launch', 'bluezone-worker', '--', '--home', '/factory', 'run', 'task',
                       '--grant', 'workspace.read'])


async def test_http_probe_uses_one_direct_request_without_redirects(monkeypatch):
    import httpx
    from jiuwenswarm.factory import operator_http

    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(302, headers={'location': 'https://elsewhere.example/v1'},
                              json={'error': 'private-upstream-body'})

    def transport(**kwargs):
        assert kwargs == {'uds': None, 'trust_env': False, 'retries': 0}
        return httpx.MockTransport(respond)

    monkeypatch.setenv('http_proxy', 'http://proxy.example:80')
    monkeypatch.setenv('HTTPS_PROXY', 'http://proxy.example:80')
    monkeypatch.setattr(operator_http.httpx, 'AsyncHTTPTransport', transport)
    assert await operator_http._request_async(
        'http://127.0.0.1:5175/v1/chat/completions', deadline=8, bearer='private-key',
    ) == ProbeResponse(302)
    assert len(requests) == 1
    assert requests[0].headers['authorization'] == 'Bearer private-key'
    assert requests[0].url.host == '127.0.0.1'
    for url in ('http://127.0.0.1:5175/{one,two}', 'http://127.0.0.1:5175/[1-2]',
                'https://remote.example\\@127.0.0.1/path', 'http://remote.example/path'):
        with pytest.raises(operator_http.ProbeError, match='destination_invalid'):
            await operator_http._request_async(url, deadline=8, bearer='private-key')
    assert len(requests) == 1


def test_cockpit_disabled_worker_cannot_pass_model_probe(capsys, monkeypatch):
    monkeypatch.setenv('FACTORY_CONTINUOUS_RUN_MOCK', '1')
    monkeypatch.setattr(operator, '_request', lambda *a, **kw: pytest.fail('unexpected network'))
    assert operator.main(['smoke', 'cockpit', 'actor']) == 69
    assert receipt(capsys)['problems'][0]['code'] == 'cockpit_worker_unavailable'


def test_review_uses_separate_route_and_text_challenge(capsys, monkeypatch):
    monkeypatch.setenv('FACTORY_AGENT_OPENAI_BASE_URL', 'https://actor.example/v1')
    monkeypatch.setenv('FACTORY_AGENT_API_KEY', 'actor-key')
    monkeypatch.setenv('FACTORY_REVIEW_OPENAI_BASE_URL', 'https://reviewer.example/v1')
    monkeypatch.setenv('FACTORY_REVIEW_MODEL', 'review-model')
    monkeypatch.setenv('FACTORY_REVIEW_API_KEY', 'review-key')
    monkeypatch.setattr(operator, '_challenge', lambda: 'fixture')

    def probe(url, *, body, bearer, deadline):
        assert url == 'https://reviewer.example/v1/chat/completions'
        assert bearer == 'review-key'
        assert body['model'] == 'review-model'
        assert 'tools' not in body
        return ProbeResponse(200, {'model': 'review-model', 'choices': [{'message': {'content': 'fixture'}}]})

    monkeypatch.setattr(operator, '_request', probe)
    assert operator.main(['smoke', 'bluezone-worker', 'checker', '--require-auth']) == 0
    result = receipt(capsys)
    assert 'wire_function_proposal' not in result
    assert result['model_tool_contract'] == 'host_runs_checker_tools'


@pytest.mark.parametrize('anonymous_status, expected', [(200, 69), (401, 0)])
def test_protected_cockpit_smoke_verifies_auth_boundary(capsys, monkeypatch, anonymous_status, expected):
    monkeypatch.setenv('COCKPIT_OPERATOR_TOKEN', 'private-token')
    calls = []

    def probe(url, *, basic=None, unix_socket=None):
        assert url.endswith('/api/factory/cockpit/slots')
        assert unix_socket is None
        calls.append(basic)
        return ProbeResponse(200, {'slots': []}) if basic else ProbeResponse(anonymous_status)

    monkeypatch.setattr(operator, '_request', probe)
    assert operator.main(['smoke', 'cockpit', 'access', '--url', 'https://cockpit.example',
                          '--require-auth']) == expected
    result = receipt(capsys)
    assert calls[0] is None
    if expected == 0:
        assert len(calls) == 2 and result['credential_protected_read']
    else:
        assert len(calls) == 1 and result['problems'][0]['code'] == 'cockpit_auth_boundary_unverified'


def test_checkout_revision_ignores_inherited_git_directory(capsys, monkeypatch, tmp_path):
    subprocess.run(['git', 'init', '-q', str(tmp_path)], check=True)
    subprocess.run(['git', '-C', str(tmp_path), '-c', 'user.email=fixture@example.test',
                    '-c', 'user.name=Fixture', 'commit', '-qm', 'fixture', '--allow-empty'], check=True)
    expected = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()
    monkeypatch.setenv('GIT_DIR', str(tmp_path / '.git'))
    assert operator.main(['check', 'bluezone-worker', 'actor']) == 69
    assert receipt(capsys)['revision']['sha'] == expected


def test_receipt_redacts_sibling_key_file(capsys, monkeypatch, tmp_path):
    secret = 'fixture-sibling-private-key'
    path = tmp_path / 'review-key'
    path.write_text(secret)
    monkeypatch.setenv('FACTORY_REVIEW_API_KEY_FILE', str(path))
    monkeypatch.setenv('FACTORY_AGENT_OPENAI_BASE_URL', 'https://worker.example/v1')
    monkeypatch.setenv('FACTORY_ACTOR_MODEL', secret)
    assert operator.main(['check', 'bluezone-worker', 'actor']) == 69
    output = capsys.readouterr().out
    assert secret not in output
    assert json.loads(output)['problems'][0]['code'] == 'model_contains_credential'


def test_model_smoke_rejects_different_response_model(capsys, monkeypatch):
    monkeypatch.setenv('FACTORY_REVIEW_OPENAI_BASE_URL', 'https://review.example/v1')
    monkeypatch.setenv('FACTORY_REVIEW_MODEL', 'expected-reviewer')
    monkeypatch.setattr(operator, '_challenge', lambda: 'fixture')
    monkeypatch.setattr(operator, '_request', lambda *a, **kw: ProbeResponse(200, {
        'model': 'different-reviewer', 'choices': [{'message': {'content': 'fixture'}}],
    }))
    assert operator.main(['smoke', 'studio', 'checker']) == 69
    assert receipt(capsys)['problems'][0]['code'] == 'response_model_mismatch'


def test_key_file_does_not_block_on_fifo(tmp_path):
    env = dict(operator.os.environ, FACTORY_AGENT_API_KEY_FILE=str(tmp_path / 'key'))
    operator.os.mkfifo(env['FACTORY_AGENT_API_KEY_FILE'])
    result = subprocess.run([operator.sys.executable, '-c', '''
from jiuwenswarm.factory.agent_runtime import read_api_key
try:
    read_api_key("FACTORY_AGENT_API_KEY")
except ValueError:
    raise SystemExit(69)
'''], env=env, timeout=3)
    assert result.returncode == 69


def test_check_refuses_cwd_relative_reviewer_executable(capsys, monkeypatch, tmp_path):
    runnable = tmp_path / 'review-fixture'
    runnable.write_text('#!/bin/sh\nexit 0\n')
    runnable.chmod(0o700)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('FACTORY_REVIEW_CMD', './review-fixture')
    assert operator.main(['check', 'studio', 'checker']) == 69
    assert receipt(capsys)['problems'][0]['code'] == 'review_command_unavailable'


def test_codex_api_key_does_not_prove_subscription(capsys, monkeypatch):
    monkeypatch.setattr(operator.shutil, 'which', lambda _: '/fixture/codex')
    monkeypatch.setattr(operator.subprocess, 'run', lambda *a, **kw:
                        subprocess.CompletedProcess(a, 0, 'Logged in using an API key\n', ''))
    assert operator.main(['smoke', 'developer', 'codex']) == 69
    result = receipt(capsys)
    assert result['credential_mode'] == 'api_key'
    assert result['problems'][0]['code'] == 'codex_subscription_unverified'


def test_check_identifies_intent_subscription_fallback(capsys):
    assert operator.main(['check', 'studio', 'intent']) == 0
    assert receipt(capsys)['transport'] == 'codex_subscription'


def test_check_identifies_configured_intent_planner_transport(capsys, monkeypatch):
    monkeypatch.setenv('FACTORY_AGENT_OPENAI_BASE_URL', 'https://worker.example/v1')
    monkeypatch.setenv('FACTORY_PLANNER_MODEL', 'planner-fixture')
    assert operator.main(['check', 'studio', 'intent']) == 0
    result = receipt(capsys)
    assert result['transport'] == 'openai_completions'
    assert result['model'] == 'planner-fixture'


def test_builtin_wave_rejects_missing_reviewer_before_gpu(tmp_path, monkeypatch):
    import asyncio
    from jiuwenswarm.factory import gui_wave_executor as wave

    monkeypatch.setenv('FACTORY_AGENT_OPENAI_BASE_URL', 'https://worker.example/v1')
    monkeypatch.setenv('FACTORY_ACTOR_MODEL', wave.ACTOR_MODEL)
    monkeypatch.setenv('FACTORY_SCHEDULER_MODEL', wave.ACTOR_MODEL)
    monkeypatch.setenv('FACTORY_PLANNER_MODEL', wave.ACTOR_MODEL)
    monkeypatch.setenv('FACTORY_REVIEW_OPENAI_BASE_URL', 'https://review.example/v1')
    monkeypatch.setattr(wave, '_inputs', lambda _: pytest.fail('worker crossed preflight'))
    with pytest.raises(ValueError, match='FACTORY_REVIEW_MODEL'):
        asyncio.run(wave.execute_wave({'target_profile': wave.BLUEZONE}, tmp_path))


@pytest.mark.parametrize('task_fields, review_model, worker_exit', [
    ({'budget': {'max_turns': 10, 'wall_clock_s': 60}}, None, 69),
    ({}, None, 69),
    ({}, 'review-model', 2),
], ids=['valid-budget', 'omitted-budget', 'omitted-budget-with-models'])
def test_worker_launch_blocks_run_but_keeps_status_and_missing_task_exit(
        tmp_path, monkeypatch, task_fields, review_model, worker_exit):
    from jiuwenswarm.factory.store import Store

    home = tmp_path / 'worker'
    with Store(home) as store:
        store.create_task({'task_id': 'probe-task', 'objective': 'offline launch preflight', **task_fields})
    monkeypatch.setenv('FACTORY_AGENT_OPENAI_BASE_URL', 'https://worker.example/v1')
    monkeypatch.setenv('FACTORY_ACTOR_MODEL', 'actor-model')
    monkeypatch.setenv('FACTORY_SCHEDULER_MODEL', 'scheduler-model')
    monkeypatch.setenv('FACTORY_REVIEW_OPENAI_BASE_URL', 'https://review.example/v1')
    if review_model:
        monkeypatch.setenv('FACTORY_REVIEW_MODEL', review_model)
    command = [operator.sys.executable, '-m', 'jiuwenswarm.factory.operator_entrypoint',
               'launch', 'bluezone-worker', '--', '--home', str(home)]
    for arguments, expected in [(('run', 'probe-task'), worker_exit), (('resume', 'probe-task'), worker_exit),
                                (('status', 'probe-task', '--json'), 0),
                                (('run', 'missing-task'), 2)]:
        result = subprocess.run(command + list(arguments), capture_output=True, text=True, timeout=30)
        assert result.returncode == expected, result.stderr
        if expected == 69:
            assert 'checker model_missing' in result.stderr
            assert 'node-verifier model_missing' in result.stderr
        elif expected == 2 and arguments[1] == 'probe-task':
            assert result.stderr.strip() == 'budget requires positive max_turns and wall_clock_s'
        elif arguments[0] == 'status':
            retained = json.loads(result.stdout)
            if worker_exit == 69:
                assert retained['outcome'] == 'paused'
            assert retained['budget_used']['turns'] == 0
    assert not list(home.glob('sessions/*.jsonl'))


@pytest.mark.parametrize('expected, exit_code, revision_status', [
    (None, 0, 'unavailable'),
    ('a' * 40, 69, 'unavailable'),
])
def test_legacy_studio_response_only_establishes_reachability(capsys, monkeypatch, expected, exit_code, revision_status):
    monkeypatch.setattr(operator, '_request', lambda *a, **kw: ProbeResponse(200, {'ready_for_live': True}))
    args = ['smoke', 'studio', 'access', '--url', 'http://127.0.0.1:5175']
    if expected is not None:
        args += ['--expect-revision', expected]
    assert operator.main(args) == exit_code
    result = receipt(capsys)
    assert result['server_identity'] == 'unavailable'
    assert result['server_revision_status'] == revision_status
    if exit_code:
        assert result['problems'][0]['code'] == 'revision_unavailable'


def test_studio_access_verifies_service_revision_pin(capsys, monkeypatch):
    monkeypatch.setattr(operator, '_request', lambda *a, **kw: ProbeResponse(
        200, {'ready_for_live': True, 'custom_runner_injected': False}, 'a' * 40, 'build_metadata', 'studio.scheduler',
    ))
    assert operator.main(['smoke', 'studio', 'access', '--url', 'http://127.0.0.1:5175',
                          '--expect-revision', 'a' * 40]) == 0
    result = receipt(capsys)
    assert result['server_identity'] == 'studio.scheduler'
    assert result['server_revision_status'] == 'matched'


def test_model_smoke_checks_explicit_alias_and_bridge_revision(capsys, monkeypatch):
    monkeypatch.setenv('FACTORY_REVIEW_OPENAI_BASE_URL', 'https://review.example/v1')
    monkeypatch.setenv('FACTORY_REVIEW_MODEL', 'configured-model')
    monkeypatch.setattr(operator, '_challenge', lambda: 'fixture')
    monkeypatch.setattr(operator, '_request', lambda *a, **kw: ProbeResponse(200, {
        'model': 'provider-model', 'choices': [{'message': {'content': 'fixture'}}],
    }, 'a' * 40, 'build_metadata'))
    command = ['smoke', 'studio', 'checker', '--response-model-alias', 'provider-model']
    assert operator.main([*command, '--expect-revision', 'b' * 40]) == 69
    assert receipt(capsys)['problems'][0]['code'] == 'revision_mismatch'
    assert operator.main([*command, '--expect-revision', 'a' * 40]) == 0
    result = receipt(capsys)
    assert result['bridge_revision_status'] == 'matched'
    assert result['response_model_match'] == 'explicit_alias'


@pytest.mark.parametrize('role', ['actor', 'scheduler'])
def test_verified_proposal_executes_correlated_echo_in_real_deep_agent(capsys, monkeypatch, role):
    from hashlib import sha256

    monkeypatch.setenv('FACTORY_AGENT_OPENAI_BASE_URL', 'http://127.0.0.1:5175/v1')
    monkeypatch.setenv(f'FACTORY_{role.upper()}_MODEL', 'fixture-model')
    monkeypatch.setattr(operator, '_challenge', lambda: 'fixture')
    monkeypatch.setattr(operator, '_request', lambda *a, **kw: ProbeResponse(200, {
        'model': 'fixture-model',
        'choices': [{'message': {'tool_calls': [{
            'id': 'fixture-call',
            'type': 'function',
            'function': {'name': 'factory_operator_probe', 'arguments': '{"challenge":"fixture"}'},
        }]}}],
    }))
    assert operator.main(['smoke', 'studio', role, '--require-tool-execution']) == 0
    result = receipt(capsys)
    assert result['verification'] == 'openai_wire_and_jiuwen_echo'
    assert result['wire_function_proposal'] == result['jiuwen_tool_execution'] == 'observed'
    assert result['jiuwen_tool_receipt'] == {
        'method': 'verified_proposal_replay',
        'call_id_sha256': sha256(b'fixture-call').hexdigest(),
        'result_sha256': sha256(b'fixture').hexdigest(),
    }


def test_required_tool_execution_cannot_pass_on_wire_proposal_alone(capsys, monkeypatch):
    from jiuwenswarm.factory import operator_echo

    async def no_result(*args):
        return None

    monkeypatch.setattr(operator_echo, 'execute_proposal', no_result)
    result = {'role': 'actor', 'receipt_id': 'test', 'wire_function_proposal': 'observed', 'problems': []}
    operator._verify_jiuwen_echo(result, {}, 'fixture')
    assert 'jiuwen_tool_receipt' not in result
    assert result['problems'][0]['code'] == 'jiuwen_tool_execution_unverified'


def test_protected_smoke_does_not_send_key_to_http_tailnet_listener(capsys, monkeypatch):
    monkeypatch.setenv('COCKPIT_OPERATOR_TOKEN', 'fixture-token')
    monkeypatch.setattr(operator, '_request', lambda *a, **kw: pytest.fail('unexpected network'))
    assert operator.main(['smoke', 'cockpit', 'access', '--url', 'http://100.64.0.1:19210',
                          '--require-auth']) == 69
    assert receipt(capsys)['problems'][0]['code'] == 'cockpit_https_required'


def test_request_process_wall_deadline_and_private_input(monkeypatch):
    from jiuwenswarm.factory import operator_http

    def stalled(args, **kwargs):
        assert args == [operator.sys.executable, '-m', 'jiuwenswarm.factory.operator_http']
        assert kwargs['timeout'] == MODEL_DEADLINE
        assert json.loads(kwargs['input'])['bearer'] == 'fixture-private-key'
        raise subprocess.TimeoutExpired(args, kwargs['timeout'])

    monkeypatch.setattr(operator_http.subprocess, 'run', stalled)
    with pytest.raises(operator_http.ProbeError, match='route_timeout'):
        operator_http.request('https://worker.example/v1', deadline=MODEL_DEADLINE, bearer='fixture-private-key')


async def test_http_probe_caps_response_bytes(monkeypatch):
    import httpx
    from jiuwenswarm.factory import operator_http

    class Oversized(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(3):
                yield b' ' * (operator_http.MAX_RESPONSE_BYTES // 2)

    monkeypatch.setattr(operator_http.httpx, 'AsyncHTTPTransport', lambda **kw: httpx.MockTransport(
        lambda request: httpx.Response(200, stream=Oversized()),
    ))
    with pytest.raises(operator_http.ProbeError, match='response_too_large'):
        await operator_http._request_async('http://127.0.0.1:5175', deadline=8)

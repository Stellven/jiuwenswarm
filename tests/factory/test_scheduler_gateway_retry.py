"""Exercise Scheduler gateway failures with the SDK, ASGI bridge and native stdio peer."""
import hashlib
import json
import subprocess
import sys

import httpx
import pytest

from fixtures.codex_actor51_stdio import FINAL, MODEL, PROPOSAL
from jiuwenswarm.factory import run_pause, scheduler, scheduler_agent
from jiuwenswarm.factory.controller import Controller
from jiuwenswarm.factory.scheduler_progress import CLIENT_REQUEST_HEADER
from jiuwenswarm.factory.store import Store
from jiuwenswarm.factory.taskgraph import operator_patch
from test_actor51_codex_reply import TOKEN, check_link, offline_bridge  # noqa: F401 - fixture
from test_codex_capacity_fallback import ALTERNATES, CHAIN, OVERLOAD
from test_scheduler_deadline_replay import NODE, TASK, drive


PRE_SUBMISSION = 'model_unavailable_before_submission'


def intercept_sdk(monkeypatch, intercept):
    fixture_transport = httpx.AsyncClient._transport_for_url(None)
    sent = []

    async def deliver(request):
        sent.append((bytes(request.content), request.headers[CLIENT_REQUEST_HEADER]))
        return await intercept(request, fixture_transport, len(sent))

    mock = httpx.MockTransport(deliver)
    monkeypatch.setattr(httpx.AsyncClient, '_transport_for_url', lambda *_: mock)
    return sent


@pytest.mark.parametrize('offline_bridge', [CHAIN], indirect=True)
@pytest.mark.parametrize('prior_tool', [False, True], ids=['initial', 'after-tool'])
@pytest.mark.parametrize('status', [429, 500, 502, 503, 504])
async def test_gateway_rewrite_of_committed_model_reply(offline_bridge, tmp_path, monkeypatch, status, prior_tool):
    bridge = offline_bridge
    bridge.scenario(([PROPOSAL] if prior_tool else []) + [FINAL, PROPOSAL, FINAL])
    home = tmp_path / 'factory'
    midpoint = 2 if prior_tool else 1
    private_gateway_body = 'fixture-gateway-private-response'

    async def rewrite(request, transport, ordinal):
        response = await transport.handle_async_request(request)
        if ordinal == midpoint:
            assert response.status_code == 200
            return httpx.Response(status, json={'error': {'message': private_gateway_body}})
        return response

    sent = intercept_sdk(monkeypatch, rewrite)
    calls = await drive(home, bridge, monkeypatch)
    attempts = bridge.attempts()
    models = [row['model'] for row in bridge.native('turn/start')]
    assert len(sent) == len(attempts) == len(models) == midpoint, (
        f'SDK requests={len(sent)}, native starts={len(models)}, effects={len(bridge.effects())}, '
        f'identical resend={len(sent) > midpoint and sent[midpoint - 1][0] == sent[midpoint][0]}'
    )
    assert models == [MODEL] * midpoint
    assert bridge.effects() == [{'effect': 'fixture_lookup'}] * int(prior_tool)
    assert len({row['turn_id'] for row in attempts}) == midpoint
    for (body, client_id), (_, response, digest), receipt in zip(sent, bridge.packets, attempts, strict=True):
        assert receipt['client_request_id'] == client_id
        assert receipt['input_sha256'] == digest == hashlib.sha256(body).hexdigest()
        assert receipt['request_id'] == receipt['response_id'] == response.headers['x-request-id']
        assert receipt['response_sha256'] == hashlib.sha256(response.content).hexdigest()
        assert receipt['native_turn_status'] == 'completed'
        assert receipt['selected_model'] == receipt['requested_model'] == receipt['resolved_model'] == MODEL
    assert attempts[-1]['outcome'] == 'stop'
    [(attempt, code, token)] = calls
    assert (attempt, code) == (1, 76)
    session = (home / 'sessions' / f'{TASK}.scheduler.jsonl').read_text()
    assert private_gateway_body not in session
    [detail] = [event['detail'] for line in session.splitlines() if
                (event := json.loads(line)).get('event_type') == 'chat.error']
    assert 'model delivery could not be confirmed' in detail

    tool_receipts = {p.stem: p.read_bytes() for p in (bridge.root / 'receipts').rglob('*.json')}
    if prior_tool:
        assert list(tool_receipts) == [check_link(bridge)['_receipt_ref']['tool_call_id']]
    else:
        assert not tool_receipts
    with Store(home) as store:
        [ended] = scheduler.turn_outcomes(store, TASK)
        assert list(scheduler._turns(store, TASK)) == [ended['turn_id']] == [token.split('.')[0]]
        assert ended['outcome'] == ended['failure_classification'] == 'model_delivery_unknown'
        assert ended['client_request_ids'] == [attempts[-1]['client_request_id']]
        assert ended['tool_call_ids'] == list(tool_receipts)
        pause = run_pause.current(store, TASK)
        assert pause['by'] == 'scheduler' and ended['obs_id'] in pause['reason']

    resumed = subprocess.run(
        [sys.executable, '-m', 'jiuwenswarm.factory.cli', '--home', str(home), 'resume', TASK,
         'Ordinary resume', '--no-run'], capture_output=True, text=True, timeout=15,
    )
    assert resumed.returncode == 2 and 'Reconcile Scheduler turn' in resumed.stderr
    with Store(home) as store:
        controller = Controller(store=store, grants=['process.exec'], scheduler=lambda *_: pytest.fail('replayed'))
        assert scheduler.reconcile_turns(store, TASK) == []
        assert run_pause.current(store, TASK) == pause
        operator_patch(store, TASK, 'hold', NODE, 'Reconcile retained dispatch evidence')
        controller.lift_pause(TASK, 'Reconciled dispatch and held the fixture node')
        assert scheduler.reconcile_turns(store, TASK) == []
        assert run_pause.current(store, TASK) is None
        assert not controller._run_scheduler_node(TASK, controller._load(TASK), NODE)
        assert scheduler.turn_outcomes(store, TASK) == [ended]
    assert bridge.attempts() == attempts
    assert {p.stem: p.read_bytes() for p in (bridge.root / 'receipts').rglob('*.json')} == tool_receipts


@pytest.mark.parametrize('offline_bridge', [CHAIN], indirect=True)
async def test_scheduler_process_logs_hide_gateway_payloads(offline_bridge, tmp_path, monkeypatch, capfd):
    bridge = offline_bridge
    bridge.scenario([PROPOSAL, FINAL])
    home = tmp_path / 'factory'
    query_marker = 'fixture-private-scheduler-query'
    gateway_marker = 'fixture-private-gateway-response'
    query = scheduler_agent.query

    def fixture_query(*args):
        return json.dumps(dict(json.loads(query(*args)), fixture_message=query_marker))

    monkeypatch.setattr(scheduler_agent, 'query', fixture_query)

    async def rewrite(request, transport, ordinal):
        response = await transport.handle_async_request(request)
        if ordinal == 2:
            assert response.status_code == 200
            return httpx.Response(502, json={'error': {'message': f'{gateway_marker} {TOKEN}'}})
        return response

    sent = intercept_sdk(monkeypatch, rewrite)
    [(attempt, code, _)] = await drive(home, bridge, monkeypatch)
    assert (attempt, code) == (1, 76)
    assert len(sent) == len(bridge.native('turn/start')) == 2
    assert all(query_marker.encode() in body for body, _ in sent)
    assert bridge.effects() == [{'effect': 'fixture_lookup'}]
    [receipt] = (bridge.root / 'receipts').rglob('*.json')
    with Store(home) as store:
        [ended] = scheduler.turn_outcomes(store, TASK)
        assert ended['tool_call_ids'] == [receipt.stem] == [check_link(bridge)['_receipt_ref']['tool_call_id']]
        assert ended['client_request_ids'] == [sent[-1][1]]

    captured = capfd.readouterr()
    process_logs = captured.out + captured.err
    markers = {'query': query_marker, 'gateway response': gateway_marker, 'echoed token': TOKEN}
    assert not [label for label, marker in markers.items() if marker in process_logs]


@pytest.mark.parametrize('offline_bridge', [CHAIN], indirect=True)
@pytest.mark.parametrize('variant', [
    'wrong-status', 'contradictory-400', 'wrong-message', 'partial', 'flat', 'duplicate-json', 'content-type',
    'missing-id', 'foreign-id', 'duplicate-id', 'body-id', 'wrong-client-id', 'duplicate-client-id',
    'veto', 'duplicate-veto', 'coalesced-veto', 'invalid-veto',
])
async def test_contradictory_gateway_proof_fails_closed(offline_bridge, tmp_path, monkeypatch, variant):
    bridge = offline_bridge
    bridge.scenario([FINAL, PROPOSAL])
    home = tmp_path / 'factory'

    async def rewrite(request, transport, ordinal):
        response = await transport.handle_async_request(request)
        if ordinal != 1:
            return response
        identity = response.headers['x-request-id']
        error = {'code': PRE_SUBMISSION, 'message': PRE_SUBMISSION}
        body = {'error': error}
        headers = [('x-request-id', identity), ('content-type', 'application/json')]
        if variant == 'wrong-message':
            error['message'] = 'Gateway rewrote the response'
        elif variant == 'partial':
            del error['message']
        elif variant == 'flat':
            body = error
        elif variant == 'content-type':
            headers.append(('content-type', 'text/plain'))
        elif variant == 'missing-id':
            headers.pop(0)
        elif variant == 'foreign-id':
            headers[0] = ('x-request-id', 'gateway-request-id')
        elif variant == 'duplicate-id':
            headers.append(('X-Request-Id', identity))
        elif variant == 'body-id':
            body['id'] = 'chatcmpl-' + 'b' * 32
        elif variant == 'wrong-client-id':
            headers.append((CLIENT_REQUEST_HEADER, 'a' * 32))
        elif variant == 'duplicate-client-id':
            headers.extend([(CLIENT_REQUEST_HEADER, request.headers[CLIENT_REQUEST_HEADER])] * 2)
        elif variant == 'veto':
            headers.append(('x-should-retry', 'false'))
        elif variant == 'duplicate-veto':
            headers.extend([('x-should-retry', 'true'), ('X-Should-Retry', 'true')])
        elif variant == 'coalesced-veto':
            headers.append(('x-should-retry', 'true, false'))
        elif variant == 'invalid-veto':
            headers.append(('x-should-retry', ''))
        content = json.dumps(body)
        if variant == 'duplicate-json':
            content = content.replace('"error": {', '"error": {"code": "model_delivery_unknown", ', 1)
        status = {'wrong-status': 502, 'contradictory-400': 400}.get(variant, 503)
        return httpx.Response(status, headers=headers, content=content)

    sent = intercept_sdk(monkeypatch, rewrite)
    [(attempt, code, _)] = await drive(home, bridge, monkeypatch)
    assert (attempt, code) == (1, 76)
    assert len(sent) == len(bridge.native('turn/start')) == 1
    assert bridge.effects() == []
    with Store(home) as store:
        [ended] = scheduler.turn_outcomes(store, TASK)
        assert ended['outcome'] == 'model_delivery_unknown'
        assert ended['client_request_ids'] == [sent[0][1]]
        assert ended['obs_id'] in run_pause.current(store, TASK)['reason']


@pytest.mark.parametrize('offline_bridge', [CHAIN], indirect=True)
@pytest.mark.parametrize(('prior_tool', 'exhausted', 'retry_header'), [
    (False, False, False), (True, False, True), (False, True, False), (True, True, False),
])
async def test_real_presubmit_proof_only_retries_the_individual_call(
    offline_bridge, tmp_path, monkeypatch, prior_tool, exhausted, retry_header,
):
    bridge = offline_bridge
    home = tmp_path / 'factory'
    monkeypatch.setenv('FACTORY_TRANSPORT_MAX_RETRIES', '2')
    bridge.scenario(([PROPOSAL] if prior_tool else []) + [FINAL], accounts=(
        (['ready'] if prior_tool else []) + ['pre_disconnect'] * (3 if exhausted else 1) + ['ready']
    ))

    async def deliver(request, transport, _ordinal):
        response = await transport.handle_async_request(request)
        if retry_header and response.status_code == 503:
            response.headers['x-should-retry'] = 'true'
            response.headers[CLIENT_REQUEST_HEADER] = request.headers[CLIENT_REQUEST_HEADER]
        return response

    sent = intercept_sdk(monkeypatch, deliver)
    [(attempt, code, _)] = await drive(home, bridge, monkeypatch)
    assert (attempt, code) == (1, 75 if exhausted else 0)
    assert [r.status_code for _, r, _ in bridge.packets] == (
        [200] * int(prior_tool) + ([503] * 3 if exhausted else [503, 200])
    )
    assert [row['model'] for row in bridge.native('turn/start')] == [MODEL] * (int(prior_tool) + int(not exhausted))
    assert bridge.effects() == [{'effect': 'fixture_lookup'}] * int(prior_tool)
    assert len({body for body, _ in sent[int(prior_tool):]}) == 1
    assert len({client_id for _, client_id in sent}) == len(sent)
    for (_, client_id), (_, response, _), receipt in zip(sent, bridge.packets, bridge.attempts(), strict=True):
        assert receipt['client_request_id'] == client_id
        if response.status_code == 503:
            assert receipt['outcome'] == PRE_SUBMISSION and receipt['turn_id'] is None
            assert receipt['response_sha256'] == hashlib.sha256(response.content).hexdigest()
    with Store(home) as store:
        [ended] = scheduler.turn_outcomes(store, TASK)
        if exhausted and prior_tool:
            assert ended['outcome'] == 'model_delivery_unknown' and ended['client_request_ids'] == []
            [tool_id] = ended['tool_call_ids']
            assert tool_id == check_link(bridge)['_receipt_ref']['tool_call_id']
            with pytest.raises(ValueError, match='Reconcile Scheduler turn'):
                run_pause.resume(store, TASK, 'Ordinary resume')
        elif exhausted:
            assert ended['outcome'] == 'transient_transport'
            assert run_pause.current(store, TASK)
            assert run_pause.resume(store, TASK, 'Bridge restored')['action'] == 'resume'
        else:
            assert ended['outcome'] == 'missing_final'
            assert run_pause.current(store, TASK) is None


@pytest.mark.parametrize('offline_bridge', [CHAIN], indirect=True)
@pytest.mark.parametrize('prior_tool', [False, True], ids=['initial', 'after-tool'])
async def test_real_bridge_veto_preserves_prior_native_attempt(offline_bridge, tmp_path, monkeypatch, prior_tool):
    bridge = offline_bridge
    bridge.scenario(([PROPOSAL] if prior_tool else []) + [OVERLOAD, FINAL],
                    accounts=(['ready'] if prior_tool else []) + ['ready', 'pre_disconnect'])
    home = tmp_path / 'factory'
    [(attempt, code, _)] = await drive(home, bridge, monkeypatch)
    assert (attempt, code) == (1, 76)
    assert len(bridge.packets) == 1 + int(prior_tool)
    _, response, _ = bridge.packets[-1]
    assert response.status_code == 503 and response.headers['x-should-retry'] == 'false'
    assert response.json()['error']['code'] == PRE_SUBMISSION
    assert [row['model'] for row in bridge.native('turn/start')] == [MODEL] * (1 + int(prior_tool))
    assert bridge.effects() == [{'effect': 'fixture_lookup'}] * int(prior_tool)
    eligible, vetoed = bridge.attempts()[int(prior_tool):]
    assert (eligible['selected_model'], eligible['fallback_eligibility']) == (MODEL, 'eligible')
    assert (vetoed['selected_model'], vetoed['outcome']) == (ALTERNATES[0], PRE_SUBMISSION)
    assert eligible['client_request_id'] == vetoed['client_request_id']
    with Store(home) as store:
        [ended] = scheduler.turn_outcomes(store, TASK)
        assert ended['outcome'] == ended['failure_classification'] == 'model_delivery_unknown'
        assert ended['client_request_ids'] == [vetoed['client_request_id']]
        assert ended['tool_call_ids'] == ([check_link(bridge)['_receipt_ref']['tool_call_id']] if prior_tool else [])
        assert ended['obs_id'] in run_pause.current(store, TASK)['reason']


@pytest.mark.parametrize('offline_bridge', [CHAIN], indirect=True)
@pytest.mark.parametrize('prior_tool', [False, True], ids=['initial', 'after-tool'])
async def test_connection_and_pool_failures_are_retried_before_submit(offline_bridge, tmp_path, monkeypatch, prior_tool):
    bridge = offline_bridge
    bridge.scenario(([PROPOSAL] if prior_tool else []) + [FINAL])
    home = tmp_path / 'factory'
    failures = [httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout]

    async def deliver(request, transport, ordinal):
        index = ordinal - int(prior_tool) - 1
        if 0 <= index < len(failures):
            raise failures[index]('Fixture did not obtain a connection', request=request)
        return await transport.handle_async_request(request)

    sent = intercept_sdk(monkeypatch, deliver)
    [(attempt, code, _)] = await drive(home, bridge, monkeypatch)
    assert (attempt, code) == (1, 0)
    assert len(sent) == len(failures) + 1 + int(prior_tool)
    assert len({body for body, _ in sent[int(prior_tool):]}) == 1
    dispatched = sent[:int(prior_tool)] + sent[-1:]
    assert [r['client_request_id'] for r in bridge.attempts()] == [client_id for _, client_id in dispatched]
    assert [row['model'] for row in bridge.native('turn/start')] == [MODEL] * (1 + int(prior_tool))
    assert bridge.effects() == [{'effect': 'fixture_lookup'}] * int(prior_tool)
    with Store(home) as store:
        [ended] = scheduler.turn_outcomes(store, TASK)
        assert ended['outcome'] == 'missing_final' and run_pause.current(store, TASK) is None


@pytest.mark.parametrize('offline_bridge', [CHAIN], indirect=True)
async def test_read_failure_with_connection_cause_cannot_retry(offline_bridge, tmp_path, monkeypatch):
    bridge = offline_bridge
    bridge.scenario([FINAL, PROPOSAL])
    home = tmp_path / 'factory'

    async def deliver(request, transport, ordinal):
        response = await transport.handle_async_request(request)
        if ordinal == 1:
            assert response.status_code == 200
            raise httpx.ReadError('Fixture lost the committed reply', request=request) from httpx.ConnectError(
                'Connection failure while recovering the response', request=request,
            )
        return response

    sent = intercept_sdk(monkeypatch, deliver)
    [(attempt, code, _)] = await drive(home, bridge, monkeypatch)
    assert (attempt, code) == (1, 76)
    assert len(sent) == len(bridge.native('turn/start')) == 1
    assert bridge.effects() == []

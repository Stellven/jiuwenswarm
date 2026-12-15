"""Exercise Factory Actor and Checker against the actual bridge and an offline native peer."""

from contextlib import redirect_stdout
from dataclasses import dataclass
import hashlib
import io
import json
from pathlib import Path
import shlex
import sqlite3
import sys

import httpx
import pytest
import pytest_asyncio

from jiuwenswarm.factory import agent_runtime, cli, operator_notes, run_pause, scheduler
from jiuwenswarm.factory.controller import Controller
from jiuwenswarm.factory.node_check import default_reviewer, NodeChecks, PermanentReviewError, _checked_role_reply
from jiuwenswarm.factory.taskgraph import operator_patch
from jiuwenswarm.server.runtime.codex_subscription.factory_api import create_app
from jiuwenswarm.server.runtime.codex_subscription.service import SubscriptionService

from fixtures.codex_actor51_stdio import (
    ARG_MARKER, FINAL, MODEL, PROMPT_MARKER, PROPOSAL, RECEIPT_MARKER, REPLIES, VERDICT,
)
from test_scheduler_runtime_v2 import CC, decide, proposal, ScriptedReview, write_task

TOKEN = 'actor51-local-fixture-token'
ENDPOINT = 'http://127.0.0.1:5175/v1'
FIXTURE = Path(__file__).parent / 'fixtures/codex_actor51_stdio.py'
ALTERNATES = ('gpt-6.2-astra', 'gpt-6.1-sol')
PROVIDER_MARKER = 'PRIVATE_FIXTURE_PROVIDER_MESSAGE: serverOverloaded (synthetic capacity text)'


def failed_native_turn(info, *, status='failed'):
    # Synthetic terminal notifications follow the Codex 0.175.0 TurnError schema.
    return {'status': status, 'error': {
        'codexErrorInfo': info, 'message': PROVIDER_MARKER, 'additionalDetails': PROMPT_MARKER,
    }}


def rows(path):
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


@dataclass
class Bridge:
    root: Path
    mcp: Path
    packets: list
    timings: list
    fallback_models: tuple

    def scenario(self, replies=(), **options):
        (self.root / 'scenario.json').write_text(json.dumps(
            dict(replies=list(replies), models=[MODEL, *self.fallback_models], **options)))

    def native(self, name):
        return [row for row in rows(self.root / 'native.jsonl') if row['method'] == name]

    def effects(self):
        return rows(self.root / 'effects.jsonl')

    def attempts(self):
        from contextlib import closing
        with closing(sqlite3.connect(self.root / 'attempts.sqlite')) as db:
            return [json.loads(receipt) for receipt, in db.execute('SELECT receipt FROM attempts ORDER BY rowid')]


@pytest_asyncio.fixture
async def offline_bridge(tmp_path, monkeypatch, request):
    root = tmp_path / 'profile'
    root.mkdir()
    native = tmp_path / 'fixture-codex'
    native.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(FIXTURE))} "$@"\n')
    native.chmod(0o700)
    mcp = tmp_path / 'fixture.toml'
    args = [str(FIXTURE), 'mcp', str(root / 'effects.jsonl')]
    mcp.write_text(
        '[mcp_servers.cc]\ncommand = ' + json.dumps(sys.executable) + '\nargs = ' + json.dumps(args)
        + '\n[mcp_servers.cc.env]\nFACTORY_WORKSPACE = ' + json.dumps(str(tmp_path))
        + '\nFACTORY_RECEIPT_DIR = ' + json.dumps(str(root / 'receipts')) + '\n'
    )
    config = getattr(request, 'param', {})
    fallback_models = config.get('fallback_models', ())
    bridge = Bridge(root, mcp, [], [], fallback_models)
    owner = SubscriptionService(root)

    def observe(row):
        if config.get('fail_timings'):
            raise OSError('Scripted timing sink failure')
        with (root / 'bridge-timings.jsonl').open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(row, separators=(',', ':')) + '\n')
        bridge.timings.append(row)

    fallback = {}
    if config and not config.get('timings_only'):
        from jiuwenswarm.server.runtime.codex_subscription.factory_api import AttemptLedger
        ledger = AttemptLedger(root / 'attempts.sqlite')

        def record_attempt(receipt):
            if receipt['attempt'] == config.get('fail_attempt'):
                raise sqlite3.OperationalError('Scripted receipt transaction failure')
            ledger(receipt)

        fallback = dict(fallback_models=fallback_models, record_attempt=record_attempt)
    asgi = httpx.ASGITransport(app=create_app(owner.invoke_governed, model=MODEL, token=TOKEN,
                                            observe=observe, **fallback))

    async def send(request):
        assert str(request.url) == ENDPOINT + '/chat/completions'
        response = await asgi.handle_async_request(request)
        await response.aread()
        bridge.packets.append((json.loads(request.content), response, hashlib.sha256(request.content).hexdigest()))
        return response

    transport = httpx.MockTransport(send)
    monkeypatch.setattr(httpx.AsyncClient, '_transport_for_url', lambda *_: transport)
    monkeypatch.setenv('JIUWENSWARM_CODEX_BIN', str(native))
    monkeypatch.delenv('JIUWENSWARM_CODEX_AGENT', raising=False)
    monkeypatch.delenv('JIUWENSWARM_GOVERNED_REASONING_EFFORT', raising=False)
    monkeypatch.delenv('AI4R_PILOT_BUDGET_DIRECTORY', raising=False)
    monkeypatch.setenv(agent_runtime.BASE_URL, ENDPOINT)
    monkeypatch.setenv('FACTORY_ACTOR_MODEL', MODEL)
    monkeypatch.setenv('FACTORY_SCHEDULER_MODEL', MODEL)
    monkeypatch.setenv('FACTORY_PLANNER_MODEL', MODEL)
    monkeypatch.setenv('FACTORY_REVIEW_OPENAI_BASE_URL', ENDPOINT)
    monkeypatch.setenv('FACTORY_REVIEW_MODEL', MODEL)
    for role in ('AGENT', 'REVIEW'):
        monkeypatch.delenv(f'FACTORY_{role}_API_KEY_FILE', raising=False)
        monkeypatch.setenv(f'FACTORY_{role}_API_KEY', TOKEN)
    monkeypatch.delenv('FACTORY_REVIEW_CMD', raising=False)
    monkeypatch.setenv('FACTORY_TRANSPORT_MAX_RETRIES', '4')
    monkeypatch.setenv('FACTORY_TRANSPORT_RETRY_BASE_SEC', '0')
    try:
        yield bridge
    finally:
        await owner.transport.close()


async def actor_turn(bridge, turn=51, *, role='actor'):
    from jiuwenswarm.common.schema.agent import AgentRequest
    from jiuwenswarm.common.schema.message import ReqMethod

    request = AgentRequest(request_id=f'fixture-{turn}', channel_id='web', session_id='original',
                           req_method=ReqMethod.CHAT_SEND,
                           params={'query': PROMPT_MARKER, 'mode': 'agent.work.normal', 'factory_turn': turn})
    return [event async for event in agent_runtime.runtime_stream(request, bridge.mcp, role=role)]


def check_link(bridge):
    first, second = bridge.packets[:2]
    assert [item['function']['name'] for item in first[0]['tools']] == ['lookup_fixture', 'cc_read_receipt']
    assistant = next(entry for entry in second[0]['messages'] if entry['role'] == 'assistant')
    tool = next(entry for entry in second[0]['messages'] if entry['role'] == 'tool')
    [call] = first[1].json()['choices'][0]['message']['tool_calls']
    assert call['id'] == assistant['tool_calls'][0]['id'] == tool['tool_call_id']
    assert len(tool['content'].encode()) <= 8192
    return json.loads(tool['content'])


@pytest.mark.asyncio
async def test_valid_actor(offline_bridge):
    bridge = offline_bridge
    bridge.scenario([PROPOSAL, FINAL])
    events = await actor_turn(bridge)
    assert events[-1]['event_type'] == 'chat.final'
    assert bridge.effects() == [{'effect': 'fixture_lookup'}]
    assert [packet[1].status_code for packet in bridge.packets] == [200, 200]
    assert len(bridge.native('turn/completed')) == 2
    assert check_link(bridge)['_compacted']


@pytest.mark.asyncio
async def test_actor_turn_51_after_27_tool_round_trips(offline_bridge):
    bridge = offline_bridge
    bridge.scenario([PROPOSAL] * 27 + [REPLIES['malformed']])
    events = await actor_turn(bridge)
    assert events[-1]['code'] == 'invalid_model_reply'
    assert [packet[1].status_code for packet in bridge.packets] == [200] * 27 + [422]
    assert len(bridge.native('turn/completed')) == 28
    assert bridge.effects() == [{'effect': 'fixture_lookup'}] * 27
    assert len(list((bridge.root / 'receipts').rglob('*.json'))) == 27
    last_request, _, _ = bridge.packets[-1]
    assert len(last_request['messages']) == 56
    assert all(len(row['content'].encode()) <= 8192 for row in last_request['messages'] if row['role'] == 'tool')
    print('Actor turn 51: 27 linked tool receipts, 56 messages at rejection, 28 native completions total')



@pytest.mark.asyncio
@pytest.mark.parametrize(('case', 'subtype'), [
    ('empty', 'blank_reply'), ('blank', 'blank_reply'), ('malformed', 'malformed_json'),
    ('wrong_envelope', 'wrong_envelope_or_action'), ('unknown_action', 'wrong_envelope_or_action'),
    ('args_type', 'invalid_arguments'), ('schema', 'invalid_arguments'),
])
async def test_actor_permanent_rejection(offline_bridge, case, subtype):
    bridge = offline_bridge
    reply = REPLIES[case]
    bridge.scenario([reply])
    events = await actor_turn(bridge)
    [(body, response, request_hash)] = bridge.packets
    [native] = bridge.native('turn/completed')
    [started] = bridge.native('turn/start')
    [timing] = bridge.timings
    error = response.json()['error']
    print(f'{case}: HTTP {response.status_code}, SDK requests={len(bridge.packets)}, '
          f'native completions=1, effects={len(bridge.effects())}, '
          f'Actor code={events[-1].get("code")}, diagnostic={error.get("subtype")}')
    assert body['model'] == MODEL
    assert response.status_code == 422 and response.headers['x-should-retry'] == 'false'
    assert error['code'] == 'invalid_model_reply'
    assert not bridge.effects() and [e['event_type'] for e in events] == ['chat.error']
    assert events[-1]['code'] == 'invalid_model_reply'
    assert error['subtype'] == subtype
    assert events[-1]['request_id'] == timing['request_id'] == response.headers['x-request-id']
    assert timing['response_id'] == timing['request_id']
    assert timing['response_sha256'] == hashlib.sha256(response.content).hexdigest()
    assert timing['input_sha256'] == request_hash
    assert timing['native_input_sha256'] == started['native_sha256']
    assert timing['thread_id'] == native['thread'] and timing['turn_id'] == native['turn']
    assert timing['native_turn_status'] == 'completed'
    encoded = reply.encode('utf-8')
    assert timing['reply_bytes'] == len(encoded) and timing['reply_sha256'] == hashlib.sha256(encoded).hexdigest()
    assert timing['tokens'] == {'prompt_tokens': 87060, 'completion_tokens': 199}
    assert timing['outcome'] == error['code'] and timing['reply_rejection'] == subtype
    assert all(marker not in json.dumps([timing, events, error]) for marker in (
        'PRIVATE_FIXTURE_', TOKEN, 'synthetic@example.invalid',
    ))


@pytest.mark.asyncio
@pytest.mark.parametrize(('case', 'options', 'status', 'code'), [
    ('bearer', {}, 401, 'bridge_auth_required'),
    ('subscription', {'account': 'signed_out'}, 403, 'model_auth_required'),
    ('model_pin', {'model_mismatch': True}, 422, 'model_identity_rejected'),
])
async def test_actor_admission_blocks_before_submission(offline_bridge, monkeypatch, case, options, status, code):
    bridge = offline_bridge
    bridge.scenario([PROPOSAL], **options)
    if case == 'bearer':
        monkeypatch.setenv('FACTORY_AGENT_API_KEY', 'wrong-local-token')
    events = await actor_turn(bridge)
    [(_, response, _)] = bridge.packets
    assert response.status_code == status and response.json()['error']['code'] == code
    assert [event['event_type'] for event in events] == ['chat.error']
    assert not bridge.native('turn/start') and not bridge.effects()
    print(f'Actor {case}: HTTP {status}, SDK requests=1, native completions=0, effects=0')


@pytest.mark.asyncio
@pytest.mark.parametrize('parallel', [1, 2], ids=['serial', 'parallel'])
async def test_rejected_actor_pauses_until_operator_lifts(offline_bridge, store, tmp_path, parallel):
    bridge = offline_bridge
    bridge.scenario([PROPOSAL, REPLIES['schema'], FINAL])
    task, node = 'actor51', 'inspect'
    write_task(store, tmp_path, task, [node], parallel=parallel)
    # A two-turn fixture budget leaves precisely one operator-authorized continuation.
    store._db.execute('UPDATE tasks SET budget=? WHERE task_id=?', (json.dumps({
        'max_turns': 2, 'wall_clock_s': 60,
    }), task))
    assert scheduler.finalize(store, task, node, proposal(node, 'final'), 'Inspect')['admitted']
    operator_patch(store, task, 'hold', 'deliver', 'Keep delivery outside this fixture')
    evidence = store.append_observation(task, dict(values=dict(node_id=node, source=PROMPT_MARKER)))
    checks = NodeChecks(store, reviewer=ScriptedReview(fail_capsule=0))
    passed = decide(checks, task, node, f'cc:{CC}', evidence['obs_id'])
    assert passed['passed']
    checkpoint = store.get_task(task)['current_decision_rev']

    async def stream(request):
        async for event in agent_runtime.runtime_stream(request, bridge.mcp, role='actor'):
            yield event

    def controller():
        return Controller(store=store, grants=['process.exec'], facade=stream)

    ctrl = controller()
    status = await ctrl.run(task)
    journal = store.home / 'sessions' / f'{task}.jsonl'
    starts = [row for row in rows(journal) if row.get('event') == 'turn.start']
    print(f'parallel={parallel}: {status["outcome"]}, charged={status["budget_used"]["turns"]}, '
          f'logical starts={[row["turn"] for row in starts]}, SDK requests={len(bridge.packets)}, '
          f'native completions={len(bridge.native("turn/completed"))}, effects={len(bridge.effects())}')
    assert status['outcome'] == 'paused' and status['budget_used']['turns'] == 1
    assert [row['turn'] for row in starts] == [1]
    assert len(bridge.packets) == len(bridge.native('turn/completed')) == 2
    assert bridge.effects() == [{'effect': 'fixture_lookup'}]
    digest = check_link(bridge)
    receipt = Path(digest['receipt_path'])
    original_bytes = receipt.read_bytes()
    pause = run_pause.current(store, task)
    assert 'invalid_model_reply' in pause['reason']
    assert bridge.timings[-1]['request_id'] in pause['reason']
    assert checks.status(task, node)['node_verification']['signoff_ids'] == {CC: passed['obs_id']}

    recovered = controller()
    assert (await recovered.resume(task))['outcome'] == 'paused'
    assert len(bridge.packets) == 2
    with redirect_stdout(io.StringIO()):
        cli.main(['--home', str(store.home), 'resume', task,
                  'Reconciled the original checkpoint and retained fixture receipt', '--no-run'])
    lift = run_pause.records(store, task)[-1]
    assert lift['by'] == 'operator' and lift['pause'] == pause['obs_id']
    status = await recovered.resume(task)
    assert status['budget_used']['turns'] == 2
    assert len(bridge.packets) == len(bridge.native('turn/completed')) == 3
    assert bridge.packets[-1][1].status_code == 200
    assert bridge.effects() == [{'effect': 'fixture_lookup'}]
    assert receipt.read_bytes() == original_bytes and store.get_task(task)['current_decision_rev'] == checkpoint
    assert checks.status(task, node)['node_verification']['signoff_ids'] == {CC: passed['obs_id']}
    starts = [row for row in rows(journal) if row.get('event') == 'turn.start']
    assert [row['turn'] for row in starts] == [1, 2]
    assert starts[0]['session_id'] != starts[1]['session_id']
    assert passed['obs_id'] in starts[1]['query']
    print(f'parallel={parallel}: operator lift linked, one new completion, receipt and checkpoint retained')


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['valid', 'blank', 'bridge_auth', 'native_auth', 'model_mismatch', 'pre_submit'])
async def test_checker_route(offline_bridge, monkeypatch, case):
    bridge = offline_bridge
    if case == 'bridge_auth':
        monkeypatch.setenv('FACTORY_REVIEW_API_KEY', 'wrong-local-token')
    options = {'native_auth': {'account': 'signed_out'}, 'model_mismatch': {'model_mismatch': True},
               'pre_submit': {'account': 'pre_disconnect'}}
    bridge.scenario([REPLIES['blank'] if case == 'blank' else json.dumps(VERDICT)],
                    review='checker', **options.get(case, {}))
    reviewer = default_reviewer()
    if case == 'valid':
        reply = await reviewer._invoke(PROMPT_MARKER, 'checker', 'checker-fixture')
        assert _checked_role_reply(reply, 'checker', {}) == (VERDICT, True)
        expected_status = 200
    else:
        from jiuwenswarm.factory.node_check import TransientTransportError
        with pytest.raises(TransientTransportError if case == 'pre_submit' else PermanentReviewError):
            await reviewer._invoke(PROMPT_MARKER, 'checker', 'checker-fixture')
        expected_status = {'blank': 422, 'bridge_auth': 401, 'native_auth': 403,
                           'model_mismatch': 422, 'pre_submit': 503}[case]
    assert [packet[1].status_code for packet in bridge.packets] == [expected_status] * (
        5 if case == 'pre_submit' else 1)
    assert not bridge.packets[0][0].get('tools') and bridge.packets[0][0]['model'] == MODEL
    assert len(bridge.native('turn/completed')) == (1 if case in {'valid', 'blank'} else 0)
    assert not bridge.effects()
    if case == 'blank':
        assert bridge.packets[0][1].json()['error']['subtype'] == 'blank_reply'
    print(f'Checker {case}: HTTP {expected_status}, requests={len(bridge.packets)}, '
          f'native completions={len(bridge.native("turn/completed"))}')


def assert_native_failure(bridge, code, *, status='failed', subtype=None):
    [(body, response, request_hash)] = bridge.packets
    [started] = bridge.native('turn/start')
    [terminal] = bridge.native('turn/completed')
    [receipt] = bridge.timings
    error = {'message': code, 'code': code}
    if subtype:
        error['subtype'] = subtype
    assert response.status_code == 424 and response.json() == {'error': error}
    assert response.headers['x-should-retry'] == 'false'
    assert body['model'] == receipt['model'] == receipt['resolved_model'] == MODEL
    assert receipt['request_id'] == receipt['response_id'] == response.headers['x-request-id']
    assert receipt['response_sha256'] == hashlib.sha256(response.content).hexdigest()
    assert receipt['input_sha256'] == request_hash and receipt['native_input_sha256'] == started['native_sha256']
    assert receipt['thread_id'] == started['thread'] == terminal['thread']
    assert receipt['turn_id'] == started['turn'] == terminal['turn']
    assert receipt['native_turn_status'] == terminal['status'] == status
    assert receipt['runtime_version'] == '0.175.0'
    assert receipt['outcome'] == code and receipt.get('native_error_subtype') == subtype
    assert receipt['tokens'] == {}
    assert all(receipt[key] is None for key in ('reply_bytes', 'reply_sha256', 'reply_rejection',
                                                'provider_request_id'))
    assert not bridge.effects()
    assert 'PRIVATE_FIXTURE_' not in json.dumps([receipt, response.json()])
    return receipt


@pytest.mark.asyncio
@pytest.mark.parametrize(('info', 'status'), [
    (None, 'failed'), ('other', 'failed'), ('policyCapacityUnavailable', 'failed'),
    ({'httpConnectionFailed': {'httpStatusCode': 503}}, 'failed'), ('serverOverloaded', 'interrupted'),
])
async def test_unrelated_native_failure_keeps_delivery_unknown(offline_bridge, info, status):
    bridge = offline_bridge
    bridge.scenario([failed_native_turn(info, status=status), FINAL],
                    unrelated_capacity=failed_native_turn('serverOverloaded'))
    events = await actor_turn(bridge)
    assert [event['code'] for event in events] == ['model_delivery_unknown']
    assert_native_failure(bridge, 'model_delivery_unknown', status=status)
    assert 'PRIVATE_FIXTURE_' not in json.dumps(events)


@pytest.mark.asyncio
@pytest.mark.parametrize('role', ['checker', 'node_verifier'])
async def test_reviewer_stops_after_one_native_capacity_failure(offline_bridge, role):
    bridge = offline_bridge
    bridge.scenario([failed_native_turn('serverOverloaded'), json.dumps(VERDICT)], review=role)
    with pytest.raises(PermanentReviewError, match='model_capacity_unavailable') as caught:
        await default_reviewer()._invoke(PROMPT_MARKER, role, 'capacity-review')
    assert_native_failure(bridge, 'model_capacity_unavailable', subtype='server_overloaded')
    assert 'PRIVATE_FIXTURE_' not in str(caught.value)
    assert not bridge.packets[0][0].get('tools')


@pytest.mark.asyncio
@pytest.mark.parametrize('parallel', [1, 2], ids=['serial', 'parallel'])
@pytest.mark.parametrize('offline_bridge', [{}, {'fallback_models': ALTERNATES}], ids=['disabled', 'exhausted'],
                         indirect=True)
async def test_capacity_pauses_actor_until_explicit_resume(offline_bridge, store, tmp_path, parallel):
    bridge = offline_bridge
    models = (MODEL, *bridge.fallback_models)
    native_attempts = len(models)
    bridge.scenario([failed_native_turn('serverOverloaded')] * native_attempts + [FINAL])
    task, node = 'capacity', 'inspect'
    write_task(store, tmp_path, task, [node], parallel=parallel)
    store._db.execute('UPDATE tasks SET budget=? WHERE task_id=?',
                      (json.dumps({'max_turns': 1, 'wall_clock_s': 60}), task))
    assert scheduler.finalize(store, task, node, proposal(node, 'final'), 'Inspect')['admitted']
    operator_patch(store, task, 'hold', 'deliver', 'Keep delivery outside this fixture')
    evidence = store.append_observation(task, dict(values=dict(node_id=node, source=PROMPT_MARKER)))
    reviews = ScriptedReview(fail_capsule=0)
    checks = NodeChecks(store, reviewer=reviews)
    signed = decide(checks, task, node, f'cc:{CC}', evidence['obs_id'])
    assert signed['passed']
    handoff = checks.status(task, node)['node_verification']
    assert handoff['state'] == 'ready' and handoff['signoff_ids'] == {CC: signed['obs_id']}
    assert handoff['call']['inputs']['candidates']['result']['refs']['evidence_ids'] == [evidence['obs_id']]
    note = operator_notes.publish(store.home, task, 'Check the pending source evidence before node review.', node)
    decision_rev = store.get_task(task)['current_decision_rev']

    def controller():
        return Controller(store=store, grants=['process.exec'],
                          facade=lambda req: agent_runtime.runtime_stream(req, bridge.mcp, role='actor'))

    ctrl = controller()
    status = await ctrl.run(task)
    if bridge.fallback_models:
        [(body, response, _)] = bridge.packets
        assert body['model'] == MODEL and response.headers['x-should-retry'] == 'false'
        assert response.json()['error'] == {
            'code': 'model_capacity_unavailable', 'message': 'model_capacity_unavailable', 'subtype': 'exhausted',
        }
        assert [r['selected_model'] for r in bridge.attempts()] == list(models)
        assert [r['fallback_eligibility'] for r in bridge.attempts()] == ['eligible', 'eligible', 'exhausted']
        assert [r['model'] for r in bridge.native('turn/start')] == list(models)
        [receipt] = bridge.timings
        assert receipt['request_id'] == response.headers['x-request-id']
    else:
        receipt = assert_native_failure(bridge, 'model_capacity_unavailable', subtype='server_overloaded')
    assert status['outcome'] == 'paused' and status['budget_used']['turns'] == 0
    pause = run_pause.current(store, task)
    assert receipt['request_id'] in pause['reason']
    [signal] = [o['values'] for o in store.dump(task)['observations'] if o['kind'] == run_pause.ACTOR_UNAVAILABLE]
    assert signal['turn'] == 1 and signal['node_id'] == node and signal['code'] == 'model_capacity_unavailable'
    assert checks.status(task, node)['node_verification'] == handoff
    assert operator_notes.pending(store.home, task, ctrl._load(task)) == [note]

    recovered = controller()
    assert (await recovered.resume(task))['outcome'] == 'paused'
    assert len(bridge.packets) == 1 and len(bridge.native('turn/start')) == native_attempts
    with redirect_stdout(io.StringIO()):
        cli.main(['--home', str(store.home), 'resume', task, 'Capacity restored in the isolated fixture', '--no-run'])
    lift = run_pause.records(store, task)[-1]
    assert lift['action'] == 'resume' and lift['by'] == 'operator' and lift['pause'] == pause['obs_id']
    status = await recovered.resume(task)
    assert status['budget_used']['turns'] == 1
    assert [packet[1].status_code for packet in bridge.packets] == [424, 200]
    assert all(packet[0]['model'] == MODEL for packet in bridge.packets)
    starts = [row for row in rows(store.home / 'sessions' / f'{task}.jsonl') if row.get('event') == 'turn.start']
    assert [row['turn'] for row in starts] == [1, 2] and starts[0]['session_id'] != starts[1]['session_id']
    assert all(part in starts[1]['query'] for part in (signed['obs_id'], evidence['obs_id'], note['text']))
    assert len(bridge.native('turn/start')) == len(bridge.native('turn/completed')) == native_attempts + 1
    assert bridge.timings[1]['turn_id'] != receipt['turn_id']
    assert checks.status(task, node)['node_verification'] == handoff
    assert store.get_task(task)['current_decision_rev'] == decision_rev
    assert [role for role, _ in reviews.calls] == ['checker'] and not bridge.effects()

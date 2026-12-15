"""Offline model-bridge fault injection at the Factory turn boundary."""
import asyncio
import json
from types import SimpleNamespace
import uuid

import httpx
from mcp.types import CallToolResult
import pytest

from jiuwenswarm.factory import agent_runtime, run_pause, scheduler, scheduler_actions, scheduler_agent
from jiuwenswarm.factory.controller import Controller, SCHEDULER_TRIES
from jiuwenswarm.factory.node_check import NodeChecks
from jiuwenswarm.factory.taskgraph import operator_patch

from test_factory_agent_runtime import tool_message
from test_node_finalize import planned  # noqa: F401 - pytest fixture
from test_scheduler_runtime_v2 import CC, ScriptedReview, decide, graph_node, proposal, write_task


@pytest.fixture
def bridge(monkeypatch):
    script, requests = [], []
    monkeypatch.setenv(agent_runtime.BASE_URL, 'https://factory-model.invalid/v1')
    monkeypatch.setenv('FACTORY_SCHEDULER_MODEL', 'scheduler-fixture')
    monkeypatch.setenv('FACTORY_ACTOR_MODEL', 'actor-fixture')
    monkeypatch.setenv('FACTORY_AGENT_API_KEY', 'fixture-key')
    monkeypatch.delenv('FACTORY_AGENT_API_KEY_FILE', raising=False)
    monkeypatch.delenv('FACTORY_TRANSPORT_MAX_RETRIES', raising=False)
    monkeypatch.setenv('FACTORY_TRANSPORT_RETRY_BASE_SEC', '0')

    async def respond(request):
        assert request.url.host == 'factory-model.invalid'
        body = json.loads(request.content)
        requests.append(body)
        step = script.pop(0)
        if callable(step):
            return await step(request)
        if isinstance(step, Exception):
            raise step
        if isinstance(step, httpx.Response):
            return step
        if isinstance(step, int):
            return httpx.Response(step, json={'error': {'message': f'injected bridge HTTP {step}'}})
        finish = 'tool_calls' if 'tool_calls' in step else 'stop'
        return httpx.Response(200, json=dict(
            id=f'fixture-{len(requests)}', object='chat.completion', created=1, model=body['model'],
            choices=[dict(index=0, finish_reason=finish, message=step)]))

    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(httpx.AsyncClient, '_transport_for_url', lambda *_: transport)
    return script, requests


async def timing_write_failure(request):
    from jiuwenswarm.server.runtime.codex_subscription.factory_api import create_app

    dispatches = []

    async def invoke(_texts, **options):
        dispatches.append(options['model'])
        return {'identity': {'effective': 'actor-fixture'}, 'text': '{"content":"Acknowledged."}'}

    def observe(row):
        assert row['outcome'] == 'stop' and row['response_sha256']
        raise OSError('Fixture timing sink unavailable')

    app = create_app(invoke, model='actor-fixture', token='fixture-key', observe=observe)
    response = await httpx.ASGITransport(app=app).handle_async_request(request)
    await response.aread()
    assert response.status_code == 424
    assert response.json()['error']['code'] == 'bridge_provenance_unavailable'
    assert response.headers['x-should-retry'] == 'false'
    assert dispatches == ['actor-fixture']
    return response


@pytest.fixture
def scheduler_runner(monkeypatch):
    """Use the real Scheduler CLI outcome mapping with an in-process mock HTTP transport."""
    def run(home, task, node, attempt, turn, mode='finalize', check_id=None, **_):
        args = ['--home', str(home), '--task', task, '--node', node, '--attempt', str(attempt), '--mode', mode]
        if check_id:
            args.extend(['--check', check_id])
        with monkeypatch.context() as env:
            env.setenv('FACTORY_SCHEDULER_TURN', turn)
            return scheduler_agent.main(args)
    return run


@pytest.fixture
def failed_review(store, tmp_path):
    write_task(store, tmp_path, 'rv', ['inspect'])
    assert scheduler.finalize(store, 'rv', 'inspect', proposal('inspect', 'final'), 'Inspect')['admitted']
    evidence = store.append_observation('rv', dict(values=dict(node_id='inspect', source='pinned fixture')))
    checks = NodeChecks(store, reviewer=ScriptedReview(fail_capsule=0, fail_node=True))
    assert decide(checks, 'rv', 'inspect', f'cc:{CC}', evidence['obs_id'])['passed']
    failure = decide(checks, 'rv', 'inspect', 'node', evidence['obs_id'])
    assert failure['outcome'] == 'fail'
    return failure['obs_id']


def revision(check):
    return tool_message('revision', 'factory.scheduler', 'revise', dict(
        node_id='inspect',
        final=dict(proposal('inspect', 'final'), briefing={'summary': 'Identify the origin of the evidence.'}),
        rationale='Repair the missing evidence origin',
        worker_brief=dict(what_failed='The origin is missing', what_to_change='Identify the source origin',
                          evidence_ids=[check])))


def verified_pre_submission():
    code = 'model_unavailable_before_submission'
    return httpx.Response(503, headers={'x-request-id': f'chatcmpl-{uuid.uuid4().hex}'},
                          json={'error': {'code': code, 'message': code}})


def test_three_verified_503s_during_scheduler_repair_complete_on_attempt_one(
    store, failed_review, bridge, scheduler_runner,
):
    script, requests = bridge
    script.extend([
        tool_message('brief', 'factory.scheduler', 'brief', {'node_id': 'inspect'}),
        *(verified_pre_submission() for _ in range(3)),
        revision(failed_review), dict(role='assistant', content='Revision submitted.'),
    ])
    ctrl = Controller(store=store, scheduler=scheduler_runner)
    state = ctrl._load('rv')
    assert ctrl._revise_failed('rv', state) == ['inspect']

    assert len(requests) == 6 and not script
    tool_messages = [[m for m in request['messages'] if m['role'] == 'tool'] for request in requests[1:5]]
    assert len(tool_messages[0]) == 1 and all(messages == tool_messages[0] for messages in tool_messages)
    ended, = scheduler.turn_outcomes(store, 'rv')
    assert (ended['attempt'], ended['outcome']) == (1, 'revised')
    assert scheduler_actions.failures(store, 'rv') == []
    assert run_pause.current(store, 'rv') is None


def test_scheduler_exhaustion_releases_the_same_logical_attempt(store, failed_review, bridge, scheduler_runner, monkeypatch):
    monkeypatch.setenv('FACTORY_TRANSPORT_MAX_RETRIES', '2')
    script, requests = bridge
    script.extend(verified_pre_submission() for _ in range(3))
    ctrl = Controller(store=store, scheduler=scheduler_runner)
    assert ctrl._revise_failed('rv', ctrl._load('rv')) == ['inspect']
    ended, = scheduler.turn_outcomes(store, 'rv')
    assert ended['outcome'] == ended['failure_classification'] == 'transient_transport'
    assert ended['attempt'] == 1 and len(requests) == 3
    assert run_pause.current(store, 'rv')
    assert not ctrl._load('rv')['revise_tries']
    assert not ctrl._load('rv').get('parallel_stuck')

    ctrl.lift_pause('rv', 'Bridge restored')
    script.extend([revision(failed_review), dict(role='assistant', content='Revision submitted.')])
    assert ctrl._revise_failed('rv', ctrl._load('rv')) == ['inspect']
    assert [(e['attempt'], e['outcome']) for e in scheduler.turn_outcomes(store, 'rv')] == [
        (1, 'transient_transport'), (1, 'revised')]


@pytest.mark.parametrize('parallel', [1, 2], ids=['serial', 'parallel'])
@pytest.mark.parametrize('failure', ['pre_submit', 'lost_response', 'bridge_uncertain', 'gateway_uncertain',
                                     'audit_failure'])
def test_actor_exhaustion_preserves_handoff_and_passing_signoff(store, tmp_path, bridge, monkeypatch, parallel, failure):
    task, node = 'retained', 'inspect'
    write_task(store, tmp_path, task, [node], parallel=parallel)
    assert scheduler.finalize(store, task, node, proposal(node, 'final'), 'Inspect')['admitted']
    operator_patch(store, task, 'hold', 'deliver', 'Hold delivery for this fixture')
    evidence = store.append_observation(task, dict(values=dict(node_id=node, source='pinned fixture')))
    reviewer = ScriptedReview(fail_capsule=0, fail_node=False)
    checks = NodeChecks(store, reviewer=reviewer)
    receipts = []
    definition = SimpleNamespace(name='cc_call', description='Submit the current handoff',
                                 inputSchema={'type': 'object', 'properties': {'cc': {'type': 'string'},
                                              'capability': {'type': 'string'}, 'inputs': {'type': 'object'}}})

    class CheckTool:
        async def call_tool(self, name, args):
            assert name == 'cc_call' and args['capability'] == 'start'
            result = decide(checks, task, node, args['inputs']['output'], evidence['obs_id'])
            assert result['passed'], result
            receipts.append(result['obs_id'])
            return CallToolResult(content=[], structuredContent={'receipt': result['obs_id']})

    async def run(request, _mcp, role, events, settings):
        if receipts:
            progress = json.loads(request.params['query'])['node']['node_verification']
            assert progress['state'] == 'ready' and progress['signoff_ids'] == {CC: receipts[0]}
            assert progress['call']['inputs']['candidates']['result']['refs']['evidence_ids'] == [evidence['obs_id']]
        result = await agent_runtime._invoke_agent(
            settings, role, 'Submit the candidate for review.', 8, CheckTool(), [definition],
            request.params['query'], request.session_id, events, 30)
        events.put_nowait(dict(event_type='chat.final', content=result['output']))

    monkeypatch.setattr(agent_runtime, '_run', run)
    script, requests = bridge
    verified_unavailable = httpx.Response(503, json={'error': {'code': 'model_unavailable_before_submission'}})
    unknown_delivery = httpx.Response(424, headers={'x-should-retry': 'false'},
                                      json={'error': {'code': 'model_delivery_unknown'}})
    if failure == 'pre_submit':
        failures = [httpx.ConnectError('connection unavailable'), httpx.ConnectTimeout('connect timeout'),
                    verified_unavailable, httpx.PoolTimeout('no connection available'),
                    httpx.ConnectError('connection still unavailable')]
        expected_code = 'transient_transport'
    else:
        failures = [{
            'lost_response': httpx.RemoteProtocolError('response lost after submission'),
            'bridge_uncertain': unknown_delivery,
            'gateway_uncertain': httpx.Response(502, headers={'x-should-retry': 'false'},
                                                json={'error': {'message': 'Fixture gateway failure'}}),
            'audit_failure': timing_write_failure,
        }[failure]]
        expected_code = 'model_delivery_unknown'
    script.extend([
        tool_message('signoff', 'factory.node_check', 'start', {'output': f'cc:{CC}'}), *failures,
        tool_message('verify', 'factory.node_check', 'start', {'output': 'node'}),
        dict(role='assistant', content='Handoff complete.'),
    ])
    ctrl = Controller(store=store, grants=['process.exec'],
                      facade=lambda req: agent_runtime.runtime_stream(req, None, role='actor'))
    status = asyncio.run(ctrl.run(task))
    assert status['outcome'] == 'paused' and status['budget_used']['turns'] == 0
    assert len(requests) == 1 + len(failures) and len(script) == 2
    assert requests[1:] == [requests[1]] * len(failures)
    assert scheduler_actions.failures(store, task) == []
    signal, = [o['values'] for o in store.dump(task)['observations'] if o['kind'] == run_pause.ACTOR_UNAVAILABLE]
    assert signal['code'] == expected_code and signal['node_id'] == node
    signoff, = receipts
    assert checks.status(task, node)['node_verification']['signoff_ids'] == {CC: signoff}

    assert asyncio.run(ctrl.resume(task))['outcome'] == 'paused'
    assert len(requests) == 1 + len(failures)
    pause = ctrl.lift_pause(task, 'Reconciled the retained sign-off and confirmed the pending handoff')
    assert pause['action'] == 'resume' and pause['by'] == 'operator'
    asyncio.run(ctrl.resume(task))
    assert len(requests) == 3 + len(failures) and not script
    completed = graph_node(store, task, node)
    assert completed['state'] == 'done' and completed['evidence_ids'] == receipts
    assert receipts[0] == signoff and [role for role, _ in reviewer.calls] == ['checker', 'node_verifier']


def test_http_400_consumes_logical_tries_without_transport_retry(planned, bridge, scheduler_runner):
    script, requests = bridge
    script.extend([400] * SCHEDULER_TRIES)
    ctrl = Controller(store=planned, scheduler=scheduler_runner)
    state = ctrl._load('pf')
    assert ctrl._run_scheduler_node('pf', state, 'integrate')
    assert len(requests) == SCHEDULER_TRIES and not script
    ended = scheduler.turn_outcomes(planned, 'pf')
    assert [e['attempt'] for e in ended] == list(range(1, SCHEDULER_TRIES + 1))
    assert all('failure_classification' not in e for e in ended)
    assert state['finalize_tries']['integrate'] == SCHEDULER_TRIES
    assert state['parallel_stuck']['integrate'] == 'tries'


def test_http_400_after_a_scheduler_tool_does_not_replay_the_turn(planned, bridge, scheduler_runner):
    script, requests = bridge
    script.extend([tool_message('brief', 'factory.scheduler', 'brief', {'node_id': 'integrate'}), 400])
    controller = Controller(store=planned, scheduler=scheduler_runner)
    state = controller._load('pf')
    assert controller._run_scheduler_node('pf', state, 'integrate')
    assert len(requests) == 2 and not script
    assert any(message.get('tool_call_id') == 'brief' for message in requests[-1]['messages'])
    [ended] = scheduler.turn_outcomes(planned, 'pf')
    assert ended['outcome'] == 'model_delivery_unknown'
    assert run_pause.current(planned, 'pf')

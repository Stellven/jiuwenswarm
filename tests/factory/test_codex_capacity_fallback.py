"""Exercise the eligible bridge route through the SDK and native stdio protocol."""

import asyncio
import hashlib
import json
import sys

import pytest

from jiuwenswarm.factory import agent_runtime, ai_planner, run_pause, scheduler, scheduler_actions, scheduler_agent
from jiuwenswarm.factory.controller import Controller
from jiuwenswarm.factory.node_check import PermanentReviewError, _checked_role_reply, default_reviewer
from jiuwenswarm.server.runtime.codex_subscription import factory_api

from test_actor51_codex_reply import ALTERNATES, actor_turn, failed_native_turn, offline_bridge  # noqa: F401
from fixtures.codex_actor51_stdio import FINAL, MODEL, PROMPT_MARKER, PROPOSAL, REPLIES, VERDICT
from test_scheduler_runtime_v2 import write_task


CHAIN = {'fallback_models': ALTERNATES}
OVERLOAD = failed_native_turn('serverOverloaded')


def check_attempts(bridge, expected):
    """Join every attempt to its nominal SDK request and matching native turn."""
    attempts = bridge.attempts()
    assert len(attempts) == len(expected)
    native = {s['turn']: s for s in bridge.native('turn/start')}
    completions = {s['turn']: s for s in bridge.native('turn/completed')}
    assert len(native) == len(completions) == len(attempts)
    counts = dict.fromkeys((packet[1].headers['x-request-id'] for packet in bridge.packets), 0)
    packets = {packet[1].headers['x-request-id']: packet for packet in bridge.packets}
    for receipt, selected in zip(attempts, expected):
        key = receipt['request_id']
        counts[key] += 1
        assert receipt['attempt'] == counts[key]
        body, response, digest = packets[key]
        assert body['model'] == receipt['requested_model'] == receipt['model'] == MODEL
        assert receipt['selected_model'] == receipt['resolved_model'] == selected
        assert receipt['input_sha256'] == digest
        matching = native[receipt['turn_id']]
        assert matching['model'] == selected and matching['thread'] == receipt['thread_id']
        assert matching['native_sha256'] == receipt['native_input_sha256']
        assert completions[receipt['turn_id']]['status'] == receipt['native_turn_status']
        if receipt['fallback_eligibility'] == 'eligible':
            assert receipt['response_id'] is None and receipt['response_sha256'] is None
            assert receipt['reply_sha256'] is None and receipt['tokens'] == {}
        else:
            assert receipt['response_id'] == key
            assert response.json()['model'] == selected
    assert len({r['turn_id'] for r in attempts}) == len(attempts)
    assert 'PRIVATE_FIXTURE_' not in json.dumps(attempts)
    return attempts


@pytest.mark.asyncio
@pytest.mark.parametrize('offline_bridge', [CHAIN], indirect=True)
async def test_primary_success_never_dispatches_an_alternate(offline_bridge):
    bridge = offline_bridge
    bridge.scenario([FINAL])
    assert (await actor_turn(bridge))[-1]['event_type'] == 'chat.final'
    assert [r['outcome'] for r in check_attempts(bridge, [MODEL])] == ['stop']


@pytest.mark.asyncio
@pytest.mark.parametrize('role', ['actor', 'scheduler'])
@pytest.mark.parametrize('offline_bridge', [CHAIN], indirect=True)
async def test_fallback_chain_preserves_repeat_tool_history(offline_bridge, role):
    bridge = offline_bridge
    astra, sol = ALTERNATES
    bridge.scenario([OVERLOAD, OVERLOAD, PROPOSAL, OVERLOAD, PROPOSAL, FINAL])
    assert (await actor_turn(bridge, role=role))[-1]['event_type'] == 'chat.final'
    attempts = check_attempts(bridge, [MODEL, astra, sol, MODEL, astra, MODEL])
    assert [r['fallback_eligibility'] for r in attempts] == [
        'eligible', 'eligible', 'not_capacity', 'eligible', 'not_capacity', 'not_capacity',
    ]
    assert len({r['native_input_sha256'] for r in attempts[:3]}) == 1
    assert attempts[3]['native_input_sha256'] == attempts[4]['native_input_sha256']
    assert [p[1].json()['model'] for p in bridge.packets] == [sol, astra, MODEL]
    assert [p[1].json()['choices'][0]['finish_reason'] for p in bridge.packets] == ['tool_calls', 'tool_calls', 'stop']
    assert bridge.effects() == [{'effect': 'fixture_lookup'}] * 2
    retained_history = bridge.packets[-1][0]['messages']
    sent_calls = [p[1].json()['choices'][0]['message']['tool_calls'][0]['id'] for p in bridge.packets[:2]]
    assert len(set(sent_calls)) == 2
    assert [r['tool_call_id'] for r in retained_history if r['role'] == 'tool'] == sent_calls
    assert [call['id'] for r in retained_history if r['role'] == 'assistant'
            for call in r['tool_calls']] == sent_calls


@pytest.mark.asyncio
@pytest.mark.parametrize('offline_bridge', [CHAIN], indirect=True)
@pytest.mark.parametrize('role', ['planner', 'checker', 'node_verifier'])
async def test_tool_free_consumers_keep_authority_and_actual_identity(offline_bridge, role):
    bridge = offline_bridge
    astra = ALTERNATES[0]
    if role == 'planner':
        text = 'Fixture plan text.'
        bridge.scenario([OVERLOAD, text])
        reply = await ai_planner.default_model_invoke()(PROMPT_MARKER, 'Plan from the fixture evidence')
        assert reply['text'] == text
        assert reply['identity']['requested'] == MODEL and reply['identity']['effective'] == astra
    else:
        verdict = VERDICT if role == 'checker' else {
            'verdict': 'pass', 'outputs': [{'output': 'result', 'status': 'pass', 'evidence': 'fixture receipt'}],
            'issues': [],
        }
        bridge.scenario([OVERLOAD, json.dumps(verdict)], review=role)
        reply = await default_reviewer()._invoke(PROMPT_MARKER, role, 'capacity-review')
        assert _checked_role_reply(reply, role, {'artifacts': {'result': {}}}) == (verdict, True)
    attempts = check_attempts(bridge, [MODEL, astra])
    assert attempts[0]['native_input_sha256'] == attempts[1]['native_input_sha256']
    assert not bridge.packets[0][0].get('tools') and not bridge.effects()


@pytest.mark.asyncio
@pytest.mark.parametrize('offline_bridge', [CHAIN], indirect=True)
@pytest.mark.parametrize('role', ['checker', 'node_verifier'])
async def test_review_exhaustion_stops_at_one_sdk_request(offline_bridge, role):
    bridge = offline_bridge
    bridge.scenario([OVERLOAD] * 3 + [json.dumps(VERDICT)], review=role)
    with pytest.raises(PermanentReviewError, match='model_capacity_unavailable'):
        await default_reviewer()._invoke(PROMPT_MARKER, role, 'capacity-review')
    [(_, response, _)] = bridge.packets
    assert response.status_code == 424 and response.json()['error']['subtype'] == 'exhausted'
    assert response.headers['x-should-retry'] == 'false'
    assert [r['model'] for r in bridge.native('turn/start')] == [MODEL, *ALTERNATES]
    assert [r['fallback_eligibility'] for r in bridge.attempts()] == ['eligible', 'eligible', 'exhausted']


@pytest.mark.asyncio
@pytest.mark.parametrize('offline_bridge', [CHAIN], indirect=True)
async def test_scheduler_exhaustion_pauses_without_spending_another_turn(offline_bridge, store, tmp_path, monkeypatch):
    bridge = offline_bridge
    bridge.scenario([OVERLOAD] * 3 + [FINAL])
    task, node = 'capacity-scheduler', 'inspect'
    write_task(store, tmp_path, task, [node])
    outcome = await scheduler_agent.turn(
        store.home, task, node,
        stream=lambda req: agent_runtime.runtime_stream(req, bridge.mcp, role='scheduler'),
    )
    assert outcome == 'model_capacity_unavailable'

    async def recorded_turn(*_, **__):
        return outcome

    monkeypatch.setattr(scheduler_agent, 'turn', recorded_turn)
    code = await asyncio.to_thread(scheduler_agent.main, ['--home', str(store.home), '--task', task, '--node', node])
    tries = []

    def runner(*_, **kwargs):
        tries.append(kwargs['attempt'])
        return code

    controller = Controller(store=store, grants=['process.exec'], scheduler=runner)
    state = controller._load(task)
    assert controller._run_scheduler_node(task, state, node)
    [ended] = scheduler.turn_outcomes(store, task)
    assert ended['outcome'] == ended['failure_classification'] == outcome
    assert tries == [1] and not state['finalize_tries'] and run_pause.current(store, task)
    monkeypatch.setattr(scheduler_actions, 'run_replans', lambda *_: pytest.fail('Replan ran during capacity pause'))
    assert controller._scheduler_requests(task, state) == ([], [])
    assert (await controller.resume(task))['outcome'] == 'paused'
    assert len(bridge.packets) == 1 and len(bridge.native('turn/start')) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize('offline_bridge', [CHAIN], indirect=True)
@pytest.mark.parametrize(('failure', 'status', 'outcome'), [
    ('unknown', 424, 'model_delivery_unknown'),
    ('rejected', 422, 'invalid_model_reply'),
    ('later_503', 503, 'model_delivery_unknown'),
])
async def test_scheduler_pauses_without_replaying_an_earlier_effect(
        offline_bridge, tmp_path, monkeypatch, failure, status, outcome):
    bridge = offline_bridge
    if failure == 'later_503':
        bridge.scenario([PROPOSAL, OVERLOAD, PROPOSAL, FINAL],
                        accounts=['ready', 'ready', 'pre_disconnect', 'ready'])
    else:
        failed = failed_native_turn('other') if failure == 'unknown' else REPLIES['malformed']
        bridge.scenario([PROPOSAL, failed, PROPOSAL, FINAL])
    monkeypatch.setattr(scheduler_agent, 'configure', lambda *_: bridge.mcp)
    real_turn = scheduler_agent.turn
    loop = asyncio.get_running_loop()

    async def same_loop(*args, **kwargs):
        return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(real_turn(*args, **kwargs), loop))

    monkeypatch.setattr(scheduler_agent, 'turn', same_loop)
    task, node = 'scheduler-effect', 'inspect'
    calls = []

    def runner(home, task_id, node_id, *, attempt, **_):
        calls.append(attempt)
        return scheduler_agent.main(['--home', str(home), '--task', task_id, '--node', node_id,
                                     '--attempt', str(attempt)])

    def drive():
        from jiuwenswarm.factory.store import Store

        with Store(tmp_path / 'factory') as store:
            write_task(store, tmp_path, task, [node])
            controller = Controller(store=store, grants=['process.exec'], scheduler=runner)
            state = controller._load(task)
            assert controller._run_scheduler_node(task, state, node)
            assert calls == [1]
            [ended] = scheduler.turn_outcomes(store, task)
            assert ended['outcome'] == ended['failure_classification'] == outcome
            assert run_pause.current(store, task)
            assert asyncio.run(controller.resume(task))['outcome'] == 'paused'

    await asyncio.to_thread(drive)
    assert calls == [1] and bridge.effects() == [{'effect': 'fixture_lookup'}]
    [(_, first, _), (history, last, _)] = bridge.packets
    assert [first.status_code, last.status_code] == [200, status]
    assert last.headers['x-should-retry'] == 'false'
    call_id = first.json()['choices'][0]['message']['tool_calls'][0]['id']
    assert [m['tool_call_id'] for m in history['messages'] if m['role'] == 'tool'] == [call_id]
    assert [row['model'] for row in bridge.native('turn/start')] == [MODEL, MODEL]
    assert bridge.attempts()[-1]['response_sha256'] == hashlib.sha256(last.content).hexdigest()


@pytest.mark.asyncio
@pytest.mark.parametrize('offline_bridge', [CHAIN], indirect=True)
@pytest.mark.parametrize(('case', 'status', 'code', 'eligibility'), [
    ('delta', 424, 'model_capacity_unavailable', 'output_observed'),
    ('plan', 424, 'model_capacity_unavailable', 'output_observed'),
    ('diff', 424, 'model_capacity_unavailable', 'output_observed'),
    ('item', 424, 'model_capacity_unavailable', 'output_observed'),
    ('usage', 424, 'model_capacity_unavailable', 'output_observed'),
    ('unknown', 424, 'model_delivery_unknown', 'not_capacity'),
    ('malformed', 422, 'invalid_model_reply', 'not_capacity'),
    ('auth', 403, 'model_auth_required', 'not_capacity'),
    ('identity', 422, 'model_identity_rejected', 'not_capacity'),
    ('reroute', 422, 'model_identity_rejected', 'not_capacity'),
    ('params', 422, 'model_parameters_rejected', 'not_capacity'),
    ('native_tool', 422, 'model_native_tools_denied', 'not_capacity'),
    ('refusal', 200, 'content_filter', 'not_capacity'),
])
async def test_ineligible_response_never_enters_fallback(offline_bridge, case, status, code, eligibility):
    bridge = offline_bridge
    replies = {
        'delta': dict(OVERLOAD, before_terminal=[('item/agentMessage/delta', {'delta': 'PRIVATE_FIXTURE_PARTIAL'})]),
        'plan': dict(OVERLOAD, before_terminal=[('turn/plan/updated', {
            'explanation': None, 'plan': [{'step': 'Fixture step', 'status': 'inProgress'}],
        })]),
        'diff': dict(OVERLOAD, before_terminal=[('turn/diff/updated', {'diff': 'Fixture diff'})]),
        'item': dict(OVERLOAD, items=[{'type': 'agentMessage', 'text': PROPOSAL}]),
        'usage': dict(OVERLOAD, before_terminal=[
            ('thread/tokenUsage/updated', {'tokenUsage': {'last': {'outputTokens': 7}}}),
            ('thread/tokenUsage/updated', {'tokenUsage': {'last': {'outputTokens': 0}}}),
        ]),
        'unknown': failed_native_turn('other'),
        'malformed': REPLIES['malformed'],
        'reroute': dict(OVERLOAD, before_terminal=[('model/rerouted', {'fromModel': MODEL, 'toModel': ALTERNATES[0]})]),
        'native_tool': dict(OVERLOAD, items=[{'type': 'commandExecution'}]),
        'refusal': '{"refusal":"Fixture refusal"}',
    }
    options = {
        'auth': {'account': 'signed_out'}, 'identity': {'model_mismatch': True}, 'params': {'invalid_parameters': True},
    }
    bridge.scenario([replies.get(case, FINAL), FINAL], **options.get(case, {}))
    await actor_turn(bridge)
    [(_, response, _)] = bridge.packets
    [receipt] = bridge.attempts()
    assert receipt['outcome'] == code and receipt['fallback_eligibility'] == eligibility
    assert receipt['selected_model'] == MODEL and response.status_code == status
    assert len(bridge.native('turn/start')) == (0 if case in options else 1)
    assert not bridge.effects()
    if status != 200:
        assert response.headers['x-should-retry'] == 'false' and response.json()['error']['code'] == code
    assert 'PRIVATE_FIXTURE_' not in json.dumps([receipt, response.json()])


@pytest.mark.asyncio
@pytest.mark.parametrize('offline_bridge', [CHAIN], indirect=True)
@pytest.mark.parametrize(('account', 'status', 'code'), [
    ('pre_disconnect', 503, 'model_unavailable_before_submission'),
    ('other_owner', 403, 'model_auth_required'),
])
async def test_later_pre_submission_failure_never_replays_entire_chain(offline_bridge, account, status, code):
    bridge = offline_bridge
    bridge.scenario([OVERLOAD, FINAL], accounts=['ready', account])
    await actor_turn(bridge)
    [(_, response, _)] = bridge.packets
    assert response.status_code == status and response.headers['x-should-retry'] == 'false'
    assert response.json()['error']['code'] == code
    assert [r['model'] for r in bridge.native('turn/start')] == [MODEL]
    assert [r['selected_model'] for r in bridge.attempts()] == [MODEL, ALTERNATES[0]]
    assert not bridge.effects()


@pytest.mark.asyncio
@pytest.mark.parametrize('offline_bridge', [
    {**CHAIN, 'fail_attempt': 1}, {**CHAIN, 'fail_attempt': 2},
], ids=['before_alternate', 'before_returning_success'], indirect=True)
async def test_audit_failure_vetoes_fallback_and_success(offline_bridge):
    bridge = offline_bridge
    bridge.scenario([OVERLOAD, PROPOSAL, FINAL])
    events = await actor_turn(bridge)
    [(_, response, _)] = bridge.packets
    assert response.status_code == 424 and response.headers['x-should-retry'] == 'false'
    assert response.json()['error']['code'] == 'bridge_provenance_unavailable'
    assert events[-1]['code'] == 'model_delivery_unknown' and not bridge.effects()
    assert len(bridge.native('turn/start')) == len(bridge.attempts()) + 1
    assert [t['model'] for t in bridge.native('turn/start')] == [MODEL, *ALTERNATES][:len(bridge.attempts()) + 1]


@pytest.mark.asyncio
@pytest.mark.parametrize('offline_bridge', [CHAIN], indirect=True)
@pytest.mark.parametrize('family', ['agentMessage', 'reasoning', 'plan'])
async def test_unknown_item_output_vetoes_capacity_fallback(offline_bridge, family):
    bridge = offline_bridge
    bridge.scenario([dict(OVERLOAD, before_terminal=[
        (f'item/{family}/futureOutput', {'delta': 'Synthetic partial output'}),
    ]), FINAL])
    events = await actor_turn(bridge)
    assert events[-1]['code'] == 'model_capacity_unavailable'
    receipt, = bridge.attempts()
    assert receipt['fallback_eligibility'] == 'output_observed'
    assert receipt['requested_model'] == receipt['selected_model'] == receipt['resolved_model'] == MODEL
    assert [turn['model'] for turn in bridge.native('turn/start')] == [MODEL]
    assert len(bridge.packets) == 1
    assert not bridge.effects()


@pytest.mark.asyncio
@pytest.mark.parametrize('offline_bridge', [{**CHAIN, 'fail_timings': True}], indirect=True)
async def test_audited_success_survives_timing_sink_loss(offline_bridge):
    bridge = offline_bridge
    bridge.scenario([OVERLOAD, FINAL])
    assert (await actor_turn(bridge))[-1]['event_type'] == 'chat.final'
    _, receipt = check_attempts(bridge, [MODEL, ALTERNATES[0]])
    [(_, response, _)] = bridge.packets
    assert response.status_code == 200 and receipt['outcome'] == 'stop'
    assert receipt['response_sha256'] == hashlib.sha256(response.content).hexdigest()
    assert not bridge.effects()


@pytest.mark.asyncio
@pytest.mark.parametrize('offline_bridge', [
    {'fail_timings': True, 'timings_only': True},
    {**CHAIN, 'fail_timings': True, 'fail_attempt': 2},
], ids=['legacy-timing-receipt', 'both-sinks'], indirect=True)
async def test_unavailable_authoritative_receipt_still_fails_closed(offline_bridge):
    bridge = offline_bridge
    bridge.scenario([OVERLOAD, PROPOSAL] if bridge.fallback_models else [PROPOSAL])
    events = await actor_turn(bridge)
    [(_, response, _)] = bridge.packets
    assert response.status_code == 424 and response.headers['x-should-retry'] == 'false'
    assert response.json()['error']['code'] == 'bridge_provenance_unavailable'
    assert events[-1]['code'] == 'model_delivery_unknown' and not bridge.effects()
    assert [row['model'] for row in bridge.native('turn/start')] == [MODEL, *bridge.fallback_models][:2]
    if bridge.fallback_models:
        [eligible] = bridge.attempts()
        assert eligible['response_sha256'] is None and eligible['fallback_eligibility'] == 'eligible'


@pytest.mark.parametrize(('fallback', 'ledger', 'error'), [
    ([MODEL], True, 'Duplicate bridge model'),
    (list(reversed(ALTERNATES)), True, 'Fallback models must follow the qualified order'),
    (['../invalid'], True, 'Invalid bridge model identifier'),
    ([ALTERNATES[0]] * 2, True, 'Duplicate bridge model'),
    ([ALTERNATES[0]], False, '--fallback-model requires --attempt-ledger'),
])
def test_invalid_fallback_cli_options_fail_before_startup(monkeypatch, capsys, fallback, ledger, error):
    options = [word for model in fallback for word in ('--fallback-model', model)]
    if ledger:
        options.extend(['--attempt-ledger', 'ledger'])
    monkeypatch.setattr(sys, 'argv', ['bridge', '--profile', 'missing-profile', '--token-file', 'missing-token',
                                    '--model', MODEL, '--port', '5175', '--timings', 'timings', *options])
    with pytest.raises(SystemExit) as caught:
        factory_api.main()
    assert caught.value.code == 2 and error in capsys.readouterr().err

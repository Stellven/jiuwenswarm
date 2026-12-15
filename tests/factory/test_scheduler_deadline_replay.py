"""Exercise Scheduler deadline replay through the SDK, ASGI bridge and native stdio."""
import asyncio
import hashlib

import httpx
import pytest

from fixtures.codex_actor51_stdio import FINAL, MODEL, PROPOSAL
from jiuwenswarm.factory import run_pause, scheduler, scheduler_agent
from jiuwenswarm.factory.controller import Controller
from jiuwenswarm.factory.store import Store
from jiuwenswarm.factory.taskgraph import operator_patch
from jiuwenswarm.factory.transport import MODEL_DELIVERY_UNKNOWN
from test_actor51_codex_reply import check_link, offline_bridge, rows  # noqa: F401 - fixture
from test_codex_capacity_fallback import CHAIN
from test_scheduler_runtime_v2 import proposal, write_task


TASK, NODE = 'scheduler-deadline', 'inspect'


async def drive(home, bridge, monkeypatch, *, on_retry=None, prepare=None):
    monkeypatch.setattr(scheduler_agent, 'configure', lambda *_: bridge.mcp)
    loop = asyncio.get_running_loop()
    native_turn = scheduler_agent.turn

    async def same_loop(*args, **kwargs):
        # Run the actual agent on the loop that owns the ASGI and stdio transport.
        return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(native_turn(*args, **kwargs), loop))

    monkeypatch.setattr(scheduler_agent, 'turn', same_loop)
    calls = []

    def runner(home, task_id, node_id, *, attempt, turn, **_):
        with monkeypatch.context() as env:
            env.setenv('FACTORY_SCHEDULER_TURN', turn)
            if attempt > 1 and on_retry is not None:
                on_retry(env)
            code = scheduler_agent.main(['--home', str(home), '--task', task_id, '--node', node_id,
                                         '--attempt', str(attempt), '--timeout', '4'])
        calls.append((attempt, code, turn))
        return code

    def run():
        with Store(home) as store:
            write_task(store, home.parent, TASK, [NODE])
            if prepare is not None:
                prepare(store)
            controller = Controller(store=store, grants=['process.exec'], scheduler=runner)
            controller._run_scheduler_node(TASK, controller._load(TASK), NODE)

    await asyncio.to_thread(run)
    return calls


@pytest.mark.parametrize('offline_bridge', [CHAIN], indirect=True)
@pytest.mark.parametrize('failure', ['held_final', 'tool_inflight', 'lost_reply', 'malformed_reply'])
async def test_uncertain_dispatch_cannot_reopen_scheduler_turn(offline_bridge, tmp_path, monkeypatch, failure):
    bridge = offline_bridge
    home = tmp_path / 'factory'
    tool_case = failure in ('held_final', 'tool_inflight')
    bridge.scenario([PROPOSAL, FINAL, PROPOSAL, FINAL] if tool_case else [FINAL, FINAL])
    if failure == 'tool_inflight':
        with bridge.mcp.open('a', encoding='utf-8') as config:
            config.write('FIXTURE_HOLD_TOOL = "1"\n')

    fixture_transport = httpx.AsyncClient._transport_for_url(None)
    withheld = []

    async def deliver(request):
        response = await fixture_transport.handle_async_request(request)
        if failure == 'held_final' and len(bridge.packets) == 2:
            withheld.append(response)
            await asyncio.Event().wait()
        if failure in ('lost_reply', 'malformed_reply') and len(bridge.packets) == 1:
            withheld.append(response)
            if failure == 'lost_reply':
                raise httpx.ReadError('Fixture lost the response after native completion')
            return httpx.Response(200, json={'choices': []})
        return response

    mock = httpx.MockTransport(deliver)
    monkeypatch.setattr(httpx.AsyncClient, '_transport_for_url', lambda *_: mock)
    [(attempt, status, token)] = await drive(home, bridge, monkeypatch)
    assert (attempt, status) == (1, 76)
    assert len(bridge.effects()) == int(tool_case)
    assert [row['model'] for row in bridge.native('turn/start')] == [MODEL] * (2 if failure == 'held_final' else 1)

    with Store(home) as store:
        [ended] = scheduler.turn_outcomes(store, TASK)
        [issued] = scheduler._turns(store, TASK)
        assert issued == ended['turn_id'] == token.split('.')[0]
        assert ended['outcome'] == ended['failure_classification'] == MODEL_DELIVERY_UNKNOWN
        pause = run_pause.current(store, TASK)
        assert pause['by'] == 'scheduler' and ended['obs_id'] in pause['reason']

        if failure == 'tool_inflight':
            assert ended['client_request_ids'] == []
            assert not list((bridge.root / 'receipts').rglob('*.json'))
        else:
            [response] = withheld
            [receipt] = [row for row in bridge.attempts() if row['request_id'] == response.headers['x-request-id']]
            assert ended['client_request_ids'] == [receipt['client_request_id']]
            assert receipt['native_turn_status'] == 'completed' and receipt['outcome'] == 'stop'
            assert receipt['response_sha256'] == hashlib.sha256(response.content).hexdigest()
        session = rows(home / 'sessions' / f'{TASK}.scheduler.jsonl')
        if tool_case:
            [tool_id] = ended['tool_call_ids']
            [call] = [row['tool_call'] for row in session if row.get('event_type') == 'chat.tool_call']
            assert tool_id == call['tool_call_id']
            if failure == 'held_final':
                [receipt_path] = list((bridge.root / 'receipts').rglob('*.json'))
                assert receipt_path.stem == tool_id == check_link(bridge)['_receipt_ref']['tool_call_id']
            else:
                assert not any(row.get('event_type') == 'chat.tool_result' for row in session)
        else:
            assert ended['tool_call_ids'] == []

    with Store(home) as reopened:
        controller = Controller(store=reopened, grants=['process.exec'], scheduler=lambda *_: pytest.fail('replayed'))
        assert scheduler.reconcile_turns(reopened, TASK) == []
        assert run_pause.current(reopened, TASK)['obs_id'] == pause['obs_id']
        assert not controller._run_scheduler_node(TASK, controller._load(TASK), NODE)
        with pytest.raises(ValueError, match='Reconcile Scheduler turn'):
            controller.lift_pause(TASK, 'Ordinary resume')
        assert run_pause.current(reopened, TASK)['obs_id'] == pause['obs_id']
        operator_patch(reopened, TASK, 'hold', NODE, 'Reconcile retained dispatch evidence')
        controller.lift_pause(TASK, 'Dispatch evidence reviewed and node held')
        assert scheduler.reconcile_turns(reopened, TASK) == []
        assert run_pause.current(reopened, TASK) is None
        assert not controller._run_scheduler_node(TASK, controller._load(TASK), NODE)
        late = scheduler.finalize(reopened, TASK, NODE, proposal(NODE, 'final'), 'Late reply', turn=token)
        assert not late['admitted'] and any('has ended' in problem for problem in late['problems'])
        assert scheduler.turn_outcomes(reopened, TASK) == [ended]


@pytest.mark.parametrize('offline_bridge', [CHAIN], indirect=True)
@pytest.mark.parametrize(('phase', 'native_calls', 'effects'), [
    ('model_started', 0, 0), ('tool_dispatched', 1, 0), ('tool_returned', 1, 1),
])
async def test_turn_stops_when_dispatch_evidence_cannot_commit(offline_bridge, tmp_path, monkeypatch, phase,
                                                             native_calls, effects):
    bridge = offline_bridge
    bridge.scenario([PROPOSAL, FINAL])
    home = tmp_path / 'factory'

    def reject(store):
        store._db.execute(f"""
            CREATE TRIGGER reject_progress BEFORE INSERT ON observations
            WHEN NEW.kind = 'scheduler_turn_progress' AND json_extract(NEW."values", '$.phase') = '{phase}'
            BEGIN SELECT RAISE(ABORT, 'Fixture failed to record progress'); END
        """)

    [(attempt, code, _)] = await drive(home, bridge, monkeypatch, prepare=reject)
    assert (attempt, code) == (1, 76)
    assert len(bridge.packets) == len(bridge.native('turn/start')) == native_calls
    assert len(bridge.effects()) == effects
    assert len(list((bridge.root / 'receipts').rglob('*.json'))) == effects
    with Store(home) as store:
        [ended] = scheduler.turn_outcomes(store, TASK)
        assert ended['outcome'] == MODEL_DELIVERY_UNKNOWN
        assert run_pause.current(store, TASK)


@pytest.mark.parametrize('offline_bridge', [CHAIN], indirect=True)
async def test_deadline_during_proven_presubmit_backoff_still_retries(offline_bridge, tmp_path, monkeypatch):
    bridge = offline_bridge
    bridge.scenario([FINAL], accounts=['pre_disconnect', 'ready'])
    monkeypatch.setenv('FACTORY_TRANSPORT_RETRY_BASE_SEC', '30')
    home = tmp_path / 'factory'
    calls = await drive(home, bridge, monkeypatch, on_retry=lambda env: env.setenv('FACTORY_TRANSPORT_RETRY_BASE_SEC', '0'))
    assert [(attempt, status) for attempt, status, _ in calls] == [(1, 124), (2, 0)]
    assert [response.status_code for _, response, _ in bridge.packets] == [503, 200]
    before, after = bridge.attempts()
    assert before['turn_id'] is None and after['native_turn_status'] == 'completed'
    assert [row['model'] for row in bridge.native('turn/start')] == [MODEL]
    assert bridge.effects() == []
    with Store(home) as store:
        assert [row['outcome'] for row in scheduler.turn_outcomes(store, TASK)] == ['timeout', 'missing_final']
        assert run_pause.current(store, TASK) is None


@pytest.mark.parametrize('returncode', [None, 124], ids=['restart', 'parent_deadline'])
def test_controller_uses_only_current_turn_progress(tmp_path, returncode):
    with Store(tmp_path / 'factory') as store:
        write_task(store, tmp_path, TASK, [NODE])
        scope = (NODE, 1, 'finalize', None)

        def record(turn, phase, call_id):
            scheduler.record_turn_progress(store, TASK, turn['token'], scope, dict(phase=phase, call_id=call_id))

        old = scheduler.issue_turn(store, TASK, NODE, 1, deadline_s=60)
        record(old, 'model_started', 'old-reply')
        record(old, 'model_replied', 'old-reply')
        record(old, 'tool_dispatched', 'old-effect')
        record(old, 'tool_returned', 'old-effect')
        assert scheduler.close_turn(store, TASK, old['turn_id'], 0)['outcome'] == 'missing_final'

        safe = scheduler.issue_turn(store, TASK, NODE, 1, deadline_s=60)
        record(safe, 'model_started', 'no-delivery')
        record(safe, 'model_not_submitted', 'no-delivery')
        assert scheduler.close_turn(store, TASK, safe['turn_id'], 124)['outcome'] == 'timeout'
        assert run_pause.current(store, TASK) is None

        pending = scheduler.issue_turn(store, TASK, NODE, 1, deadline_s=60)
        record(pending, 'model_started', 'current-reply')
        record(pending, 'model_replied', 'current-reply')
        record(pending, 'tool_dispatched', 'current-effect')
        with pytest.raises(ValueError, match='matching open turn'):
            record(old, 'tool_dispatched', 'late-effect')
        if returncode is None:
            [ended] = scheduler.reconcile_turns(store, TASK)
        else:
            ended = scheduler.close_turn(store, TASK, pending['turn_id'], returncode)
        assert ended['outcome'] == MODEL_DELIVERY_UNKNOWN and ended['returncode'] == returncode
        assert ended['client_request_ids'] == [] and ended['tool_call_ids'] == ['current-effect']
        assert ended['obs_id'] in run_pause.current(store, TASK)['reason']
        assert scheduler.reconcile_turns(store, TASK) == []


@pytest.mark.parametrize('returncode', [0, 124, None], ids=['success', 'watchdog', 'restart'])
def test_interrupted_turn_reconciles_a_delivered_reply_before_retry(tmp_path, returncode):
    with Store(tmp_path / 'factory') as store:
        write_task(store, tmp_path, TASK, [NODE])
        turn = scheduler.issue_turn(store, TASK, NODE, 1, deadline_s=60)
        scope = (NODE, 1, 'finalize', None)
        for phase in ('model_started', 'model_replied'):
            scheduler.record_turn_progress(store, TASK, turn['token'], scope, dict(phase=phase, call_id='delivered'))
        ended = scheduler.close_turn(store, TASK, turn['turn_id'], returncode)
        if returncode == 0:
            assert ended['outcome'] == 'missing_final'
            assert run_pause.current(store, TASK) is None
        else:
            assert ended['outcome'] == MODEL_DELIVERY_UNKNOWN
            assert ended['client_request_ids'] == ['delivered']
            assert ended['tool_call_ids'] == []
            assert ended['obs_id'] in run_pause.current(store, TASK)['reason']

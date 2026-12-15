"""Durable native Scheduler outcomes and authority checks."""
import httpx
from fastapi import FastAPI, Request

from test_node_finalize import planned  # noqa: F401 - fixture
from jiuwenswarm.factory import scheduler, scheduler_agent, scheduler_actions, run_pause
from jiuwenswarm.factory.api import dispatch
from jiuwenswarm.factory.controller import Controller
from jiuwenswarm.factory.store import Store


def test_native_result_survives_before_controller_close(planned, monkeypatch):
    task, key = 'pf', 'integrate'
    app = FastAPI()
    calls = []

    @app.post('/v1/chat/completions')
    async def complete(request: Request):
        body = await request.json()
        calls.append(body)
        call = dict(id=str(len(calls)), type='function', function=dict(name='cc_list', arguments='{}'))
        return dict(id=str(len(calls)), model='synthetic', created=0, object='chat.completion',
                    choices=[dict(index=0, finish_reason='tool_calls', message=dict(role='assistant', tool_calls=[call]))])

    transport = httpx.ASGITransport(app=app)
    monkeypatch.setattr(httpx.AsyncClient, '_transport_for_url', lambda *_: transport)
    monkeypatch.setenv('FACTORY_AGENT_OPENAI_BASE_URL', 'http://127.0.0.1:5175/v1')
    monkeypatch.setenv('FACTORY_SCHEDULER_MODEL', 'synthetic')
    ctrl = Controller(store=planned)
    turns = ctrl._scheduler_turns(task, ctrl._load(task), key)
    ident, args = next(turns)
    monkeypatch.setenv('FACTORY_SCHEDULER_TURN', args['turn'])
    assert scheduler_agent.main(['--home', str(planned.home), '--task', task, '--node', key,
                                 '--timeout', '45']) == scheduler_agent.ITERATION_EXHAUSTED
    assert len(calls) == 24
    turns.close()  # Parent stopped before recording the exit code.
    with Store(planned.home) as restarted:
        ctrl = Controller(store=restarted)
        [closed] = scheduler.reconcile_turns(restarted, task)
        assert closed['turn_id'] == ident and closed['returncode'] == scheduler_agent.ITERATION_EXHAUSTED
        assert run_pause.current(restarted, task)['scheduler_turn'] == ident
        pending = ctrl._scheduler_turns(task, ctrl._load(task), key)
        replay = next(pending, None)
        assert (closed['outcome'], replay[1]['attempt'] if replay else None) == ('iteration_exhausted', None)


def test_scoped_revision_rows_do_not_override_native_outcome(planned):
    turn = scheduler.issue_turn(planned, 'pf', 'integrate', 1, deadline_s=60, mode='revise', check_id='fixture')
    record = dispatch(planned.scoped('pf'), 'pf', 'evidence.publish', {'inputs': dict(type='observation',
                      record=dict(kind=scheduler_actions.REVISION_KIND, values=dict(node_id='integrate', revision=99)))})
    assert not record['host_run']
    ended = scheduler.close_turn(planned, 'pf', turn['turn_id'], scheduler_agent.ITERATION_EXHAUSTED)
    assert ended['outcome'] == 'iteration_exhausted' and not ended['proposals']
    assert not scheduler_actions.revisions(planned, 'pf', 'integrate')


def test_other_authenticated_turn_does_not_mask_this_native_exhaustion(planned):
    task, node = 'pf', 'integrate'
    first = scheduler.issue_turn(planned, task, node, 1, deadline_s=30)
    second = scheduler.issue_turn(planned, task, node, 2, deadline_s=30)
    evidence = planned.append_observation(task, dict(kind='fixture_input', values={'why': 'recompute fixture'}))
    replanned = scheduler_actions.request_replan(
        planned, task, node, 'Revise the fixture plan', [evidence['obs_id']], turn=second['token'])
    assert replanned['admitted']
    scheduler.record_native_exhaustion(planned, task, node, 1, 'finalize', first['token'])

    older = scheduler.close_turn(planned, task, first['turn_id'], scheduler_agent.ITERATION_EXHAUSTED)
    later = scheduler.close_turn(planned, task, second['turn_id'], 0)

    assert older['outcome'] == 'iteration_exhausted' and older['proposals'] == 0
    assert later['outcome'] == 'replan_requested' and later['proposals'] == 1


def test_confirmed_native_exhaustion_survives_child_signal(planned):
    task, node = 'pf', 'integrate'
    turn = scheduler.issue_turn(planned, task, node, 1, deadline_s=30)
    scheduler.record_native_exhaustion(planned,task,node,1,'finalize',turn['token'])
    ended = scheduler.close_turn(planned, task, turn['turn_id'], returncode=-15)
    assert ended['outcome']=='iteration_exhausted', ended
    assert ended['returncode']==scheduler_agent.ITERATION_EXHAUSTED

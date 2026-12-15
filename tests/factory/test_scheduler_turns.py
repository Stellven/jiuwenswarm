"""Scheduler turns: one bounded outcome per turn (review item 10) and turns bound to their task, node, brief
revision, pause state and budget (item 11). Fake runners only; no model calls."""
import os
from pathlib import Path

import pytest

from jiuwenswarm.factory import run_pause, scheduler, scheduler_agent
from jiuwenswarm.factory.controller import Controller
from jiuwenswarm.factory.taskgraph import operator_patch, plan_get

from test_node_finalize import good_final, planned  # noqa: F401
from test_node_kit_fixtures import contract_capsules  # noqa: F401


def outcomes(store, task_id='pf'):
    return [o['outcome'] for o in scheduler.turn_outcomes(store, task_id)]


def test_an_invalid_proposal_then_a_corrected_one_in_one_turn(planned):
    turn = scheduler.issue_turn(planned, 'pf', 'integrate', 1, deadline_s=600)
    bad = good_final()
    bad['outputs'].append({'kind': 'diff'})
    assert scheduler.finalize(planned, 'pf', 'integrate', bad, 'r', turn=turn['token'])['outcome'] == 'malformed'
    assert scheduler.finalize(planned, 'pf', 'integrate', good_final(), 'r', turn=turn['token'])['admitted']
    ended = scheduler.close_turn(planned, 'pf', turn['turn_id'], 0)
    assert ended['outcome'] == 'admitted' and ended['refusals'] == 1 and ended['proposal_digest']
    assert scheduler.close_turn(planned, 'pf', turn['turn_id'], 1)['obs_id'] == ended['obs_id']  # one outcome per turn


def test_the_runner_return_code_decides_a_turn_without_a_proposal(planned):
    codes = {1: 124, 2: 1, 3: 0}
    controller = Controller(store=planned, facade=object(), scheduler=lambda home, task_id, node_id, attempt=1: codes[attempt])
    state = {}
    assert controller._finalize_pending('pf', state) == ['integrate']
    assert outcomes(planned) == ['timeout', 'transport_error', 'missing_final']
    assert state['scheduler_outcomes']['integrate'] == 'missing_final'


def test_a_timeout_after_admission_is_reconciled_and_not_retried(planned):
    calls = []

    def runner(home, task_id, node_id, attempt=1, turn=None):
        calls.append(attempt)
        scheduler.finalize(planned, task_id, node_id, good_final(), 'admitted, then the transport hung', turn=turn)
        return 124
    controller = Controller(store=planned, facade=object(), scheduler=runner)
    assert controller._finalize_pending('pf', {}) == [] and calls == [1]
    ended = scheduler.turn_outcomes(planned, 'pf')[-1]
    assert ended['outcome'] == 'admitted' and ended['returncode'] == 124


def test_a_spec_gap_stops_the_tries_for_an_owner_decision(planned):
    calls = []

    def runner(home, task_id, node_id, attempt=1, turn=None):
        calls.append(attempt)
        return 0 if scheduler.finalize(planned, task_id, node_id, None, 'the 5-point margin is impossible: record x',
                                       turn=turn) else 1
    controller = Controller(store=planned, facade=object(), scheduler=runner)
    assert controller._finalize_pending('pf', {}) == ['integrate'] and calls == [1]
    assert outcomes(planned) == ['owner_decision_needed']


def test_a_change_elsewhere_in_the_graph_does_not_make_a_turn_stale(planned):
    turn = scheduler.issue_turn(planned, 'pf', 'integrate', 1, deadline_s=600)
    operator_patch(planned, 'pf', 'hold', 'build', 'downstream only')  # the graph revision moves; integrate's brief not
    result = scheduler.finalize(planned, 'pf', 'integrate', good_final(), 'r', turn=turn['token'])
    assert result['admitted'], result


def test_a_turn_token_is_bound_to_its_node_brief_and_deadline(planned, monkeypatch):
    stale = scheduler.issue_turn(planned, 'pf', 'integrate', 1, deadline_s=600)
    from jiuwenswarm.factory.taskgraph import plan_get, plan_patch
    plan_patch(planned, 'pf', {'update': [dict(node_id='integrate', reason='planner note')]},
               plan_get(planned, 'pf')['rev'], 1)  # this node changed after the brief
    result = scheduler.finalize(planned, 'pf', 'integrate', good_final(), 'r', turn=stale['token'])
    assert result['outcome'] == 'stale' and any('plan changed' in p for p in result['problems'])
    forged = stale['turn_id'] + '.' + '0' * 32
    assert 'no scheduler turn' in scheduler.finalize(planned, 'pf', 'integrate', good_final(), 'r', turn=forged)['problems'][0]
    late = scheduler.issue_turn(planned, 'pf', 'integrate', 2, deadline_s=600)
    real = scheduler.time.time
    with monkeypatch.context() as clock:
        clock.setattr(scheduler.time, 'time', lambda: real() + 3600)
        assert any('deadline' in p for p in scheduler.finalize(planned, 'pf', 'integrate', good_final(), 'r',
                                                               turn=late['token'])['problems'])
    closed = scheduler.issue_turn(planned, 'pf', 'integrate', 3, deadline_s=600)
    scheduler.close_turn(planned, 'pf', closed['turn_id'], 0)
    assert any('has ended' in p for p in scheduler.finalize(planned, 'pf', 'integrate', good_final(), 'r',
                                                            turn=closed['token'])['problems'])
    assert not next(n for n in plan_get(planned, 'pf')['nodes'] if n['node_id'] == 'integrate').get('final_contract')


def test_a_pause_between_brief_and_proposal_is_refused_inside_admission(planned):
    def runner(home, task_id, node_id, attempt=1, turn=None):
        controller.pause(task_id, 'operator stops the run while the scheduler works')
        result = scheduler.finalize(planned, task_id, node_id, good_final(), 'r', turn=turn)
        assert not result['admitted'] and result['outcome'] == 'owner_decision_needed'
        assert any('paused' in p for p in result['problems'])
        return 0
    controller = Controller(store=planned, facade=object(), scheduler=runner)
    assert controller._finalize_pending('pf', {}) == []  # paused: the caller stops before anything else
    assert outcomes(planned) == ['owner_decision_needed'] and run_pause.current(planned, 'pf')
    assert not next(n for n in plan_get(planned, 'pf')['nodes'] if n['node_id'] == 'integrate').get('final_contract')


def test_a_controller_restart_during_a_turn_closes_it_and_a_late_proposal_is_refused(planned):
    orphan = scheduler.issue_turn(planned, 'pf', 'integrate', 1, deadline_s=600)  # the controller died here
    assert scheduler.reconcile_turns(planned, 'pf')[0]['outcome'] == 'interrupted'
    late = scheduler.finalize(planned, 'pf', 'integrate', good_final(), 'late', turn=orphan['token'])
    assert not late['admitted'] and any('has ended' in p for p in late['problems'])

    def runner(home, task_id, node_id, attempt=1, turn=None):
        return 0 if scheduler.finalize(planned, task_id, node_id, good_final(), 'r', turn=turn)['admitted'] else 1
    assert Controller(store=planned, facade=object(), scheduler=runner)._finalize_pending('pf', {}) == []
    assert outcomes(planned) == ['interrupted', 'admitted']


def test_model_stop_pause_is_recovered_and_operator_resume_is_preserved(planned, monkeypatch):
    task, node = 'pf', 'integrate'
    turn = scheduler.issue_turn(planned, task, node, 1, deadline_s=600)
    exit_code = scheduler_agent.MODEL_STOP_EXIT_CODES['model_delivery_unknown']

    def interrupted_pause(*_, **__):
        raise RuntimeError('Controller stopped before recording the pause')

    with monkeypatch.context() as stopped:
        stopped.setattr(run_pause, 'pause', interrupted_pause)
        with pytest.raises(RuntimeError, match='before recording the pause'):
            scheduler.close_turn(planned, task, turn['turn_id'], exit_code)
    assert outcomes(planned) == ['model_delivery_unknown']
    assert run_pause.current(planned, task) is None
    scheduler.reconcile_turns(planned, task)
    assert run_pause.current(planned, task)['by'] == 'scheduler'
    run_pause.resume(planned, task, 'Fixture reconciliation complete')
    scheduler.reconcile_turns(planned, task)
    assert run_pause.current(planned, task) is None
    assert outcomes(planned) == ['model_delivery_unknown']


def test_the_turn_deadline_is_capped_by_the_remaining_budget(store, tmp_path, contract_capsules):
    from test_node_contracts import write_contract
    from test_node_finalize import preliminary_nodes
    from jiuwenswarm.factory.taskgraph import seed_plan
    store.create_task(dict(task_id='bt', objective='o', contract_id=write_contract(tmp_path, preliminary_nodes()),
                           constraints={}, budget=dict(max_turns=10, wall_clock_s=1000)))
    seed_plan(store, store.get_task('bt'))
    seen = []

    def runner(home, task_id, node_id, attempt=1, turn=None, timeout=None):
        seen.append(timeout)
        return 0
    controller = Controller(store=store, facade=object(), scheduler=runner)
    state = dict(turns=0, started=controller.clock(), active_s=700, tick=None)
    controller._finalize_pending('bt', state)
    assert seen and all(t is not None and t <= 300 for t in seen)
    issued = [v for _, v, _ in scheduler._host_records(store, 'bt', scheduler.TURN_KIND)]
    assert all(v['deadline'] - v['issued'] <= 300 + 1 for v in issued)
    seen.clear()
    state['active_s'] = 990  # less than a turn needs: no turn starts
    assert controller._finalize_pending('bt', state) == ['integrate'] and seen == []
    assert scheduler_agent.turn_seconds(None) == (scheduler_agent.TURN_TIMEOUT_S, scheduler_agent.TURN_TIMEOUT_S + 60)
    turn_s, process_s = scheduler_agent.turn_seconds(120)
    assert process_s == 120 and turn_s < process_s


def test_two_tasks_in_one_home_get_separate_scheduler_profiles(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, 'home', lambda: tmp_path / 'nobody')
    monkeypatch.setattr(os, 'environ', dict(os.environ))
    a = scheduler_agent.configure(tmp_path, 'task-a')
    b = scheduler_agent.configure(tmp_path, 'task-b')
    assert a != b and a.parent.name == 'task-a' and b.parent.name == 'task-b'
    assert 'FACTORY_TASK_ID = "task-a"' in a.read_text() and 'task-b' not in a.read_text()
    with pytest.raises(ValueError):
        scheduler_agent.profile(tmp_path, '../escape')


def test_large_run_budget_does_not_extend_one_scheduler_subprocess_deadline():
    turn, deadline = scheduler_agent.turn_seconds(24 * 3600)
    assert turn == scheduler_agent.TURN_TIMEOUT_S
    assert deadline == turn + scheduler_agent.GRACE_S
    turn, deadline = scheduler_agent.turn_seconds(20)
    assert turn == 15 and deadline == 20

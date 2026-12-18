"""Decision context in the scheduler's brief, from persisted host records."""
import json
import time

import pytest

from jiuwenswarm.factory import contract, scheduler, scheduler_brief
from jiuwenswarm.factory.controller import Controller
from jiuwenswarm.factory.operator_notes import directory, publish
from jiuwenswarm.factory.taskgraph import seed_plan

from test_node_contracts import write_contract
from test_node_finalize import CC, good_final, planned, preliminary_nodes  # noqa: F401
from test_scheduler_revise import fail


def brief(store, task_id='pf'):
    return scheduler.finalize_brief(store.scoped(task_id), task_id, 'integrate')


def record(store, kind, values, *, host=True):
    return store.append_observation('pf', dict(kind=kind, values=values,
                                              host_run={'by': 'controller'} if host else {}))['obs_id']


def test_node_limits_charge_attempts_against_the_current_contract(planned):
    planned.create_attempt('pf', dict(kind='build', idem_key='b1', fingerprint='f', request={'node_id': 'integrate'}))
    assert brief(planned)['limits_left'] == dict(turns=20, build_attempts=2)
    final = good_final()
    final['node_limits']['build_attempts'] = 1
    assert scheduler.finalize(planned, 'pf', 'integrate', final, 'one build is enough')['admitted']
    assert brief(planned)['limits_left'] == dict(turns=20, build_attempts=0)


def test_no_run_yet_and_corrupt_state_are_distinct(planned):
    assert brief(planned)['budget_left'] == 'no run yet'
    path = planned.home / 'sessions' / 'pf.state.json'
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(dict(finalize_tries={'integrate': 1}, scheduler_outcomes={})))
    assert brief(planned)['budget_left'] == 'no run yet'
    path.write_text(json.dumps(dict(active_s=17, finalize_tries={'integrate': 1})))
    with pytest.raises(ValueError, match='turn count'):
        brief(planned)
    path.write_text('{')
    with pytest.raises(ValueError, match='pf.state.json'):
        brief(planned)


@pytest.mark.parametrize('state', [
    dict(turns=3, active_s=30, tick=95), dict(turns=9, active_s=30, tick=None), dict(turns=2, started=10),
])
def test_budget_matches_controller_active_paused_and_legacy(store, tmp_path, monkeypatch, state, contract_capsules):
    store.create_task(dict(task_id='budget', objective='o', contract_id=write_contract(tmp_path, preliminary_nodes()),
                           budget=dict(max_turns=8, wall_clock_s=80)))
    task = store.get_task('budget')
    seed_plan(store, task)
    controller = Controller(store=store, clock=lambda: 100)
    controller._state_path('budget').write_text(json.dumps(state))
    monkeypatch.setattr(time, 'time', controller.clock)
    assert brief(store, 'budget')['budget_left'] == controller._remaining(task, state)


def test_budget_honors_shared_campaign_caps(store, tmp_path, monkeypatch, contract_capsules):
    store.create_task(dict(task_id='owner', objective='o', budget=dict(max_turns=12, wall_clock_s=300), created=1000))
    store.create_task(dict(task_id='sibling', objective='o', constraints=dict(campaign_budget_owner='owner')))
    store.create_task(dict(task_id='child', objective='o', contract_id=write_contract(tmp_path, preliminary_nodes()),
                           constraints=dict(campaign_budget_owner='owner'), budget=dict(max_turns=20, wall_clock_s=500)))
    task = store.get_task('child')
    seed_plan(store, task)
    controller = Controller(store=store, clock=lambda: 1250)
    for name, turns in [('owner', 3), ('sibling', 4), ('child', 2)]:
        controller._state_path(name).write_text(json.dumps(dict(turns=turns, active_s=5, tick=None)))
    monkeypatch.setattr(time, 'time', controller.clock)
    assert brief(store, 'child')['budget_left'] == controller._remaining(task, controller._load('child')) == {
        'turns': 3, 'wall_clock_s': 50}


def test_turn_history_keeps_issued_and_closed_host_records_for_this_node(planned):
    turn = scheduler.issue_turn(planned, 'pf', 'integrate', 1, deadline_s=30)
    scheduler.finalize(planned, 'pf', 'integrate', None, 'need a different spec', turn=turn['token'])
    closed = scheduler.close_turn(planned, 'pf', turn['turn_id'], 124)
    scheduler.issue_turn(planned, 'pf', 'build', 1, deadline_s=30)
    opened = scheduler.issue_turn(planned, 'pf', 'integrate', 2, deadline_s=30, mode='revise')
    record(planned, scheduler.TURN_END_KIND, dict(closed, outcome='admitted'), host=False)
    issued, outcome, pending = brief(planned)['history']['scheduler_turns']
    assert [r['kind'] for r in (issued, outcome, pending)] == [scheduler.TURN_KIND, scheduler.TURN_END_KIND,
                                                                scheduler.TURN_KIND]
    assert issued['values']['turn_id'] == outcome['values']['turn_id'] == turn['turn_id']
    assert pending['values']['turn_id'] == opened['turn_id']
    assert pending['values']['mode'] == 'revise' and pending['values']['attempt'] == 2
    assert outcome['id'] == closed['obs_id']
    assert outcome['values']['outcome'] == 'owner_decision_needed' and outcome['values']['returncode'] == 124
    assert outcome['values']['problems'] == closed['problems'] and closed['problems']
    assert 'token_sha256' not in issued['values']


def test_request_history_follows_node_less_results_to_the_host_request(planned):
    cc = record(planned, 'cc_request', dict(node_id='integrate', kind='fix', why='bad verifier'))
    other = record(planned, 'cc_request', dict(node_id='build', kind='fix'))
    record(planned, 'cc_request_dispatch', dict(request_id=other, returncode=0))
    sent = record(planned, 'cc_request_dispatch', dict(request_id=cc, returncode=17))
    resolved = record(planned, 'cc_request_resolved', dict(request_id=cc, node_id='integrate', how='new release'))
    request = record(planned, 'replan_request', dict(node_id='integrate', reason='missing input'))
    result = record(planned, 'replan_result', dict(request_id=request, outcome='revised'))
    record(planned, 'replan_result', dict(request_id=request, outcome='no_plan'), host=False)
    actions = brief(planned)['history']['scheduler_actions']
    assert [a['id'] for a in actions] == [cc, sent, resolved, request, result]
    assert [a['kind'] for a in actions] == ['cc_request', 'cc_request_dispatch', 'cc_request_resolved',
                                            'replan_request', 'replan_result']
    assert actions[0]['values']['kind'] == 'fix' and actions[1]['values']['returncode'] == 17
    assert actions[-1]['values']['outcome'] == 'revised'


def test_capsule_and_node_histories_report_their_own_finished_decisions(planned, tmp_path):
    from jiuwenswarm.ccv2.ccv2 import Host, load
    import shutil
    import yaml

    candidate = tmp_path / "release-under-test"
    shutil.copytree(scheduler_brief.ccs_root() / "thing", candidate)
    manifest = candidate / "cc.yaml"
    declaration = load(manifest)
    host = Host(planned.home / "ccstore")
    assert scheduler.finalize(planned, 'pf', 'integrate', good_final(), 'first admission')['admitted']
    releases = []
    for index, outcomes in enumerate([['pass', 'fail', 'error'], ['pass']]):
        version = f'1.{index}.0'
        manifest.write_text(yaml.safe_dump(dict(declaration, version=version), sort_keys=False))
        pin = dict(version=version, release=host.prepare(candidate))
        releases.append(pin)
        binding = f'bind{index}'
        record(planned, 'node_dispatch_binding', dict(node_id='build', node_contract='build', digest=binding, final_digest='final',
                                                      releases={CC: pin}))
        for outcome in outcomes:
            values = dict(node_id='build', output=f'cc:{CC}', binding=binding, subjects={},
                          state='finished', passed=outcome == 'pass', outcome=outcome,
                          findings=[dict(detail=f'capsule {outcome}')])
            latest = record(planned, 'node_check', values)
        record(planned, 'node_check', dict(values, state='running'))
    verdict = record(planned, 'node_check', dict(node_id='build', output='node', subjects={}, state='finished',
                                                passed=False, outcome='fail', issues=['artifact incomplete']))
    result = brief(planned)
    history = result['capsule_history']['build'][CC]
    assert [history[k] for k in ('pass_count', 'fail_count', 'error_count')] == [2, 1, 1]
    assert history['releases'] == releases
    assert history['latest']['id'] == latest and history['latest']['findings'] == [dict(detail='capsule pass')]
    node = result['node_verdict_history']['build']
    assert [node[k] for k in ('pass_count', 'fail_count', 'error_count')] == [0, 1, 0]
    assert node['records'][0]['id'] == verdict and node['records'][0]['issues'] == ['artifact incomplete']
    admitted = result['capsule_history']['integrate'][CC]
    assert admitted['pass_count'] == 0 and admitted['releases'][0]['version'] == scheduler.catalog()[CC]['version']


def test_superseded_capsule_check_keeps_the_next_scheduler_brief_readable(planned):
    check = dict(node_id='build', output=f'cc:{CC}', binding='previous', subjects={},
                 state='finished', passed=False, outcome='superseded')
    superseded = record(planned, 'node_check', check)
    history = brief(planned)['capsule_history']['build'][CC]
    assert history['superseded_count'] == 1
    assert history['latest']['id'] == superseded
    assert [history[k] for k in ('pass_count', 'fail_count', 'error_count')] == [0, 0, 0]
    accepted = record(planned, 'node_check', dict(check, binding='current', passed=True, outcome='pass'))
    history = brief(planned)['capsule_history']['build'][CC]
    assert history['superseded_count'] == history['pass_count'] == 1
    assert history['latest']['id'] == accepted and history['latest']['verdict'] == 'pass'


def test_host_measurement_alone_grants_no_capsule_signoff_or_node_verdict(planned):
    record(planned, 'node_check', dict(node_id='build', output='sources', state='finished', passed=True,
                                       verifier=dict(cc=CC, release='0' * 64)))
    result = brief(planned)
    assert not result['capsule_history']['build']
    assert result['node_verdict_history']['build']['records'] == []


def test_bad_notes_report_their_file_and_leave_other_notes_readable(planned):
    path = directory(planned.home, 'pf')
    path.mkdir(parents=True, exist_ok=True)
    (path / 'broken.json').write_text('{')
    (path / 'wrong-shape.json').write_text('[]')
    good = publish(planned.home, 'pf', 'retry the smaller build')
    notes = brief(planned)['history']['operator']['notes']
    assert [n['text'] for n in notes if n.get('note_id') == good['note_id']] == [good['text']]
    assert {n['file'] for n in notes if n.get('error')} == {'broken.json', 'wrong-shape.json'}


def test_contract_read_failure_after_node_contract_resolution_aborts_the_brief(planned, monkeypatch):
    contracts = scheduler._contracts(planned, planned.get_task('pf'))
    monkeypatch.setattr(scheduler, '_contracts', lambda *args: contracts)

    def unreadable(*args):
        raise OSError('contract storage offline')

    monkeypatch.setattr(contract, 'load_for_task', unreadable)
    with pytest.raises((ValueError, OSError), match='contract storage offline'):
        brief(planned)


def test_revise_paging_preserves_failure_and_the_working_contract(store, tmp_path, monkeypatch, contract_capsules):
    nodes = preliminary_nodes()
    nodes['nodes'][0]['briefing'] = dict(summary='Check the unset path', facts=['Retain stock outputs.'])
    store.create_task(dict(task_id='pf', objective='o', contract_id=write_contract(tmp_path, nodes)))
    seed_plan(store, store.get_task('pf'))
    final = good_final(nodes['nodes'][0])
    assert scheduler.finalize(store, 'pf', 'integrate', final, 'first admission')['admitted']
    failed = fail(store, task_id='pf')
    full = brief(store)
    for i in range(30):
        record(store, 'operator_halt', dict(key=f'h{i}', reason='long history' * 500))
    # Force last-resort paging, including the case where the required context itself exceeds the limit.
    monkeypatch.setattr(scheduler_brief, 'BRIEF_CHARS', 1000)
    small = brief(store)
    assert small['failure']['failed_check'] == failed
    for key in ('preliminary', 'inputs', 'current_final', 'draft_final', 'briefing'):
        assert small[key] == full[key]
    assert 'over_budget' in small['bounds']
    assert any(p['at'] == 'history.operator.halts' and p['kept'] == 0 for p in small['bounds']['paged'])


def test_revise_pages_old_checks_within_budget_and_keeps_the_latest_failure(planned, monkeypatch):
    assert scheduler.finalize(planned, 'pf', 'integrate', good_final(), 'first admission')['admitted']
    for i in range(60):
        record(planned, 'node_check', dict(node_id='integrate', state='finished', passed=False, output='change',
                                           verifier=dict(cc=CC, checks=[dict(name='gate', status='fail',
                                                                            detail=f'{i}: ' + 'x' * 4000)])))
    failed = fail(planned, task_id='pf')
    monkeypatch.setattr(scheduler_brief, 'BRIEF_CHARS', 24_000)
    small = brief(planned)
    assert scheduler_brief._size(small) <= 24_000
    assert small['failure']['failed_check'] == small['failure']['check']['id'] == failed
    assert small['failure']['checks'][-1]['id'] == failed
    assert any(p['at'] == 'failure.checks' and p['kept'] < 61 for p in small['bounds']['paged'])

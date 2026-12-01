"""Regression cases for interrupted and reopened scheduler work."""
import json
import os
import shutil
import subprocess
import sys
import time

import pytest

from jiuwenswarm.factory import node_check, run_pause, scheduler, scheduler_actions as actions, scheduler_brief
from jiuwenswarm.factory.controller import Controller
from jiuwenswarm.factory.taskgraph import operator_patch

from test_node_finalize import CC, good_final, planned
from test_scheduler_revise import fail, failing, node, revised_final


def request_repair(store):
    return actions.request_cc(store, 'rv', 'integrate', dict(
        kind='fix', target={'cc': CC}, why='repair the capsule', evidence_ids=[fail(store)]))


def test_capsule_repairs_consume_the_node_attempt_cap(failing, monkeypatch):
    monkeypatch.setenv('FACTORY_CC_FACTORY', 'true')
    release = 'first'
    monkeypatch.setattr(actions, '_release', lambda cc: ('1', release))
    for generation in (2, 3):
        request = request_repair(failing)
        release = f'repair-{generation}'
        resolved, = actions.poll_cc_requests(failing, 'rv')
        assert resolved['request_id'] == request['request_id']
        result = scheduler.finalize(failing, 'rv', 'integrate', revised_final(generation), 'use the repair')
        if generation == 2:
            assert result['admitted']
            fail(failing)
            assert actions.failures(failing, 'rv')[0]['attempts'] == 2
        else:
            assert result['outcome'] == 'owner_decision_needed' and not result['admitted']
    assert len(scheduler.recorded_finals(failing, 'rv')) == 2


@pytest.mark.parametrize('historical', [False, True])
def test_same_version_capsule_repair_can_refinalize(planned, tmp_path, monkeypatch, historical):
    root = tmp_path / 'catalog'
    folder = scheduler.catalog()[CC]['folder']
    shutil.copytree(scheduler_brief.ccs_root() / folder, root / folder)
    monkeypatch.setattr(scheduler_brief, 'ccs_root', lambda: root)
    monkeypatch.setenv('FACTORY_CC_FACTORY', 'true')
    with monkeypatch.context() as patch:
        if historical:
            # Persist the admission format that preceded release pins.
            insert = planned._insert

            def historical_insert(table, row):
                if table == 'observations' and row['kind'] == scheduler.FINAL_KIND:
                    values = row['values']
                    values.pop('cc_releases', None)
                    if 'version_key' in values:
                        values['repeat_key'] = values.pop('version_key')
                return insert(table, row)

            patch.setattr(planned, '_insert', historical_insert)
        assert scheduler.finalize(planned, 'pf', 'integrate', good_final(), 'first')['admitted']
    actions.request_cc(planned, 'pf', 'integrate', dict(kind='fix', target={'cc': CC}, why='fix behavior',
                                                       evidence_ids=[fail(planned, 'pf')]))
    assert not actions.poll_cc_requests(planned, 'pf')
    (root / folder / 'repair.txt').write_text('corrected release')
    assert actions.poll_cc_requests(planned, 'pf')
    assert scheduler.finalize(planned, 'pf', 'integrate', good_final(), 'use repaired capsule')['admitted']
    operator_patch(planned, 'pf', 'reopen', 'integrate', 'retry unchanged')
    assert not scheduler.finalize(planned, 'pf', 'integrate', good_final(), 'identical')['admitted']


def test_replacement_pass_clears_give_up(failing):
    controller = Controller(store=failing, scheduler=lambda *args: 0)
    state = {}
    check = fail(failing)
    controller._revise_failed('rv', state)
    assert state['scheduler_stuck_at']['integrate']['check_id'] == check
    failing.append_observation('rv', dict(kind='node_check', values=dict(node_id='integrate', output='change',
                               state='finished', passed=True, outcome='pass')))
    controller._scheduler_requests('rv', state)
    assert not state['parallel_stuck'] and not state['revise_tries']


def test_merge_reopen_count_reaches_revise_brief(failing):
    check = fail(failing)
    scheduler.host_record(failing, 'rv', actions.MERGE_REOPEN_KIND, dict(node_id='integrate', predecessor='other',
                          conflict=check), by='scheduler', module=actions.MODULE, limitations='recorded reopen')
    failure = scheduler.finalize_brief(failing, 'rv', 'integrate')['failure']
    assert failure['attempts_used'] == actions.failures(failing, 'rv')[0]['attempts'] == 2


def test_superseded_generation_error_is_recorded_as_stale(failing):
    from jiuwenswarm.factory.final_binding import require_final
    checks = node_check.NodeChecks(failing)
    generation = node_check.generation_of(node(failing), require_final(failing, 'rv', 'integrate', purpose='check'))
    packet = dict(key='1' * 64, generation=generation)
    seq = checks._request('rv', 'integrate', 'change', packet)
    operator_patch(failing, 'rv', 'reopen', 'integrate', 'replace first final')
    assert scheduler.finalize(failing, 'rv', 'integrate', revised_final(), 'next final')['admitted']
    late = checks._record('rv', 'integrate', dict(packet, node_id='integrate', output='change', state='finished',
                          request_seq=seq, passed=False, outcome='error', reason='late worker error'), [])
    for _ in range(2):
        assert actions.retry_check_errors(failing, 'rv') == (set(), set())
    stale, = scheduler._host_records(failing, 'rv', 'scheduler_check_stale')
    assert stale[1]['check_id'] == late['obs_id'] and stale[1]['request_seq'] == seq


@pytest.mark.parametrize('lost_claim', ['expired', 'missing'])
def test_lost_retry_is_charged_until_pause(store, tmp_path, monkeypatch, lost_claim):
    from scripts.factory import smoke_scheduler as smoke
    task = 'retry'
    roots = smoke.check_roots(smoke.make_ccs(tmp_path))
    smoke.new_task(store, tmp_path, task, smoke.preliminary_nodes())
    scheduler.finalize(store, task, 'integrate', good_final(), 'first')
    checkout = smoke.make_checkout(tmp_path / 'checkout')
    (checkout / 'a.c').write_text('int a = 1;\n')
    script = tmp_path / 'offline.py'
    script.write_text('raise SystemExit("reviewer unavailable")')
    monkeypatch.setenv('FACTORY_REVIEW_CMD', f'{sys.executable} {script}')
    checks = node_check.NodeChecks(store, ccs_roots=roots)
    error = checks.start(task, 'integrate', checkout=checkout, background=False)
    assert error['outcome'] == 'error'
    monkeypatch.setattr(node_check, '_spawn', lambda *args, **kwargs: None)
    claim = checks._root() / error['check_id'] / 'running'
    for _ in range(actions.ERROR_RETRIES):
        assert actions.retry_check_errors(store, task)[0] == {'integrate'}
        assert claim.exists()
        assert actions.retry_check_errors(store, task)[0] == {'integrate'}
        if lost_claim == 'expired':
            os.utime(claim, (1, 1))
        else:
            claim.unlink()
        actions.retry_check_errors(store, task)
    for _ in range(2):
        if not run_pause.current(store, task):
            actions.retry_check_errors(store, task)
    pause = run_pause.current(store, task)
    assert pause and 'claim' in pause['reason']
    finished = [c for c in node_check.checks_for(store, task, 'integrate') if c['state'] == 'finished']
    assert [c['request_seq'] for c in finished] == [1, 2, 3]
    assert all(c['outcome'] == 'error' for c in finished)


def test_host_error_pause_survives_interruption(planned, monkeypatch):
    turn = scheduler.issue_turn(planned, 'pf', 'integrate', 1, deadline_s=60)

    def crash(*args, **kwargs):
        raise RuntimeError('injected interruption')

    monkeypatch.setattr(scheduler, 'proposal_problems', crash)
    refused = scheduler.finalize(planned, 'pf', 'integrate', good_final(), 'first', turn=turn['token'])
    assert refused['outcome'] == 'host_error'
    with monkeypatch.context() as patch:
        patch.setattr(run_pause, 'pause', crash)
        with pytest.raises(RuntimeError, match='interruption'):
            scheduler.close_turn(planned, 'pf', turn['turn_id'], 0)
    scheduler.reconcile_turns(planned, 'pf')
    assert run_pause.current(planned, 'pf')['reason'].startswith('Host validation failed')
    run_pause.resume(planned, 'pf', 'validation repaired')
    scheduler.reconcile_turns(planned, 'pf')
    assert run_pause.current(planned, 'pf') is None


def test_operator_can_cancel_capability_only_request(failing):
    req = scheduler.host_record(failing, 'rv', actions.CC_REQUEST_KIND, dict(
        node_id='integrate', kind='new', target=None, capability='historical', at=time.time()),
        by='scheduler', module=actions.MODULE, limitations='historical request')
    operator_patch(failing, 'rv', 'hold', 'integrate', actions.AWAITING_CC + req['obs_id'])
    actions.poll_cc_requests(failing, 'rv')
    assert run_pause.current(failing, 'rv')
    cmd = [sys.executable, '-m', actions.__name__, 'cancel-cc-request', 'rv', req['obs_id'],
           'capability no longer required', '--home', str(failing.home)]
    cancelled = json.loads(subprocess.check_output(cmd, text=True))
    assert cancelled['how'] == 'cancelled'
    run_pause.resume(failing, 'rv', 'continue')
    assert not actions.poll_cc_requests(failing, 'rv') and not actions.open_cc_requests(failing, 'rv')
    assert not node(failing).get('hold') and not run_pause.current(failing, 'rv')
    resolved, = scheduler._host_records(failing, 'rv', actions.CC_RESOLVED_KIND)
    assert resolved[1]['request_id'] == req['obs_id'] and resolved[1]['by'] == 'operator'

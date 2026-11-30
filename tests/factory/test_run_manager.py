"""The run manager's first step (review item 14): one idempotent turn per durable checkpoint, limited to
evidence-linked fix notes and human questions, recorded by=manager-agent. Fake managers only."""
import json

import pytest

from jiuwenswarm.factory import corrections, run_manager, run_pause, scheduler
from jiuwenswarm.factory.controller import Controller
from jiuwenswarm.factory.halt_policy import STEP_REASON
from jiuwenswarm.factory.taskgraph import operator_patch

from test_node_finalize import planned  # noqa: F401


def halt(store):
    row = store.append_observation('pf', dict(kind='node_check', host_run=dict(by='test'), values=dict(
        node_id='integrate', output='change', state='finished', passed=False)))
    halted = store.append_observation('pf', dict(kind='operator_halt', host_run=dict(by='test'), values=dict(
        key='checks:integrate:change:x', node_id='integrate', reason='two failed checks', evidence=[row['obs_id']])))
    return row['obs_id'], halted['obs_id']


def test_one_fix_note_per_halt_across_controller_restarts(planned):
    check, halted = halt(planned)
    calls = []

    def manager(brief):
        calls.append(brief['checkpoint']['checkpoint'])
        assert brief['evidence'][0]['id'] == halted and brief['allowed'] == ['fix_note', 'question']
        return [dict(type='fix_note', text='Rebuild with the gate checked before the matmul.', evidence_ids=[check])]
    for _ in range(2):  # a restart replays the checkpoint
        Controller(store=planned, facade=object(), manager=manager)._manage('pf', {})
    assert calls == ['halt:' + halted]
    notes = run_manager.actions(planned, 'pf')
    assert len(notes) == 1 and notes[0]['by'] == 'manager-agent' and notes[0]['evidence_ids'] == [check]
    timeline = corrections.project(planned.dump('pf'))['integrate']['events']
    assert any(e['actor'] == 'manager-agent' and e['kind'] == 'note' for e in timeline)


def test_the_manager_cannot_pass_change_excuse_release_or_approve(planned):
    check, halted = halt(planned)
    planned.create_attempt('pf', dict(attempt_id='a1', kind='build', idem_key='i', fingerprint='f',
                                      request={'node_id': 'integrate'}))
    planned.transition_attempt('pf', 'a1', 'running')
    planned.transition_attempt('pf', 'a1', 'failed')
    other = planned.append_observation('pf', dict(kind='node_check', host_run=dict(by='test'), values=dict(
        node_id='build', output='sources', state='finished', passed=False)))['obs_id']
    tries = [dict(type='pass_check', check_id=check), dict(type='edit_verifier_inputs', inputs={'tolerance': 99}),
             dict(type='excuse', attempt_id='a1'), dict(type='approve_model_load', recipe='serve'),
             dict(type='release', node_id='integrate'), dict(type='resume'),
             dict(type='fix_note', text='raise the tolerance', evidence_ids=[check], verifier_inputs={'tolerance': 9}),
             dict(type='fix_note', text='unrelated', evidence_ids=[other]),
             dict(type='fix_note', text='invented', evidence_ids=['no-such-record']),
             dict(type='question', text='Is the 5-point margin a hard requirement?', evidence_ids=[check])]
    controller = Controller(store=planned, facade=object(), manager=lambda brief: tries)
    controller.pause('pf', 'operator looks at the failures')
    turn = controller._manage('pf', {})[0]
    assert len(turn['admitted']) == 1 and len(turn['refused']) == len(tries) - 1, (turn['refused'], turn['error'])
    reasons = ' '.join(r['reason'] for r in turn['refused'])
    assert 'verifier and the host gate' in reasons and 'only the operator excuses' in reasons and 'ledger' in reasons
    assert not scheduler.excused(planned, 'pf')
    assert run_pause.current(planned, 'pf')['by'] == 'operator'  # the operator's pause stays in force
    assert planned._db.execute("SELECT COUNT(*) FROM observations WHERE kind='node_check'").fetchone()[0] == 2
    assert 'margin' in (planned.home / 'QUESTIONS.md').read_text()


def test_a_step_checkpoint_and_a_failing_manager_get_one_turn_each(planned):
    operator_patch(planned, 'pf', 'hold', 'integrate', STEP_REASON)
    calls = []

    def manager(brief):
        calls.append(brief['checkpoint']['kind'])
        raise RuntimeError('transport down')
    controller = Controller(store=planned, facade=object(), manager=manager)
    controller._manage('pf', {})
    controller._manage('pf', {})
    assert calls == ['step']
    turn = next(iter(run_manager.turns(planned, 'pf').values()))
    assert turn['error'].startswith('RuntimeError') and turn['admitted'] == []


def test_no_manager_means_no_turns(planned):
    halt(planned)
    assert Controller(store=planned, facade=object())._manage('pf', {}) == []
    assert run_manager.turns(planned, 'pf') == {}

"""Tests for ME-01: telemetry events, summary KPIs, show output, and run_record.compute_run_metrics."""
from __future__ import annotations

import json
import pytest

from jiuwenswarm.factory import run_record, telemetry
from jiuwenswarm.factory.store import Store


def test_telemetry_record_emits_new_observation_kinds_and_helpers(tmp_path):
    with Store(tmp_path / 'store') as store:
        store.create_task({'task_id': 't1', 'objective': 'measure me01'})

        store.append_observation('t1', dict(
            obs_id='chk-cc-1',
            kind='node_check',
            values=dict(
                node_id='deliver', output='cc:factory.build', state='finished',
                outcome='pass', passed=True, decided_by='checker_agent',
                duration_ms=420.0, session_id='sess-1', subjects={'a': {}},
            ),
            host_run={'by': 'node_check'},
        ))
        store.append_observation('t1', dict(
            obs_id='chk-node-1',
            kind='node_check',
            values=dict(
                node_id='deliver', output='node', state='finished',
                outcome='pass', passed=True, decided_by='node_verifier',
                duration_ms=580.0, session_id='sess-2', subjects={'a': {}},
            ),
            host_run={'by': 'node_check'},
        ))
        store.append_observation('t1', dict(
            obs_id='chk-pending',
            kind='node_check',
            values=dict(node_id='deliver', output='node', state='running'),
            host_run={'by': 'node_check'},
        ))
        store.append_observation('t1', dict(
            obs_id='cr-1',
            kind='capped_run',
            values=dict(node_id='measure', outcome='ok', kind='llama_bench', wall_s=12.5, passed=True),
            host_run={'by': 'capped runner', 'attempt_id': 'att-cr-1'},
        ))
        store.append_observation('t1', dict(
            obs_id='lr-1',
            kind='lab_report',
            values=dict(
                node_id='deliver', request_id='req-1', valid=True, verdict='pass',
                outcome='ok', passed=True, improved=True, ratio=1.18, spark_s=1800.0,
                admission_id='adm-1',
            ),
            host_run={'by': 'lab_manager'},
        ))
        store.append_observation('t1', dict(
            obs_id='pause-1',
            kind='operator_pause',
            values=dict(action='pause', at=1000.0, by='operator', reason='check gpu'),
            host_run={'by': 'operator'},
        ))
        store.append_observation('t1', dict(
            obs_id='resume-1',
            kind='operator_pause',
            values=dict(action='resume', pause='pause-1', at=1120.0, by='operator', reason='fixed'),
            host_run={'by': 'operator'},
        ))
        store.append_observation('t1', dict(
            obs_id='halt-1',
            kind='operator_halt',
            values=dict(at=1050.0, by='halt_policy', node_id='measure', key='h1', reason='stalled'),
            host_run={'by': 'halt_policy'},
        ))
        store.append_observation('t1', dict(
            obs_id='exc-1',
            kind='attempt_excused',
            values=dict(attempt_id='att-lab-fail-1', node_id='measure', kind='lab', reason='power glitch'),
            host_run={'by': 'operator'},
        ))
        store.append_observation('t1', dict(
            obs_id='reuse-1',
            kind='reuse_decision',
            values=dict(action='reuse_receipt', kind='pack', compat_key='ck-1', node_id='pack'),
            host_run={'by': 'scheduler'},
        ))

        telemetry.emit_reviewer_call(
            store.home, 't1', role='checker', selector='cc:factory.pack',
            node_id='pack', outcome='fail', passed=False, duration_ms=250.0,
            tokens={'input_tokens': 200, 'output_tokens': 50},
        )
        telemetry.emit_reuse(
            store.home, 't1', action='skip_stable_failure', kind='native_result',
            compat_key='ck-2', node_id='infer',
        )

        events = telemetry.read_events(store.home, 't1')
        kinds = {e['event'] for e in events}
        assert {
            'node.check', 'capped.run', 'lab.report', 'operator.pause',
            'operator.halt', 'attempt.excused', 'reuse.decision', 'reviewer.call',
        }.issubset(kinds)
        assert not any(e.get('record_id') == 'chk-pending' for e in events)

        res = telemetry.summary(events)
        assert {'capabilities', 'turns', 'jobs', 'where_time_went', 'metrics'} == set(res.keys())
        m = res['metrics']
        assert m['reviewer_calls']['total'] == 3
        assert m['reviewer_calls']['by_role'] == {'checker': 2, 'node_verifier': 1}
        assert m['reviewer_calls']['passed'] == 2
        assert m['reviewer_calls']['failed'] == 1
        assert m['reviewer_calls']['duration_ms'] == pytest.approx(1250.0)
        assert m['operator_rescue'] == {'incidents': 1, 'total_s': pytest.approx(120.0), 'open_pause_since': None}
        assert m['reuse'] == {'receipts_reused': 1, 'inflight_linked': 0, 'stable_failures_skipped': 1}


def test_telemetry_summary_all_me01_kpis_and_show(tmp_path, capsys):
    events = [
        dict(event='agent.turn', task_id='t', ts=1000.0, turn=1, duration_ms=1500.0,
             tool_calls={'cc': 2}, tokens={'input_tokens': 400, 'output_tokens': 100}, outcome='ok'),
        dict(event='scheduler.turn', task_id='t', ts=1050.0, node_id='n1', attempt=1,
             duration_ms=800.0, tool_calls={}, tokens={'input_tokens': 300, 'output_tokens': 80}, outcome='ok'),
        dict(event='reviewer.call', task_id='t', ts=1100.0, role='checker', selector='cc:pack',
             outcome='pass', passed=True, duration_ms=300.0, tokens={'input_tokens': 150, 'output_tokens': 20},
             record_id='chk-1', session_id='s-1'),
        dict(event='node.check', task_id='t', ts=1101.0, role='checker', selector='cc:pack',
             outcome='pass', passed=True, duration_ms=300.0, record_id='chk-1', session_id='s-1', is_reviewer=True),
        dict(event='reviewer.call', task_id='t', ts=1150.0, role='node_verifier', selector='node',
             outcome='error', passed=False, error_kind='TIMEOUT', duration_ms=500.0),
        dict(event='capped.run', task_id='t', ts=1200.0, outcome='ok', kind='measure', passed=True),
        dict(event='job.transition', task_id='t', ts=1300.0, attempt_id='lab-1', kind='lab',
             **{'from': 'running', 'to': 'failed'}, queue_wait_s=1.0, run_s=600.0),
        dict(event='job.transition', task_id='t', ts=1400.0, attempt_id='lab-2', kind='lab',
             **{'from': 'running', 'to': 'failed'}, queue_wait_s=1.0, run_s=600.0),
        dict(event='attempt.excused', task_id='t', ts=1410.0, attempt_id='lab-1', reason='host reboot'),
        dict(event='lab.report', task_id='t', ts=1600.0, request_id='req-1', passed=True,
             verdict='improved', improved=True, spark_s=600.0, custody=True),
        dict(event='lab.custody', task_id='t', ts=1610.0, request_id='req-1', accepted=True),
        dict(event='lab.custody', task_id='t', ts=2800.0, node_id='publish-source',
             request_id='req-2', accepted=True),
        dict(event='node.check', task_id='t', ts=2800.0, node_id='deliver', selector='node',
             role='node_verifier', outcome='pass', passed=True, record_id='chk-deliv', is_reviewer=True, duration_ms=200.0),
        dict(event='operator.pause', task_id='t', ts=2000.0, record_id='p1', action='pause', at=2000.0, by='op'),
        dict(event='operator.pause', task_id='t', ts=2090.0, record_id='r1', action='resume', pause='p1', at=2090.0, by='op'),
        dict(event='operator.pause', task_id='t', ts=2700.0, record_id='p2', action='pause', at=2700.0, by='op'),
        dict(event='reuse.decision', task_id='t', ts=2750.0, action='reuse_receipt', kind='pack', compat_key='a'),
        dict(event='reuse.decision', task_id='t', ts=2760.0, action='reuse_receipt', kind='inspect', compat_key='b'),
        dict(event='reuse.decision', task_id='t', ts=2770.0, action='link_inflight', kind='build', compat_key='c'),
        dict(event='reuse.decision', task_id='t', ts=2780.0, action='skip_stable_failure', kind='native_result', compat_key='d'),
    ]

    res = telemetry.summary(events)
    m = res['metrics']

    assert m['candidates_accepted'] == 2
    assert m['candidates_per_factory_hour'] == pytest.approx(4.0)
    assert m['verified_improvements'] == 1
    assert m['verified_improvements_per_spark_hour'] == pytest.approx(2.0)
    assert m['time_to_first_inference_s'] == pytest.approx(200.0)
    assert m['time_to_first_custody_s'] == pytest.approx(600.0)
    assert m['reviewer_calls'] == {
        'total': 3,
        'by_role': {'checker': 1, 'node_verifier': 2},
        'passed': 2,
        'failed': 0,
        'errors': 1,
        'duration_ms': pytest.approx(1000.0),
    }
    assert m['model_turns'] == {
        'actor_turns': 1,
        'scheduler_turns': 1,
        'reviewer_calls': 3,
        'total_turns': 5,
        'total_tokens': 1050,
    }
    assert m['failed_lab_attempts'] == {'total': 2, 'excused': 1, 'unexcused': 1}
    assert m['operator_rescue'] == {'incidents': 2, 'total_s': pytest.approx(90.0), 'open_pause_since': 2700.0}
    assert m['reuse'] == {'receipts_reused': 2, 'inflight_linked': 1, 'stable_failures_skipped': 1}

    empty_m = telemetry.summary([])['metrics']
    assert empty_m['candidates_per_factory_hour'] is None
    assert empty_m['verified_improvements_per_spark_hour'] is None
    assert empty_m['time_to_first_custody_s'] is None
    assert empty_m['time_to_first_inference_s'] is None

    for e in events:
        telemetry.emit(tmp_path, e['event'], e['task_id'], **{k: v for k, v in e.items() if k not in {'event', 'task_id', 'ts'}})
    telemetry.show(home=tmp_path, task_id='t')
    out = capsys.readouterr().out
    assert 'KPI: accepted=2' in out
    assert 'reuse=r2/i1/s1' in out

    telemetry.show(home=tmp_path, task_id='t', as_json=True)
    parsed = json.loads(capsys.readouterr().out)
    assert parsed['metrics']['candidates_accepted'] == 2


def test_run_record_compute_run_metrics_from_snapshot():
    snapshot = {
        'nodes': [
            {
                'node_id': 'implement',
                'state': 'done',
                'turns': [
                    {'turn_id': 'st-1', 'issued': 1000.0, 'tokens': {'input_tokens': 500, 'output_tokens': 100}},
                ],
                'turn_outcomes': [{'turn_id': 'st-1', 'ended': 1020.0}],
                'cc_signoffs': [
                    {'obs_id': 'so-1', 'created': 1100.0, 'verdict': 'pass', 'passed': True, 'duration_ms': 350.0},
                    {'obs_id': 'so-2', 'created': 1150.0, 'verdict': 'fail', 'passed': False, 'duration_ms': 450.0},
                ],
                'node_verdicts': [
                    {'obs_id': 'nv-1', 'created': 1200.0, 'verdict': 'pass', 'passed': True, 'duration_ms': 500.0},
                ],
            },
            {
                'node_id': 'deliver',
                'state': 'done',
                'turns': [{'turn_id': 'st-2', 'issued': 1300.0}],
                'cc_signoffs': [],
                'node_verdicts': [
                    {'obs_id': 'nv-deliv', 'created': 2800.0, 'verdict': 'pass', 'passed': True, 'duration_ms': 200.0},
                ],
            },
        ],
        'attempts': [
            {'attempt_id': 'lab-ok', 'kind': 'lab', 'state': 'succeeded', 'started': 1400.0, 'ended': 2000.0, 'resources': {}},
            {'attempt_id': 'lab-f1', 'kind': 'lab', 'state': 'failed', 'started': 2050.0, 'ended': 2350.0, 'resources': {}},
            {'attempt_id': 'lab-f2', 'kind': 'spark_eval', 'state': 'failed', 'started': 2400.0, 'ended': 2700.0, 'resources': {}},
        ],
        'decisions': [
            {'rev': 1, 'created': 2750.0, 'action': {'type': 'accept', 'ratio': 1.25}},
        ],
        'pause_history': [
            {'obs_id': 'p1', 'action': 'pause', 'at': 1500.0, 'by': 'op'},
            {'obs_id': 'r1', 'action': 'resume', 'pause': 'p1', 'at': 1680.0, 'by': 'op'},
        ],
        'actions': [
            {'kind': 'lab_custody', 'obs_id': 'req-1:request', 'created': 2800.0,
             'values': {'node_id': 'publish-source', 'request_id': 'req-1', 'accepted': True}},
            {'kind': 'actor_turn', 'obs_id': 'at-1', 'created': 1030.0, 'values': {'tokens': {'input_tokens': 250, 'output_tokens': 50}}},
            {'kind': 'attempt_excused', 'obs_id': 'ex-1', 'created': 2360.0, 'values': {'attempt_id': 'lab-f1', 'reason': 'host reset'}},
            {'kind': 'reuse_decision', 'obs_id': 'ru-1', 'created': 1040.0, 'values': {'action': 'reuse_receipt', 'kind': 'pack'}},
            {'kind': 'reuse_decision', 'obs_id': 'ru-2', 'created': 1045.0, 'values': {'action': 'link_inflight', 'kind': 'build'}},
            {'kind': 'reuse_decision', 'obs_id': 'ru-3', 'created': 1050.0, 'values': {'action': 'skip_stable_failure', 'kind': 'native_result'}},
        ],
    }

    m = run_record.compute_run_metrics(snapshot)
    assert m['candidates_accepted'] == 1
    assert m['candidates_per_factory_hour'] == pytest.approx(2.0)
    assert m['verified_improvements'] == 1
    assert m['verified_improvements_per_spark_hour'] == pytest.approx(3.0)
    assert m['time_to_first_inference_s'] == pytest.approx(1000.0)
    assert m['time_to_first_custody_s'] == pytest.approx(1800.0)
    assert m['reviewer_calls'] == {
        'total': 4,
        'by_role': {'checker': 2, 'node_verifier': 2},
        'passed': 3,
        'failed': 1,
        'errors': 0,
        'duration_ms': pytest.approx(1500.0),
    }
    assert m['model_turns'] == {
        'actor_turns': 1,
        'scheduler_turns': 2,
        'reviewer_calls': 4,
        'total_turns': 7,
        'total_tokens': 900,
    }
    assert m['failed_lab_attempts'] == {'total': 2, 'excused': 1, 'unexcused': 1}
    assert m['operator_rescue'] == {'incidents': 1, 'total_s': pytest.approx(180.0), 'open_pause_since': None}
    assert m['reuse'] == {'receipts_reused': 1, 'inflight_linked': 1, 'stable_failures_skipped': 1}


@pytest.mark.parametrize(('gate', 'correctness', 'outcome', 'linked', 'expected'), [
    ('improved', 'pass', 'ok', True, 1),
    ('invalid', 'pass', 'ok', True, 0),
    ('not_measured', 'pass', 'ok', True, 0),
    ('improved', 'fail', 'ok', True, 0),
    ('improved', 'pass', 'measurement_failed', True, 0),
    ('improved', 'pass', 'ok', False, 0),
])
def test_ab_improvement_kpis_use_the_linked_evaluation(tmp_path, gate, correctness, outcome, linked, expected):
    with Store(tmp_path / 'store') as store:
        task_id = 'ab-kpis'
        store.create_task(dict(task_id=task_id, objective='Compare candidate and stock',
                               contract_id='ab-contract', constraints={'contract_sha256': 'a' * 64}))
        result = store.append_observation(task_id, dict(
            obs_id='lab-run:observation', kind='ab_result', values=dict(gate=gate, ratio=1.25),
            host_run={'attempt_id': 'lab-run'},
        ))
        store.add_evaluation(task_id, dict(
            eval_id='lab-run:evaluation', contract_id='ab-contract', contract_version='1', contract={},
            inputs=dict(observation_id=result['obs_id'] if linked else 'another:observation', ab_result=result['values']),
            execution_outcome=outcome, correctness=correctness, evidence_completeness='complete',
        ))
        events = telemetry.read_events(store.home, task_id)
        assert telemetry.summary(events)['metrics']['verified_improvements'] == expected
        assert run_record.run_metrics(store, task_id)['verified_improvements'] == expected

        if linked:
            # Old events retained the producer's paired record IDs.
            for event in events:
                event.pop('observation_id', None)
            assert telemetry.summary(events)['metrics']['verified_improvements'] == expected

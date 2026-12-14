"""Synthetic CPU regressions for contract-scoped quality truncation evidence."""
import copy
import json

import pytest

from benchmarks.ifbench.lab_adapter import _extract_bundle_metrics, build_lab_report
from test_ifbench_lab_integration import (
    _make_synthetic_bundle, _offline_make_run, _standard_bundle,
    _standard_measured_run, _write_package,
)


QUALITY = ['gsm8k_sample', 'ruler_sample', 'infer_check_sample']


def _contract(scope=None):
    return {'contract_id': 'muse-nvfp4-spark-v2',
            'workload': {'requests': [{'id': name} for name in QUALITY]},
            'extensions': {'factory.ifbench': {
                'gsm8k': {'natural_stop': False}, 'ruler': {'allow_truncation': True},
                'determinism': {'natural_stop': False},
                'tests': [{'id': 'any-truncation-test-name', 'check': 'zero_truncation_gate',
                           'requests': QUALITY if scope is None else scope}],
                'gates': {'zero_truncation_gate': {'max_percent': 0}},
            }}}


def _rows(run):
    return [json.loads(line) for line in (run / 'requests.jsonl').read_text().splitlines()]


def _save_rows(run, rows):
    (run / 'requests.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in rows))


def _edit_report(run, change):
    path = run / 'report.json'
    doc = json.loads(path.read_text())
    change(doc)
    path.write_text(json.dumps(doc))


def _rev4(root):
    root.mkdir()
    (root / 'rev4-summary.json').write_text(json.dumps({'L1.truncation_rate': {
        'status': 'ok', 'evidence': 'runs/formal/telemetry.jsonl',
        'value': {'selected': {'total': {'requests': 7, 'length': 0, 'percent': 0}}},
    }}))
    return root


def test_quality_truncation_counts_two_of_seven_and_excludes_other_stages(tmp_path):
    run = _standard_measured_run(tmp_path)
    rows = _rows(run)
    for row in rows:
        if row['request_id'] in {'gsm8k-0', 'ruler-0'}:
            row['finish_reason'] = 'length'
    # Performance already ends by length. Probability diagnostics must also be excluded.
    for index in range(2):
        row = copy.deepcopy(rows[-1])
        row.update(request_id=f'probability-{index}', finish_reason='length',
                   t_send_unix=161 + index * 2, t_done_unix=162 + index * 2)
        rows.append(row)
    _save_rows(run, rows)
    _edit_report(run, lambda doc: doc['benchmarks'].append({
        'benchmark': 'token_probs', 'outcome': 'ok', 't_start': 160, 't_end': 170}))
    profile = _offline_make_run(tmp_path, 'profile', 'profile', status='incomplete', profiler=True)
    _save_rows(profile, rows)
    bundle = _standard_bundle(tmp_path, [run, profile])
    result = _extract_bundle_metrics(bundle, _rev4(tmp_path / 'legacy'), contract_doc=_contract())
    evidence = result['selection']['truncation']
    assert evidence == {'requests': 7, 'length': 2, 'percent': pytest.approx(200 / 7),
                        'workloads': sorted(QUALITY), 'evidence': ['runs/formal/requests.jsonl']}
    check = result['checks']['zero_truncation_gate']
    assert check['verdict'] == 'fail'
    assert '2/7 (28.57%, max=0.00%)' in check['detail']
    package, _ = _write_package(tmp_path)
    package['contract']['document'] = _contract()
    package['lab_task']['tests'] = [{'id': 'quality-truncation', 'arms': ['baseline'],
                                  'check': 'zero_truncation_gate', 'requests': QUALITY}]
    report = build_lab_report(package, result)
    assert report['outcome'] == 'completed' and report['not_run'] == []
    assert report['checks'][0]['verdict'] == 'fail'


def test_complete_zero_truncation_quality_is_pass(tmp_path):
    run = _standard_measured_run(tmp_path)
    result = _extract_bundle_metrics(_standard_bundle(tmp_path, [run]), contract_doc=_contract())
    assert result['selection']['truncation']['requests'] == 7
    assert result['selection']['truncation']['length'] == 0
    assert result['checks']['zero_truncation_gate']['verdict'] == 'pass'


@pytest.mark.parametrize('bad', ['missing_request', 'duplicate_request', 'duplicate_outside_window',
                                 'missing_id', 'unknown_finish', 'null_finish', 'failed_request',
                                 'duplicate_benchmark', 'failed_duplicate_benchmark', 'missing_tool_result',
                                 'overlapping_window', 'missing_benchmark'])
def test_incomplete_or_ambiguous_quality_cannot_pass_or_use_legacy_summary(tmp_path, bad):
    run = _standard_measured_run(tmp_path)
    rows = _rows(run)
    row = next(row for row in rows if row['request_id'] == 'gsm8k-0')
    if bad == 'missing_request':
        rows.remove(row)
    elif bad == 'duplicate_request':
        row['request_id'] = 'gsm8k-1'
    elif bad == 'duplicate_outside_window':
        duplicate = copy.deepcopy(row)
        duplicate.update(t_send_unix=201, t_done_unix=202)
        rows.append(duplicate)
    elif bad == 'missing_id':
        row.pop('request_id')
    elif bad in {'unknown_finish', 'null_finish'}:
        row['finish_reason'] = 'content_filter' if bad == 'unknown_finish' else None
    elif bad == 'failed_request':
        row['ok'] = False
    elif bad in {'duplicate_benchmark', 'failed_duplicate_benchmark'}:
        def duplicate(doc):
            item = copy.deepcopy(doc['benchmarks'][1])
            if bad == 'failed_duplicate_benchmark':
                item['outcome'] = 'failed'
            doc['benchmarks'].append(item)
        _edit_report(run, duplicate)
    elif bad == 'missing_tool_result':
        (run / 'bench/gsm8k_sample/results_fixture.json').unlink()
    elif bad == 'overlapping_window':
        _edit_report(run, lambda doc: doc['benchmarks'].append({
            'benchmark': 'token_probs', 'outcome': 'ok', 't_start': 100, 't_end': 110}))
    else:
        _edit_report(run, lambda doc: doc['benchmarks'].pop(1))
    _save_rows(run, rows)
    result = _extract_bundle_metrics(_standard_bundle(tmp_path, [run]), _rev4(tmp_path / 'legacy'),
                                     contract_doc=_contract())
    assert 'zero_truncation_gate' not in result['checks']
    package, _ = _write_package(tmp_path)
    package['lab_task']['tests'] = [{'id': 'quality-truncation', 'arms': ['baseline'], 'check': 'zero_truncation_gate'}]
    report = build_lab_report(package, result)
    assert report['outcome'] == 'partial'
    assert report['not_run'][0]['test_id'] == 'quality-truncation'


@pytest.mark.parametrize('scope', [[], ['gsm8k_sample', 'gsm8k_sample'], ['pp512_tg32'], ['missing'], [None]])
def test_invalid_explicit_scope_cannot_fall_back_to_legacy_pass(tmp_path, scope):
    run = _standard_measured_run(tmp_path)
    result = _extract_bundle_metrics(_standard_bundle(tmp_path, [run]), _rev4(tmp_path / 'legacy'),
                                     contract_doc=_contract(scope))
    assert 'zero_truncation_gate' not in result['checks']


def test_explicit_subset_uses_only_requested_quality_workloads(tmp_path):
    run = _standard_measured_run(tmp_path)
    rows = _rows(run)
    rows[3]['ok'] = False  # Unrequested GSM8K failure cannot replace the selected determinism scope.
    _save_rows(run, rows)
    result = _extract_bundle_metrics(_standard_bundle(tmp_path, [run]), contract_doc=_contract(['infer_check_sample']))
    assert result['selection']['truncation']['requests'] == 2
    assert result['checks']['zero_truncation_gate']['verdict'] == 'pass'


def test_repeated_formal_run_cannot_be_selected_as_single_scope(tmp_path):
    runs = [_standard_measured_run(tmp_path, name) for name in ['first', 'second']]
    result = _extract_bundle_metrics(_standard_bundle(tmp_path, runs), contract_doc=_contract())
    assert 'zero_truncation_gate' not in result['checks']


def test_legacy_rev4_truncation_remains_supported_without_explicit_scope(tmp_path):
    bundle, rev4 = _make_synthetic_bundle(tmp_path)
    result = _extract_bundle_metrics(bundle, rev4)
    assert result['checks']['zero_truncation_gate']['verdict'] == 'pass'
    assert '0/7' in result['checks']['zero_truncation_gate']['detail']

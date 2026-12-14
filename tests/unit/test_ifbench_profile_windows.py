"""CPU-only regression for the request/phase protocol produced by profile.analyze."""
import json
import sqlite3

import pytest

from benchmarks.ifbench.lab_adapter import _profile_complete


@pytest.fixture
def captured_profile(tmp_path):
    folder = tmp_path / 'nsys'
    folder.mkdir()
    (folder / 'profile.nsys-rep').write_bytes(b'synthetic CPU trace fixture')
    with sqlite3.connect(folder / 'profile.sqlite') as db:
        db.execute('CREATE TABLE CUPTI_ACTIVITY_KIND_KERNEL (start INTEGER, end INTEGER)')
        db.execute('INSERT INTO CUPTI_ACTIVITY_KIND_KERNEL VALUES (1, 2)')
    report = {'status': 'completed', 'comparable': False, 'profile': [
        {'label': 'first short', 'ok': True, 't0': 1.0, 't_first': 2.0,
         't_last': 3.0, 't1': 3.1, 'tokens': 16},
        {'label': 'repeat short', 'ok': True, 't0': 4.0, 't_first': 5.0,
         't_last': 6.0, 't1': 6.1, 'tokens': 16},
    ]}
    summary = {'clock': 'TARGET_INFO_SESSION_START_TIME', 'windows': {
        'startup': {'kernels': 1810},
        'first short prefill': {'kernels': 2372},
        'first short decode': {'kernels': 13515},
        'repeat short prefill': {'kernels': 2372},
        'repeat short decode': {'kernels': 13515},
    }}
    (folder / 'profile_summary.json').write_text(json.dumps(summary))
    return tmp_path, report, summary


@pytest.mark.parametrize('clock', ['TARGET_INFO_SESSION_START_TIME', 'server launch time (approximate)'])
def test_profile_accepts_analyzer_request_phase_windows(captured_profile, clock):
    run, report, summary = captured_profile
    summary['clock'] = clock
    (run / 'nsys/profile_summary.json').write_text(json.dumps(summary))
    assert _profile_complete(run, report)


@pytest.mark.parametrize('bad', [
    'missing_decode', 'missing_prefill', 'empty_phase', 'invented_whole_request',
    'clock_warning', 'unknown_clock', 'no_clock', 'no_kernels', 'bad_sqlite',
    'missing_trace', 'empty_trace', 'comparable', 'incomplete', 'failed_request',
    'missing_request', 'duplicate_request_label', 'missing_timing', 'invalid_timing',
    'missing_tokens', 'multi_token_without_decode_span',
])
def test_profile_rejects_incomplete_capture_evidence(captured_profile, bad):
    run, report, summary = captured_profile
    if bad in {'missing_decode', 'missing_prefill'}:
        summary['windows'].pop('repeat short ' + bad.removeprefix('missing_'))
    elif bad == 'empty_phase':
        summary['windows']['repeat short decode']['kernels'] = 0
    elif bad == 'invented_whole_request':
        summary['windows'] = {'first short': {'kernels': 1}, 'repeat short': {'kernels': 1}}
    elif bad == 'clock_warning':
        summary['clock'] += '; WARNING: only 1 of 2 request windows contain kernels'
    elif bad == 'unknown_clock':
        summary['clock'] = 'test'
    elif bad == 'no_clock':
        summary.pop('clock')
    elif bad == 'no_kernels':
        with sqlite3.connect(run / 'nsys/profile.sqlite') as db:
            db.execute('DELETE FROM CUPTI_ACTIVITY_KIND_KERNEL')
    elif bad == 'bad_sqlite':
        (run / 'nsys/profile.sqlite').write_bytes(b'not a SQLite database')
    elif bad == 'missing_trace':
        (run / 'nsys/profile.nsys-rep').unlink()
    elif bad == 'empty_trace':
        (run / 'nsys/profile.nsys-rep').write_bytes(b'')
    elif bad == 'comparable':
        report['comparable'] = True
    elif bad == 'incomplete':
        report['status'] = 'incomplete'
    elif bad == 'failed_request':
        report['profile'][1]['ok'] = False
    elif bad == 'missing_request':
        report.pop('profile')
    elif bad == 'duplicate_request_label':
        report['profile'][1]['label'] = 'first short'
    elif bad == 'missing_timing':
        report['profile'][1].pop('t_last')
    elif bad == 'invalid_timing':
        report['profile'][1]['t_last'] = report['profile'][1]['t0']
    elif bad == 'missing_tokens':
        report['profile'][1].pop('tokens')
    elif bad == 'multi_token_without_decode_span':
        report['profile'][1]['t_last'] = report['profile'][1]['t_first']
    (run / 'nsys/profile_summary.json').write_text(json.dumps(summary))
    assert not _profile_complete(run, report)


def test_profile_one_token_has_only_a_prefill_interval(captured_profile):
    run, report, summary = captured_profile
    row = report['profile'][1]
    row.update(tokens=1, t_last=row['t_first'])
    summary['windows'].pop('repeat short decode')
    (run / 'nsys/profile_summary.json').write_text(json.dumps(summary))
    assert _profile_complete(run, report)

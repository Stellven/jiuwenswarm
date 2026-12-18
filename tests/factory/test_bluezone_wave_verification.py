"""Offline checks of the Bluezone operator command. No GPU qualification claimed."""
from contextlib import closing
import json
import os
import sqlite3
import subprocess
from unittest.mock import Mock

import pytest

from deploy.lab_agent import verify_bluezone_wave as verify
from jiuwenswarm.factory import fresh_bluezone, gui_wave_executor, gui_wave_isolation, gui_wave_lab
from jiuwenswarm.factory.lab_build import sha256_file
from jiuwenswarm.factory.lab_dispatcher import default_dispatcher
from jiuwenswarm.factory.lab_mailbox import Mailbox
from test_bluezone_wave_dispatch import isolate_wave_notifications, lock_dir, mismatch_tier, wave  # noqa: F401
from test_lab_build import git, repo  # noqa: F401


@pytest.fixture
def seed(wave, repo, monkeypatch):
    (directory, inputs, gpus, _, _), _ = wave
    for key in list(os.environ):
        if key.startswith(verify._EXTERNAL_SETTINGS):
            monkeypatch.delenv(key)
    default_dispatcher()
    src, commit = repo
    binary = directory / 'seed-server'
    binary.write_bytes(b'seed')
    monkeypatch.delenv('FACTORY_BLUEZONE_SEED_KERNEL_PROFILE', raising=False)
    monkeypatch.setitem(fresh_bluezone.MODEL, 'sha256', sha256_file(inputs['model']))
    identity = dict(model=dict(fresh_bluezone.MODEL, filename=inputs['model'].name),
                    seed=dict(commit=commit, tree=git(src, 'rev-parse', 'HEAD^{tree}'),
                              executable_sha256=sha256_file(binary), runtime_libraries={}),
                    stock=dict(commit='a' * 40, tree='b' * 40,
                               executable_sha256=sha256_file(inputs['stock']), runtime_libraries={}),
                    seed_runtime={}, cuda_runtime_libraries={})
    staged = fresh_bluezone.Inputs(inputs, src, binary, identity)
    monkeypatch.setattr(fresh_bluezone, 'inputs', lambda: staged)
    monkeypatch.setattr(gui_wave_executor, '_gpu_ids', lambda: gpus)
    monkeypatch.setattr(gui_wave_isolation, 'check_isolation', lambda: None)
    # Qualification temporarily changes this setting in its dedicated process.
    monkeypatch.setenv('FACTORY_SOURCE_MIRROR_DIR', str(src))
    peaks = {role: {gpu: 1000 for gpu in gpus} for role in ('seed', 'stock')}
    monkeypatch.setattr(verify, '_gpu_usage', lambda *_: peaks)

    def measure(engine, files, gpu, device, tier, budget, runtime, libraries):
        rate = 60 if engine == binary else 50
        sample = dict(tokens=[1, 2], text='ok', stop_type='limit', decode_tok_s=rate,
                      client_decode_tok_s=rate, server_decode_tok_s=rate, ttft_ms=5, itl_p95_ms=2)
        samples = {w['id']: [sample] * tier for w in gui_wave_lab.WORKLOADS if w['tier'] <= tier}
        return samples, 1200, {'@executable': sha256_file(engine)}

    monkeypatch.setattr(gui_wave_lab, '_measure_on_gpu', measure)
    return directory, peaks


def test_existing_wave_readback_cross_checks_queue_manager_and_cockpit(wave):
    args, calls = wave
    root = args[0]
    _, _, _, receipt = verify.bluezone_wave_dispatch.dispatch_wave(*args)
    result = dict(status='completed', wave_id=root.name, report_sha256=receipt['report_sha256'], lab_dispatch=receipt)
    gui_wave_executor.write_json(root / 'wave-result.json', result)
    before = list(calls)
    verified = verify.check_wave(root)
    assert verified['wave_id'] == root.name and verified['receipt'] == receipt
    assert verified['queued_at'] <= verified['started_at'] <= verified['finished_at']
    assert str(root) not in json.dumps(verified)
    result['lab_dispatch']['request_id'] = 'unrelated'
    gui_wave_executor.write_json(root / 'wave-result.json', result)
    with pytest.raises(ValueError, match='Cockpit wave result'):
        verify.check_wave(root)
    assert calls == before


@pytest.mark.parametrize('defect', ['tier1', 'tier2', 'candidate_as_stock'])
def test_candidate_without_matching_stock_tier_cannot_be_published(wave, monkeypatch, defect):
    args, calls = wave
    root = args[0]
    benchmark = gui_wave_lab.benchmark

    def omit_control(*params, **kwargs):
        rows = benchmark(*params, **kwargs)
        stock, = [row for row in rows if row.get('role') == 'baseline']
        if defect == 'candidate_as_stock':
            candidate, = [row for row in rows if row is not stock]
            return [candidate, dict(candidate, role='baseline')]
        del stock['gpu_results'][defect]
        (root / 'lab' / f"{stock['id']}-{defect}.json").unlink()
        return rows

    monkeypatch.setattr(gui_wave_lab, 'benchmark', omit_control)
    with pytest.raises(RuntimeError, match='paired control'):
        verify.bluezone_wave_dispatch.dispatch_wave(*args)
    assert calls.count('build') == 1 and len(calls) == 9
    assert not (root / 'lab-report.json').exists()
    mailbox = Mailbox(root / 'wave-lab' / 'mailbox')
    rid, = mailbox.requests()
    assert mailbox.thread(rid)['state'] == 'failed'
    assert not default_dispatcher().status()['active_leases']


@pytest.mark.parametrize('defect', ['omitted', 'missing_rate', 'failed', 'wrong_gpu'])
def test_readback_rejects_unpaired_candidate_even_with_matching_hashes(wave, defect):
    args, _ = wave
    root = args[0]
    handoff, board, _, _ = verify.bluezone_wave_dispatch.dispatch_wave(*args)
    report_path = root / 'lab-report.json'
    report = gui_wave_executor.read_object(report_path)
    stock, = [row for row in board['results'] if row.get('role') == 'baseline']
    path = root / 'lab' / f"{stock['id']}-tier2.json"
    key = str(path.relative_to(root))
    if defect == 'omitted':
        del stock['gpu_results']['tier2']
        path.unlink()
        del report['evidence'][key]
    else:
        pair = stock['gpu_results']['tier2']
        if defect == 'missing_rate':
            del pair[0]['decode_tok_s']
        elif defect == 'failed':
            pair[0]['parity'] = False
        else:
            pair[0]['gpu'] = pair[1]['gpu']
        evidence = gui_wave_executor.read_object(path)
        gui_wave_executor.write_json(path, dict(evidence, results=pair))
        report['evidence'][key] = sha256_file(path)
    # Rebuild the old report envelope so a stale digest cannot mask the defect.
    leaderboard = root / f'{root.name}-leaderboard.json'
    gui_wave_executor.write_json(leaderboard, board)
    report.update(results=board['results'], leaderboard_sha256=sha256_file(leaderboard))
    gui_wave_executor.write_json(report_path, report)
    with pytest.raises(ValueError, match='paired control|leased GPUs'):
        verify.bluezone_wave_dispatch.verify_wave_report(
            root, handoff, board, report['campaign_id'], sha256_file(report_path))


def test_verifier_checks_both_tiers_and_manager_receipt(seed):
    directory, peaks = seed
    report = verify._qualify(directory, 'a' * 32)
    job = default_dispatcher().get_job(report['receipt']['job_id'])
    assert job.state == 'completed' and job.receipt['request_id'] == report['receipt']['request_id']
    assert not default_dispatcher().status()['active_leases']
    assert report['receipt']['report_sha256'] == sha256_file(directory / 'qualification' / 'lab-report.json')
    assert report['queued_at'] <= report['started_at'] <= report['finished_at']
    for role in ('stock', 'seed'):
        assert report[role]['process_peak_mib'] == peaks[role]
        for tier in ('tier1', 'tier2'):
            results = report[role]['gpu_results'][tier]
            assert {r['gpu'] for r in results if r['parity']} == set(peaks[role])
    assert str(directory) not in json.dumps(report)


def test_verifier_rejects_missing_driver_evidence_even_with_reported_parity(seed):
    directory, peaks = seed
    peaks['seed'].popitem()
    with pytest.raises(ValueError, match='driver evidence'):
        verify._qualify(directory, 'b' * 32)


@pytest.mark.parametrize('schema', [
    '',
    'CREATE TABLE devices (target_id TEXT);',
    'CREATE TABLE jobs (job_id TEXT); CREATE TABLE gpu_leases (target_id TEXT, gpu_id TEXT, job_id TEXT);',
])
def test_verifier_rejects_wrong_db_without_initializing_it(tmp_path, monkeypatch, lock_dir, schema):
    db = tmp_path / 'other queue #1.sqlite'
    with closing(sqlite3.connect(db)) as connection:
        connection.executescript(schema)
    original = db.read_bytes()
    monkeypatch.setenv('FACTORY_LAB_DISPATCH_DB', str(db))
    popen = Mock(side_effect=AssertionError('worker must not start'))
    monkeypatch.setattr(subprocess, 'Popen', popen)
    directory = tmp_path / 'verification'
    with pytest.raises(ValueError, match='FACTORY_LAB_DISPATCH_DB'):
        verify.run(directory)
    popen.assert_not_called()
    assert not directory.exists() and db.read_bytes() == original
    assert not db.with_name(db.name + '.dispatch-locks').exists()


@pytest.mark.parametrize('key', ['FACTORY_LAB_DISCORD_WEBHOOK_URL', 'FACTORY_LAB_DISCORD_WEBHOOK_FILE',
                                 'FACTORY_BLUEZONE_LAB_MAILBOX_URL'])
def test_direct_worker_rejects_external_settings_before_qualification(tmp_path, monkeypatch, key):
    monkeypatch.setenv(key, 'unused')
    discovery = Mock(side_effect=AssertionError('GPU discovery must not start'))
    monkeypatch.setattr(gui_wave_executor, '_gpu_ids', discovery)
    with pytest.raises(ValueError, match='private mailbox'):
        verify._qualify(tmp_path, 'c' * 32)
    discovery.assert_not_called()


def test_verifier_timeout_reaps_before_cleanup_and_never_publishes_summary(wave, tmp_path, monkeypatch):
    default_dispatcher()
    directory = tmp_path / 'qualification-check'
    proc = Mock()
    proc.__enter__ = Mock(return_value=proc)
    proc.__exit__ = Mock(return_value=False)
    proc.wait.side_effect = [subprocess.TimeoutExpired('worker', 1), -9]
    proc.poll.return_value = None
    popen = Mock(return_value=proc)
    monkeypatch.setattr(subprocess, 'Popen', popen)
    monkeypatch.setenv('FACTORY_LAB_DISCORD_WEBHOOK_URL', 'unused')
    monkeypatch.setenv('FACTORY_BLUEZONE_LAB_MAILBOX_URL', 'unused')
    events = []
    monkeypatch.setattr(gui_wave_executor.WaveExecutor, '_terminate', lambda worker: events.append('stop'))

    def abandon(root, attempt):
        assert root == directory and proc.wait.call_count == 2
        events.append('cleanup')

    monkeypatch.setattr(gui_wave_executor.WaveExecutor, '_abandon_dispatch', abandon)
    with pytest.raises(subprocess.TimeoutExpired):
        verify.run(directory, 1)
    assert events == ['stop', 'cleanup'] and not (directory / 'summary.json').exists()
    assert not any(k.startswith(('FACTORY_BLUEZONE_LAB_', 'FACTORY_LAB_DISCORD_'))
                   for k in popen.call_args.kwargs['env'])
    with pytest.raises(FileExistsError):
        verify.run(directory, 1)
    popen.assert_called_once()

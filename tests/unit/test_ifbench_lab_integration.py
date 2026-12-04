"""Integration tests for benchmarks.ifbench and M2 factory lab protocol."""
from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
from jsonschema import Draft202012Validator

from benchmarks.ifbench.bundle import digest, verify
from benchmarks.ifbench.lab_adapter import run_command_adapter
from benchmarks.ifbench.requests import Capture, rates
from benchmarks.ifbench.run import checkpoint_files
from jiuwenswarm.factory import contract_v2
from jiuwenswarm.factory.lab_agent import CommandAdapter, LabAgent, serve
from jiuwenswarm.factory.lab_mailbox import Mailbox
from jiuwenswarm.factory.lab_manager import LabManager, admission_problems, report_problems
from jiuwenswarm.factory.store import Store

REPO = Path(__file__).resolve().parents[2]
CONTRACT_PATH = REPO / 'jiuwenswarm/factory/contracts/muse-nvfp4-spark-v2.json'
SAMPLE_REPORT_PATH = REPO / 'benchmarks/ifbench/examples/muse-nvfp4-baseline-lab-report-1.json'
SCHEMAS = REPO / 'jiuwenswarm/factory/schemas'


def _schema_validator(filename: str) -> Draft202012Validator:
    doc = json.loads((SCHEMAS / filename).read_text(encoding='utf-8'))
    Draft202012Validator.check_schema(doc)
    return Draft202012Validator(doc, format_checker=Draft202012Validator.FORMAT_CHECKER)


def _sample_lab_task() -> dict:
    return {
        'schema': 'factory.lab-task/1',
        'lab_task_id': 'muse-nvfp4-baseline-20261126',
        'purpose': 'Validate Muse NVFP4 compact baseline report through M2 lab protocol.',
        'contract': {'id': 'muse-nvfp4-spark-v2'},
        'subjects': {
            'baseline_engine': {
                'kind': 'native_build',
                'identity': {
                    'executable_sha256': 'd166c0445434822fa880b5e212c4b8ac05d58b97695933c6ac523366d88981c7',
                },
            },
        },
        'arms': {'baseline': {'subject': 'baseline_engine'}},
        'tests': [
            {
                'id': 'perf_pp512_tg32',
                'arms': ['baseline'],
                'requests': ['pp512_tg32'],
                'measure': [
                    'engine_decode_tok_s',
                    'e2e_output_tok_s',
                    'client_ttft_ms',
                    'storage_read_prefill_gb',
                    'storage_read_decode_gb',
                ],
            },
            {
                'id': 'quality_gsm8k',
                'arms': ['baseline'],
                'requests': ['gsm8k_sample'],
                'measure': ['gsm8k_exact_match'],
                'check': 'gsm8k_gate',
            },
            {
                'id': 'quality_ruler',
                'arms': ['baseline'],
                'requests': ['ruler_sample'],
                'measure': ['ruler_match'],
                'check': 'ruler_gate',
            },
            {
                'id': 'stability_determinism',
                'arms': ['baseline'],
                'requests': ['infer_check_sample'],
                'measure': ['determinism_score'],
                'check': 'determinism_gate',
            },
            {'id': 'gate_truncation', 'arms': ['baseline'], 'check': 'zero_truncation_gate'},
            {
                'id': 'resources_memory_load',
                'arms': ['baseline'],
                'measure': [
                    'gpu_working_set_gib',
                    'host_anonymous_gib',
                    'mem_available_min_gib',
                    'cold_load_seconds',
                ],
                'check': 'memory_budget_gate',
            },
            {'id': 'stability_disconnect', 'arms': ['baseline'], 'check': 'disconnect_recovery_gate'},
        ],
        'deliverables': {'raw_samples': True, 'files': []},
    }


def _make_synthetic_bundle(root: Path) -> tuple[Path, Path]:
    bundle = root / 'bundle'
    (bundle / 'preflight').mkdir(parents=True)
    (bundle / 'handoff.json').write_text(json.dumps({'schema_version': 1, 'runs': [
        {'run_id': 'formal', 'status': 'completed', 'comparable': True, 'profiler_attached': False}]}), encoding='utf-8')
    run = bundle / 'runs/formal'
    run.mkdir(parents=True)
    (run / 'report.json').write_text(json.dumps({'status': 'completed', 'comparable': True}))
    _bind_synthetic_identity(bundle, _package())
    (bundle / 'preflight' / 'final-baseline-selection.json').write_text(json.dumps({
        'validated': True,
        'benchmarks': {
            'gsm8k_sample': {'scores': {'gsm8k sample_len': 3, 'gsm8k exact_match,strict-match': 1.0}},
            'ruler_sample': {'scores': {'niah_single_2 selected_sample_match': 1.0, 'ruler_qa_hotpot selected_sample_match': 1.0}},
            'infer_check_sample': {'scores': {'determinism_score_mean': 1.0, 'prompts': 1, 'fully_identical_prompts': 1}},
        },
        'performance': {
            'aggregate_engine_decode_tok_s': 0.22887467211303728,
            'aggregate_e2e_output_tok_s': 0.06418469785813821,
            'requests': [
                {'engine_decode_tok_s': 0.2227, 'e2e_output_tok_s': 0.0640, 'first_nonempty_event_s': 387.1},
                {'engine_decode_tok_s': 0.2272, 'e2e_output_tok_s': 0.0634, 'first_nonempty_event_s': 386.2},
                {'engine_decode_tok_s': 0.2372, 'e2e_output_tok_s': 0.0653, 'first_nonempty_event_s': 376.6},
            ],
        },
    }), encoding='utf-8')
    rev4 = root / 'rev4'
    rev4.mkdir(parents=True)
    (rev4 / 'coverage-rev4.json').write_text(json.dumps({
        'L0.time_to_ready': {'status': 'ok', 'value': 283.5, 'evidence': 'runs/formal/telemetry.jsonl'},
        'L0.weight_load': {'status': 'ok', 'value': {'seconds': 283.5, 'start': 'cold'},
                           'evidence': 'runs/formal/telemetry.jsonl'},
        'M.gpu_working_set': {'status': 'ok', 'value': 45.66},
        'M.host_memory': {'status': 'ok', 'value': {'anonymous': 0.22}},
        'M.mem_available_min': {'status': 'ok', 'value': 70.64},
        'L2.disconnect_recovery': {'status': 'ok', 'value': {'passed': True}},
    }), encoding='utf-8')
    (rev4 / 'rev4-summary.json').write_text(json.dumps({
        'L1.truncation_rate': {'status': 'ok', 'value': {'selected': {'total': {'requests': 7, 'length': 0, 'percent': 0.0}}}},
        'M.storage_read_split': {
            'status': 'ok',
            'value': {
                'prefill_read_GB_bounds': [1709.175566336, 1724.563214336],
                'decode_read_GB_bounds': [506.202349568, 522.807201792],
            },
        },
    }), encoding='utf-8')
    telemetry = []
    for filename in ('coverage-rev4.json', 'rev4-summary.json'):
        path = rev4 / filename
        document = json.loads(path.read_text())
        for key, row in document.items():
            row['evidence'] = 'runs/formal/telemetry.jsonl'
            telemetry.append({'id': key, **row})
        path.write_text(json.dumps(document))
    (run / 'telemetry.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in telemetry))
    return bundle, rev4


@pytest.mark.parametrize('missing_pair', [0, 1])
@pytest.mark.parametrize('side', ['ref', 'cand'])
def test_remaining_required_token_probabilities_cover_every_pair(tmp_path, missing_pair, side):
    from benchmarks.ifbench.stats import compare
    refs = [_stats_run(tmp_path, f'ref{i}') for i in range(2)]
    cands = [_stats_run(tmp_path, f'cand{i}') for i in range(2)]
    row = {'text': 'ok', 'top_logprobs': [{'ok': -0.1}]}
    for path in refs + cands:
        (path / 'token_probs.jsonl').write_text(json.dumps(row) + '\n')
    assert compare(list(map(str, refs)), list(map(str, cands)), min_top1=0.99)['result'] == 'pass'
    (refs if side == 'ref' else cands)[missing_pair].joinpath('token_probs.jsonl').write_text('')
    assert compare(list(map(str, refs)), list(map(str, cands)), min_top1=0.99)['result'] == 'incomplete'


def test_remaining_probe_never_contributes_formal_speed(tmp_path):
    from benchmarks.ifbench.stats import load_run, compare
    ref, cand = _stats_run(tmp_path, 'ref'), _stats_run(tmp_path, 'cand')
    _rewrite_json(cand / 'report.json', lambda doc: doc['probe'][0]['engine'].update(predicted_per_second=999))
    assert all('probe' not in name for name in load_run(str(cand))['speed'])
    assert all(row['verdict'] == 'no change' for row in compare([str(ref)], [str(cand)])['speed'])
    for path in (ref, cand):
        (path / 'bench/llama_benchy/result.json').unlink()
    assert compare([str(ref)], [str(cand)])['result'] == 'incomplete'


@pytest.mark.parametrize('evidence', [None, '../outside.jsonl', 'runs/profile/telemetry.jsonl'])
def test_remaining_curated_telemetry_requires_eligible_evidence(tmp_path, evidence):
    from benchmarks.ifbench.lab_adapter import _extract_bundle_metrics
    bundle, supplement = _make_synthetic_bundle(tmp_path)
    _rewrite_json(supplement / 'coverage-rev4.json', lambda doc: doc['M.mem_available_min'].update(evidence=evidence))
    extracted = _extract_bundle_metrics(bundle, supplement)
    assert 'mem_available_min_gib' not in extracted['metrics']
    assert 'memory_budget_gate' not in extracted['checks']


@pytest.mark.parametrize('name', ['samples.tar.gz', 'readme.txt', 'unrecognized.json'])
def test_remaining_unsupported_deliverable_fails_before_execution(tmp_path, monkeypatch, name):
    from benchmarks.ifbench import run as runner
    task = _sample_lab_task()
    task['deliverables']['files'] = [{'name': name}]
    _, path = _write_package(tmp_path, task)
    def forbidden(*args, **kwargs):
        pytest.fail('invalid deliverable must be rejected before live execution')
    monkeypatch.setattr(runner, 'run', forbidden)
    with pytest.raises(ValueError, match='[Dd]eliverable'):
        run_command_adapter(path, tmp_path / 'out', config_path=tmp_path / 'unused.toml')


def test_remaining_report_deliverable_contains_report(tmp_path):
    task = _sample_lab_task()
    task['deliverables']['files'] = [{'name': 'report.json'}, {'name': 'ifbench_summary.json'}]
    _, path = _write_package(tmp_path, task)
    bundle, supplement = _make_synthetic_bundle(tmp_path)
    out = tmp_path / 'out'
    report = run_command_adapter(path, out, bundle_dir=bundle, rev4_dir=supplement)
    assert json.loads((out / 'files/report.json').read_text()) == report
    assert 'arms' in json.loads((out / 'files/ifbench_summary.json').read_text())


def test_remaining_compact_manager_draft_accepts_mixed_request_metrics(tmp_path):
    with Store(tmp_path / 'factory') as store:
        store.create_task({'task_id': 'compact-draft', 'objective': 'offline draft compatibility',
                           'contract_id': 'muse-nvfp4-spark-v2'})
        manager = LabManager(store, Mailbox(tmp_path / 'mailbox'), route='mailbox')
        draft = manager.draft_task('compact-draft', {'baseline': 'baseline_engine'}, _sample_lab_task()['subjects'])
        assert draft['problems'] == []
        package, path = _write_package(tmp_path, draft['lab_task'])
        bundle, supplement = _make_synthetic_bundle(tmp_path)
        out = tmp_path / 'out'
        report = run_command_adapter(path, out, bundle_dir=bundle, rev4_dir=supplement)
        _assert_report_body(package, report, out)
        assert report['outcome'] == 'completed'
        assert not report['not_run']


def _remaining_process_alive(pid):
    # A terminated orphan may briefly remain a zombie until container init reaps it.
    path = Path(f'/proc/{pid}/stat')
    try:
        stat = path.read_text()
    except (FileNotFoundError, ProcessLookupError):
        return False
    return stat.rsplit(')', 1)[1].split()[0] != 'Z'


def _remaining_child_command(tmp_path):
    script = tmp_path / 'sleep_tree.py'
    script.write_text('import os, subprocess, sys, time\n'
                      'from pathlib import Path\n'
                      'child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])\n'
                      'Path(sys.argv[1]).write_text(str(os.getpid()) + " " + str(child.pid))\n'
                      'time.sleep(60)\n')
    return [sys.executable, str(script), str(tmp_path / 'pids')]


@pytest.mark.parametrize('timeout_source', ['tool', 'lab_budget'])
def test_remaining_tool_timeout_cleans_child_group(tmp_path, timeout_source):
    import shlex
    from benchmarks.ifbench.benchmarks import _execute
    from benchmarks.ifbench.engine import execution_budget
    command = shlex.join(_remaining_child_command(tmp_path))
    if timeout_source == 'tool':
        result = _execute({}, command, {'timeout_min': 0.01}, str(tmp_path), lambda: True)
        assert result['outcome'] == 'incomplete'
    else:
        with pytest.raises(TimeoutError, match='wall_clock_s'):
            with execution_budget(0.8):
                _execute({}, command, {'timeout_min': 1}, str(tmp_path), lambda: True)
    assert all(not _remaining_process_alive(int(pid)) for pid in (tmp_path / 'pids').read_text().split())


def _remaining_runner_fixture(tmp_path, monkeypatch, argv):
    from benchmarks.ifbench import run as runner, telemetry, engine
    model = tmp_path / 'model.bin'
    model.write_bytes(b'offline synthetic model')
    config = tmp_path / 'test.toml'
    config.write_text('# fixture loaded below\n')
    cfg = {'checkpoint': {'path': str(model)}, 'generation': {},
           'server': {'command': argv, 'base_url': 'http://127.0.0.1:1', 'ready_timeout_s': 60},
           'sets': {'compact': {'budget': {}, 'benchmarks': []}}, 'sample_interval_s': 0.01}
    monkeypatch.setattr(runner, 'load', lambda _: copy.deepcopy(cfg))
    monkeypatch.setattr(runner, '_input_assets', lambda _: {})
    monkeypatch.setattr(runner, 'sh', lambda _: '')
    monkeypatch.setattr(engine, 'healthy', lambda _: False)
    monkeypatch.setattr(telemetry, 'nvidia_smi_sample', lambda: {})
    monkeypatch.setattr(telemetry, 'gpu_processes', lambda: [])
    monkeypatch.setattr(telemetry, 'scrape_metrics', lambda _: {})
    monkeypatch.setattr(telemetry, 'get_json', lambda *args, **kwargs: {})
    samplers = []
    def sampler(*args, **kwargs):
        item = telemetry.Sampler(*args, **kwargs)
        samplers.append(item)
        return item
    monkeypatch.setattr(runner, 'Sampler', sampler)
    return runner, config, samplers


def test_remaining_live_package_budget_stops_server_and_sampler(tmp_path, monkeypatch):
    runner, config, samplers = _remaining_runner_fixture(tmp_path, monkeypatch, _remaining_child_command(tmp_path))
    monkeypatch.setattr(runner, 'machine_static', lambda *args, **kwargs: [])
    task = _sample_lab_task()
    task['constraints'] = {'wall_clock_s': 1}
    _, path = _write_package(tmp_path, task)
    out = tmp_path / 'out'
    with pytest.raises(TimeoutError, match='wall_clock_s'):
        run_command_adapter(path, out, config_path=config)
    assert samplers and all(not sampler.is_alive() for sampler in samplers)
    assert all(not _remaining_process_alive(int(pid)) for pid in (tmp_path / 'pids').read_text().split())
    assert not (out / 'report.json').exists()
    assert not (out / 'ifbench-bundle').exists()


def test_remaining_no_server_excludes_but_never_stops_external_pid(tmp_path, monkeypatch):
    from benchmarks.ifbench.engine import stop_process_group
    external = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)
    try:
        runner, config, samplers = _remaining_runner_fixture(tmp_path, monkeypatch, [sys.executable])
        observed = []
        monkeypatch.setattr(runner, 'find_pid', lambda _: external.pid)
        def static(*args, **kwargs):
            observed.append(kwargs['own_pids'])
            return []
        monkeypatch.setattr(runner, 'machine_static', static)
        monkeypatch.setattr(runner, 'healthy', lambda _: False)
        runner.run(str(config), 'compact', str(tmp_path / 'runs'), no_server=True)
        assert observed == [(external.pid,)]
        assert external.poll() is None
        assert samplers and all(not sampler.is_alive() for sampler in samplers)
    finally:
        stop_process_group(external)


def test_remaining_budget_cannot_be_swallowed_as_http_error():
    import signal
    import time
    from benchmarks.ifbench.engine import execution_budget
    old = signal.getsignal(signal.SIGALRM)
    with pytest.raises(TimeoutError, match='wall_clock_s'):
        with execution_budget(0.1):
            try:
                time.sleep(5)
            except Exception:
                pytest.fail('HTTP error handlers must not swallow cancellation')
    assert signal.getsignal(signal.SIGALRM) == old
    assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)


def test_remaining_deadline_during_server_shutdown_still_cleans_group(tmp_path):
    import time
    from benchmarks.ifbench.engine import Server, execution_budget
    script = tmp_path / 'ignore_term.py'
    script.write_text('import signal, time\nfrom pathlib import Path\n'
                      'signal.signal(signal.SIGTERM, signal.SIG_IGN)\n'
                      'Path("ready").touch()\ntime.sleep(60)\n')
    server = Server({'server': {'command': [sys.executable]}}, str(tmp_path))
    server.proc = subprocess.Popen([sys.executable, str(script)], cwd=tmp_path, start_new_session=True)
    pid = server.proc.pid
    try:
        until = time.monotonic() + 3
        while not (tmp_path / 'ready').exists() and time.monotonic() < until:
            time.sleep(0.01)
        assert (tmp_path / 'ready').exists()
        with pytest.raises(TimeoutError, match='wall_clock_s'):
            with execution_budget(0.2):
                server.stop()
        assert not _remaining_process_alive(pid)
    finally:
        server.stop(grace_seconds=0.1, finalize=False)


@pytest.mark.parametrize('set_name', ['smoke', 'baseline', 'baseline_short', 'profile'])
def test_remaining_noncompact_live_set_is_rejected(tmp_path, monkeypatch, set_name):
    from benchmarks.ifbench import run as runner
    _, path = _write_package(tmp_path)
    monkeypatch.setattr(runner, 'run', lambda *args: pytest.fail('unsupported live set must not start'))
    with pytest.raises(ValueError, match='compact only'):
        run_command_adapter(path, tmp_path / 'out', config_path=tmp_path / 'unused.toml', set_name=set_name)


def _package(task: dict | None = None) -> dict:
    task = copy.deepcopy(task or _sample_lab_task())
    sha = contract_v2.file_sha256(CONTRACT_PATH)
    task['contract']['sha256'] = sha
    return {
        'schema': 'factory.lab-package/1',
        'package_id': 'labpkg-' + '1' * 32,
        'lab_task': task,
        'contract': {
            'id': 'muse-nvfp4-spark-v2', 'sha256': sha, 'format': 2,
            'document': json.loads(CONTRACT_PATH.read_text(encoding='utf-8')),
        },
        'subjects': {
            name: dict(subject, verification={
                'verified': False, 'against': None, 'note': 'Synthetic offline test identity.',
            })
            for name, subject in task['subjects'].items()
        },
        'origin': {'task_id': 'task-ifbench-test'},
    }


def _bind_synthetic_identity(bundle, package):
    """Synthetic metadata only; these tests do not attest to a real model execution."""
    arm = next(iter(package['lab_task']['arms'].values()))
    identity = package['subjects'][arm['subject']]['identity']
    files = package['contract']['document']['subject']['model']['files']
    (bundle / 'runs/formal/manifest.json').write_text(json.dumps({
        'run_id': 'formal', 'engine': identity,
        'checkpoint': {'sha256': {f['name']: f['sha256'] for f in files}},
        'release_digest': (package.get('release') or {}).get('digest'),
    }))


def _two_arm_task() -> dict:
    task = _sample_lab_task()
    task['subjects']['candidate_engine'] = {
        'kind': 'native_build', 'identity': {'executable_sha256': 'c' * 64},
    }
    task['arms']['candidate'] = {'subject': 'candidate_engine'}
    for test in task['tests']:
        test['arms'].append('candidate')
    return task


def _write_package(root: Path, task: dict | None = None) -> tuple[dict, Path]:
    package = _package(task)
    _schema_validator('lab-package-1.schema.json').validate(package)
    _schema_validator('lab-task-1.schema.json').validate(package['lab_task'])
    path = root / 'package.json'
    path.write_text(json.dumps(package), encoding='utf-8')
    return package, path


def _assert_report_body(package: dict, body: dict, output: Path) -> dict:
    full = dict(body, schema='factory.lab-report/1', request_id='labreq-ifbench-test',
                package_id=package['package_id'], lab_task_id=package['lab_task']['lab_task_id'],
                contract={key: package['contract'][key] for key in ('id', 'sha256')},
                lab={'name': 'offline-ifbench', 'kind': 'command'},
                files=[{'name': path.name, 'sha256': digest(path), 'size': path.stat().st_size}
                       for path in sorted((output / 'files').iterdir()) if path.is_file()])
    _schema_validator('lab-report-1.schema.json').validate(full)
    assert report_problems(full, package) == []
    return full


def _different_candidate_bundle(root: Path) -> tuple[Path, Path]:
    bundle, supplement = _make_synthetic_bundle(root)
    manifest_path = bundle / 'runs/formal/manifest.json'
    manifest = json.loads(manifest_path.read_text())
    manifest['engine']['executable_sha256'] = 'c' * 64
    manifest_path.write_text(json.dumps(manifest))
    path = bundle / 'preflight/final-baseline-selection.json'
    selection = json.loads(path.read_text(encoding='utf-8'))
    selection['performance']['aggregate_engine_decode_tok_s'] = 0.5
    for request in selection['performance']['requests']:
        request['engine_decode_tok_s'] = 0.5
    selection['benchmarks']['gsm8k_sample']['scores']['gsm8k exact_match,strict-match'] = 0.0
    path.write_text(json.dumps(selection), encoding='utf-8')
    path = supplement / 'coverage-rev4.json'
    coverage = json.loads(path.read_text(encoding='utf-8'))
    coverage['M.gpu_working_set']['value'] = 80.0
    path.write_text(json.dumps(coverage), encoding='utf-8')
    return bundle, supplement


def test_review_telemetry_keeps_worst_memory_window(tmp_path):
    from benchmarks.ifbench.bundle import pack
    from benchmarks.ifbench.lab_adapter import _extract_bundle_metrics
    run = _standard_measured_run(tmp_path)
    records = [
        {'id': 'M.gpu_working_set', 'status': 'ok', 'value': 45.0},
        {'id': 'M.mem_available_min', 'status': 'ok', 'value': 40.0, 'window': 'startup'},
        {'id': 'M.mem_available_min', 'status': 'ok', 'value': 3.0, 'window': 'benchmark'},
        {'id': 'M.host_memory', 'status': 'ok', 'value': {'anonymous': 1.0}},
        {'id': 'M.host_memory', 'status': 'ok', 'value': {'anonymous': 12.0}},
    ]
    (run / 'telemetry.jsonl').write_text(''.join(json.dumps(r) + '\n' for r in records))
    bundle = tmp_path / 'packed'
    pack([run], bundle)
    assert verify(bundle)['ok']
    observed = _extract_bundle_metrics(bundle)
    assert observed['metrics']['mem_available_min_gib']['value'] == 3.0
    assert observed['metrics']['host_anonymous_gib']['value'] == 12.0
    assert observed['checks']['memory_budget_gate']['verdict'] == 'fail'


def test_review_pack_preserves_diagnostic_labels(tmp_path):
    from benchmarks.ifbench.bundle import pack
    from benchmarks.ifbench.lab_adapter import _extract_bundle_metrics
    run = _standard_measured_run(tmp_path)
    (run / 'telemetry.jsonl').write_text(json.dumps({
        'id': 'M.gpu_working_set', 'status': 'ok', 'value': 1.0, 'measurement_kind': 'simulation'}) + '\n')
    bundle = tmp_path / 'packed'
    pack([run], bundle)
    assert 'gpu_working_set_gib' not in _extract_bundle_metrics(bundle)['metrics']


@pytest.mark.parametrize('kind', ['simulation', 'diagnostic'])
def test_review_curated_selection_cannot_promote_diagnostic_memory(tmp_path, kind):
    from benchmarks.ifbench.lab_adapter import _extract_bundle_metrics
    bundle, supplement = _make_synthetic_bundle(tmp_path)
    path = supplement / 'coverage-rev4.json'
    coverage = json.loads(path.read_text())
    for record in coverage.values():
        record['measurement_kind'] = kind
    path.write_text(json.dumps(coverage))
    observed = _extract_bundle_metrics(bundle, supplement)
    assert 'memory_budget_gate' not in observed['checks']
    assert 'gpu_working_set_gib' not in observed['metrics']


def test_review_adapter_rejects_bundle_for_different_engine(tmp_path):
    from benchmarks.ifbench.bundle import pack
    run = _standard_measured_run(tmp_path)
    manifest_path = run / 'manifest.json'
    manifest = json.loads(manifest_path.read_text())
    manifest['engine'] = {'executable_sha256': 'a' * 64}
    manifest_path.write_text(json.dumps(manifest))
    bundle = tmp_path / 'packed'
    pack([run], bundle)
    package, path = _write_package(tmp_path)
    assert package['subjects']['baseline_engine']['identity']['executable_sha256'] != 'a' * 64
    with pytest.raises(ValueError, match='identity|subject|executable'):
        run_command_adapter(path, tmp_path / 'out', bundle_dir=bundle)


@pytest.mark.parametrize('case', ['missing_engine', 'model_hash', 'task_identity', 'release', 'payload'])
def test_review_adapter_binds_all_subject_inputs(tmp_path, case):
    package, path = _write_package(tmp_path)
    bundle, supplement = _make_synthetic_bundle(tmp_path)
    manifest_path = bundle / 'runs/formal/manifest.json'
    manifest = json.loads(manifest_path.read_text())
    payloads = {}
    if case == 'missing_engine':
        manifest.pop('engine')
    elif case == 'model_hash':
        manifest['checkpoint']['sha256'] = {'wrong.gguf': 'a' * 64}
    elif case == 'task_identity':
        package['subjects']['baseline_engine']['identity']['executable_sha256'] = 'b' * 64
    elif case == 'release':
        package['release'] = {'digest': 'c' * 64, 'document': {}}
    else:
        payload = tmp_path / 'engine.bin'
        payload.write_bytes(b'changed')
        package['subjects']['baseline_engine']['payload'] = {'name': payload.name, 'size': 7, 'sha256': 'd' * 64}
        payloads['baseline_engine'] = {'path': str(payload), 'sha256': 'd' * 64}
    manifest_path.write_text(json.dumps(manifest))
    path.write_text(json.dumps(package))
    payloads_path = tmp_path / 'payloads.json'
    payloads_path.write_text(json.dumps(payloads))
    with pytest.raises(ValueError, match='identity|subject|payload|checkpoint'):
        run_command_adapter(path, tmp_path / 'out', payloads_path, bundle_dir=bundle, rev4_dir=supplement)
    assert not (tmp_path / 'out/report.json').exists()


def test_review_finish_counts_failed_benchmark_requests(tmp_path):
    from benchmarks.ifbench.run import finish
    from benchmarks.ifbench.telemetry import Recorder
    run = _standard_measured_run(tmp_path)
    _rewrite_requests(run, lambda rows: [row.update(ok=False) for row in rows[-2:]])
    report = json.loads((run / 'report.json').read_text())
    rec = Recorder(str(run), 'formal', None, None)
    finish(str(run), report, rec)
    assert next(row for row in rec.records if row['id'] == 'L1.failed_requests')['value'] == 2


def test_review_resume_retains_exact_benchmark_requests(tmp_path):
    from benchmarks.ifbench.run import reuse_benchmark_requests
    prior = _standard_measured_run(tmp_path)
    dest = tmp_path / 'resumed'
    dest.mkdir()
    benchmark = json.loads((prior / 'report.json').read_text())['benchmarks'][1]
    reuse_benchmark_requests(prior, dest, benchmark)
    before = [json.loads(line) for line in (prior / 'requests.jsonl').read_text().splitlines()]
    after = [json.loads(line) for line in (dest / 'requests.jsonl').read_text().splitlines()]
    expected = [r for r in before if benchmark['t_start'] <= r['t_send_unix'] <= benchmark['t_end']]
    assert after == [{**r, 'reused_from_run': prior.name} for r in expected]
    with pytest.raises(ValueError, match='duplicate'):
        reuse_benchmark_requests(prior, dest, benchmark)
    (prior / 'requests.jsonl').unlink()
    with pytest.raises(ValueError, match='raw request'):
        reuse_benchmark_requests(prior, dest, benchmark)


def test_review_statistics_reject_corrupt_json_and_empty_comparisons(tmp_path):
    from benchmarks.ifbench.stats import compare, noise
    assert noise([])['result'] == 'blocked'
    assert compare([], [])['result'] == 'blocked'
    run = _stats_run(tmp_path, 'corrupt')
    (run / 'report.json').write_text('{bad json')
    with pytest.raises(json.JSONDecodeError):
        noise([str(run), str(run)])


@pytest.mark.parametrize('value', [0, -1, float('nan'), float('inf')])
def test_review_statistics_cannot_divide_by_invalid_rate(tmp_path, value):
    from benchmarks.ifbench.stats import noise, compare
    first, second = _stats_run(tmp_path, 'first'), _stats_run(tmp_path, 'second')
    for run in (first, second):
        directory = run / 'bench/perf'
        directory.mkdir()
        (directory / 'result.json').write_text(json.dumps({'benchmarks': [
            {'context_size': 0, 'tg_throughput': {'values': [value, value]}}]}))
        _rewrite_json(run / 'report.json', lambda doc: doc['benchmarks'].append({'benchmark': 'perf', 'outcome': 'ok'}))
    assert noise([str(first), str(second)])['result'] == 'blocked'
    assert compare([str(first)], [str(second)])['result'] == 'blocked'


def test_muse_nvfp4_contract_v2_is_valid_and_inputs_match():
    doc = json.loads(CONTRACT_PATH.read_text(encoding='utf-8'))
    assert doc['schema'] == 'factory.contract/2'
    assert contract_v2.problems(doc) == []
    binding = {
        'model': '/lab/Muse-Spark-Open-816B-A42B-NVFP4-lossless.gguf',
        'inputs': {name: str(REPO / spec['repo_path']) for name, spec in doc['inputs'].items()},
    }
    assert contract_v2.verify_inputs(doc, binding) == []
    resolved = contract_v2.resolve(doc, binding)
    assert resolved['argv'][:2] == ['-m', '/lab/Muse-Spark-Open-816B-A42B-NVFP4-lossless.gguf']


def test_muse_nvfp4_baseline_sample_report_passes_schema_and_contract():
    doc = json.loads(CONTRACT_PATH.read_text(encoding='utf-8'))
    csha = contract_v2.file_sha256(CONTRACT_PATH)
    sample = json.loads(SAMPLE_REPORT_PATH.read_text(encoding='utf-8'))
    _schema_validator('lab-report-1.schema.json').validate(sample)
    assert sample['contract'] == {'id': 'muse-nvfp4-spark-v2', 'sha256': csha}
    assert sample['outcome'] == 'completed'
    package = {
        'schema': 'factory.lab-package/1',
        'package_id': sample['package_id'],
        'lab_task': _sample_lab_task(),
        'contract': {'id': 'muse-nvfp4-spark-v2', 'sha256': csha, 'document': doc},
        'subjects': _sample_lab_task()['subjects'],
    }
    assert report_problems(sample, package) == []


def test_ifbench_tool_coverage_uses_selected_workload_requests():
    from jiuwenswarm.factory.lab_report_markdown import render
    sample = json.loads(SAMPLE_REPORT_PATH.read_text())
    view = render(sample, _package(), {})
    for name in ('gsm8k_sample', 'ruler_sample', 'infer_check_sample', 'pp512_tg32'):
        assert 'Requested workload `' + name + '`' in view
    assert 'Tools outside this request' not in view


def test_lab_adapter_cli_produces_valid_m2_report(tmp_path):
    csha = contract_v2.file_sha256(CONTRACT_PATH)
    lab_task = _sample_lab_task()
    _schema_validator('lab-task-1.schema.json').validate(lab_task)

    package = _package(lab_task)
    _schema_validator('lab-package-1.schema.json').validate(package)
    pkg_path = tmp_path / 'package.json'
    pkg_path.write_text(json.dumps(package), encoding='utf-8')
    payloads_path = tmp_path / 'payloads.json'
    payloads_path.write_text('{}', encoding='utf-8')
    out_dir = tmp_path / 'out'
    bundle_dir, rev4_dir = _make_synthetic_bundle(tmp_path)

    proc = subprocess.run(
        [
            sys.executable,
            '-m',
            'benchmarks.ifbench.lab_adapter',
            str(pkg_path),
            str(out_dir),
            str(payloads_path),
            '--bundle',
            str(bundle_dir),
            '--rev4',
            str(rev4_dir),
        ],
        cwd=str(REPO),
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.returncode == 0
    body = json.loads((out_dir / 'report.json').read_text(encoding='utf-8'))
    attached = sorted(p for p in (out_dir / 'files').iterdir() if p.is_file())
    assert attached, 'expected summary attachment under output/files/'
    full_report = {
        'schema': 'factory.lab-report/1',
        'request_id': 'labreq-2026112600000001',
        'package_id': package['package_id'],
        'lab_task_id': lab_task['lab_task_id'],
        'contract': {'id': 'muse-nvfp4-spark-v2', 'sha256': csha},
        'lab': {'name': 'spark-ifbench-cmd', 'kind': 'command', 'version': '0.4.1'},
        **body,
        'files': [
            {
                'name': p.name,
                'sha256': digest(p),
                'size': p.stat().st_size,
                'media_type': 'application/json',
            }
            for p in attached
        ],
    }
    _schema_validator('lab-report-1.schema.json').validate(full_report)
    assert report_problems(full_report, package) == []
    assert full_report['outcome'] == 'completed'


@pytest.mark.skipif(sys.platform == 'win32', reason='lab_mailbox uses POSIX os.link')
def test_command_adapter_end_to_end_with_m2_lab_agent(tmp_path):
    lab_task = _sample_lab_task()
    _schema_validator('lab-task-1.schema.json').validate(lab_task)

    mailbox = Mailbox(tmp_path / 'mailbox')
    package = _package(lab_task)
    _schema_validator('lab-package-1.schema.json').validate(package)
    request_id = 'labreq-2026112600000001'
    mailbox.open_request(request_id, package)
    mailbox.post(request_id, 'factory', 'request')
    bundle_dir, rev4_dir = _make_synthetic_bundle(tmp_path)

    cmd = (
        f'"{sys.executable}" -m benchmarks.ifbench.lab_adapter '
        f'{{package}} {{output}} {{payloads}} '
        f'--bundle "{bundle_dir}" --rev4 "{rev4_dir}"'
    )
    adapter = CommandAdapter(cmd, tmp_path / 'work')
    agent = LabAgent(mailbox, 'spark-ifbench-cmd', 'command', 'spark-gb10')
    serve(agent, adapter, once=True, log=lambda _: None)
    serve(agent, adapter, once=True, log=lambda _: None)

    thread = mailbox.thread(request_id)
    assert thread['state'] == 'reported', thread
    report_msg = mailbox.latest(request_id, 'report')
    assert report_msg is not None
    report_doc = report_msg['body']
    _schema_validator('lab-report-1.schema.json').validate(report_doc)
    assert report_problems(report_doc, package) == []
    assert report_doc['outcome'] == 'completed'


def test_ifbench_core_offline_invariants(tmp_path):
    # Rate calculation and Capture failure preservation
    r = rates(128, 200, 1, 101)
    assert r['e2e_output_tok_s'] == 0.64
    assert r['decode_tok_s_client_estimate'] == 1.27

    req_path = tmp_path / 'requests.jsonl'
    cap = Capture(req_path, '/v1/chat/completions', {'stream': True})
    cap.feed(b'data: {"choices":[{"delta":{"reasoning_content":"think"}}]}\n\n')
    cap.feed(b'data: {"choices":[{"delta":{"content":"ans"},"finish_reason":"stop"}],"usage":{"completion_tokens":8}}\n\n')
    cap.feed(b'data: [DONE]\n\n')
    cap.finish(200)
    row = json.loads(req_path.read_text(encoding='utf-8'))
    assert row['ok'] is True and row['output_tokens'] == 8 and row['reasoning'] == 'think' and row['text'] == 'ans'

    # Safetensors index escape protection
    ckpt = tmp_path / 'ckpt'
    ckpt.mkdir()
    shard = ckpt / 'a.safetensors'
    shard.write_bytes(b'123')
    idx = ckpt / 'model.safetensors.index.json'
    idx.write_text(json.dumps({'weight_map': {'l0': 'a.safetensors'}}), encoding='utf-8')
    assert checkpoint_files({'checkpoint': {'path': str(ckpt)}}) == [str(shard.resolve())]

    # Bundle tamper detection
    b = tmp_path / 'tamper-bundle'
    run_dir = b / 'runs' / 'r1'
    run_dir.mkdir(parents=True)
    for name, body in [
        ('manifest.json', {'run_id': 'r1'}),
        ('report.json', {'status': 'completed', 'comparable': True}),
        ('config.toml', None),
        ('telemetry.jsonl', None),
    ]:
        (run_dir / name).write_text(json.dumps(body) if body is not None else '', encoding='utf-8')
    (b / 'handoff.json').write_text(json.dumps({'schema_version': 1, 'runs': [{'run_id': 'r1'}]}), encoding='utf-8')
    hashes = {p.relative_to(b).as_posix(): digest(p) for p in sorted(b.rglob('*')) if p.is_file()}
    (b / 'checksums.json').write_text(json.dumps(hashes), encoding='utf-8')
    assert verify(b)['ok'] is True
    (run_dir / 'report.json').write_text('{"tampered": true}', encoding='utf-8')
    assert verify(b)['ok'] is False


def test_legacy_bundle_never_mirrors_metrics_to_multiple_arms(tmp_path):
    """An unbound historical bundle cannot stand in for two measured engines."""
    task = _sample_lab_task()
    task['subjects']['candidate_engine'] = task['subjects']['baseline_engine'].copy()
    task['arms']['candidate'] = {'subject': 'candidate_engine'}
    for test in task['tests']:
        test['arms'].append('candidate')
    package = {
        'lab_task': task,
        'contract': {'document': json.loads(CONTRACT_PATH.read_text(encoding='utf-8'))},
    }
    path = tmp_path / 'package.json'
    path.write_text(json.dumps(package), encoding='utf-8')
    bundle, rev4 = _make_synthetic_bundle(tmp_path)
    try:
        report = run_command_adapter(path, tmp_path / 'out', bundle_dir=bundle, rev4_dir=rev4)
    except ValueError as exc:
        assert 'arm' in str(exc).lower()
    else:
        assert report['outcome'] == 'partial'
        assert not any(row['arm'] == 'candidate' for row in report['results'])
        assert not any(row.get('arm') == 'candidate' for row in report['checks'])
        assert any('candidate' in row['reason'] for row in report['not_run'])


def test_arm_bundles_keep_measurements_and_checks_independent(tmp_path):
    package, path = _write_package(tmp_path, _two_arm_task())
    baseline, base_rev4 = _make_synthetic_bundle(tmp_path / 'baseline')
    candidate, candidate_rev4 = _different_candidate_bundle(tmp_path / 'candidate')
    out = tmp_path / 'out'
    body = run_command_adapter(path, out, arm_bundles={'baseline': baseline, 'candidate': candidate},
                               arm_rev4_dirs={'baseline': base_rev4, 'candidate': candidate_rev4})
    _assert_report_body(package, body, out)
    assert body['outcome'] == 'completed'
    speeds = {row['arm']: row['value'] for row in body['results'] if row['metric'] == 'engine_decode_tok_s'}
    assert speeds == {'baseline': 0.22887467211303728, 'candidate': 0.5}
    for check in ('gsm8k_gate', 'memory_budget_gate'):
        assert {row['arm']: row['verdict'] for row in body['checks'] if row['check'] == check} == {
            'baseline': 'pass', 'candidate': 'fail',
        }
    summary = json.loads((out / 'files/ifbench_summary.json').read_text(encoding='utf-8'))
    assert summary['arms']['baseline']['metrics']['engine_decode_tok_s']['value'] == speeds['baseline']
    assert summary['arms']['candidate']['metrics']['engine_decode_tok_s']['value'] == speeds['candidate']


def test_missing_arm_is_explicitly_not_run_without_results_or_checks(tmp_path):
    package, path = _write_package(tmp_path, _two_arm_task())
    baseline, supplement = _make_synthetic_bundle(tmp_path)
    out = tmp_path / 'out'
    body = run_command_adapter(path, out, arm_bundles={'baseline': baseline},
                               arm_rev4_dirs={'baseline': supplement})
    _assert_report_body(package, body, out)
    assert body['outcome'] == 'partial'
    assert body['results'] and body['checks']
    assert {row['arm'] for row in body['results'] + body['checks']} == {'baseline'}
    assert {row['test_id'] for row in body['not_run']} == {test['id'] for test in package['lab_task']['tests']}
    assert all('candidate' in row['reason'] for row in body['not_run'])


@pytest.mark.parametrize('source', ['bundle', 'supplement', 'cross_role'])
def test_reused_arm_sources_are_rejected(tmp_path, source):
    _, path = _write_package(tmp_path, _two_arm_task())
    baseline, supplement = _make_synthetic_bundle(tmp_path / 'baseline')
    candidate, candidate_supplement = _different_candidate_bundle(tmp_path / 'candidate')
    bundles = {'baseline': baseline, 'candidate': candidate}
    supplements = {'baseline': supplement, 'candidate': candidate_supplement}
    if source == 'bundle':
        bundles['candidate'] = baseline / '..' / baseline.name
    elif source == 'supplement':
        supplements['candidate'] = supplement / '..' / supplement.name
    else:
        supplements['candidate'] = baseline
    with pytest.raises(ValueError, match='(?i)(same|reuse|duplicate|distinct|already)'):
        run_command_adapter(path, tmp_path / 'out', arm_bundles=bundles, arm_rev4_dirs=supplements)


@pytest.mark.parametrize('invalid', ['unknown_arm', 'orphan_supplement', 'ambiguous_legacy'])
def test_invalid_arm_bindings_fail_explicitly(tmp_path, invalid):
    _, path = _write_package(tmp_path, _two_arm_task())
    bundle, supplement = _make_synthetic_bundle(tmp_path)
    arguments = {'arm_bundles': {'baseline': bundle}}
    if invalid == 'unknown_arm':
        arguments['arm_bundles'] = {'typo': bundle}
    elif invalid == 'orphan_supplement':
        arguments['arm_rev4_dirs'] = {'candidate': supplement}
    else:
        arguments['bundle_dir'] = bundle
    with pytest.raises(ValueError, match='(?i)(arm|bundle)'):
        run_command_adapter(path, tmp_path / 'out', **arguments)


@pytest.mark.parametrize('mode', ['cli', 'environment'])
def test_arm_bundle_cli_and_environment_mapping(tmp_path, mode):
    package, path = _write_package(tmp_path, _two_arm_task())
    baseline, base_rev4 = _make_synthetic_bundle(tmp_path / 'baseline')
    candidate, candidate_rev4 = _different_candidate_bundle(tmp_path / 'candidate')
    out = tmp_path / 'out'
    payloads = tmp_path / 'payloads.json'
    payloads.write_text('{}', encoding='utf-8')
    command = [sys.executable, '-m', 'benchmarks.ifbench.lab_adapter', str(path), str(out), str(payloads)]
    env = {key: value for key, value in os.environ.items() if not key.startswith('IFBENCH_')}
    if mode == 'cli':
        command += ['--arm-bundle', f'baseline={baseline}', '--arm-bundle', f'candidate={candidate}',
                    '--arm-rev4', f'baseline={base_rev4}', '--arm-rev4', f'candidate={candidate_rev4}']
    else:
        env['IFBENCH_ARM_BUNDLES'] = json.dumps({'baseline': str(baseline), 'candidate': str(candidate)})
        env['IFBENCH_ARM_REV4_DIRS'] = json.dumps({'baseline': str(base_rev4), 'candidate': str(candidate_rev4)})
    process = subprocess.run(command, cwd=REPO, env=env, capture_output=True, text=True)
    assert process.returncode == 0, process.stderr
    body = json.loads((out / 'report.json').read_text(encoding='utf-8'))
    _assert_report_body(package, body, out)
    assert body['outcome'] == 'completed'
    assert {row['arm']: row['value'] for row in body['results'] if row['metric'] == 'engine_decode_tok_s'} == {
        'baseline': 0.22887467211303728, 'candidate': 0.5,
    }


def test_bundle_measurement_cannot_answer_another_request(tmp_path):
    task = _sample_lab_task()
    task['tests'] = [{'id': 'wrong_request', 'arms': ['baseline'], 'requests': ['gsm8k_sample'],
                      'measure': ['engine_decode_tok_s']}]
    package, path = _write_package(tmp_path, task)
    bundle, _ = _make_synthetic_bundle(tmp_path)
    out = tmp_path / 'out'
    body = run_command_adapter(path, out, bundle_dir=bundle)
    _assert_report_body(package, body, out)
    assert body['results'] == []
    assert body['outcome'] == 'partial'
    assert body['not_run'][0]['test_id'] == 'wrong_request'


@pytest.mark.parametrize('passed,expected', [(False, 'fail'), (True, 'pass'), (None, 'not_run')])
def test_disconnect_check_preserves_explicit_verdict(tmp_path, passed, expected):
    package, path = _write_package(tmp_path)
    bundle, supplement = _make_synthetic_bundle(tmp_path)
    coverage_path = supplement / 'coverage-rev4.json'
    coverage = json.loads(coverage_path.read_text(encoding='utf-8'))
    coverage['L2.disconnect_recovery']['value'] = {'passed': passed}
    coverage_path.write_text(json.dumps(coverage), encoding='utf-8')
    out = tmp_path / 'out'
    body = run_command_adapter(path, out, bundle_dir=bundle, rev4_dir=supplement)
    _assert_report_body(package, body, out)
    checks = [row for row in body['checks'] if row['check'] == 'disconnect_recovery_gate']
    if expected == 'not_run':
        assert not checks
        assert any(row['test_id'] == 'stability_disconnect' for row in body['not_run'])
    else:
        assert [row['verdict'] for row in checks] == [expected]


def test_unavailable_measurements_cannot_supply_stale_values(tmp_path):
    package, path = _write_package(tmp_path)
    bundle, supplement = _make_synthetic_bundle(tmp_path)
    for name in ('coverage-rev4.json', 'rev4-summary.json'):
        source = supplement / name
        doc = json.loads(source.read_text(encoding='utf-8'))
        for record in doc.values():
            record['status'] = 'unavailable'
        source.write_text(json.dumps(doc), encoding='utf-8')
    out = tmp_path / 'out'
    body = run_command_adapter(path, out, bundle_dir=bundle, rev4_dir=supplement)
    _assert_report_body(package, body, out)
    assert body['outcome'] == 'partial'
    assert not {'gpu_working_set_gib', 'host_anonymous_gib', 'cold_load_seconds',
                'mem_available_min_gib', 'storage_read_prefill_gb', 'storage_read_decode_gb'} & {
                    row['metric'] for row in body['results']}
    assert not {'memory_budget_gate', 'zero_truncation_gate', 'disconnect_recovery_gate'} & {
        row['check'] for row in body['checks']}


def test_adapter_verifies_present_bundle_checksums_before_reporting(tmp_path):
    _, path = _write_package(tmp_path)
    bundle, supplement = _make_synthetic_bundle(tmp_path)
    (bundle / 'runs/formal/telemetry.jsonl').write_text('')
    (bundle / 'runs/formal/config.toml').write_text('')
    hashes = {source.relative_to(bundle).as_posix(): digest(source)
              for source in bundle.rglob('*') if source.is_file()}
    (bundle / 'checksums.json').write_text(json.dumps(hashes), encoding='utf-8')
    verification = verify(bundle)
    assert verification['ok'], verification['errors']
    run_command_adapter(path, tmp_path / 'valid', bundle_dir=bundle, rev4_dir=supplement)
    source = bundle / 'preflight/final-baseline-selection.json'
    source.write_text('{}', encoding='utf-8')
    with pytest.raises(ValueError, match='(?i)(bundle|checksum|digest)'):
        run_command_adapter(path, tmp_path / 'tampered', bundle_dir=bundle, rev4_dir=supplement)
    assert not (tmp_path / 'tampered/report.json').exists()


@pytest.mark.parametrize('input_name', ['probe_filler', 'token_prob_prompts', 'kernel_categories'])
@pytest.mark.parametrize('change', ['digest', 'size', 'missing'])
def test_contract_input_verification_rejects_changed_or_missing_bytes(tmp_path, input_name, change):
    doc = json.loads(CONTRACT_PATH.read_text(encoding='utf-8'))
    binding = {'inputs': {name: str(REPO / spec['repo_path']) for name, spec in doc['inputs'].items()}}
    source = Path(binding['inputs'][input_name])
    data = source.read_bytes()
    assert hashlib.sha256(data).hexdigest() == doc['inputs'][input_name]['sha256']
    changed = tmp_path / source.name
    if change == 'digest':
        changed.write_bytes(bytes([data[0] ^ 1]) + data[1:])
    elif change == 'size':
        changed.write_bytes(data + b'\n')
    binding['inputs'][input_name] = str(changed)
    problems = contract_v2.verify_inputs(doc, binding)
    assert len(problems) == 1 and problems[0].startswith(input_name + ':')


@pytest.mark.parametrize('field', ['sha256', 'unit', 'request', 'samples'])
def test_measured_sample_rejects_contract_or_measurement_mismatches(field):
    sample = json.loads(SAMPLE_REPORT_PATH.read_text(encoding='utf-8'))
    package = _package()
    package['package_id'] = sample['package_id']
    if field == 'sha256':
        sample['contract']['sha256'] = '0' * 64
    elif field == 'unit':
        sample['results'][0]['unit'] = 'ms'
    elif field == 'request':
        sample['results'][0]['request'] = 'gsm8k_sample'
    else:
        sample['results'][0].pop('samples')
    assert report_problems(sample, package)


@pytest.mark.skipif(sys.platform == 'win32', reason='lab_mailbox uses POSIX os.link')
@pytest.mark.parametrize('delivery', ['legacy', 'admitted', 'refused'])
def test_lab_manager_command_agent_round_trip_and_admission(tmp_path, delivery):
    """Real compose/send/admit/command/report; all evidence is synthetic and offline."""
    constraints = {}
    if delivery != 'legacy':
        pack = tmp_path / 'tiny.gguf'
        pack.write_bytes(b'GGUF synthetic offline admission fixture')
        doc = _package()['contract']['document']
        doc['subject']['model']['files'] = [{'name': pack.name, 'size': pack.stat().st_size, 'sha256': digest(pack)}]
        contract = tmp_path / 'synthetic-contract.json'
        contract.write_text(json.dumps(doc))
        constraints = {'contract_revision': str(contract), 'contract_sha256': digest(contract)}
    with Store(tmp_path / 'factory') as store:
        store.create_task({'task_id': 'ifbench', 'objective': 'offline adapter integration',
                           'contract_id': 'muse-nvfp4-spark-v2', 'constraints': constraints})
        mailbox = Mailbox(tmp_path / 'mailbox')
        manager = LabManager(store, mailbox, route='mailbox')
        sealed = None
        if delivery != 'legacy':
            sealed = manager.release('ifbench', pack_files=[pack],
                                     workload=[REPO / spec['repo_path'] for spec in _package()['contract']['document']['inputs'].values()],
                                     launch={'baseline': {
                                         'argv': ['-m', '{pack}/tiny.gguf'], 'env': {},
                                         'limits': {'swap_bytes': 1 if delivery == 'refused' else 0},
                                     }})
            _schema_validator('release-1.schema.json').validate(sealed['document'])
        composed = manager.compose('ifbench', _sample_lab_task(),
                                   release=sealed['release_digest'] if sealed else None)
        sent = manager.send('ifbench', composed['package_id'], 'offline-round-trip')
        request = sent['request_id']
        package = mailbox.package(request)
        _schema_validator('lab-package-1.schema.json').validate(package)
        _schema_validator('lab-task-1.schema.json').validate(package['lab_task'])
        assert bool(package.get('release')) == bool(sealed)
        bundle, supplement = _make_synthetic_bundle(tmp_path)
        _bind_synthetic_identity(bundle, package)
        command = (f'"{sys.executable}" -m benchmarks.ifbench.lab_adapter '
                   f'{{package}} {{output}} {{payloads}} --bundle "{bundle}" --rev4 "{supplement}"')
        adapter = CommandAdapter(command, tmp_path / 'work', verify_blobs=True)
        agent = LabAgent(mailbox, 'offline-ifbench', 'command', 'spark-gb10', state=tmp_path / 'agent-state')
        serve(agent, adapter, once=True, log=lambda _: None)
        assert manager.status('ifbench', request)['state'] == 'accepted'
        serve(agent, adapter, once=True, log=lambda _: None)
        recorded = manager.report('ifbench', request)
        output = tmp_path / 'work' / request / 'out'
        if delivery == 'refused':
            assert recorded['state'] == 'failed' and recorded['report'] is None
            assert agent.admission(request)['decision'] == 'refused'
            assert any('zero swap' in item for item in agent.admission(request)['problems'])
            assert not (output / 'report.json').exists(), 'the adapter must not launch after refusal'
            assert not any(message['body'].get('note') == 'lab command started'
                           for message in mailbox.thread(request)['messages'])
            return
        assert recorded['valid'], recorded['problems']
        assert recorded['report']['verdict'] == 'pass'
        full = mailbox.latest(request, 'report')['body']
        _schema_validator('lab-report-1.schema.json').validate(full)
        assert report_problems(full, package) == []
        assert admission_problems(full, package, request) == []
        assert recorded['evidence_id'] == request + ':report'
        assert recorded['report']['files']
        for attached in recorded['report']['files']:
            assert hashlib.sha256(store.artifact_bytes('ifbench', attached['artifact_id'])).hexdigest() == attached['sha256']
        if delivery == 'legacy':
            assert 'admission' not in full
            assert recorded['report']['release_digest'] is None
        else:
            receipt = full['admission']
            assert receipt['decision'] == 'admitted'
            assert receipt['release_digest'] == sealed['release_digest']
            assert recorded['report']['admitted_launch_digest'] == sealed['launch_digest']
            assert (Path(agent.admission(request)['pack']['view']) / 'tiny.gguf').read_bytes() == pack.read_bytes()
            for spec in package['contract']['document']['inputs'].values():
                materialized = tmp_path / 'work' / request / 'inputs/workload' / Path(spec['repo_path']).name
                assert digest(materialized) == spec['sha256']
            for key in ('release_digest', 'package_id', 'request_id', 'contract_sha256', 'launch_digest', 'decision'):
                forged = copy.deepcopy(full)
                forged['admission'][key] = 'refused' if key == 'decision' else '0' * 64
                assert admission_problems(forged, package, request), key
                assert agent.check_report(request, forged), key
            missing = copy.deepcopy(full)
            missing.pop('admission')
            assert admission_problems(missing, package, request)


@pytest.mark.parametrize('output,elapsed,first,last,e2e,decode', [
    (128, 200, 1, 101, 0.64, 1.27),
    (None, 10, 1, 9, None, None),
    (1, 10, 1, 9, 0.1, None),
    (0, 10, None, None, 0.0, None),
    (8, 0, 1, 1, None, None),
    (8, 10, None, 9, 0.8, None),
])
def test_offline_rates_preserve_unknown_counts_and_boundaries(output, elapsed, first, last, e2e, decode):
    actual = rates(output, elapsed, first, last)
    assert actual['e2e_output_tok_s'] == e2e
    assert actual['decode_tok_s_client_estimate'] == decode


@pytest.mark.parametrize('usage', [None, {'completion_tokens': 9}])
def test_offline_capture_fragmented_stream_never_counts_chunks_as_tokens(tmp_path, usage):
    path = tmp_path / 'requests.jsonl'
    cap = Capture(path, '/v1/chat/completions', {'stream': True})
    cap.feed(b'data: {"choices":[{"delta":{"role":"assistant"}}]}\r\n\r\n')
    assert cap.first is None
    events = [
        {'choices': [{'delta': {'reasoning_content': 'think'}}]},
        {'choices': [{'delta': {'content': 'multiple tokens 中文🙂'}, 'finish_reason': 'stop'}], 'usage': usage},
    ]
    raw = b''.join(b'data: ' + json.dumps(event, ensure_ascii=False).encode() + b'\r\n\r\n' for event in events)
    for byte in raw + b'data: [DONE]\r\n\r\n':
        cap.feed(bytes([byte]))
    cap.finish(200)
    row = json.loads(path.read_text(encoding='utf-8'))
    assert row['ok'] and row['stream_completed']
    assert row['reasoning'] == 'think' and row['text'] == 'multiple tokens 中文🙂'
    assert len(row['events']) == 2
    assert row['output_tokens'] == (9 if usage else None)
    if usage is None:
        assert row['e2e_output_tok_s'] is None
        assert row['decode_tok_s_client_estimate'] is None
        assert row['token_count_source'] == 'unavailable'


@pytest.mark.parametrize('status,error', [(502, 'upstream unavailable'), (200, None)])
def test_offline_capture_failure_and_incomplete_stream_are_preserved(tmp_path, status, error):
    path = tmp_path / 'requests.jsonl'
    cap = Capture(path, '/v1/completions', {'stream': True})
    cap.feed(b'data: {"choices":[{"text":"partial"}]}\n\n')
    cap.finish(status, error=error)
    cap.finish(200)
    rows = path.read_text(encoding='utf-8').splitlines()
    assert len(rows) == 1
    row = json.loads(rows[0])
    assert row['ok'] is False and row['stream_completed'] is False
    assert row['http_status'] == status and row['error'] == error
    assert row['text'] == 'partial' and row['output_tokens'] is None


def test_offline_nonstream_has_no_streaming_rate(tmp_path):
    path = tmp_path / 'requests.jsonl'
    cap = Capture(path, '/v1/completions', {})
    cap.finish(200, nonstream=b'{"choices":[{"text":"answer","finish_reason":"stop"}],"usage":{"completion_tokens":8}}')
    row = json.loads(path.read_text(encoding='utf-8'))
    assert row['ok'] and row['text'] == 'answer' and row['output_tokens'] == 8
    assert row['ttft_s'] is None and row['decode_tok_s_client_estimate'] is None


@pytest.mark.parametrize('last_ok,last_count,expected', [(True, 5, 1.0), (True, None, None), (False, 5, None)])
def test_offline_request_summary_requires_complete_successful_counts(tmp_path, last_ok, last_count, expected):
    from benchmarks.ifbench.requests import summary
    path = tmp_path / 'requests.jsonl'
    rows = [
        {'ok': True, 'output_tokens': 5, 't_send_monotonic': 0, 'elapsed_s': 2, 'finish_reason': 'stop'},
        {'ok': last_ok, 'output_tokens': last_count, 't_send_monotonic': 8, 'elapsed_s': 2, 'finish_reason': 'length'},
    ]
    path.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
    result = summary(path)
    assert result['requests'] == 2 and result['window_s'] == 10
    assert result['service_output_tok_s'] == expected
    assert result['failed'] == int(not last_ok)
    assert result['missing_token_counts'] == int(last_count is None)
    assert result['finish_length'] == 1


@pytest.mark.parametrize('shard', ['missing.safetensors', '../escape.safetensors'])
def test_offline_checkpoint_index_rejects_missing_and_escape(tmp_path, shard):
    root = tmp_path / 'checkpoint'
    root.mkdir()
    (tmp_path / 'escape.safetensors').write_bytes(b'exists outside checkpoint')
    (root / 'model.safetensors.index.json').write_text(json.dumps({'weight_map': {'layer': shard}}))
    with pytest.raises(ValueError, match='Missing or unsafe'):
        checkpoint_files({'checkpoint': {'path': str(root)}})


def test_offline_request_analysis_keeps_logprobs_in_benchmark_window(tmp_path):
    from benchmarks.ifbench.requests import analyze_run
    (tmp_path / 'report.json').write_text(json.dumps({'benchmarks': [
        {'benchmark': 'infer_check_short', 't_start': 0, 't_end': 100}]}))
    row = {'request_id': 'a', 'request': {'logprobs': 1}, 't_send_unix': 50,
           'output_tokens': 1, 'finish_reason': 'stop', 'ok': True}
    outside = {**row, 'request_id': 'b', 't_send_unix': 150}
    (tmp_path / 'requests.jsonl').write_text(json.dumps(row) + '\n' + json.dumps(outside) + '\n')
    result = analyze_run(tmp_path)
    assert result['infer_check_short']['request_ids'] == ['a']
    assert result['token_probs']['request_ids'] == ['b']


@pytest.mark.parametrize('changed', [None, 'checkpoint', 'generation', 'environment', 'engine'])
def test_offline_probe_reuse_ignores_timeout_but_pins_execution(tmp_path, changed):
    from benchmarks.ifbench.run import matching_probe
    cfg = {'probe': {'depth_words': [0, 100], 'read_timeout_s': 60}}
    manifest = {'engine': 'engine-sha', 'checkpoint': 'model-sha', 'generation': {'seed': 1}, 'environment': 'fixture'}
    root = tmp_path / 'test-probe'
    root.mkdir()
    (root / 'config.toml').write_text('[probe]\ndepth_words=[0,100]\nread_timeout_s=5\n')
    (root / 'manifest.json').write_text(json.dumps(manifest))
    report = {'status': 'probe only', 'probe': [{'depth_words': 0}, {'depth_words': 100}]}
    (root / 'report.json').write_text(json.dumps(report))
    if changed:
        manifest[changed] = 'different'
    actual = matching_probe(cfg, manifest, tmp_path)
    assert actual == (None if changed else report)


def test_offline_failed_gpu_query_is_unknown_not_idle(monkeypatch):
    from types import SimpleNamespace
    from benchmarks.ifbench import telemetry
    monkeypatch.setattr(telemetry.subprocess, 'run', lambda *a, **k: SimpleNamespace(returncode=1, stdout=''))
    assert telemetry.gpu_processes() is None


def _offline_make_run(root, run_id, set_name='formal', status='completed', profiler=False):
    run = root / run_id
    run.mkdir()
    package = _package()
    manifest = {'run_id': run_id, 'set': set_name,
                'engine': package['subjects']['baseline_engine']['identity'],
                'checkpoint': {'sha256': {f['name']: f['sha256'] for f in
                    package['contract']['document']['subject']['model']['files']}}}
    if profiler:
        manifest['profiler'] = {'tool': 'Nsight'}
    (run / 'manifest.json').write_text(json.dumps(manifest))
    (run / 'report.json').write_text(json.dumps({'status': status, 'comparable': not profiler, 'benchmarks': []}))
    (run / 'telemetry.jsonl').write_text('')
    (run / 'config.toml').write_text('')
    return run


def test_offline_bundle_preserves_failure_and_simulation_provenance(tmp_path):
    from benchmarks.ifbench.bundle import pack
    evidence = tmp_path / 'evidence'
    diagnostics = evidence / 'diagnostics/routing'
    diagnostics.mkdir(parents=True)
    (evidence / 'trial.json').write_text(json.dumps({'required_sets': ['formal', 'profile']}))
    (diagnostics / 'telemetry.jsonl').write_text(json.dumps({
        'id': 'M.expert_cache_hit', 'status': 'ok', 'value': {'hit_pct': 90},
        'source': 'decode routing trace replayed through LRU caches'}) + '\n')
    runs = [_offline_make_run(tmp_path, 'formal'),
            _offline_make_run(tmp_path, 'profile', 'profile', 'incomplete: no Nsight report', True)]
    bundle = tmp_path / 'bundle'
    result = pack(runs, bundle, evidence=evidence, scope='offline synthetic fixture')
    assert result['ok']
    assert json.loads((bundle / 'handoff.json').read_text())['status'] == 'incomplete'
    assert json.loads((bundle / 'coverage.json').read_text())['M.expert_cache_hit']['measurement_kind'] == 'simulation'
    (bundle / 'runs/formal/report.json').write_text('tampered')
    assert verify(bundle)['ok'] is False


def test_offline_packaged_toolkit_resolves_profile_data_from_unrelated_cwd(tmp_path):
    from benchmarks.ifbench.bundle import pack
    bundle = tmp_path / 'bundle'
    pack([_offline_make_run(tmp_path, 'formal')], bundle)
    script = '''
import importlib, pkgutil, sys
sys.path.insert(0, sys.argv[1])
import ifbench
for info in pkgutil.iter_modules(ifbench.__path__):
    if info.name != '__main__':
        importlib.import_module('ifbench.' + info.name)
from ifbench import run
seen = []
def analyze(*args):
    seen.append(args[2])
    return {'clock': 'aligned'}
run.nsys_profile.analyze = analyze
run.analyze_profile({}, None, '.', {'profile': [], 'profile_clock': {'t_launch': 0, 't_ready': 1}})
assert seen and seen[0]
'''
    subprocess.run([sys.executable, '-S', '-c', script, str(bundle / 'source')], cwd=tmp_path, check=True, capture_output=True, text=True)
    env = {**os.environ, 'PYTHONPATH': str(bundle / 'source'), 'PYTHONDONTWRITEBYTECODE': '1'}
    proc = subprocess.run([sys.executable, '-S', '-m', 'ifbench', '--help'], cwd=tmp_path, env=env, check=True, capture_output=True, text=True)
    assert 'profile-analyze' in proc.stdout


def test_offline_repository_toolkit_imports_without_site_packages(tmp_path):
    from benchmarks import ifbench
    repo = Path(ifbench.__file__).resolve().parents[2]
    script = '''
import importlib, pkgutil, sys
sys.path.insert(0, sys.argv[1])
from benchmarks import ifbench
for info in pkgutil.iter_modules(ifbench.__path__):
    if info.name != '__main__':
        importlib.import_module('benchmarks.ifbench.' + info.name)
'''
    subprocess.run([sys.executable, '-S', '-c', script, str(repo)], cwd=tmp_path, check=True, capture_output=True, text=True)
    env = {**os.environ, 'PYTHONPATH': str(repo), 'PYTHONDONTWRITEBYTECODE': '1'}
    proc = subprocess.run([sys.executable, '-S', '-m', 'benchmarks.ifbench.lab_adapter', '--help'], cwd=tmp_path, env=env, check=True, capture_output=True, text=True)
    assert '--arm-bundle' in proc.stdout


def _standard_measured_run(root: Path, run_id: str = 'formal') -> Path:
    """Synthetic values in the fields written by run_one and requests.Capture."""
    from benchmarks.ifbench.benchmarks import scores
    run = _offline_make_run(root, run_id)
    benchmarks = [
        {'benchmark': 'pp512_tg32', 'outcome': 'ok', 't_start': 10, 't_end': 90,
         'scores': None},
        {'benchmark': 'gsm8k_sample', 'outcome': 'ok', 't_start': 100, 't_end': 110,
         'scores': {'gsm8k sample_len': 3, 'gsm8k exact_match,strict-match': 1.0}},
        {'benchmark': 'ruler_sample', 'outcome': 'ok', 't_start': 120, 't_end': 130,
         'scores': {'niah_single_2 selected_sample_match': 1.0, 'ruler_qa_hotpot selected_sample_match': 1.0}},
        {'benchmark': 'infer_check_sample', 'outcome': 'ok', 't_start': 140, 't_end': 150,
         'scores': {'determinism_score_mean': 1.0, 'prompts': 1, 'fully_identical_prompts': 1}},
    ]
    tool_outputs = {
        'gsm8k_sample': ('results_fixture.json', {'results': {'gsm8k': {
            'sample_len': 3, 'exact_match,strict-match': 1.0,
        }}}),
        'ruler_sample': ('results_compact_ruler.json', {'results': {
            'niah_single_2': {'selected_sample_match': 1.0, 'actual_input_tokens': 1892, 'truncated': 0},
            'ruler_qa_hotpot': {'selected_sample_match': 1.0, 'actual_input_tokens': 2044, 'truncated': 0},
        }}),
        'infer_check_sample': ('determinism_fixture.json', {'results': [{'determinism_score': 1.0}]}),
    }
    for benchmark in benchmarks[1:]:
        directory = run / 'bench' / benchmark['benchmark']
        directory.mkdir(parents=True)
        filename, data = tool_outputs[benchmark['benchmark']]
        (directory / filename).write_text(json.dumps(data), encoding='utf-8')
        benchmark['scores'] = scores(benchmark['benchmark'], str(directory))
    (run / 'report.json').write_text(json.dumps({
        'run_id': run_id, 'status': 'completed', 'comparable': True, 'benchmarks': benchmarks,
    }), encoding='utf-8')
    (run / 'config.toml').write_text('[generation]\ntemperature=0\n', encoding='utf-8')
    rows = []
    for index, (start, elapsed, decode_ms) in enumerate(((10.0, 10.0, 8000.0),
                                                       (30.0, 20.0, 10000.0),
                                                       (60.0, 30.0, 12000.0))):
        rows.append({
            'schema_version': 1, 'request_id': f'timing-{index}', 'endpoint': '/v1/completions',
            'request': {'stream': True, 'max_tokens': 32, 'cache_prompt': False, 'temperature': 0},
            'ok': True, 'http_status': 200, 'error': None, 'stream_completed': True,
            'input_tokens': 512, 'output_tokens': 32, 'token_count_source': 'usage.completion_tokens',
            'usage': {'prompt_tokens': 512, 'completion_tokens': 32},
            'timings': {'prompt_n': 512, 'predicted_n': 32, 'predicted_ms': decode_ms,
                        'predicted_per_second': 31 / (decode_ms / 1000)},
            'elapsed_s': elapsed, 'e2e_output_tok_s': 32 / elapsed, 'ttft_s': 0.1 * (index + 1),
            't_send_monotonic': start, 't_send_unix': start, 't_done_unix': start + elapsed,
            'finish_reason': 'length', 'text': 'synthetic measured output', 'events': [],
        })
    ruler_inputs = [json.loads(line) for line in
                    (REPO / 'benchmarks/ifbench/data/compact-ruler-inputs.jsonl').read_text(encoding='utf-8').splitlines()]
    for name, start, maximum, prompts, inputs in (
        ('gsm8k', 101, 1024, ['question one', 'question two', 'question three'], [512] * 3),
        ('ruler', 121, 128, [row['prompt'] for row in ruler_inputs], [1892, 2044]),
        ('infer', 141, 512, ['determinism fixture'] * 2, [64] * 2),
    ):
        for index, (prompt, tokens) in enumerate(zip(prompts, inputs)):
            body = {'prompt': prompt, 'max_tokens': maximum, 'temperature': 0, 'cache_prompt': False}
            if name == 'ruler':
                body['stop'] = ['\nQuestion:']
            elif name == 'infer':
                body.update(seed=1234, reasoning_effort='low')
            rows.append({'request_id': f'{name}-{index}', 'request': body,
                         'ok': True, 'http_status': 200, 'finish_reason': 'stop', 'error': None,
                         'input_tokens': tokens, 'output_tokens': 16, 'text': 'synthetic answer',
                         'e2e_output_tok_s': 16.0, 'token_count_source': 'usage.completion_tokens',
                         't_send_unix': start + index * 2, 't_done_unix': start + index * 2 + 1,
                         't_send_monotonic': start + index * 2, 'elapsed_s': 1, 'timings': {}})
    (run / 'requests.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
    return run


def _rewrite_requests(run: Path, change) -> None:
    path = run / 'requests.jsonl'
    rows = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]
    change(rows)
    path.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')


@pytest.mark.parametrize('name,index,metric,gate', [
    ('gsm8k_sample', 1, 'gsm8k_exact_match', 'gsm8k_gate'),
    ('ruler_sample', 2, 'ruler_match', 'ruler_gate'),
    ('infer_check_sample', 3, 'determinism_score', 'determinism_gate'),
])
@pytest.mark.parametrize('bad', ['missing', 'extra', 'duplicate_id', 'failed', 'truncated',
                                 'cached', 'temperature', 'max_tokens', 'outside_window'])
def test_compact_quality_requires_complete_matching_raw_workload(tmp_path, name, index, metric, gate, bad):
    from benchmarks.ifbench.lab_adapter import _extract_bundle_metrics, build_lab_report
    run = _standard_measured_run(tmp_path)
    benchmark = json.loads((run / 'report.json').read_text())['benchmarks'][index]

    def change(rows):
        group = [row for row in rows if benchmark['t_start'] <= row['t_send_unix'] <= benchmark['t_end']]
        row = group[0]
        if bad == 'missing':
            rows.remove(row)
        elif bad == 'extra':
            rows.append({**row, 'request_id': 'extra-request'})
        elif bad == 'duplicate_id':
            row['request_id'] = group[1]['request_id']
        elif bad == 'failed':
            row['ok'] = False
        elif bad == 'truncated':
            row['finish_reason'] = 'length'
        elif bad == 'cached':
            row['request']['cache_prompt'] = True
        elif bad == 'temperature':
            row['request']['temperature'] = 0.8
        elif bad == 'max_tokens':
            row['request']['max_tokens'] = 16
        else:
            row['t_done_unix'] = benchmark['t_end'] + 1

    _rewrite_requests(run, change)
    bundle = _standard_bundle(tmp_path, [run])
    assert verify(bundle)['ok']
    extracted = _extract_bundle_metrics(bundle)
    assert metric not in extracted['metrics'] and gate not in extracted['checks']
    assert len(extracted['checks']) == 2, 'unaffected quality groups remain usable'
    package, _ = _write_package(tmp_path, _quality_and_speed_task())
    body = build_lab_report(package, extracted)
    assert body['outcome'] == 'partial'
    assert {row['test_id'] for row in body['not_run']} == {package['lab_task']['tests'][index]['id']}


@pytest.mark.parametrize('bad', ['gsm_count', 'gsm_duplicate_prompt', 'ruler_20k', 'ruler_wrong_task',
                                 'infer_distinct_prompts', 'infer_distinct_replies', 'infer_seed',
                                 'infer_reasoning', 'missing_tool_output', 'score_mismatch'])
def test_compact_quality_cross_checks_counts_context_and_tool_evidence(tmp_path, bad):
    from benchmarks.ifbench.lab_adapter import _extract_bundle_metrics
    run = _standard_measured_run(tmp_path)
    def change(rows):
        if bad == 'gsm_duplicate_prompt':
            rows[4]['request']['prompt'] = rows[3]['request']['prompt']
        elif bad == 'ruler_20k':
            rows[6]['input_tokens'] = 20000
        elif bad == 'ruler_wrong_task':
            rows[6]['request']['prompt'] = 'a different RULER task'
        elif bad == 'infer_distinct_prompts':
            rows[8]['request']['prompt'] = 'another prompt'
        elif bad == 'infer_distinct_replies':
            rows[8]['text'] = 'another answer'
        elif bad == 'infer_seed':
            for row in rows[8:]:
                row['request']['seed'] = 42
        elif bad == 'infer_reasoning':
            for row in rows[8:]:
                row['request']['reasoning_effort'] = 'high'
    _rewrite_requests(run, change)
    if bad == 'gsm_count':
        _rewrite_json(run / 'bench/gsm8k_sample/results_fixture.json',
                      lambda doc: doc.update({'n-samples': {'gsm8k': {'effective': 1}}}))
    elif bad == 'missing_tool_output':
        (run / 'bench/gsm8k_sample/results_fixture.json').unlink()
    elif bad == 'score_mismatch':
        _rewrite_json(run / 'report.json', lambda doc: doc['benchmarks'][1]['scores'].update(
            {'gsm8k exact_match,strict-match': 0.5}))
    metric = ('ruler_match' if bad.startswith('ruler') else 'determinism_score'
              if bad.startswith('infer') else 'gsm8k_exact_match')
    extracted = _extract_bundle_metrics(_standard_bundle(tmp_path, [run]))
    assert metric not in extracted['metrics']
    assert len(extracted['checks']) == 2


def test_matching_compact_quality_failure_is_reported_as_fail_not_missing(tmp_path):
    from benchmarks.ifbench.lab_adapter import _extract_bundle_metrics
    run = _standard_measured_run(tmp_path)
    _rewrite_json(run / 'bench/gsm8k_sample/results_fixture.json',
                  lambda doc: doc['results']['gsm8k'].update({'exact_match,strict-match': 0.3333}))
    _rewrite_json(run / 'report.json', lambda doc: doc['benchmarks'][1]['scores'].update(
        {'gsm8k exact_match,strict-match': 0.3333}))
    extracted = _extract_bundle_metrics(_standard_bundle(tmp_path, [run]))
    assert extracted['metrics']['gsm8k_exact_match']['value'] == 0.3333
    assert extracted['checks']['gsm8k_gate']['verdict'] == 'fail'


@pytest.mark.parametrize('curated', [False, True], ids=['standard-pack', 'curated'])
@pytest.mark.parametrize('case', ['cold', 'warm', 'unknown', 'missing', 'different_seconds',
                                 'different_evidence', 'contradictory_note'])
def test_cold_load_requires_matching_explicit_cold_observation(tmp_path, curated, case):
    from benchmarks.ifbench.lab_adapter import _extract_bundle_metrics
    if curated:
        bundle, supplement = _make_synthetic_bundle(tmp_path)
        path = supplement / 'coverage-rev4.json'
    else:
        run = _standard_measured_run(tmp_path)
        records = [
            {'id': 'L0.time_to_ready', 'status': 'ok', 'value': 283.5, 'note': 'cold start'},
            {'id': 'L0.weight_load', 'status': 'ok', 'value': {'seconds': 283.5, 'start': 'cold'}},
        ]
        (run / 'telemetry.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in records))
        bundle = _standard_bundle(tmp_path, [run])
        supplement = None
        path = bundle / 'coverage.json'
    def change(doc):
        load = doc['L0.weight_load']
        if case in ('warm', 'unknown'):
            load['value']['start'] = case if case == 'warm' else None
        elif case == 'missing':
            doc.pop('L0.weight_load')
        elif case == 'different_seconds':
            load['value']['seconds'] = 1.0
        elif case == 'different_evidence':
            load['evidence'] = 'runs/another/telemetry.jsonl'
        elif case == 'contradictory_note':
            doc['L0.time_to_ready']['note'] = 'warm start (cached weights)'
    _rewrite_json(path, change)
    if not curated:
        _rehash_bundle(bundle)
    metrics = _extract_bundle_metrics(bundle, supplement)['metrics']
    if case == 'cold':
        assert metrics['cold_load_seconds']['value'] == 283.5
    else:
        assert 'cold_load_seconds' not in metrics


def _stats_run(root: Path, name: str, rate: float = 1.0) -> Path:
    run = _offline_make_run(root, name)
    _rewrite_json(run / 'manifest.json', lambda doc: doc.update(
        engine={'version': 'same-engine', 'command': ['llama-server', '-m', 'model with spaces.gguf']},
        checkpoint={'id': 'same-checkpoint-hash'}, generation={'seed': 1234}))
    _rewrite_json(run / 'report.json', lambda doc: doc.update(
        probe=[{'depth_words': 0, 'engine': {'predicted_per_second': rate}}],
        benchmarks=[{'benchmark': 'gsm8k', 'outcome': 'ok', 'scores': {'exact_match': 1.0}},
                    {'benchmark': 'llama_benchy', 'outcome': 'ok'}]))
    speed = run / 'bench/llama_benchy'
    speed.mkdir(parents=True)
    (speed / 'result.json').write_text(json.dumps({'benchmarks': [
        {'context_size': 512, 'tg_throughput': {'values': [rate, rate, rate]}}]}))
    folder = run / 'bench/gsm8k'
    folder.mkdir(parents=True)
    (folder / 'samples_gsm8k_2026-12-02T000000.jsonl').write_text(json.dumps(
        {'metrics': ['exact_match'], 'exact_match': 1.0, 'doc_id': 0, 'filter': 'strict'}))
    return run


@pytest.mark.parametrize('command,warning', [
    (['llama-server', '-m', 'model with spaces.gguf'], False),
    ('llama-server -m "model with spaces.gguf"', False),
    (['llama-server', '-m', 'another model.gguf'], True),
])
def test_noise_cli_supports_portable_argv_and_equivalent_quoted_command(tmp_path, command, warning):
    reference, repeat = _stats_run(tmp_path, 'reference'), _stats_run(tmp_path, 'repeat')
    _rewrite_json(repeat / 'manifest.json', lambda doc: doc['engine'].update(command=command))
    out = tmp_path / 'noise.json'
    proc = subprocess.run([sys.executable, '-B', '-S', '-m', 'benchmarks.ifbench', 'noise',
                           str(reference), str(repeat), '--out', str(out)], cwd=REPO,
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    result = json.loads(out.read_text())
    assert result['speed']['llama-benchy depth 512 decode_tok_s']['noise_rel'] == 0
    assert any('engine version or server command' in item for item in result['warnings']) == warning


@pytest.mark.parametrize('case', ['contended', 'missing_comparable', 'truthy_comparable', 'failed',
                                 'incomplete', 'manifest_profiler', 'report_profiler'])
@pytest.mark.parametrize('side', ['reference', 'candidate'])
def test_stats_excludes_ineligible_runs_before_any_official_statistics(tmp_path, case, side):
    from benchmarks.ifbench.stats import compare, noise, to_markdown
    reference, candidate = _stats_run(tmp_path, 'reference'), _stats_run(tmp_path, 'candidate', 2.0)
    bad = reference if side == 'reference' else candidate
    if case == 'manifest_profiler':
        _rewrite_json(bad / 'manifest.json', lambda doc: doc.update(profiler={'tool': 'Nsight Systems'}))
    else:
        def change(doc):
            if case == 'contended':
                doc['comparable'] = False
            elif case == 'missing_comparable':
                doc.pop('comparable')
            elif case == 'truthy_comparable':
                doc['comparable'] = 1
            elif case in ('failed', 'incomplete'):
                doc['status'] = case
            else:
                doc['profile'] = []
        _rewrite_json(bad / 'report.json', change)
    directories = [str(reference), str(candidate)]
    aa = noise(directories, out=str(tmp_path / 'noise.json'))
    assert aa['result'] == 'blocked'
    assert all(not aa[key] for key in ('speed', 'score', 'items', 'token_probs'))
    assert 'Blocked' in to_markdown(aa)
    result = compare(directories[:1], directories[1:], out_dir=str(tmp_path / 'comparison'))
    assert result['result'] == 'blocked'
    assert all(not result[key] for key in ('speed', 'quality', 'score', 'memory', 'token_probs'))
    assert result['warnings']
    assert json.loads((tmp_path / 'comparison/compare.json').read_text()) == result
    assert 'blocked' in (tmp_path / 'comparison/compare.md').read_text()


def test_compare_keeps_valid_improvement_and_rejects_blocked_noise_evidence(tmp_path):
    from benchmarks.ifbench.stats import compare
    reference, candidate = _stats_run(tmp_path, 'reference'), _stats_run(tmp_path, 'candidate', 2.0)
    result = compare([str(reference)], [str(candidate)])
    assert result['result'] == 'pass'
    assert result['speed'][0]['verdict'] == 'improved'
    noise = tmp_path / 'noise.json'
    noise.write_text(json.dumps({'result': 'blocked', 'speed': {}}))
    result = compare([str(reference)], [str(candidate)], noise_file=str(noise))
    assert result['result'] == 'blocked' and result['speed'] == []


def _standard_bundle(root: Path, runs: list[Path]) -> Path:
    from benchmarks.ifbench.bundle import pack
    bundle = root / 'standard-bundle'
    assert pack(runs, bundle, scope='Synthetic offline adapter regression')['ok']
    assert not (bundle / 'preflight/final-baseline-selection.json').exists()
    return bundle


def _quality_and_speed_task() -> dict:
    task = _sample_lab_task()
    task['tests'] = task['tests'][:4]
    task['tests'][0]['measure'] = ['engine_decode_tok_s', 'e2e_output_tok_s', 'client_ttft_ms']
    return task


def test_standard_pack_without_selection_extracts_scores_gates_and_request_timings(tmp_path):
    package, path = _write_package(tmp_path, _quality_and_speed_task())
    bundle = _standard_bundle(tmp_path, [_standard_measured_run(tmp_path)])
    out = tmp_path / 'out'
    body = run_command_adapter(path, out, bundle_dir=bundle)
    _assert_report_body(package, body, out)
    assert body['outcome'] == 'completed', body['not_run']
    values = {row['metric']: row['value'] for row in body['results']}
    assert values == pytest.approx({
        'engine_decode_tok_s': 3.1, 'e2e_output_tok_s': 1.2, 'client_ttft_ms': 200.0,
        'gsm8k_exact_match': 1.0, 'ruler_match': 1.0, 'determinism_score': 1.0,
    })
    assert {row['check']: row['verdict'] for row in body['checks']} == {
        'gsm8k_gate': 'pass', 'ruler_gate': 'pass', 'determinism_gate': 'pass',
    }
    decode = next(row for row in body['results'] if row['metric'] == 'engine_decode_tok_s')
    assert decode['samples'] == pytest.approx([31 / 8, 31 / 10, 31 / 12])
    assert decode['request'] == 'pp512_tg32'


def test_boolean_memory_measurement_is_not_a_numeric_result(tmp_path):
    package, path = _write_package(tmp_path)
    bundle, supplement = _make_synthetic_bundle(tmp_path)
    coverage_path = supplement / 'coverage-rev4.json'
    coverage = json.loads(coverage_path.read_text(encoding='utf-8'))
    coverage['M.gpu_working_set']['value'] = True
    coverage_path.write_text(json.dumps(coverage), encoding='utf-8')
    out = tmp_path / 'out'
    body = run_command_adapter(path, out, bundle_dir=bundle, rev4_dir=supplement)
    _assert_report_body(package, body, out)
    assert all(row['metric'] != 'gpu_working_set_gib' for row in body['results'])
    assert all(row['check'] != 'memory_budget_gate' for row in body['checks'])
    assert any(row['test_id'] == 'resources_memory_load' for row in body['not_run'])


def _rewrite_json(path: Path, change) -> None:
    document = json.loads(path.read_text(encoding='utf-8'))
    change(document)
    path.write_text(json.dumps(document), encoding='utf-8')


def _rehash_bundle(bundle: Path) -> None:
    hashes = {source.relative_to(bundle).as_posix(): digest(source)
              for source in bundle.rglob('*') if source.is_file() and source.name != 'checksums.json'}
    (bundle / 'checksums.json').write_text(json.dumps(hashes), encoding='utf-8')


@pytest.mark.parametrize('field,value', [
    ('status', 'failed'), ('status', 'incomplete'), ('comparable', False),
    ('comparable', 'true'), ('comparable', None), ('profiler_attached', True),
    ('profiler_attached', None), ('profiler_attached', 0),
])
def test_standard_bundle_excludes_unqualified_handoff_runs(tmp_path, field, value):
    package, path = _write_package(tmp_path, _quality_and_speed_task())
    bundle = _standard_bundle(tmp_path, [_standard_measured_run(tmp_path)])
    _rewrite_json(bundle / 'handoff.json', lambda doc: doc['runs'][0].__setitem__(field, value))
    if field == 'profiler_attached' and value is True:
        # A valid profile bundle is retained as evidence but cannot answer timed tests.
        _rewrite_json(bundle / 'handoff.json', lambda doc: doc['runs'][0].update(
            status='incomplete: trace kept', comparable=False))
    _rehash_bundle(bundle)
    out = tmp_path / 'out'
    body = run_command_adapter(path, out, bundle_dir=bundle)
    _assert_report_body(package, body, out)
    assert body['outcome'] == 'partial'
    assert body['results'] == [] and body['checks'] == []
    assert {row['test_id'] for row in body['not_run']} == {test['id'] for test in package['lab_task']['tests']}


@pytest.mark.parametrize('contradiction', ['failed_report', 'incomplete_report', 'noncomparable_report',
                                         'profile_report', 'profile_manifest'])
def test_standard_bundle_cross_checks_run_evidence_before_using_handoff(tmp_path, contradiction):
    package, path = _write_package(tmp_path, _quality_and_speed_task())
    bundle = _standard_bundle(tmp_path, [_standard_measured_run(tmp_path)])
    report = bundle / 'runs/formal/report.json'
    if contradiction == 'failed_report':
        _rewrite_json(report, lambda doc: doc.update(status='failed'))
    elif contradiction == 'incomplete_report':
        _rewrite_json(report, lambda doc: doc.update(status='incomplete: benchmark interrupted'))
    elif contradiction == 'noncomparable_report':
        _rewrite_json(report, lambda doc: doc.update(comparable=False))
    elif contradiction == 'profile_report':
        _rewrite_json(report, lambda doc: doc.update(profile=[]))
    else:
        _rewrite_json(bundle / 'runs/formal/manifest.json', lambda doc: doc.update(profiler={'tool': 'Nsight Systems'}))
    _rehash_bundle(bundle)
    out = tmp_path / 'out'
    body = run_command_adapter(path, out, bundle_dir=bundle)
    _assert_report_body(package, body, out)
    assert body['results'] == [] and body['checks'] == []
    assert body['outcome'] == 'partial'


@pytest.mark.parametrize('outcome', ['fail', 'blocked', 'incomplete'])
def test_standard_bundle_ignores_failed_benchmark_scores(tmp_path, outcome):
    task = _quality_and_speed_task()
    task['tests'] = task['tests'][1:]
    package, path = _write_package(tmp_path, task)
    run = _standard_measured_run(tmp_path)
    _rewrite_json(run / 'report.json', lambda doc: [row.update(outcome=outcome) for row in doc['benchmarks']])
    bundle = _standard_bundle(tmp_path, [run])
    out = tmp_path / 'out'
    body = run_command_adapter(path, out, bundle_dir=bundle)
    _assert_report_body(package, body, out)
    assert body['results'] == [] and body['checks'] == []
    assert body['outcome'] == 'partial'


@pytest.mark.parametrize('wrong', ['tokens', 'max_tokens', 'temperature', 'cached', 'nonstream',
                                 'logprobs', 'quality_window', 'outside_performance', 'failed_request'])
def test_standard_bundle_cannot_relabel_other_requests_as_formal_performance(tmp_path, wrong):
    task = _quality_and_speed_task()
    task['tests'] = task['tests'][:1]
    package, path = _write_package(tmp_path, task)
    run = _standard_measured_run(tmp_path)
    request_path = run / 'requests.jsonl'
    rows = [json.loads(line) for line in request_path.read_text(encoding='utf-8').splitlines()]
    for row in rows:
        if wrong == 'tokens':
            row['input_tokens'] = 128
        elif wrong == 'max_tokens':
            row['request']['max_tokens'] = 64
        elif wrong == 'temperature':
            row['request']['temperature'] = 0.8
        elif wrong == 'cached':
            row['request']['cache_prompt'] = True
        elif wrong == 'nonstream':
            row['request']['stream'] = False
        elif wrong == 'logprobs':
            row['request']['logprobs'] = 5
        elif wrong == 'quality_window':
            row['t_send_unix'] = 105
        elif wrong == 'outside_performance':
            row['t_send_unix'] = 500
        else:
            row['ok'] = False
    request_path.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
    # Budget-probe values must not rescue invalid formal request evidence.
    _rewrite_json(run / 'report.json', lambda doc: doc.update(
        estimate_source_run='another-run', probe=[{
            'prompt_tokens': 512, 'output_tokens': 32, 'cache_prompt': False,
            'engine': {'predicted_per_second': 999}, 'e2e_output_tok_s': 999, 'ttft_ms': 1,
        }]))
    bundle = _standard_bundle(tmp_path, [run])
    out = tmp_path / 'out'
    body = run_command_adapter(path, out, bundle_dir=bundle)
    _assert_report_body(package, body, out)
    assert body['results'] == []
    assert body['outcome'] == 'partial' and body['not_run']


@pytest.mark.parametrize('bad', [True, False, float('nan'), float('inf'), -float('inf')],
                         ids=['true', 'false', 'nan', 'positive-infinity', 'negative-infinity'])
def test_nonfinite_and_boolean_values_are_not_measurements_or_gate_evidence(tmp_path, bad):
    package, path = _write_package(tmp_path)
    bundle, supplement = _make_synthetic_bundle(tmp_path)
    selection_path = bundle / 'preflight/final-baseline-selection.json'
    selection = json.loads(selection_path.read_text(encoding='utf-8'))
    performance = selection['performance']
    performance['aggregate_engine_decode_tok_s'] = bad
    performance['aggregate_e2e_output_tok_s'] = bad
    for row in performance['requests']:
        row.update(engine_decode_tok_s=bad, e2e_output_tok_s=bad, first_nonempty_event_s=bad)
    for bench in selection['benchmarks'].values():
        bench['scores'] = {key: bad for key in bench['scores']}
    selection_path.write_text(json.dumps(selection), encoding='utf-8')
    coverage_path = supplement / 'coverage-rev4.json'
    coverage = json.loads(coverage_path.read_text(encoding='utf-8'))
    for name in ('L0.time_to_ready', 'M.gpu_working_set', 'M.mem_available_min'):
        coverage[name]['value'] = bad
    coverage['M.host_memory']['value']['anonymous'] = bad
    coverage_path.write_text(json.dumps(coverage), encoding='utf-8')
    summary_path = supplement / 'rev4-summary.json'
    summary = json.loads(summary_path.read_text(encoding='utf-8'))
    summary['L1.truncation_rate']['value']['selected']['total']['percent'] = bad
    summary['M.storage_read_split']['value'] = {
        'prefill_read_GB_bounds': [bad, 100], 'decode_read_GB_bounds': [1, bad],
    }
    summary_path.write_text(json.dumps(summary), encoding='utf-8')
    out = tmp_path / 'out'
    body = run_command_adapter(path, out, bundle_dir=bundle, rev4_dir=supplement)
    _assert_report_body(package, body, out)
    assert body['results'] == []
    assert {row['check'] for row in body['checks']} == {'disconnect_recovery_gate'}
    assert body['outcome'] == 'partial'
    json.dumps(body, allow_nan=False)


@pytest.mark.parametrize('bad', [True, float('nan'), float('inf')], ids=['boolean', 'nan', 'infinity'])
@pytest.mark.parametrize('aggregate,metric', [
    ('aggregate_engine_decode_tok_s', 'engine_decode_tok_s'),
    ('aggregate_e2e_output_tok_s', 'e2e_output_tok_s'),
])
def test_invalid_aggregate_is_not_replaced_with_sample_mean(tmp_path, bad, aggregate, metric):
    package, path = _write_package(tmp_path)
    bundle, supplement = _make_synthetic_bundle(tmp_path)
    _rewrite_json(bundle / 'preflight/final-baseline-selection.json',
                  lambda doc: doc['performance'].__setitem__(aggregate, bad))
    out = tmp_path / 'out'
    body = run_command_adapter(path, out, bundle_dir=bundle, rev4_dir=supplement)
    _assert_report_body(package, body, out)
    assert all(row['metric'] != metric for row in body['results'])
    assert body['outcome'] == 'partial'
    json.dumps(body, allow_nan=False)


@pytest.mark.parametrize('value', [1, True, 'unknown', [1, 2]])
def test_malformed_storage_record_is_unavailable_instead_of_crashing(tmp_path, value):
    package, path = _write_package(tmp_path)
    bundle, supplement = _make_synthetic_bundle(tmp_path)
    _rewrite_json(supplement / 'rev4-summary.json',
                  lambda doc: doc['M.storage_read_split'].__setitem__('value', value))
    out = tmp_path / 'out'
    body = run_command_adapter(path, out, bundle_dir=bundle, rev4_dir=supplement)
    _assert_report_body(package, body, out)
    assert not {'storage_read_prefill_gb', 'storage_read_decode_gb'} & {row['metric'] for row in body['results']}
    assert body['outcome'] == 'partial'


def test_requested_sections_summarize_real_partial_outcome_and_missing_arm(tmp_path):
    task = _two_arm_task()
    task['deliverables']['sections'] = ['results', 'limitations']
    package, path = _write_package(tmp_path, task)
    bundle, supplement = _make_synthetic_bundle(tmp_path)
    out = tmp_path / 'out'
    body = run_command_adapter(path, out, arm_bundles={'baseline': bundle}, arm_rev4_dirs={'baseline': supplement})
    _assert_report_body(package, body, out)
    assert set(body['sections']) == {'results', 'limitations'}
    for section in body['sections'].values():
        assert 'partial' in section.lower() and 'baseline' in section
        assert str(len(body['results'])) in section
        assert str(len(body['checks'])) in section
        assert 'candidate' in section
        assert 'not_run' in section.lower() or 'not run' in section.lower()
        assert body['not_run'][0]['test_id'] in section
        assert 'Provided by ifbench' not in section


def test_live_config_path_packs_run_output_and_returns_measured_values_offline(tmp_path, monkeypatch):
    from benchmarks.ifbench import run as runner
    package, path = _write_package(tmp_path, _quality_and_speed_task())
    config = tmp_path / 'offline-fixture.toml'
    config.write_text('# Synthetic test fixture; no engine or network is launched.\n', encoding='utf-8')
    invoked = []

    def synthetic_run(config_path, set_name, out_root):
        invoked.append((config_path, set_name))
        _standard_measured_run(Path(out_root))

    monkeypatch.setattr(runner, 'run', synthetic_run)
    out = tmp_path / 'out'
    body = run_command_adapter(path, out, config_path=config, set_name='compact')
    _assert_report_body(package, body, out)
    assert invoked == [(str(config), 'compact')]
    assert verify(out / 'ifbench-bundle')['ok']
    assert not (out / 'ifbench-bundle/preflight/final-baseline-selection.json').exists()
    values = {row['metric']: row['value'] for row in body['results']}
    assert values['engine_decode_tok_s'] == pytest.approx(3.1)
    assert values['e2e_output_tok_s'] == pytest.approx(1.2)
    assert values['gsm8k_exact_match'] == 1.0
    assert body['outcome'] == 'completed'


def test_standard_bundle_keeps_good_run_without_leaking_failed_run_coverage(tmp_path):
    package, path = _write_package(tmp_path)
    good = _standard_measured_run(tmp_path, 'good')
    failed = _standard_measured_run(tmp_path, 'failed')
    _rewrite_json(failed / 'report.json', lambda doc: doc.update(status='failed'))
    (failed / 'telemetry.jsonl').write_text(json.dumps({
        'id': 'M.gpu_working_set', 'status': 'ok', 'value': 999.0, 'source': 'failed run measurement',
    }) + '\n', encoding='utf-8')
    bundle = _standard_bundle(tmp_path, [failed, good])
    assert json.loads((bundle / 'handoff.json').read_text(encoding='utf-8'))['status'] == 'incomplete'
    out = tmp_path / 'out'
    body = run_command_adapter(path, out, bundle_dir=bundle)
    _assert_report_body(package, body, out)
    values = {row['metric']: row['value'] for row in body['results']}
    assert values['engine_decode_tok_s'] == pytest.approx(3.1)
    assert values['gsm8k_exact_match'] == 1.0
    assert 'gpu_working_set_gib' not in values
    assert body['outcome'] == 'partial'


def test_standard_bundle_repeated_benchmark_is_ambiguous_not_last_wins(tmp_path):
    task = _quality_and_speed_task()
    task['tests'] = task['tests'][1:2]
    package, path = _write_package(tmp_path, task)
    run = _standard_measured_run(tmp_path)
    duplicate = {'benchmark': 'gsm8k_sample', 'outcome': 'ok',
                 'scores': {'gsm8k sample_len': 3, 'gsm8k exact_match,strict-match': 0.0}}
    _rewrite_json(run / 'report.json', lambda doc: doc['benchmarks'].append(duplicate))
    bundle = _standard_bundle(tmp_path, [run])
    out = tmp_path / 'out'
    body = run_command_adapter(path, out, bundle_dir=bundle)
    _assert_report_body(package, body, out)
    assert body['results'] == [] and body['checks'] == []
    assert body['outcome'] == 'partial' and body['not_run']


def test_standard_bundle_multiple_performance_runs_are_not_implicitly_selected(tmp_path):
    task = _quality_and_speed_task()
    task['tests'] = task['tests'][:1]
    package, path = _write_package(tmp_path, task)
    bundle = _standard_bundle(tmp_path, [_standard_measured_run(tmp_path, 'first'),
                                         _standard_measured_run(tmp_path, 'second')])
    out = tmp_path / 'out'
    body = run_command_adapter(path, out, bundle_dir=bundle)
    _assert_report_body(package, body, out)
    assert body['results'] == []
    assert body['outcome'] == 'partial' and body['not_run']


def test_standard_bundle_does_not_rename_another_benchmark_to_contract_request(tmp_path):
    task = _quality_and_speed_task()
    task['tests'] = task['tests'][1:2]
    package, path = _write_package(tmp_path, task)
    run = _standard_measured_run(tmp_path)
    _rewrite_json(run / 'report.json', lambda doc: doc['benchmarks'][1].update(benchmark='gsm8k_smoke'))
    bundle = _standard_bundle(tmp_path, [run])
    out = tmp_path / 'out'
    body = run_command_adapter(path, out, bundle_dir=bundle)
    _assert_report_body(package, body, out)
    assert body['results'] == [] and body['checks'] == []
    assert body['outcome'] == 'partial'


@pytest.mark.parametrize('bad', [True, float('nan'), float('inf')], ids=['boolean', 'nan', 'infinity'])
def test_standard_bundle_rejects_nonfinite_numeric_evidence(tmp_path, bad):
    task = _quality_and_speed_task()
    package, path = _write_package(tmp_path, task)
    run = _standard_measured_run(tmp_path)
    report_path = run / 'report.json'
    report = json.loads(report_path.read_text(encoding='utf-8'))
    for benchmark in report['benchmarks'][1:]:
        benchmark['scores'] = {key: bad for key in benchmark['scores']}
    report_path.write_text(json.dumps(report), encoding='utf-8')
    request_path = run / 'requests.jsonl'
    rows = [json.loads(line) for line in request_path.read_text(encoding='utf-8').splitlines()]
    for row in rows:
        row['timings']['predicted_ms'] = bad
        row['ttft_s'] = bad
    request_path.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
    bundle = _standard_bundle(tmp_path, [run])
    out = tmp_path / 'out'
    body = run_command_adapter(path, out, bundle_dir=bundle)
    _assert_report_body(package, body, out)
    rejected = {'engine_decode_tok_s', 'client_ttft_ms', 'gsm8k_exact_match', 'ruler_match', 'determinism_score'}
    assert not rejected & {row['metric'] for row in body['results']}
    assert body['checks'] == [] and body['outcome'] == 'partial'
    json.dumps(body, allow_nan=False)


@pytest.mark.parametrize('case', ['missing_task', 'unrelated_only', 'extra_unrelated'])
def test_standard_ruler_requires_both_exact_tasks_and_ignores_unrelated_scores(tmp_path, case):
    task = _quality_and_speed_task()
    task['tests'] = task['tests'][2:3]
    package, path = _write_package(tmp_path, task)
    run = _standard_measured_run(tmp_path)
    report_path = run / 'report.json'
    report = json.loads(report_path.read_text(encoding='utf-8'))
    ruler = report['benchmarks'][2]['scores']
    if case == 'missing_task':
        ruler.pop('ruler_qa_hotpot selected_sample_match')
    elif case == 'unrelated_only':
        report['benchmarks'][2]['scores'] = {'another_task selected_sample_match': 1.0}
    else:
        ruler['another_task selected_sample_match'] = 0.0
    report_path.write_text(json.dumps(report), encoding='utf-8')
    bundle = _standard_bundle(tmp_path, [run])
    out = tmp_path / 'out'
    body = run_command_adapter(path, out, bundle_dir=bundle)
    _assert_report_body(package, body, out)
    if case == 'extra_unrelated':
        assert body['outcome'] == 'completed'
        assert [row['value'] for row in body['results']] == [1.0]
        assert [row['verdict'] for row in body['checks']] == ['pass']
    else:
        assert body['outcome'] == 'partial'
        assert body['results'] == [] and body['checks'] == []
        assert body['not_run'][0]['test_id'] == 'quality_ruler'


_FAST_GPU_GUARD = {
    'idle_seconds': 0.0, 'poll_interval': 0.01, 'wait_timeout': 0.1,
    'run_timeout': 3.0, 'stop_timeout': 0.1,
}


def _gpu_evidence(root: Path) -> tuple[list[dict], list[dict], str]:
    states = [json.loads(path.read_text(encoding='utf-8')) for path in root.rglob('gpu-state.json')]
    samples = [json.loads(line) for path in root.rglob('gpu-watch.jsonl')
               for line in path.read_text(encoding='utf-8').splitlines()]
    output = '\n'.join(path.read_text(encoding='utf-8') for path in root.rglob('command.log'))
    assert states and samples, 'every attempt must preserve its state and GPU-query observations'
    return states, samples, output


@pytest.mark.skipif(sys.platform != 'linux', reason='GPU guard ownership is checked with Linux /proc')
def test_gpu_guard_runs_idle_command_without_external_controller(tmp_path, monkeypatch):
    from benchmarks.ifbench import gpu_calibration, telemetry
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(telemetry, 'gpu_processes', lambda: [])
    attempt = gpu_calibration.guarded_attempt(
        tmp_path / 'calibration', 'idle', sys.executable,
        ['-c', 'from pathlib import Path; print("guarded-success", flush=True); Path("result.txt").write_text("measured")'],
        **_FAST_GPU_GUARD,
    )
    assert attempt.is_relative_to(tmp_path / 'calibration')
    assert (attempt / 'result.txt').read_text(encoding='utf-8') == 'measured'
    states, _, output = _gpu_evidence(tmp_path / 'calibration')
    assert 'guarded-success' in output
    assert any(state.get('returncode') == 0 for state in states)
    assert not (tmp_path / 'tools/run_muse_v03.py').exists()


@pytest.mark.skipif(sys.platform != 'linux', reason='GPU guard ownership is checked with Linux /proc')
@pytest.mark.parametrize('query', ['busy', 'unavailable'])
def test_gpu_guard_does_not_launch_when_idle_cannot_be_confirmed(tmp_path, monkeypatch, query):
    from benchmarks.ifbench import gpu_calibration, telemetry
    marker = tmp_path / 'must-not-run.txt'
    processes = [{'pid': os.getpid(), 'name': 'unrelated-worker', 'used_memory': '10'}] if query == 'busy' else None
    monkeypatch.setattr(telemetry, 'gpu_processes', lambda: processes)
    command = f'from pathlib import Path; Path({str(marker)!r}).write_text("started")'
    with pytest.raises((RuntimeError, TimeoutError)):
        gpu_calibration.guarded_attempt(tmp_path / 'calibration', query, sys.executable, ['-c', command],
                                        **_FAST_GPU_GUARD)
    assert not marker.exists()
    _gpu_evidence(tmp_path / 'calibration')


def _process_running(pid: int) -> bool:
    try:
        # A terminated orphan can remain a zombie until the container's init reaps it.
        return Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[0] != 'Z'
    except FileNotFoundError:
        return False


@pytest.mark.skipif(sys.platform != 'linux', reason='GPU guard ownership is checked with Linux /proc')
@pytest.mark.parametrize('interruption', ['contention', 'unavailable'])
def test_gpu_guard_stops_only_owned_group_when_gpu_state_changes(tmp_path, monkeypatch, interruption):
    import signal
    import time
    from benchmarks.ifbench import gpu_calibration, telemetry
    marker = tmp_path / 'owned-processes.json'
    external = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)'],
                                start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    command = (
        'import json,os,subprocess,sys,time; from pathlib import Path; '
        'child=subprocess.Popen([sys.executable,"-c","import time; time.sleep(300)"]); '
        f'Path({str(marker)!r}).write_text(json.dumps([os.getpid(), child.pid])); '
        'print("owned-command-started",flush=True); time.sleep(300)'
    )
    owned = []

    def query_gpu():
        if not marker.exists():
            return []
        try:
            current = json.loads(marker.read_text(encoding='utf-8'))
        except json.JSONDecodeError:
            return []
        if interruption == 'unavailable':
            return None
        return [{'pid': pid, 'name': 'test-process', 'used_memory': '10'} for pid in [*current, external.pid]]

    monkeypatch.setattr(telemetry, 'gpu_processes', query_gpu)
    try:
        with pytest.raises(RuntimeError):
            gpu_calibration.guarded_attempt(tmp_path / 'calibration', interruption, sys.executable,
                                            ['-c', command], **_FAST_GPU_GUARD)
        assert marker.exists(), 'the guarded command must start before this interruption'
        owned = json.loads(marker.read_text(encoding='utf-8'))
        deadline = time.monotonic() + 2
        while any(_process_running(pid) for pid in owned) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not any(_process_running(pid) for pid in owned), 'owned parent and child must both stop'
        assert external.poll() is None, 'a competing process is observed, never terminated by the guard'
        _, _, output = _gpu_evidence(tmp_path / 'calibration')
        assert 'owned-command-started' in output
    finally:
        if marker.exists():
            owned = json.loads(marker.read_text(encoding='utf-8'))
        for pid in owned:
            if _process_running(pid):
                try:
                    if os.getpgid(pid) == owned[0]:
                        os.killpg(owned[0], signal.SIGKILL)
                    else:
                        os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        external.terminate()
        external.wait(timeout=5)


@pytest.mark.skipif(sys.platform != 'linux', reason='GPU guard ownership is checked with Linux /proc')
def test_gpu_guard_preserves_nonzero_exit_and_command_output(tmp_path, monkeypatch):
    from benchmarks.ifbench import gpu_calibration, telemetry
    monkeypatch.setattr(telemetry, 'gpu_processes', lambda: [])
    with pytest.raises(subprocess.CalledProcessError) as failure:
        gpu_calibration.guarded_attempt(
            tmp_path / 'calibration', 'failed-tool', sys.executable,
            ['-c', 'import sys; print("tool-diagnostic",flush=True); sys.exit(7)'], **_FAST_GPU_GUARD,
        )
    assert failure.value.returncode == 7
    states, _, output = _gpu_evidence(tmp_path / 'calibration')
    assert 'tool-diagnostic' in output
    assert any(state.get('returncode') == 7 for state in states)


def _fake_infer_check_modules(monkeypatch, *, exit_code=None, fail=False):
    import asyncio
    from types import ModuleType, SimpleNamespace
    observed = {}
    monkeypatch.delenv('IFBENCH_INFER_CHECK_SEED', raising=False)

    class Backend:
        def __init__(self, *args, **kwargs):
            observed['init'] = (args, kwargs)
            self._client = SimpleNamespace(timeout=None)

        async def _post_chat(self, payload):
            observed.setdefault('payloads', []).append(payload)
            return {'answer': 'fixture'}

    class Timeout:
        def __init__(self, seconds):
            self.seconds = seconds

    def cli_main():
        observed['argv'] = list(sys.argv)
        backend = Backend('fixture-model', fixture_option=True)
        observed['timeout'] = backend._client.timeout.seconds
        payload = {'messages': [{'role': 'user', 'content': 'fixture'}], 'reasoning_effort': 'minimal'}
        observed['original_payload'] = copy.deepcopy(payload)
        assert asyncio.run(backend._post_chat(payload)) == {'answer': 'fixture'}
        observed['caller_payload'] = payload
        asyncio.run(backend._post_chat({'reasoning_effort': 'high'}))
        asyncio.run(backend._post_chat({'reasoning_effort': 'low', 'seed': 42}))
        if fail:
            raise RuntimeError('fixture CLI failed')
        return exit_code

    modules = {name: ModuleType(name) for name in (
        'httpx', 'infer_check', 'infer_check.backends', 'infer_check.backends.openai_compat', 'infer_check.cli',
    )}
    modules['httpx'].Timeout = Timeout
    modules['infer_check'].__path__ = []
    modules['infer_check.backends'].__path__ = []
    modules['infer_check.backends.openai_compat'].OpenAICompatBackend = Backend
    modules['infer_check.cli'].main = cli_main
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)
    return Backend, observed


@pytest.mark.parametrize('source,expected', [('default', 600), ('environment', 75), ('argument', 90)])
def test_infer_check_launcher_applies_timeout_and_compatibility_only_during_call(monkeypatch, source, expected):
    from benchmarks.ifbench import infer_check_launcher
    monkeypatch.delenv('IFBENCH_INFER_CHECK_TIMEOUT', raising=False)
    monkeypatch.delenv('IFBENCH_INFER_CHECK_REASONING_EFFORT', raising=False)
    backend, observed = _fake_infer_check_modules(monkeypatch)
    original_init, original_post = backend.__init__, backend._post_chat
    original_argv = sys.argv
    if source == 'environment':
        monkeypatch.setenv('IFBENCH_INFER_CHECK_TIMEOUT', str(expected))
    kwargs = {'timeout_s': expected} if source == 'argument' else {}
    assert infer_check_launcher.main(['determinism', '--model', 'fixture'], **kwargs) == 0
    assert observed['timeout'] == expected
    assert observed['argv'] == [original_argv[0], 'determinism', '--model', 'fixture']
    assert observed['payloads'][0]['reasoning_effort'] == 'minimal'
    assert observed['payloads'][1]['reasoning_effort'] == 'high'
    assert observed['payloads'][0]['seed'] == 1234
    assert observed['payloads'][2]['seed'] == 42
    assert observed['caller_payload'] == observed['original_payload']
    assert backend.__init__ is original_init and backend._post_chat is original_post
    assert sys.argv is original_argv

    # Muse compatibility rewrite is opt-in via --reasoning-effort-mode minimal-to-low.
    _, observed_muse = _fake_infer_check_modules(monkeypatch)
    assert infer_check_launcher.main(
        ['--reasoning-effort-mode', 'minimal-to-low', 'determinism', '--model', 'fixture'], **kwargs
    ) == 0
    assert observed_muse['argv'] == [original_argv[0], 'determinism', '--model', 'fixture']
    assert observed_muse['payloads'][0]['reasoning_effort'] == 'low'
    assert observed_muse['payloads'][1]['reasoning_effort'] == 'high'


@pytest.mark.parametrize('fail', [False, True])
def test_infer_check_launcher_propagates_cli_result_and_restores_patches_on_failure(monkeypatch, fail):
    from benchmarks.ifbench import infer_check_launcher
    backend, _ = _fake_infer_check_modules(monkeypatch, exit_code=7, fail=fail)
    original_init, original_post, original_argv = backend.__init__, backend._post_chat, sys.argv
    if fail:
        with pytest.raises(RuntimeError, match='fixture CLI failed'):
            infer_check_launcher.main(['determinism'], timeout_s=600)
    else:
        assert infer_check_launcher.main(['determinism'], timeout_s=600) == 7
    assert backend.__init__ is original_init and backend._post_chat is original_post
    assert sys.argv is original_argv


@pytest.mark.parametrize('value', [True, 0, -1, float('nan'), float('inf')],
                         ids=['boolean', 'zero', 'negative', 'nan', 'infinity'])
def test_infer_check_launcher_rejects_invalid_timeout_before_running(monkeypatch, value):
    from benchmarks.ifbench import infer_check_launcher
    _, observed = _fake_infer_check_modules(monkeypatch)
    with pytest.raises(ValueError):
        infer_check_launcher.main([], timeout_s=value)
    assert observed == {}


@pytest.mark.parametrize('portable', [True, False])
def test_configuration_env_bindings_and_relative_paths_work_from_unrelated_cwd(tmp_path, monkeypatch, portable):
    from benchmarks.ifbench.run import load
    config_dir = tmp_path / 'configuration'
    config_dir.mkdir()
    config = config_dir / 'fixture.toml'
    config.write_text(
        f'portable_paths = {str(portable).lower()}\n'
        'tokenizer = "${IFBENCH_TOKENIZER}"\n'
        '[checkpoint]\npath = "${IFBENCH_MODEL}"\n'
        '[probe]\nfiller_text = "{data_dir}/filler.txt"\n'
        '[token_probs]\nprompts_file = "{data_dir}/token_prob_prompts.txt"\n'
        '[profile]\nkernel_categories = "{data_dir}/kernel_categories.json"\n'
        '[benchmarks.fixture]\ncommand = "{python} {package_dir}/infer_check_launcher.py --base-url {base_url}"\n',
        encoding='utf-8',
    )
    monkeypatch.setenv('IFBENCH_TOKENIZER', 'tokenizer')
    monkeypatch.setenv('IFBENCH_MODEL', 'weights/model.gguf')
    elsewhere = tmp_path / 'unrelated'
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    cfg = load(config)
    assert cfg['checkpoint']['path'] == (str((config_dir / 'weights/model.gguf').resolve()) if portable else 'weights/model.gguf')
    assert cfg['tokenizer'] == (str((config_dir / 'tokenizer').resolve()) if portable else 'tokenizer')
    assert Path(cfg['probe']['filler_text']).is_file()
    assert Path(cfg['token_probs']['prompts_file']).is_file()
    assert Path(cfg['profile']['kernel_categories']).is_file()
    assert '{python}' in cfg['benchmarks']['fixture']['command'] and '{base_url}' in cfg['benchmarks']['fixture']['command']
    monkeypatch.setenv('IFBENCH_MODEL', 'weights/replacement.gguf')
    assert load(config)['checkpoint']['path'].endswith('replacement.gguf')
    monkeypatch.delenv('IFBENCH_MODEL')
    with pytest.raises(ValueError, match='IFBENCH_MODEL'):
        load(config)


def test_probe_reuse_uses_saved_configuration_bindings_after_environment_changes(tmp_path, monkeypatch):
    from benchmarks.ifbench.run import matching_probe
    cfg = {'probe': {'depth_words': [0], 'read_timeout_s': 600}}
    manifest = {'engine': 'engine', 'checkpoint': 'model', 'generation': {'seed': 1}, 'environment': 'fixture'}
    run = tmp_path / 'saved-probe'
    run.mkdir()
    (run / 'config.toml').write_text('[probe]\nfiller_text="${IFBENCH_NO_LONGER_SET}"\ndepth_words=[99]\n', encoding='utf-8')
    (run / 'config-resolved.json').write_text(json.dumps(cfg), encoding='utf-8')
    (run / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
    report = {'status': 'probe only', 'probe': [{'depth_words': 0}]}
    (run / 'report.json').write_text(json.dumps(report), encoding='utf-8')
    monkeypatch.delenv('IFBENCH_NO_LONGER_SET', raising=False)
    assert matching_probe(cfg, manifest, tmp_path) == report


def _template_environment(tmp_path, monkeypatch):
    model = tmp_path / 'model.gguf'
    model.write_bytes(b'GGUF offline configuration fixture')
    tokenizer = tmp_path / 'tokenizer'
    tokenizer.mkdir()
    monkeypatch.setenv('IFBENCH_SERVER', sys.executable)
    monkeypatch.setenv('IFBENCH_MODEL', str(model))
    monkeypatch.setenv('IFBENCH_TOKENIZER', str(tokenizer))


@pytest.mark.parametrize('filename,sets', [
    ('muse-nvfp4-compact.toml', {'smoke', 'compact', 'profile', 'probe'}),
    ('mimo-mxfp4-compact.toml', {'smoke', 'compact', 'profile', 'probe'}),
    ('generic-openai-compact.toml', {'smoke', 'compact', 'profile', 'probe'}),
    ('reference-full.toml', {'smoke', 'baseline', 'baseline_short', 'profile', 'probe'}),
])
def test_shipped_templates_are_portable_parseable_and_define_all_run_sets(tmp_path, monkeypatch, filename, sets):
    import tomllib
    from benchmarks.ifbench.run import load
    path = REPO / 'benchmarks/ifbench/configs' / filename
    text = path.read_text(encoding='utf-8')
    raw = tomllib.loads(text)
    assert '/home/' not in text and 'run_muse_v03.py' not in text
    assert sets <= set(raw['sets'])
    command = raw['server']['command']
    assert command[command.index('-np') + 1] == '1'
    _template_environment(tmp_path, monkeypatch)
    monkeypatch.chdir(tmp_path)
    cfg = load(path)
    assert cfg['checkpoint']['path'] == str(tmp_path / 'model.gguf')
    assert '${' not in json.dumps(cfg)
    for setting in cfg['sets'].values():
        assert set(setting.get('benchmarks', [])) <= set(cfg['benchmarks']) | {'token_probs'}
    for section, key in (('probe', 'filler_text'), ('token_probs', 'prompts_file'), ('profile', 'kernel_categories')):
        assert Path(cfg[section][key]).is_file(), (section, key)


def test_bundle_preserves_templates_launcher_and_offline_configuration_resolution(tmp_path, monkeypatch):
    from benchmarks.ifbench.bundle import pack
    _template_environment(tmp_path, monkeypatch)
    bundle = tmp_path / 'bundle'
    assert pack([_offline_make_run(tmp_path, 'formal')], bundle)['ok']
    package = bundle / 'source/ifbench'
    for name in ('muse-nvfp4-compact.toml', 'reference-full.toml'):
        assert (package / 'configs' / name).is_file()
    for name in ('infer_check_launcher.py', 'compact_workloads.py'):
        assert (package / name).is_file()
    script = '''
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from ifbench.run import load
cfg = load(Path(sys.argv[1]) / 'ifbench/configs/muse-nvfp4-compact.toml')
assert Path(cfg['probe']['filler_text']).is_file()
assert Path(cfg['token_probs']['prompts_file']).is_file()
assert Path(cfg['profile']['kernel_categories']).is_file()
import ifbench.infer_check_launcher, ifbench.compact_workloads
assert 'httpx' not in sys.modules and 'infer_check' not in sys.modules
'''
    proc = subprocess.run([sys.executable, '-B', '-S', '-c', script, str(bundle / 'source')], cwd=tmp_path,
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    verification = verify(bundle)
    assert verification['ok'], verification['errors']


@pytest.mark.skipif(sys.platform != 'linux', reason='GPU guard ownership is checked with Linux /proc')
def test_gpu_guard_requires_an_uninterrupted_idle_window(tmp_path, monkeypatch):
    import time
    from benchmarks.ifbench import gpu_calibration, telemetry
    observations = []
    marker = tmp_path / 'started.txt'

    def query_gpu():
        observations.append(time.monotonic())
        return [{'pid': os.getpid(), 'name': 'briefly-busy', 'used_memory': '1'}] if len(observations) == 2 else []

    monkeypatch.setattr(telemetry, 'gpu_processes', query_gpu)
    options = dict(_FAST_GPU_GUARD, idle_seconds=0.03, wait_timeout=1)
    command = f'import time; from pathlib import Path; Path({str(marker)!r}).write_text(str(time.monotonic()))'
    gpu_calibration.guarded_attempt(tmp_path / 'calibration', 'idle-window', sys.executable,
                                    ['-c', command], **options)
    assert float(marker.read_text()) - observations[1] >= 0.03


@pytest.mark.skipif(sys.platform != 'linux', reason='GPU guard ownership is checked with Linux /proc')
def test_gpu_guard_timeout_stops_command_and_records_failure(tmp_path, monkeypatch):
    from benchmarks.ifbench import gpu_calibration, telemetry
    monkeypatch.setattr(telemetry, 'gpu_processes', lambda: [])
    with pytest.raises(TimeoutError):
        gpu_calibration.guarded_attempt(tmp_path / 'calibration', 'timeout', sys.executable,
                                        ['-c', 'import time; print("started",flush=True); time.sleep(300)'],
                                        **dict(_FAST_GPU_GUARD, run_timeout=0.1))
    states, _, _ = _gpu_evidence(tmp_path / 'calibration')
    assert all(state.get('status') != 'completed' for state in states)
    assert all(state.get('returncode') is not None for state in states)


def test_gpu_calibration_records_failure_and_does_not_run_next_tool(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from benchmarks.ifbench import gpu_calibration
    calls, records = [], []

    def refused(run_dir, name, executable, options, **guard_options):
        calls.append(name)
        raise RuntimeError('GPU state could not be confirmed')

    monkeypatch.setattr(gpu_calibration, 'guarded_attempt', refused)
    recorder = SimpleNamespace(add=lambda *args, **kwargs: records.append((args, kwargs)))
    with pytest.raises(RuntimeError, match='could not be confirmed'):
        gpu_calibration.calibrate_gpu(tmp_path, recorder, sys.executable, sys.executable, **_FAST_GPU_GUARD)
    assert calls == ['babelstream']
    assert len(records) == 1 and records[0][0][1] is None
    assert records[0][1]['status'] == 'unavailable'


@pytest.fixture
def compact_http_engine():
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    state = {'mode': 'valid', 'seen': []}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            state['seen'].append((self.path, body))
            if self.path == '/tokenize':
                data = json.dumps({'tokens': list(range(600))}).encode()
                media = 'application/json'
            elif body.get('stream'):
                count = 31 if state['mode'] == 'wrong_counts' else 32
                event = {'choices': [{'text': 'fixture output', 'finish_reason': 'length'}],
                         'usage': {'prompt_tokens': 512, 'completion_tokens': count},
                         'timings': {'prompt_n': 512, 'predicted_n': count, 'predicted_ms': 1000}}
                data = ('data: ' + json.dumps(event) + '\n\ndata: [DONE]\n\n').encode()
                media = 'text/event-stream'
            else:
                data = json.dumps({
                    'choices': [{'text': 'Answer: ' + body['prompt'].split()[-1],
                                 'finish_reason': 'length' if state['mode'] == 'truncated' else 'stop'}],
                    'usage': {'prompt_tokens': 128 if state['mode'] == 'wrong_context' else 2048},
                }).encode()
                media = 'application/json'
            self.send_response(200)
            self.send_header('Content-Type', media)
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f'http://127.0.0.1:{server.server_port}', state
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)


def _compact_command(tmp_path, url, workload):
    command = [sys.executable, '-S', str(REPO / 'benchmarks/ifbench/compact_workloads.py'), workload,
               '--base-url', url, '--model', 'offline-fixture', '--timeout', '2']
    if workload == 'performance':
        command += ['--filler', str(REPO / 'benchmarks/ifbench/data/filler.txt')]
    else:
        inputs = tmp_path / 'ruler-inputs.jsonl'
        inputs.write_text(''.join(json.dumps(row) + '\n' for row in [
            {'task': 'niah_single_2', 'prompt': 'find alpha', 'references': ['alpha']},
            {'task': 'ruler_qa_hotpot', 'prompt': 'find beta', 'references': ['beta']},
        ]), encoding='utf-8')
        command += ['--inputs', str(inputs)]
    return command


@pytest.mark.parametrize('workload', ['performance', 'ruler'])
def test_compact_workload_cli_uses_contract_request_shape_with_local_http_fixture(tmp_path, compact_http_engine, workload):
    from benchmarks.ifbench.benchmarks import scores
    url, state = compact_http_engine
    process = subprocess.run(_compact_command(tmp_path, url, workload), cwd=tmp_path, capture_output=True, text=True, timeout=10)
    assert process.returncode == 0, process.stderr
    requests = [body for route, body in state['seen'] if route == '/v1/completions']
    assert len(requests) == (3 if workload == 'performance' else 2)
    assert all(body['temperature'] == 0 and body['cache_prompt'] is False for body in requests)
    if workload == 'performance':
        assert all(body['prompt'] == list(range(512)) and body['max_tokens'] == 32 and body['stream'] is True for body in requests)
        report = json.loads((tmp_path / 'performance.json').read_text(encoding='utf-8'))
        assert len(report['requests']) == 3 and all(row['stream_completed'] for row in report['requests'])
    else:
        assert all(body['max_tokens'] == 128 and body['stop'] == ['\nQuestion:'] for body in requests)
        measured = scores('ruler_sample', str(tmp_path))
        assert measured['niah_single_2 selected_sample_match'] == 1.0
        assert measured['ruler_qa_hotpot selected_sample_match'] == 1.0
        assert len((tmp_path / 'ruler-raw.jsonl').read_text(encoding='utf-8').splitlines()) == 2


@pytest.mark.parametrize('mode,workload', [('wrong_counts', 'performance'), ('truncated', 'ruler'), ('wrong_context', 'ruler')])
def test_compact_workload_rejects_mismatched_measurement_and_keeps_raw_evidence(tmp_path, compact_http_engine, mode, workload):
    url, state = compact_http_engine
    state['mode'] = mode
    process = subprocess.run(_compact_command(tmp_path, url, workload), cwd=tmp_path, capture_output=True, text=True, timeout=10)
    assert process.returncode != 0
    assert (tmp_path / ('performance.json' if workload == 'performance' else 'ruler-raw.jsonl')).is_file()
    assert not (tmp_path / 'results_compact_ruler.json').exists()


@pytest.mark.parametrize('text,expected', [
    ('', []),
    ('123, python, 42\n', [{'pid': 123, 'name': 'python', 'used_memory': '42'}]),
    ('malformed line\n', None),
    ('0, python, 42\n', None),
    ('-1, python, 42\n', None),
    ('123, , 42\n', None),
    ('123, python, \n', None),
    ('123, python, 42, extra\n', None),
    ('123, python, 42\nmalformed line\n', None),
])
def test_gpu_process_query_distinguishes_idle_from_malformed_output(monkeypatch, text, expected):
    from types import SimpleNamespace
    from benchmarks.ifbench import telemetry
    monkeypatch.setattr(telemetry.subprocess, 'run',
                        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout=text))
    assert telemetry.gpu_processes() == expected


def test_infer_check_launcher_seed_override_preserves_explicit_payload_seed(monkeypatch):
    from benchmarks.ifbench import infer_check_launcher
    _, observed = _fake_infer_check_modules(monkeypatch)
    monkeypatch.setenv('IFBENCH_INFER_CHECK_SEED', '9876')
    assert infer_check_launcher.main([], timeout_s=600) == 0
    assert observed['payloads'][0]['seed'] == 9876
    assert observed['payloads'][1]['seed'] == 9876
    assert observed['payloads'][2]['seed'] == 42
    assert 'seed' not in observed['caller_payload']


@pytest.mark.parametrize('value', ['nan', '1.5', 'true'])
def test_infer_check_launcher_rejects_invalid_seed_before_running(monkeypatch, value):
    from benchmarks.ifbench import infer_check_launcher
    _, observed = _fake_infer_check_modules(monkeypatch)
    monkeypatch.setenv('IFBENCH_INFER_CHECK_SEED', value)
    with pytest.raises(ValueError, match='SEED'):
        infer_check_launcher.main([], timeout_s=600)
    assert observed == {}


def test_compact_template_matches_contract_and_pins_frozen_ruler_inputs(tmp_path, monkeypatch):
    import shlex
    from benchmarks.ifbench.run import _input_assets, load
    _template_environment(tmp_path, monkeypatch)
    cfg = load(REPO / 'benchmarks/ifbench/configs/muse-nvfp4-compact.toml')
    contract = json.loads(CONTRACT_PATH.read_text(encoding='utf-8'))
    requests = {row['id']: row['params'] for row in contract['workload']['requests']}
    assert set(requests) <= set(cfg['sets']['compact']['benchmarks'])
    assert cfg['sets']['compact']['benchmarks'].index('pp512_tg32_warmup') < cfg['sets']['compact']['benchmarks'].index('pp512_tg32')
    assert 'pp512_tg32' not in cfg['sets']['smoke']['benchmarks']
    bindings = {'python': sys.executable, 'base_url': cfg['server']['base_url'],
                'model': cfg['server']['model'], 'tokenizer': cfg['tokenizer'], 'out': str(tmp_path)}
    commands = {name: shlex.split(spec['command'].format(**bindings)) for name, spec in cfg['benchmarks'].items()}

    def option(name, flag):
        command = commands[name]
        return command[command.index(flag) + 1]

    assert int(option('pp512_tg32', '--repeats')) == requests['pp512_tg32']['repeats']
    assert int(option('gsm8k_sample', '--limit')) == requests['gsm8k_sample']['questions']
    assert 'max_gen_toks=' + str(requests['gsm8k_sample']['max_tokens']) in option('gsm8k_sample', '--gen_kwargs')
    for flag, parameter in (('--runs', 'repeats'), ('--num-prompts', 'prompts'), ('--max-tokens', 'max_tokens')):
        assert int(option('infer_check_sample', flag)) == requests['infer_check_sample'][parameter]
    assert float(option('infer_check_sample', '--temperature')) == requests['infer_check_sample']['temperature']
    determinism = cfg['assets']['determinism_prompts']
    assert Path(option('infer_check_sample', '--prompts')).resolve() == Path(determinism['path']).resolve()
    prompts = [json.loads(line) for line in Path(determinism['path']).read_text(encoding='utf-8').splitlines()]
    assert len(prompts) == requests['infer_check_sample']['prompts']
    assert prompts[0]['max_tokens'] == requests['infer_check_sample']['max_tokens']
    assert _input_assets(cfg)['determinism_prompts']['sha256'] == determinism['sha256']
    for setting, parameter in (('n_prompts', 'prompts'), ('n_tokens', 'positions'), ('top_k', 'top_k')):
        assert cfg['token_probs'][setting] == requests['token_probs'][parameter]
    assert all(cfg['benchmarks'][name]['prompt_cache'] == 'off'
               for name in ('pp512_tg32', 'gsm8k_sample', 'ruler_sample', 'infer_check_sample'))
    server = cfg['server']['command']
    for flag in ('-c', '-b', '-ub'):
        assert server[server.index(flag) + 1] == contract['workload']['argv'][contract['workload']['argv'].index(flag) + 1]
    assert '--cpu-moe' in server
    asset = cfg['assets']['ruler_inputs']
    rows = [json.loads(line) for line in Path(asset['path']).read_text(encoding='utf-8').splitlines()]
    assert {row['task'] for row in rows} == set(requests['ruler_sample']['tasks'])
    assert len(rows) == 2
    assert option('ruler_sample', '--inputs') == asset['path']
    assert _input_assets(cfg)['ruler_inputs']['sha256'] == asset['sha256']
    tampered = tmp_path / 'changed-ruler.jsonl'
    data = Path(asset['path']).read_bytes()
    tampered.write_bytes(bytes([data[0] ^ 1]) + data[1:])
    cfg['assets']['ruler_inputs']['path'] = str(tampered)
    with pytest.raises(ValueError, match='sha256'):
        _input_assets(cfg)


@pytest.mark.skipif(sys.platform != 'linux', reason='GPU guard ownership is checked with Linux /proc')
def test_gpu_guard_sigterm_cleans_owned_group_and_preserves_external_process(tmp_path):
    import signal
    import time
    marker = tmp_path / 'signal-owned.json'
    calibration = tmp_path / 'calibration'
    command = (
        'import json,os,subprocess,sys,time; from pathlib import Path; '
        'child=subprocess.Popen([sys.executable,"-c","import time; time.sleep(300)"]); '
        f'Path({str(marker)!r}).write_text(json.dumps([os.getpid(),child.pid])); '
        'time.sleep(300)'
    )
    script = (
        'import sys; from pathlib import Path; '
        'from benchmarks.ifbench import gpu_calibration,telemetry; '
        'telemetry.gpu_processes=lambda: []; '
        f'gpu_calibration.guarded_attempt(Path({str(calibration)!r}),"signal",sys.executable,'
        f'["-c",{command!r}],idle_seconds=0,poll_interval=.01,wait_timeout=1,run_timeout=30,stop_timeout=.1)'
    )
    environment = {**os.environ, 'PYTHONPATH': str(REPO), 'PYTHONDONTWRITEBYTECODE': '1'}
    guard = subprocess.Popen([sys.executable, '-S', '-c', script], cwd=tmp_path, env=environment,
                             start_new_session=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    external = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)'], start_new_session=True,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    owned = []
    try:
        deadline = time.monotonic() + 5
        while not owned and guard.poll() is None and time.monotonic() < deadline:
            if marker.exists():
                try:
                    owned = json.loads(marker.read_text(encoding='utf-8'))
                except json.JSONDecodeError:
                    pass
            time.sleep(.01)
        assert owned, 'guarded command did not start'
        guard.terminate()
        guard.communicate(timeout=5)
        assert guard.returncode != 0
        assert not any(_process_running(pid) for pid in owned)
        assert external.poll() is None
        states, _, _ = _gpu_evidence(calibration)
        assert all(state['status'] == 'failed' for state in states)
    finally:
        if guard.poll() is None:
            guard.kill()
            guard.communicate(timeout=5)
        for pid in owned:
            if _process_running(pid):
                try:
                    if os.getpgid(pid) == owned[0]:
                        os.killpg(owned[0], signal.SIGKILL)
                    else:
                        os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        external.terminate()
        external.wait(timeout=5)


def test_moved_bundle_rebinds_toolkit_paths_without_requiring_original_environment(tmp_path, monkeypatch):
    from benchmarks.ifbench.bundle import pack
    from benchmarks.ifbench.run import load
    _template_environment(tmp_path, monkeypatch)
    template = REPO / 'benchmarks/ifbench/configs/muse-nvfp4-compact.toml'
    saved = load(template)
    model, tokenizer, executable = saved['checkpoint']['path'], saved['tokenizer'], saved['server']['command'][0]
    saved['profile']['kernel_categories'] = '/retired/ifbench/data/kernel_categories.json'
    run = _offline_make_run(tmp_path, 'formal')
    (run / 'config.toml').write_text(template.read_text(encoding='utf-8'), encoding='utf-8')
    (run / 'config-resolved.json').write_text(json.dumps(saved), encoding='utf-8')
    bundle = tmp_path / 'bundle'
    pack([run], bundle)
    moved = tmp_path / 'relocated-bundle'
    bundle.rename(moved)
    environment = {key: value for key, value in os.environ.items()
                   if key not in {'IFBENCH_SERVER', 'IFBENCH_MODEL', 'IFBENCH_TOKENIZER'}}
    script = '''
import sys
from pathlib import Path
root = Path(sys.argv[1])
sys.path.insert(0, str(root / 'source'))
from ifbench.run import _run_config, _input_assets
cfg = _run_config(root / 'runs/formal')
assert cfg['checkpoint']['path'] == sys.argv[2]
assert cfg['tokenizer'] == sys.argv[3]
assert cfg['server']['command'][0] == sys.argv[4]
for section, key in [('probe','filler_text'), ('token_probs','prompts_file'), ('profile','kernel_categories')]:
    path = Path(cfg[section][key])
    assert path.is_file() and path.is_relative_to(root / 'source'), path
assert set(_input_assets(cfg)) == {'ruler_inputs', 'determinism_prompts'}
'''
    process = subprocess.run([sys.executable, '-B', '-S', '-c', script, str(moved), model, tokenizer, executable],
                             cwd=tmp_path, env=environment, capture_output=True, text=True)
    assert process.returncode == 0, process.stderr
    verification = verify(moved)
    assert verification['ok'], verification['errors']

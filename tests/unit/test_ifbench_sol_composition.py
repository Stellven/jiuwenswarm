"""CPU-only composition fixtures. No engine, CUDA workload or Discord is launched."""
import copy
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import zipfile
from contextlib import nullcontext

import pytest

from benchmarks.ifbench import lab_adapter, run as runner
from deploy.lab_agent import sol_execbench, sol_lab, spark_command_adapter
from test_ifbench_lab_integration import (_write_package, _quality_and_speed_task,
                                         _standard_measured_run, _offline_make_run, _standard_bundle)


def _sol():
    return sol_execbench.normalize_request({
        'definition': {'name': 'tiny_add', 'reference': 'def run(x): return x + 1',
                       'axes': {'N': {'type': 'var'}}, 'inputs': {'x': {'shape': ['N'], 'dtype': 'float32'}},
                       'outputs': {'out': {'shape': ['N'], 'dtype': 'float32'}}},
        'solution': {'name': 'submitted-add', 'definition': 'tiny_add',
                     'spec': {'languages': ['pytorch'], 'entry_point': 'main.py::run'},
                     'sources': [{'path': 'main.py', 'content': 'def run(x): return x + 1'}]},
        'workloads': [{'uuid': 'tiny-a', 'axes': {'N': 4}, 'inputs': {'x': {'type': 'random'}}},
                      {'uuid': 'tiny-b', 'axes': {'N': 8}, 'inputs': {'x': {'type': 'random'}}}],
    })


def _package(tmp_path):
    package, path = _write_package(tmp_path, _quality_and_speed_task())
    doc = package['contract']['document']
    doc.setdefault('extensions', {})['factory.ifbench'] = {'allowed_sets': ['compact', 'profile'],
                                                          'execution_mode': 'extracted_oci_native'}
    for request in doc['workload']['requests']:
        if request['id'] == 'pp512_tg32':
            request['id'] = 'llama_benchy_small'
    for test in package['lab_task']['tests']:
        test['requests'] = ['llama_benchy_small' if req == 'pp512_tg32' else req for req in test.get('requests', [])]
    bench_metrics = ['llama_benchy_prefill_tok_s', 'llama_benchy_decode_tok_s', 'llama_benchy_ttft_ms']
    package['lab_task']['tests'][0]['measure'] += bench_metrics
    for metric in bench_metrics:
        doc['measurement']['metrics'][metric] = {'unit': 'ms' if metric.endswith('_ms') else 'tokens/s'}
    doc['arms'] = [row for row in doc['arms'] if row['id'] == 'baseline']
    package['lab_task']['tests'].append({'id': 'capture', 'arms': ['baseline'], 'check': 'nsys_profile_gate'})
    sol_lab.add_contract_tests(doc, _sol())
    sol_lab.add_lab_tests(package['lab_task'], _sol())
    path.write_text(json.dumps(package), encoding='utf-8')
    return package, path


def _benchy_run(root):
    run = _standard_measured_run(root)
    path = run / 'report.json'
    doc = json.loads(path.read_text())
    doc['benchmarks'][0].update(benchmark='llama_benchy_small', command='llama-benchy --no-warmup --runs 3')
    path.write_text(json.dumps(doc))
    bench = run / 'bench/llama_benchy_small'
    bench.mkdir()
    row = {'prompt_size': 512, 'response_size': 32, 'context_size': 0, 'concurrency': 1, 'is_context_prefill_phase': False}
    for key, values in [('pp_throughput', [100., 110., 120.]), ('tg_throughput', [3., 4., 5.]), ('e2e_ttft', [10., 20., 30.])]:
        row[key] = {'mean': sum(values) / len(values), 'values': values}
    (bench / 'result.json').write_text(json.dumps({'version': '0.4.0', 'benchmarks': [row]}))
    return run


def _profile(root, valid=True):
    run = _offline_make_run(root, 'profile', 'profile', profiler=True)
    manifest = json.loads((run / 'manifest.json').read_text())
    manifest['profiler'] = {'tool': 'Nsight Systems'}
    (run / 'manifest.json').write_text(json.dumps(manifest))
    report = json.loads((run / 'report.json').read_text())
    report.update(profile=[{'label': label, 'ok': True, 't0': start, 't_first': start + 1,
                            't_last': start + 2, 't1': start + 3, 'tokens': 16}
                           for label, start in [('one', 1.0), ('two', 5.0)]])
    if not valid:
        report['status'] = 'incomplete: missing Nsight trace'
    (run / 'report.json').write_text(json.dumps(report))
    if valid:
        folder = run / 'nsys'
        folder.mkdir()
        (folder / 'profile.nsys-rep').write_bytes(b'CPU fixture; not a real GPU trace')
        with sqlite3.connect(folder / 'profile.sqlite') as db:
            db.execute('CREATE TABLE CUPTI_ACTIVITY_KIND_KERNEL (start INTEGER, end INTEGER)')
            db.execute('INSERT INTO CUPTI_ACTIVITY_KIND_KERNEL VALUES (1, 2)')
        (folder / 'profile_summary.json').write_text(json.dumps({'clock': 'TARGET_INFO_SESSION_START_TIME',
            'windows': {f'{label} {phase}': {'kernels': 1}
                        for label in ['one', 'two'] for phase in ['prefill', 'decode']}}))
    return run


@pytest.mark.parametrize('sol_status,profile_ok,expected', [
    ('completed', True, 'completed'), ('unavailable', True, 'partial'),
    ('failed', True, 'failed'), ('completed', False, 'failed')])
def test_live_combination_keeps_each_evaluator_status_and_bound_evidence(tmp_path, monkeypatch, sol_status, profile_ok, expected):
    package, path = _package(tmp_path)
    config = tmp_path / 'fixture.toml'
    config.write_text('[sets.compact]\nbenchmarks=[]\n[sets.profile]\nprofile=true\nbenchmarks=[]\n')
    extension = package['contract']['document']['extensions']['factory.ifbench']
    extension.update(config=str(config), config_sha256=hashlib.sha256(config.read_bytes()).hexdigest(), profile_set='profile')
    path.write_text(json.dumps(package))
    calls = []
    def run(_config, name, root):
        calls.append(name)
        return _profile(Path(root), profile_ok) if name == 'profile' else _benchy_run(Path(root))
    def sol(spec, directory):
        assert calls == ['compact', 'profile']
        calls.append('SOL')
        directory.mkdir()
        (directory / 'trace.jsonl').write_text('CPU test fixture\n')
        return {'status': sol_status, 'passed': sol_status == 'completed',
                'bundle_sha256': spec['bundle_sha256'], 'artifacts': ['trace.jsonl'],
                'results': [{'workload_uuid': row['uuid'], 'latency_ms': .01, 'status': 'PASSED'}
                            for row in spec['workloads']] if sol_status == 'completed' else []}
    monkeypatch.setattr(runner, 'run', run)
    monkeypatch.setattr(sol_execbench, 'run', sol)
    monkeypatch.setattr(lab_adapter.subprocess, 'check_output', lambda *a, **k: 'NVIDIA fixture GPU')
    if sys.platform == 'win32':
        from benchmarks.ifbench import engine
        monkeypatch.setattr(engine, 'execution_budget', lambda budget: nullcontext())
    output = tmp_path / 'out'
    report = lab_adapter.run_command_adapter(path, output, config_path=config)
    assert calls == ['compact', 'profile', 'SOL']
    assert report['outcome'] == expected
    values = {row['metric']: row['value'] for row in report['results']}
    assert values['llama_benchy_decode_tok_s'] == 4.
    assert values['llama_benchy_ttft_ms'] == 20.
    assert values['gsm8k_exact_match'] == 1. and values['ruler_match'] == 1. and values['determinism_score'] == 1.
    assert next(row for row in report['checks'] if row['check'] == 'nsys_profile_gate')['verdict'] == ('pass' if profile_ok else 'fail')
    sol_ids = {test['id'] for test in package['lab_task']['tests'] if sol_lab.is_sol_test(test)}
    if sol_status == 'completed':
        assert not any(row['test_id'] in sol_ids for row in report['not_run'])
    else:
        assert any(row['test_id'] in sol_ids for row in report['not_run'])
    plan = json.loads((output / 'files/evaluation-plan.json').read_text())
    assert plan['package_id'] == package['package_id'] and plan['contract_sha256'] == package['contract']['sha256']
    benchy = next(row for row in plan['benchmarks'] if row['tool'] == 'llama-benchy')
    assert benchy['sample_count'] == 3 and benchy['status'] == 'ok'
    prof = next(row for row in plan['benchmarks'] if row['tool'] == 'Nsight Systems')
    assert prof['diagnostic_only'] is True and prof['sample_count'] == 2
    with zipfile.ZipFile(output / 'files/ifbench-evidence.zip') as archive:
        assert 'baseline/runs/formal/bench/llama_benchy_small/result.json' in archive.namelist()
        if profile_ok:
            assert 'baseline/runs/profile/nsys/profile.nsys-rep' in archive.namelist()
    record = json.loads((output / 'files/measurement-record.json').read_text())
    assert any(row['timing_source'] == 'llama_benchy_official' for row in record['measurements'])
    assert not any(row['boundary'] == 'ifbench_unprofiled_tool_window' and row['original_metric'] == sol_lab.METRIC for row in record['measurements'])


@pytest.mark.parametrize('bad', ['mean', 'count', 'shape', 'version', 'missing'])
def test_real_benchy_json_required_for_benchy_metrics(tmp_path, bad):
    package, _ = _package(tmp_path)
    run = _benchy_run(tmp_path)
    file = run / 'bench/llama_benchy_small/result.json'
    doc = json.loads(file.read_text())
    if bad == 'missing':
        file.unlink()
    else:
        if bad == 'mean':
            doc['benchmarks'][0]['tg_throughput']['mean'] = 999
        elif bad == 'count':
            doc['benchmarks'][0]['tg_throughput']['values'].pop()
        elif bad == 'shape':
            doc['benchmarks'][0]['context_size'] = 4096
        else:
            doc['version'] = 'unknown'
        file.write_text(json.dumps(doc))
    bundle = _standard_bundle(tmp_path, [run])
    data = lab_adapter._extract_bundle_metrics(bundle, contract_doc=package['contract']['document'])
    assert 'llama_benchy_decode_tok_s' not in data['metrics']
    assert 'engine_decode_tok_s' in data['metrics']  # independently captured timing stays usable


def test_sol_test_binding_is_idempotent_and_single_arm(tmp_path):
    package, _ = _package(tmp_path)
    before = copy.deepcopy(package['lab_task'])
    sol_lab.add_lab_tests(package['lab_task'], _sol())
    assert package['lab_task'] == before
    assert all(test.get('measure') != [] for test in before['tests'])
    assert all(test['arms'] == ['baseline'] for test in before['tests'] if sol_lab.is_sol_test(test))
    package['lab_task']['arms']['candidate'] = {'subject': 'other'}
    with pytest.raises(ValueError, match='exactly one'):
        sol_lab.add_lab_tests(package['lab_task'], _sol())


def test_sealed_launch_environment_overrides_and_restores_and_checks_executable(tmp_path, monkeypatch):
    executable = tmp_path / 'fake-engine.exe'
    executable.write_bytes(b'CPU fixture executable identity only')
    executable.chmod(0o755)
    cfg = tmp_path / 'fixture.toml'
    cfg.write_text('[server]\ncommand=[' + json.dumps(str(executable)) + ']\n')
    package = {'lab_task': {'arms': {'candidate': {}}}, 'release': {'document': {
        'engine': {'executable': {'sha256': hashlib.sha256(executable.read_bytes()).hexdigest()}},
        'launch': {'arms': {'candidate': {'env': {'FACTORY_TEST_MODE': 'sealed'}}}}}}}
    monkeypatch.setenv('FACTORY_TEST_MODE', 'old')
    with lab_adapter._sealed_launch_environment(package, cfg) as digest:
        assert os.environ['FACTORY_TEST_MODE'] == 'sealed' and len(digest) == 64
    assert os.environ['FACTORY_TEST_MODE'] == 'old'
    executable.write_bytes(b'changed')
    with pytest.raises(ValueError, match='executable differs'):
        with lab_adapter._sealed_launch_environment(package, cfg):
            pytest.fail('changed executable must not run')
    assert os.environ['FACTORY_TEST_MODE'] == 'old'


def test_native_unknown_check_never_inherits_smoke_pass(tmp_path, monkeypatch):
    package = {'contract': {'document': {}}, 'lab_task': {'arms': {'candidate': {}}, 'tests': [
        {'id': 'quality', 'arms': ['candidate'], 'check': 'gsm8k_gate'},
        {'id': 'boot', 'arms': ['candidate'], 'check': 'smoke'}]}}
    path = tmp_path / 'package.json'
    path.write_text(json.dumps(package))
    output = tmp_path / 'out'
    monkeypatch.delenv('FACTORY_LAB_RELEASE', raising=False)
    monkeypatch.setattr(sys, 'argv', ['adapter', str(path), str(output)])
    monkeypatch.setattr(spark_command_adapter, 'gpu_telemetry', lambda: {})
    monkeypatch.setattr(spark_command_adapter, 'run_local_llama_server', lambda *a, **k: {'completions': [{'content': 'fixture'}]})
    assert spark_command_adapter.main() == 0
    report = json.loads((output / 'report.json').read_text())
    assert report['outcome'] == 'partial'
    assert {row['check']: row['verdict'] for row in report['checks']} == {'gsm8k_gate': 'not_run', 'smoke': 'pass'}
    assert report['not_run'][0]['test_id'] == 'quality'

@pytest.mark.parametrize('bad', ['missing_trace', 'empty_trace', 'not_sqlite', 'no_kernels', 'wrong_engine'])
def test_profile_gate_requires_trace_and_same_engine(tmp_path, bad):
    package, _ = _package(tmp_path)
    run = _benchy_run(tmp_path)
    prof = _profile(tmp_path)
    if bad == 'missing_trace':
        (prof / 'nsys/profile.nsys-rep').unlink()
    elif bad == 'empty_trace':
        (prof / 'nsys/profile.nsys-rep').write_bytes(b'')
    elif bad == 'not_sqlite':
        (prof / 'nsys/profile.sqlite').write_bytes(b'not a database')
    elif bad == 'no_kernels':
        with sqlite3.connect(prof / 'nsys/profile.sqlite') as db:
            db.execute('DELETE FROM CUPTI_ACTIVITY_KIND_KERNEL')
    else:
        manifest = json.loads((prof / 'manifest.json').read_text())
        manifest['engine']['executable_sha256'] = '0' * 64
        (prof / 'manifest.json').write_text(json.dumps(manifest))
    if bad == 'missing_trace':
        assert not lab_adapter._profile_complete(prof, json.loads((prof / 'report.json').read_text()))
        return  # bundle.verify additionally rejects missing required trace bytes.
    bundle = _standard_bundle(tmp_path, [run, prof])
    if bad == 'wrong_engine':
        with pytest.raises(ValueError, match='identity'):
            lab_adapter._validate_bundle_identity(package, 'baseline', bundle, {})
    else:
        observed = lab_adapter._extract_bundle_metrics(bundle, contract_doc=package['contract']['document'])
        assert observed['checks']['nsys_profile_gate']['verdict'] == 'fail'


@pytest.mark.parametrize('bad', [None, 'missing_sample', 'nan', 'tool_failure'])
def test_token_probability_capture_is_bound_to_actual_complete_samples(tmp_path, bad):
    package, _ = _package(tmp_path)
    package['contract']['document']['workload']['requests'].append({'id': 'token_probs', 'params': {'n_prompts': 2}})
    run = _benchy_run(tmp_path)
    path = run / 'report.json'
    doc = json.loads(path.read_text())
    doc['benchmarks'].append({'benchmark': 'token_probs', 'outcome': 'fail' if bad == 'tool_failure' else 'ok'})
    path.write_text(json.dumps(doc))
    rows = [{'i': 0, 'top_logprobs': [{'a': -.5}]}, {'i': 1, 'top_logprobs': [{'b': -.6}]}]
    if bad == 'missing_sample':
        rows.pop()
    elif bad == 'nan':
        rows[1]['top_logprobs'][0]['b'] = float('nan')
    (run / 'token_probs.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in rows))
    bundle = _standard_bundle(tmp_path, [run])
    observed = lab_adapter._extract_bundle_metrics(bundle, contract_doc=package['contract']['document'])
    assert observed['checks']['token_probs_capture_gate']['verdict'] == ('pass' if bad is None else 'fail')
    if bad is None:
        assert observed['metrics']['token_probs_recorded']['value'] == 2


@pytest.mark.parametrize('bad', [None, 'missing_count', 'wrong_count', 'wrong_length', 'out_of_range', 'bool_score', 'tampered_report'])
def test_native_lm_eval_ruler_length_scores_require_exact_selected_samples(tmp_path, bad):
    from benchmarks.ifbench.benchmarks import scores
    run = _standard_measured_run(tmp_path)
    folder = run / 'bench/ruler_sample'
    native = {'results': {
        'niah_single_2': {'4096,none': 1.0, '8192,none': -1},
        'ruler_qa_hotpot': {'4096,none': 0.0, '8192,none': -1},
    }, 'n-samples': {'niah_single_2': {'original': 500, 'effective': 1},
                    'ruler_qa_hotpot': {'original': 500, 'effective': 1}}}
    if bad == 'missing_count':
        native.pop('n-samples')
    elif bad == 'wrong_count':
        native['n-samples']['ruler_qa_hotpot']['effective'] = 2
    elif bad == 'wrong_length':
        native['results']['ruler_qa_hotpot']['4096,none'] = -1
    elif bad == 'out_of_range':
        native['results']['niah_single_2']['4096,none'] = 100
    elif bad == 'bool_score':
        native['results']['niah_single_2']['4096,none'] = True
    (folder / 'results_compact_ruler.json').write_text(json.dumps(native))
    report_path = run / 'report.json'
    report = json.loads(report_path.read_text())
    report['benchmarks'][2]['scores'] = scores('ruler_sample', str(folder))
    if bad == 'tampered_report':
        report['benchmarks'][2]['scores']['ruler_qa_hotpot 4096'] = 1.
    report_path.write_text(json.dumps(report))
    contract = {'contract_id': 'native-ruler', 'extensions': {'factory.ifbench': {'ruler': {
        'tasks': ['niah_single_2', 'ruler_qa_hotpot'], 'max_seq_len': 4096, 'match_frozen_prompts': False}}}}
    bundle = _standard_bundle(tmp_path, [run])
    result = lab_adapter._extract_bundle_metrics(bundle, contract_doc=contract)
    if bad is None:
        assert result['metrics']['ruler_match']['value'] == .5
        assert result['metrics']['ruler_match']['samples'] == [1., 0.]
    else:
        assert 'ruler_match' not in result['metrics']


def test_evidence_archive_accepts_epoch_source_mtime_without_changing_bytes(tmp_path):
    bundle = tmp_path / 'bundle'
    bundle.mkdir()
    source = bundle / 'source.py'
    source.write_bytes(b'CPU archive timestamp fixture\n')
    os.utime(source, (0, 0))
    target = tmp_path / 'evidence.zip'
    lab_adapter._evidence_zip({'candidate': bundle}, target)
    with zipfile.ZipFile(target) as archive:
        assert archive.read('candidate/source.py') == source.read_bytes()
        assert archive.getinfo('candidate/source.py').date_time == (1980, 1, 1, 0, 0, 0)

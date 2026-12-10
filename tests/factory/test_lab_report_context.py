"""Synthetic context fixtures; these tests do not establish hardware execution."""
import json

import pytest

from jiuwenswarm.factory.lab_report_context import build_context, markdown_context


def package():
    return {
        'contract': {'document': {
            'subject': {'engine': {'name': 'llama.cpp', 'revision': 'abc123'}},
            'target': {'profile': 'spark-gb10'},
            'extensions': {'factory.lab-loop': {'model_id': 'requested/model'}},
            'workload': {'tool': 'lab_command_adapter', 'requests': [
                {'id': 'short-12', 'params': {'n_predict': 12, 'prompt': 'SECRET PROMPT'}}]},
        }},
        'lab_task': {'tests': [{'id': 'latency', 'measure': ['ttft_ms'], 'requests': ['short-12']},
                               {'id': 'smoke', 'check': 'smoke'}]},
        'release': {'document': {'pack': {'members': [{'name': 'requested.gguf', 'sha256': 'a' * 64}]}}},
    }


def rendered(report=None, pkg=None, files=None):
    return markdown_context(build_context(report or {}, pkg, files))


def test_requested_and_runner_identities_remain_distinct_without_private_values():
    files = {'spark-telemetry.json': json.dumps({
        'model': 'actual.gguf', 'physical_device_id': 'spark-01',
        'execution': {'execution_mode': 'local_llama_server', 'env': {'API_KEY': 'SECRET ENV'}},
        'pre_gpu': {'status': 'ok', 'raw': 'NVIDIA GB10, 580.95, 0, 40, 5'},
        'summary': 'SECRET SUMMARY', 'failure_reasons': ['/private/SECRET REASON'],
    }).encode()}
    text = rendered({'results': [{'test_id': 'latency', 'request': 'short-12', 'metric': 'ttft_ms', 'value': 1.2}]}, package(), files)
    assert 'Model ID (requested): requested/model' in text
    assert 'Model file (requested): requested.gguf' in text
    assert 'Model file (runner-reported): actual.gguf' in text
    assert 'Engine (requested): llama.cpp' in text
    assert 'Hardware GPU (runner-reported): NVIDIA GB10' in text
    assert 'workload=short-12' in text and 'n_predict=12' in text
    assert 'measurements recorded (ttft_ms)' in text
    assert 'SECRET' not in text


def test_native_model_path_is_filename_and_oci_pack_directory_is_not_model_identity():
    native = rendered({}, package(), {'spark-telemetry.json': {
        'model': 'model-id', 'execution': {'execution_mode': 'spark_native_source_build',
        'model': '/private/weights/actual.gguf', 'resolved_model': 'loaded-id', 'executable_sha256': 'b' * 64}}})
    assert 'Model file (runner-reported): actual.gguf' in native
    assert 'Model ID (runner-reported): loaded-id' in native
    assert '/private/' not in native
    oci = rendered({}, package(), {'spark-telemetry.json': {'model': '/private/model-pack',
        'execution': {'execution_mode': 'docker_oci', 'pack_dir_mounted': '/private/model-pack',
                      'image_id': 'sha256:' + 'c' * 64}}})
    assert 'Engine image (runner-reported): sha256:' in oci
    assert 'Model (runner-reported): unknown (not recorded)' in oci
    assert 'model-pack' not in oci


@pytest.mark.parametrize('name', ['runtime.json', 'runtime-observation.json'])
def test_oci_runtime_observation_whitelist(name):
    text = rendered({}, package(), {name: {
        'tool': 'llama-server', 'model': {'name': 'observed.gguf', 'target': '/private/model'},
        'environment': {'gpu': 'NVIDIA GB10', 'driver': '580.95', 'architecture': 'aarch64', 'API_KEY': 'HIDDEN'},
        'launch': {'env': {'KEY': 'HIDDEN'}, 'argv': ['--prompt', 'HIDDEN']},
        'evidence_mode': 'synthetic',
    }})
    assert 'observed.gguf' in text and 'NVIDIA GB10' in text and 'synthetic' in text
    assert 'HIDDEN' not in text and '/private' not in text


def test_native_agent_report_carries_runtime_not_requested_image_as_observation():
    text = rendered({}, package(), {'spark-report.json': {
        'arms': [{'id': 'candidate', 'model': 'requested-native-model', 'engine_image': 'wrong-image'}],
        'runtime': {'engine_image': 'actual-image', 'engine_commit': 'actual-rev',
                    'gpu_name': 'NVIDIA GB10', 'driver_version': '580.95'},
    }})
    assert 'Model ID (requested (native arm)): requested-native-model' in text
    assert 'Engine image (runner-reported): actual-image' in text
    assert 'wrong-image' not in text


def test_ifbench_workload_names_work_for_any_contract_and_missing_evidence_is_not_execution():
    pkg = package()
    pkg['contract']['id'] = 'new-model-custom-contract'
    requests = [
        {'id': 'pp1024_tg64', 'params': {'prompt_tokens': 1024, 'n_predict': 64, 'repeats': 3}},
        {'id': 'gsm8k_sample', 'params': {'questions': 3}},
        {'id': 'ruler_sample', 'params': {'tasks': ['niah_single_2'], 'context': 2048}},
        {'id': 'infer_check_sample', 'params': {'runs': 2}},
        {'id': 'token_probs', 'params': {'top_k': 5}},
    ]
    pkg['contract']['document']['workload']['requests'] = requests
    pkg['lab_task']['tests'] = [{'id': 'suite', 'measure': ['rate'], 'requests': [r['id'] for r in requests]}]
    text = rendered({'results': [{'test_id': 'suite', 'request': 'pp1024_tg64', 'metric': 'rate', 'value': 12}],
                     'not_run': [{'test_id': 'suite', 'reason': 'SECRET missing /private/cache'}]}, pkg)
    assert 'inference performance:' in text and 'GSM8K:' in text and 'RULER:' in text
    assert 'infer-check:' in text and 'token probabilities:' in text
    assert 'questions=3' in text and 'context=2048' in text
    gsm = next(line for line in text.splitlines() if 'GSM8K:' in line)
    assert 'measurements recorded' not in gsm and 'not_run recorded' in gsm
    assert 'SECRET' not in text and '/private' not in text


@pytest.mark.parametrize('verdict', ['pass', 'fail', 'not_run', 'not_applicable'])
def test_aggregate_quality_check_shows_actual_result_for_each_requested_workload(verdict):
    pkg = package()
    workloads = ['gsm8k_sample', 'ruler_sample', 'infer_check_sample']
    pkg['contract']['document']['workload']['requests'] = [{'id': rid} for rid in workloads]
    pkg['lab_task']['tests'] = [{'id': 'quality-truncation', 'requests': workloads,
                                 'check': 'zero_truncation_gate'}]
    text = rendered({'checks': [{'test_id': 'quality-truncation', 'check': 'zero_truncation_gate',
                                 'verdict': verdict}]}, pkg)
    for family in ('GSM8K', 'RULER', 'infer-check'):
        line = next(line for line in text.splitlines() if family + ':' in line)
        assert f'covered by aggregate check zero_truncation_gate={verdict}' in line
        assert 'measurements recorded' not in line
    assert 'unknown; requested only' not in text
    assert 'per-workload coverage unknown' not in text


def test_aggregate_display_is_generic_and_missing_check_stays_unknown():
    pkg = package()
    pkg['lab_task']['tests'] = [{'id': 'multi', 'requests': ['one', 'two'], 'check': 'accuracy'}]
    text = rendered({'checks': [{'test_id': 'multi', 'check': 'accuracy', 'verdict': 'pass'}]}, pkg)
    assert text.count('covered by aggregate check accuracy=pass') == 2
    missing = rendered({}, pkg)
    assert missing.count('unknown; requested only') == 2
    assert 'covered by aggregate' not in missing


def test_request_scoped_check_does_not_cover_other_workloads():
    pkg = package()
    pkg['lab_task']['tests'] = [{'id': 'multi', 'requests': ['one', 'two'], 'check': 'accuracy'}]
    text = rendered({'checks': [{'test_id': 'multi', 'request': 'one', 'check': 'accuracy',
                                 'verdict': 'pass'}]}, pkg)
    one = next(line for line in text.splitlines() if 'workload=one;' in line)
    two = next(line for line in text.splitlines() if 'workload=two;' in line)
    assert 'check accuracy=pass' in one
    assert 'unknown; requested only' in two
    assert 'aggregate' not in text


def test_check_outside_sealed_test_does_not_claim_aggregate_coverage():
    pkg = package()
    pkg['lab_task']['tests'] = [{'id': 'multi', 'requests': ['one', 'two'], 'check': 'accuracy'}]
    text = rendered({'checks': [{'test_id': 'multi', 'check': 'different-check', 'verdict': 'pass'}]}, pkg)
    assert text.count('unknown; requested only') == 2
    assert 'covered by aggregate' not in text
    assert 'check different-check=pass; workload scope not recorded' in text


def sol_package():
    pkg = package()
    pkg['contract']['document']['extensions']['factory.sol-execbench'] = {
        'bundle_sha256': 'd' * 64, 'definition': {'name': 'rmsnorm', 'reference': 'SECRET SOURCE'},
        'solution': {'name': 'submitted-triton', 'sources': [{'content': 'SECRET SOURCE'}]},
        'workloads': [{'uuid': 'tiny-1', 'axes': {'B': 1, 'D': 1024}}, {'uuid': 'tiny-2', 'axes': {'B': 2, 'D': 1024}}],
    }
    pkg['lab_task']['tests'].append({'id': 'sol-execbench-0', 'measure': ['sol_kernel_latency_ms'], 'requests': ['sol-0']})
    return pkg


@pytest.mark.parametrize('status', ['completed', 'failed', 'unavailable'])
def test_sol_bound_definition_solution_shapes_and_status(status):
    text = rendered({}, sol_package(), {'sol-execbench.json': {
        'status': status, 'bundle_sha256': 'd' * 64,
        'results': [{'workload_uuid': 'tiny-2', 'status': 'PASSED'}] if status == 'completed' else [],
        'reason': 'SECRET /private/path',
    }})
    assert 'SOL-ExecBench standalone kernel' in text and 'definition=rmsnorm' in text
    assert 'solution=submitted-triton' in text and 'workloads=2' in text
    assert 'B=1, D=1024' in text and f'runner-reported status={status}' in text
    assert 'no official B200 score' in text and 'SECRET' not in text
    assert 'test=sol-execbench-0' not in text
    if status == 'completed':
        one = next(line for line in text.splitlines() if 'SOL workload tiny-1' in line)
        two = next(line for line in text.splitlines() if 'SOL workload tiny-2' in line)
        assert 'unknown' in one and 'PASSED' in two


def test_sol_unbound_results_do_not_claim_the_requested_workload_completed():
    text = rendered({}, sol_package(), {'sol-execbench.json': {'bundle_sha256': 'different', 'status': 'completed',
        'results': [{'workload_uuid': 'tiny-1', 'status': 'PASSED'}]}})
    assert 'status=unknown (result binding unavailable)' in text
    assert 'PASSED' not in text


def test_old_malformed_reports_fall_back_without_crashing_or_guessing_identity():
    text = rendered({'results': [{'test_id': 'historical', 'metric': 'rate', 'value': 12}]}, None,
                    {'spark-telemetry.json': b'not-json', 'runtime.json': '[]'})
    assert 'Model (runner-reported): unknown (not recorded)' in text
    assert 'Hardware (runner-reported): unknown (not recorded)' in text
    assert 'test=historical' in text and 'measurements recorded' in text
    assert 'Benchmark/test cases: unknown (not recorded)' in rendered()
    assert build_context(None, [], [])['subject']


def test_untrusted_identifiers_are_single_line_bounded_and_mentions_links_paths_are_neutralized():
    pkg = package()
    pkg['contract']['document']['subject']['engine']['name'] = '@everyone\n# **malicious** <@123> ' + 'x' * 400
    pkg['contract']['document']['extensions']['factory.lab-loop']['model_id'] = 'https://private/credential'
    pkg['contract']['document']['subject']['engine']['revision'] = '/secret/engine'
    context = build_context({}, pkg)
    for group in context.values():
        assert all('\n' not in row and '\r' not in row for row in group)
    text = markdown_context(context)
    assert '@everyone' not in text and '<@123>' not in text and '**malicious**' not in text
    assert 'https://' not in text and '/secret/' not in text
    assert '## Test target' in text and '## Benchmarks and test cases' in text
    assert len(next(row for row in context['subject'] if row.startswith('Engine (requested)'))) < 180


def test_real_identifiers_keep_spacing_and_underscores_and_gsm8k_counts():
    pkg = sol_package()
    pkg['contract']['document']['extensions']['factory.sol-execbench']['definition']['name'] = 'rmsnorm_h4096'
    pkg['contract']['document']['extensions']['factory.lab-loop']['model_id'] = 'Qwen2.5-1.5B-Instruct-Q8_0'
    pkg['lab_task']['tests'].append({'id': 'gsm8k-case', 'requests': ['gsm8k_small']})
    pkg['contract']['document']['workload']['requests'].append({'id': 'gsm8k_small', 'params': {'sample_count': 3, 'sample_len': 128}})
    text = rendered({}, pkg)
    assert 'rmsnorm_h4096' in text and 'Qwen2.5-1.5B-Instruct-Q8_0' in text
    assert 'sample_count=3' in text and 'sample_len=128' in text
    assert 'r m s n o r m' not in text


def test_arbitrary_search_identity_does_not_imply_arc_benchmark():
    text = rendered({'results': [{'test_id': 'search', 'metric': 'rate', 'value': 1}]})
    assert 'ARC:' not in text
    text = rendered({'checks': [{'test_id': 'arc_challenge', 'check': 'accuracy', 'verdict': 'pass'}]})
    assert 'ARC:' in text


@pytest.mark.parametrize('measurement, recorded', [
    ({'samples': [0, 1.25]}, True),
    ({'value': None, 'samples': [2.5], 'measurement_status': 'measured'}, True),
    ({'value': 0}, True),
    ({'value': None, 'samples': []}, False),
    ({'samples': [True]}, False),
    ({'samples': [1, False]}, False),
    ({'samples': [float('nan')]}, False),
    ({'samples': [float('inf')]}, False),
    ({'samples': ['1.25']}, False),
    ({'value': True}, False),
    ({'value': float('nan')}, False),
    ({'value': 1, 'samples': [1], 'measurement_status': 'unavailable'}, False),
])
def test_legacy_samples_only_and_unavailable_measurements(measurement, recorded):
    row = {'test_id': 'historical', 'metric': 'rate', **measurement}
    text = rendered({'results': [row]})
    assert ('measurements recorded (rate)' in text) is recorded
    assert ('unknown; requested only' in text) is not recorded


@pytest.mark.parametrize("raw_status,displayed", [("fail", "failed"), ("incomplete", "incomplete"), ("unexpected", "unknown")])
def test_ifbench_failure_status_survives_context_and_discord(raw_status, displayed):
    from jiuwenswarm.factory.lab_discord import build_embed
    pkg = package()
    pkg['package_id'] = 'pkg'
    pkg['contract']['sha256'] = 'abc'
    plan = {'schema': 'factory.lab-execution/1', 'package_id': 'pkg', 'contract_sha256': 'abc',
            'evidence_mode': 'live'}
    plan["benchmarks"] = [{"benchmark": "gsm8k_sample", "tool": "lm-eval", "status": raw_status,
        "sample_count": 1, "diagnostic_only": False, "evidence": "raw.json"}]
    context = build_context({}, pkg, {"evaluation-plan.json": plan})
    markdown = markdown_context(context)
    embed = build_embed({"state": "reported", "valid": True, "report": {}}, task_id="fixture", report_context=context)
    overview = next(field["value"] for field in embed["fields"] if field["name"] == "Benchmarks / Test cases")
    assert f"gsm8k_sample (lm-eval): {displayed}; samples=1" in overview
    assert f"runner-reported tool status={displayed}; samples=1" in markdown
    assert "tool status=ok" not in markdown
    if raw_status in ("fail", "incomplete"):
        assert "unknown" not in overview


def test_benchy_logical_and_rendered_prompt_sizes_are_distinct_in_report():
    pkg = package()
    pkg['package_id'] = 'pkg'
    pkg['contract']['sha256'] = 'abc'
    plan = {'schema': 'factory.lab-execution/1', 'package_id': 'pkg', 'contract_sha256': 'abc',
            'evidence_mode': 'live', 'benchmarks': [{
                'benchmark': 'llama_benchy', 'tool': 'llama-benchy', 'status': 'ok',
                'sample_count': 1, 'requested_parameters': {
                    'prompt_tokens': 512, 'rendered_prompt_tokens': 519, 'max_tokens': 32}}]}
    rendered = markdown_context(build_context({}, pkg, {'evaluation-plan.json': plan}))
    assert 'prompt_tokens=512' in rendered
    assert 'rendered_prompt_tokens=519' in rendered

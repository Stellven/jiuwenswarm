"""CPU fixtures for logical benchy input versus exact rendered engine input."""
import copy
import json

import pytest

from benchmarks.ifbench import lab_adapter
from test_ifbench_sol_composition import _benchy_run
from test_ifbench_lab_integration import _standard_bundle


METRICS = {'llama_benchy_prefill_tok_s', 'llama_benchy_decode_tok_s', 'llama_benchy_ttft_ms',
           'e2e_output_tok_s', 'client_ttft_ms'}


def _chat_bundle(tmp_path, bad=None, rendered_location='extension'):
    run = _benchy_run(tmp_path)
    raw_path = run / 'requests.jsonl'
    rows = [json.loads(line) for line in raw_path.read_text().splitlines()]
    group = [row for row in rows if 10 <= row['t_send_unix'] <= 90]
    row = group[0]
    row.update(endpoint='/v1/chat/completions', input_tokens=519)
    row['usage']['prompt_tokens'] = 519
    row['timings']['prompt_n'] = 519
    row['request']['messages'] = [{'role': 'user', 'content': 'CPU fixture, not a real prompt'}]
    rows = [item for item in rows if item not in group[1:]]
    if bad == 'usage':
        row['input_tokens'] = row['usage']['prompt_tokens'] = row['timings']['prompt_n'] = 520
    elif bad == 'output':
        row['output_tokens'] = row['timings']['predicted_n'] = row['usage']['completion_tokens'] = 31
        row['e2e_output_tok_s'] = 31 / row['elapsed_s']
        row['timings']['predicted_per_second'] = 30 / (row['timings']['predicted_ms'] / 1000)
    elif bad == 'count':
        extra = copy.deepcopy(group[1])
        rows.append(extra)
    raw_path.write_text(''.join(json.dumps(item) + '\n' for item in rows))
    result_path = run / 'bench/llama_benchy_small/result.json'
    result = json.loads(result_path.read_text())
    benchmark = result['benchmarks'][0]
    for key in ('pp_throughput', 'tg_throughput', 'e2e_ttft'):
        benchmark[key]['values'] = benchmark[key]['values'][:1]
        benchmark[key]['mean'] = benchmark[key]['values'][0]
    if bad == 'tool_prompt':
        benchmark['prompt_size'] = 511
    result_path.write_text(json.dumps(result))
    request = {'id': 'llama_benchy_small', 'params': {'prompt_tokens': 512, 'n_predict': 32, 'repeats': 1}}
    performance = {'request_id': request['id'], 'prompt_tokens': 512, 'output_tokens': 32, 'repeats': 1}
    if bad != 'missing_rendered':
        target = performance if rendered_location == 'extension' else request.setdefault(rendered_location, {})
        target['rendered_prompt_tokens'] = 519
    contract = {'contract_id': 'chat-benchy', 'workload': {'requests': [request]},
                'extensions': {'factory.ifbench': {'performance': performance}}}
    return _standard_bundle(tmp_path, [run]), contract


@pytest.mark.parametrize('bad', [None, 'usage', 'tool_prompt', 'output', 'count', 'missing_rendered'])
def test_benchy_and_engine_prompt_boundaries_are_independently_exact(tmp_path, bad):
    bundle, contract = _chat_bundle(tmp_path, bad)
    extracted = lab_adapter._extract_bundle_metrics(bundle, contract_doc=contract)
    if bad is None:
        assert METRICS <= extracted['metrics'].keys()
        policy = lab_adapter._contract_policy(contract)['performance']
        assert policy['tool_prompt_tokens'] == 512 and policy['prompt_tokens'] == 519
        assert policy['prompt_token_tolerance'] == 0
    elif bad == 'tool_prompt':
        assert not {metric for metric in METRICS if metric.startswith('llama_benchy_')} & extracted['metrics'].keys()
        assert {'e2e_output_tok_s', 'client_ttft_ms'} <= extracted['metrics'].keys()
    else:
        assert not METRICS & extracted['metrics'].keys()


@pytest.mark.parametrize('location', ['params', 'expect'])
def test_rendered_prompt_boundary_can_be_pinned_in_workload(tmp_path, location):
    bundle, contract = _chat_bundle(tmp_path, rendered_location=location)
    assert METRICS <= lab_adapter._extract_bundle_metrics(bundle, contract_doc=contract)['metrics'].keys()


def test_execution_plan_preserves_logical_and_rendered_counts(tmp_path):
    bundle, contract = _chat_bundle(tmp_path, rendered_location='params')
    package = {'package_id': 'fixture', 'contract': {'sha256': 'fixture', 'document': contract}}
    plan = lab_adapter._execution_plan({'candidate': bundle}, package, live=False)
    performance = next(row for row in plan['benchmarks'] if row['benchmark'] == 'llama_benchy_small')
    assert performance['requested_parameters']['prompt_tokens'] == 512
    assert performance['requested_parameters']['rendered_prompt_tokens'] == 519


def test_explicit_rendered_count_never_uses_logical_prompt_tolerance(tmp_path):
    bundle, contract = _chat_bundle(tmp_path, bad='usage')
    contract['extensions']['factory.ifbench']['performance']['prompt_token_tolerance'] = 8
    assert not METRICS & lab_adapter._extract_bundle_metrics(bundle, contract_doc=contract)['metrics'].keys()

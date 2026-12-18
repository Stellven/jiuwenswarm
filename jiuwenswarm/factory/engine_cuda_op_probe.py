"""Run and corroborate the Lab's separate single-token CUDA operator probe."""

import hashlib
import json
import math
import mmap
from pathlib import Path
import re
import subprocess
import sys

from .capability_capsules.cuda_op_timer.run import PREFIX, parse
from .release import digest_of

SCHEMA = 'ai4r-cuda-op-timer-v1'
WORKLOAD_ID = re.compile(r'[a-z0-9][a-z0-9_-]{0,63}')
OP = re.compile(r'[A-Z][A-Z0-9_]*(?:\+[A-Z][A-Z0-9_]*){0,63}')
TOKEN_BUDGET = 10
TOP_K = 6
RANK_LIMIT = 2450
TIMEOUT = 150
TRACE_LIMIT = 512 * 1024
PROFILE_ENV = {'LLAMA_CUDA_OP_PROFILE': '1', 'GGML_CUDA_DISABLE_GRAPHS': '1'}


def validate_enrollment(probe):
    if (not isinstance(probe, dict) or set(probe) != {'schema', 'workload_id'}
            or probe['schema'] != SCHEMA or not isinstance(probe['workload_id'], str)
            or not WORKLOAD_ID.fullmatch(probe['workload_id'])):
        raise ValueError('CUDA operator probe requires a valid timer schema and pinned workload ID')


def eligible(binary, libraries):
    """Preflight the pinned runtime for the hook. Only emitted records prove execution."""
    app = binary.parent
    files = {binary, *((app / name).resolve(strict=True) for name in libraries)}
    for path in sorted(files):
        with path.open('rb') as stream:
            if path.stat().st_size:
                with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
                    if data.find(b'LLAMA_CUDA_OP_PROFILE\0') >= 0:
                        return True
    return False


def binding(config, build, recipe):
    probe = config['cuda_op_probe']
    return dict(
        schema=SCHEMA, workload_id=probe['workload_id'], executable_sha256=build['executable_sha256'],
        recipe_sha256=digest_of(recipe), cuda_graphs=False, phase='single_token_decode',
        **{key: config[key] for key in ('gpu_uuid', 'model_sha256', 'workloads_sha256')},
    )


def _trace_sha256(trace):
    return hashlib.sha256(trace.encode('utf-8')).hexdigest()


def summarize(trace, generated_tokens, branch=None):
    """Rank real operator events per observed single-token decode step."""
    if (not isinstance(trace, str) or not trace or len(trace.encode('utf-8')) > TRACE_LIMIT
            or not all(line.startswith(PREFIX) for line in trace.splitlines())
            or type(generated_tokens) is not int or not 2 <= generated_tokens <= TOKEN_BUDGET):
        raise ValueError('Invalid CUDA operator trace or generated-token count')
    parsed = parse(trace, TOP_K, full=True)
    expected, observed = generated_tokens - 1, parsed['decode_steps']
    if observed > expected:
        raise ValueError('CUDA timer windows exceed the request decode steps')
    operations = parsed['operations']
    observed_branch = None
    seen = set()
    for row in operations:
        op, shape, calls = row['op'], row['shape'], row['calls']
        if (not isinstance(op, str) or len(op) > 512 or not OP.fullmatch(op)
                or any(type(dim) is not int or not 1 <= dim < 2**40 for dim in shape)
                or type(calls) is not int or not 1 <= calls < 2**32
                or type(row['gpu_us']) not in (int, float) or row['gpu_us'] > 1e12):
            raise ValueError('Invalid CUDA operator identity, shape or timing')
        key = op, tuple(shape)
        if key in seen:
            raise ValueError('Duplicate CUDA operator aggregate')
        seen.add(key)
        if branch:
            hits = row.get('hits')
            if (row.get('site') != branch['cc_sha256'] or type(hits) is not int
                    or not 0 <= hits <= calls):
                raise ValueError('Unbound CUDA branch counter')
            if op == branch['op'] and shape == branch['shape']:
                observed_branch = dict(branch, hits=hits, calls=calls,
                                       gpu_us_per_token=round(row['gpu_us_per_token'], 3))
        elif 'site' in row or 'hits' in row:
            raise ValueError('Unexpected CUDA branch counter')
    observed_time = sum(row['gpu_us'] for row in operations)
    if not math.isfinite(observed_time) or observed_time <= 0:
        raise ValueError('No positive CUDA event time was captured')
    selected, top_ops = [], []
    for row in parsed['top_ops']:
        op = dict(op=row['op'], symbols=list(dict.fromkeys(row['op'].lower().split('+'))),
                  shape=row['shape'], calls=row['calls'], gpu_us_per_token=round(row['gpu_us_per_token'], 3))
        if len(json.dumps([*top_ops, op], separators=(',', ':'))) > RANK_LIMIT:
            break
        selected.append(row)
        top_ops.append(op)
    return dict(
        status='measured' if observed == expected else 'partial',
        trace_sha256=_trace_sha256(trace),
        coverage=dict(generated_tokens=generated_tokens, expected_decode_steps=expected,
                      observed_decode_steps=observed, operation_rows=len(operations), ranked_rows=len(selected),
                      ranked_gpu_time_share=round(sum(row['gpu_us'] for row in selected) / observed_time, 4)),
        top_ops=top_ops,
        **({'branch': observed_branch} if observed_branch else {}),
        **({'reason': 'single_token_steps_only'} if observed < expected else {}),
    )


def _capture(command, env, endpoint, workload):
    from .engine_experiment_lab import _run

    captured = _run([*command, '--no-warmup'], {**env, **PROFILE_ENV}, endpoint, [workload], 1)
    trace = '\n'.join(line for line in captured.pop('log').splitlines() if line.startswith(PREFIX))
    if len(trace.encode('utf-8')) > TRACE_LIMIT:
        return dict(error='trace_size_limit')
    if 'error' in captured:
        return dict(error='diagnostic_execution_failed', trace=trace)
    sample = captured['samples'][workload['id']][0]
    return dict(trace=trace, tokens=sample['tokens'], prompt_tokens=sample['prompt_tokens'])


def collect(config, build, recipe, command, env, endpoint, workloads, ordinary_samples, *, mounts, devices,
            lab_python):
    """Caller holds the provisioned GPU lease. Keep diagnostic outputs out of measured samples."""
    enrolled = binding(config, build, recipe)
    name = enrolled['workload_id']
    workload = next((row for row in workloads if row['id'] == name), None)
    trace = ''
    if workload is None:
        return dict(enrolled, status='unavailable', reason='workload_missing'), trace
    args = {**workload, 'n_predict': min(workload['n_predict'], TOKEN_BUDGET)}
    expected = ordinary_samples[name][0]
    if args['n_predict'] < 2 or expected['prompt_tokens'] < 2:
        return dict(enrolled, status='unavailable', reason='insufficient_incremental_workload'), trace
    try:
        if not eligible(Path(command[0]), build['runtime_libraries']):
            return dict(enrolled, status='unavailable', reason='operator_hook_missing'), trace
        capture = lab_python('jiuwenswarm.factory.engine_cuda_op_probe',
                             [json.dumps([command, env, endpoint, args])],
                             readonly=mounts, devices=devices, timeout=TIMEOUT)
    except (subprocess.TimeoutExpired, TimeoutError):
        return dict(enrolled, status='failed', reason='capture_timeout'), trace
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return dict(enrolled, status='failed', reason='capture_failed'), trace
    trace = capture.get('trace', '')
    summary = dict(enrolled, trace_sha256=_trace_sha256(trace)) if trace else enrolled
    if capture.get('error'):
        return dict(summary, status='failed', reason=capture['error']), trace
    if not trace:
        return dict(enrolled, status='unavailable', reason='operator_hook_emitted_no_events'), trace
    if (capture['tokens'] != expected['tokens'][:args['n_predict']]
            or capture['prompt_tokens'] != expected['prompt_tokens']):
        return dict(summary, status='failed', reason='diagnostic_workload_mismatch'), trace
    try:
        return dict(enrolled, **summarize(trace, len(capture['tokens']), config.get('cuda_branch'))), trace
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return dict(summary, status='failed', reason='unverifiable_operator_capture'), trace


def verify(summary, trace, config, build, recipe):
    """Corroborate the report's compact rank with the retained timer records."""
    if not isinstance(summary, dict) or summary.get('schema') != SCHEMA:
        raise ValueError('Invalid CUDA operator probe report')
    enrolled = config.get('cuda_op_probe') or {'schema': SCHEMA, 'workload_id': summary.get('workload_id')}
    validate_enrollment(enrolled)
    bound = binding({**config, 'cuda_op_probe': enrolled}, build, recipe)
    if any(summary.get(key) != value for key, value in bound.items()):
        raise ValueError('CUDA operator profile differs from the enrolled workload, runtime or GPU')
    if (not isinstance(trace, str) or len(trace.encode('utf-8')) > TRACE_LIMIT
            or summary.get('trace_sha256') != (_trace_sha256(trace) if trace else None)):
        raise ValueError('CUDA operator trace differs from the reported digest')
    if summary.get('status') in ('measured', 'partial'):
        try:
            audited = summarize(trace, summary['coverage']['generated_tokens'], config.get('cuda_branch'))
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ValueError('Invalid CUDA rank attachment') from exc
        if summary != {**bound, **audited}:
            raise ValueError('CUDA operator rank differs from the verified attachment')
    else:
        unavailable = {'workload_missing', 'insufficient_incremental_workload', 'operator_hook_missing',
                       'operator_hook_emitted_no_events'}
        failures = {'capture_timeout', 'capture_failed', 'trace_size_limit', 'diagnostic_execution_failed',
                    'diagnostic_workload_mismatch', 'unverifiable_operator_capture'}
        reason = summary.get('reason')
        status = 'unavailable' if reason in unavailable else 'failed' if reason in failures else None
        expected = {**bound, 'status': status, 'reason': reason}
        if trace:
            expected['trace_sha256'] = _trace_sha256(trace)
        if status is None or summary != expected:
            raise ValueError('Invalid CUDA operator probe coverage status')
    return summary


if __name__ == '__main__':
    print(json.dumps(_capture(*json.loads(sys.argv[1])), allow_nan=False))

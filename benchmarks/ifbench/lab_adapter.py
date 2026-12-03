"""M2 Lab Agent command adapter for ifbench.

Bridges ``jiuwenswarm.factory.lab_agent`` (``--adapter command``) to ``ifbench``:

    jiuwenswarm-factory lab-agent serve --adapter command \\
        --command "python -m benchmarks.ifbench.lab_adapter {package} {output} {payloads}"

Reads a ``factory.lab-package/1`` JSON document, runs ``ifbench`` (or ingests a
pre-collected verified ``ifbench`` bundle via ``--bundle`` / ``IFBENCH_BUNDLE``),
and writes ``{output}/report.json`` (body for ``factory.lab-report/1``; identity
fields are filled in by ``LabAgent.report``) plus attachments under
``{output}/files/``.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import statistics
from typing import Any

from . import __version__


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding='utf-8'))


def _finite_number(value: Any) -> bool:
    """JSON booleans, numeric strings and non-finite values are not measurements."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _performance_window(run_dir: Path, benchmark: dict[str, Any]) -> dict[str, Any]:
    """Recover one complete 512/32, three-repeat measurement from raw requests.

    A probe, an engine/client rate summary or a successful subset of a failed
    group cannot establish the contract's aggregate timing measurements.
    """
    start, end = benchmark.get('t_start'), benchmark.get('t_end')
    request_path = run_dir / 'requests.jsonl'
    if not (_finite_number(start) and _finite_number(end) and end > start and request_path.is_file()):
        return {}
    rows = [json.loads(line) for line in request_path.read_text(encoding='utf-8').splitlines() if line.strip()]
    # Missing timestamps prevent assigning a request to (or excluding it from) this group.
    if any(not isinstance(row, dict) or not _finite_number(row.get('t_send_unix')) for row in rows):
        return {}
    group = [row for row in rows if start <= row['t_send_unix'] <= end]
    if len(group) != 3:
        return {}
    for row in group:
        body, timings = row.get('request'), row.get('timings')
        if not isinstance(body, dict) or not isinstance(timings, dict):
            return {}
        if (row.get('ok') is not True or row.get('http_status') != 200 or row.get('error')
                or body.get('stream') is not True or body.get('cache_prompt') is not False
                or body.get('logprobs') is not None
                or not _finite_number(body.get('temperature')) or body['temperature'] != 0
                or not _finite_number(body.get('max_tokens')) or body['max_tokens'] != 32
                or not _finite_number(row.get('input_tokens')) or row['input_tokens'] != 512
                or not _finite_number(row.get('output_tokens')) or row['output_tokens'] != 32
                or not _finite_number(timings.get('prompt_n')) or timings['prompt_n'] != 512
                or not _finite_number(timings.get('predicted_n')) or timings['predicted_n'] != 32
                or not _finite_number(timings.get('predicted_ms')) or timings['predicted_ms'] <= 0
                or timings['predicted_ms'] / 1000 <= 0
                or not _finite_number(row.get('elapsed_s')) or row['elapsed_s'] <= 0
                or not _finite_number(row.get('ttft_s')) or not 0 <= row['ttft_s'] <= row['elapsed_s']
                or not _finite_number(row.get('t_send_monotonic'))
                or row['t_send_unix'] + row['elapsed_s'] > end
                or timings['predicted_ms'] / 1000 > row['elapsed_s']
                or (row.get('stream_completed') is not True and row.get('finish_reason') is None)):
            return {}
    group.sort(key=lambda row: row['t_send_monotonic'])
    # Contract concurrency is one. Do not aggregate overlapping or repeated rows.
    if any(left['t_send_monotonic'] + left['elapsed_s'] > right['t_send_monotonic']
           for left, right in zip(group, group[1:])):
        return {}
    duration = group[-1]['t_send_monotonic'] + group[-1]['elapsed_s'] - group[0]['t_send_monotonic']
    decode_seconds = sum(row['timings']['predicted_ms'] / 1000 for row in group)
    if not (_finite_number(duration) and duration > 0 and _finite_number(decode_seconds) and decode_seconds > 0):
        return {}
    has_prefill = all(
        _finite_number(row['timings'].get('prompt_ms'))
        and row['timings']['prompt_ms'] > 0
        and row['timings']['prompt_ms'] / 1000 > 0
        and row['timings']['prompt_ms'] / 1000 <= row['elapsed_s']
        for row in group
    )
    out: dict[str, Any] = {
        'aggregate_engine_decode_tok_s': sum(row['output_tokens'] - 1 for row in group) / decode_seconds,
        'aggregate_e2e_output_tok_s': sum(row['output_tokens'] for row in group) / duration,
        'requests': [{
            'engine_decode_tok_s': (row['output_tokens'] - 1) / (row['timings']['predicted_ms'] / 1000),
            'e2e_output_tok_s': row['output_tokens'] / row['elapsed_s'],
            'first_nonempty_event_s': row['ttft_s'],
            **({'engine_prefill_tok_s': row['timings']['prompt_n'] / (row['timings']['prompt_ms'] / 1000)} if has_prefill else {}),
        } for row in group],
    }
    if has_prefill:
        prefill_seconds = sum(row['timings']['prompt_ms'] / 1000 for row in group)
        if _finite_number(prefill_seconds) and prefill_seconds > 0:
            out['aggregate_engine_prefill_tok_s'] = sum(row['timings']['prompt_n'] for row in group) / prefill_seconds
    return out


def _quality_window(run_dir: Path, benchmark: dict[str, Any]) -> dict[str, Any]:
    """A tool name or score alone cannot establish the compact contract workload."""
    from .benchmarks import scores as tool_scores

    name = benchmark['benchmark']
    count, max_tokens = {'gsm8k_sample': (3, 1024), 'ruler_sample': (2, 128),
                         'infer_check_sample': (2, 512)}[name]
    start, end = benchmark.get('t_start'), benchmark.get('t_end')
    path = run_dir / 'requests.jsonl'
    if not (_finite_number(start) and _finite_number(end) and end > start and path.is_file()):
        return {}
    rows = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]
    if any(not isinstance(row, dict) or not _finite_number(row.get('t_send_unix')) for row in rows):
        return {}
    group = [row for row in rows if start <= row['t_send_unix'] <= end]
    if len(group) != count or len({row.get('request_id') for row in group}) != count:
        return {}
    for row in group:
        body = row.get('request')
        if (not isinstance(body, dict) or row.get('ok') is not True
                or row.get('http_status') != 200 or row.get('error')
                or row.get('finish_reason') != 'stop'
                or not _finite_number(row.get('elapsed_s')) or row['elapsed_s'] <= 0
                or not _finite_number(row.get('t_done_unix')) or row['t_done_unix'] > end
                or row['t_done_unix'] <= row['t_send_unix']
                or not _finite_number(row.get('input_tokens')) or row['input_tokens'] <= 0
                or not _finite_number(row.get('output_tokens')) or not 0 < row['output_tokens'] <= max_tokens
                or body.get('cache_prompt') is not False
                or not _finite_number(body.get('temperature')) or body['temperature'] != 0
                or not _finite_number(body.get('max_tokens')) or body['max_tokens'] != max_tokens):
            return {}
    scores = benchmark.get('scores')
    raw_scores = tool_scores(name, str(run_dir / 'bench' / name))
    if not isinstance(scores, dict) or not isinstance(raw_scores, dict):
        return {}

    def score(key):
        value = scores.get(key)
        return (_finite_number(value) and 0 <= value <= 1
                and _finite_number(raw_scores.get(key)) and raw_scores[key] == value)

    if name == 'gsm8k_sample':
        key = 'gsm8k exact_match,strict-match'
        prompts = [row['request'].get('prompt') for row in group]
        if (not score(key) or any(not isinstance(prompt, str) or not prompt for prompt in prompts)
                or len(set(prompts)) != 3):
            return {}
        # lm-eval versions differ: sample_len may be absent, but an explicit
        # contradictory count is never replaced by a count inferred from requests.
        for values in (scores, raw_scores):
            if 'gsm8k sample_len' in values and (not _finite_number(values['gsm8k sample_len'])
                                                or values['gsm8k sample_len'] != 3):
                return {}
        for result in (run_dir / 'bench' / name).rglob('results_*.json'):
            samples = (_read_json(result).get('n-samples') or {}).get('gsm8k')
            if samples is not None and (not isinstance(samples, dict)
                    or not _finite_number(samples.get('effective')) or samples['effective'] != 3):
                return {}
        return {**benchmark, 'scores': {key: scores[key], 'gsm8k sample_len': 3}}
    if name == 'ruler_sample':
        inputs = Path(__file__).with_name('data') / 'compact-ruler-inputs.jsonl'
        tasks = {row['prompt']: row['task'] for row in
                 (json.loads(line) for line in inputs.read_text(encoding='utf-8').splitlines() if line.strip())}
        observed = set()
        for row in group:
            body = row['request']
            task = tasks.get(body.get('prompt')) if isinstance(body.get('prompt'), str) else None
            if (task is None or task in observed or not 1800 <= row['input_tokens'] <= 2306
                    or body.get('stop') != ['\nQuestion:'] or not score(f'{task} selected_sample_match')
                    or not _finite_number(raw_scores.get(f'{task} actual_input_tokens'))
                    or raw_scores[f'{task} actual_input_tokens'] != row['input_tokens']
                    or raw_scores.get(f'{task} truncated') != 0):
                return {}
            observed.add(task)
        return {**benchmark, 'scores': {f'{task} selected_sample_match': scores[f'{task} selected_sample_match']
                                       for task in sorted(observed)}}
    key = 'determinism_score_mean'
    if (not score(key) or any(not _finite_number(values.get('prompts')) or values['prompts'] != 1
                             for values in (scores, raw_scores))
            or group[0]['request'] != group[1]['request']):
        return {}
    body = group[0]['request']
    if (not _finite_number(body.get('seed')) or body['seed'] != 1234
            or body.get('reasoning_effort') != 'low'
            or not (body.get('prompt') or body.get('messages'))
            or any(not isinstance(row.get('text'), str) or not row['text'] for row in group)
            or (scores[key] == 1 and group[0]['text'] != group[1]['text'])):
        return {}
    return benchmark


def _standard_selection(bundle_dir: Path, handoff: dict[str, Any]) -> tuple[dict[str, Any], set[str]]:
    """Read standard pack output without inventing a curated baseline selection."""
    benchmarks: dict[str, list[tuple[Path, dict[str, Any]]]] = {}
    performance_windows: list[tuple[Path, dict[str, Any]]] = []
    eligible_runs: set[str] = set()
    for run in handoff.get('runs') or []:
        if not isinstance(run, dict) or (run.get('status') != 'completed'
                or run.get('comparable') is not True or run.get('profiler_attached') is not False):
            continue
        run_id = run.get('run_id')
        if not isinstance(run_id, str) or not run_id or Path(run_id).name != run_id:
            raise ValueError('Unsafe run id in ifbench handoff')
        run_dir = (bundle_dir / 'runs' / run_id).resolve()
        if not run_dir.is_relative_to((bundle_dir / 'runs').resolve()):
            raise ValueError('Run directory escapes ifbench bundle')
        report = _read_json(run_dir / 'report.json')
        manifest = _read_json(run_dir / 'manifest.json')
        if (report.get('status') != 'completed' or report.get('comparable') is not True
                or manifest.get('profiler') or report.get('profile') is not None
                or report.get('benchmarks') != run.get('benchmarks')):
            continue
        eligible_runs.add(run_id)
        for benchmark in report.get('benchmarks') or []:
            if not isinstance(benchmark, dict) or benchmark.get('outcome') != 'ok':
                continue
            name = benchmark.get('benchmark')
            if name in {'gsm8k_sample', 'ruler_sample', 'infer_check_sample'}:
                benchmarks.setdefault(name, []).append((run_dir, benchmark))
            elif isinstance(name, str) and (name == 'pp512_tg32' or name.startswith('llama_benchy')):
                performance_windows.append((run_dir, benchmark))
    # Repeated sources cannot be assigned an unambiguous compact workload by name alone.
    selected_benchmarks = {}
    for name, rows in benchmarks.items():
        if len(rows) != 1:
            continue
        benchmark = _quality_window(*rows[0])
        if benchmark:
            selected_benchmarks[name] = benchmark
    selection = {'benchmarks': selected_benchmarks}
    if len(performance_windows) == 1:
        selection['performance'] = _performance_window(*performance_windows[0])
    return selection, eligible_runs


def _extract_bundle_metrics(bundle_dir: Path, rev4_dir: Path | None = None) -> dict[str, Any]:
    """Extract canonical metrics and check verdicts from a verified ifbench bundle."""
    bundle_dir = Path(bundle_dir)
    if (bundle_dir / 'checksums.json').is_file():
        from .bundle import verify
        verification = verify(bundle_dir)
        if not verification['ok']:
            raise ValueError(f'Invalid bundle {bundle_dir}: {verification["errors"]}')
    handoff = _read_json(bundle_dir / 'handoff.json')
    selection_path = bundle_dir / 'preflight' / 'final-baseline-selection.json'
    standard_selection, eligible_runs = _standard_selection(bundle_dir, handoff)
    if selection_path.is_file():
        selection = _read_json(selection_path) if eligible_runs else {}
    else:
        selection = standard_selection

    coverage_path = (rev4_dir / 'coverage-rev4.json') if (rev4_dir and (rev4_dir / 'coverage-rev4.json').is_file()) else (bundle_dir / 'coverage.json')
    coverage = _read_json(coverage_path) if coverage_path.is_file() else {}

    rev4_summary_path = (rev4_dir / 'rev4-summary.json') if rev4_dir else None
    rev4_summary = _read_json(rev4_summary_path) if (rev4_summary_path and rev4_summary_path.is_file()) else {}

    metrics: dict[str, dict[str, Any]] = {}
    checks: dict[str, dict[str, str]] = {}

    perf = selection.get('performance') or {}
    reqs = perf.get('requests') or []
    if isinstance(reqs, list) and reqs:
        for metric, field, factor in (
            ('engine_prefill_tok_s', 'engine_prefill_tok_s', 1.0),
            ('engine_decode_tok_s', 'engine_decode_tok_s', 1.0),
            ('e2e_output_tok_s', 'e2e_output_tok_s', 1.0),
            ('client_ttft_ms', 'first_nonempty_event_s', 1000.0),
        ):
            values = [row.get(field) if isinstance(row, dict) else None for row in reqs]
            if not all(_finite_number(value) for value in values):
                continue
            samples = [float(value) * factor for value in values]
            if not all(_finite_number(value) for value in samples):
                continue
            default_aggregate = statistics.median(samples) if metric == 'client_ttft_ms' else statistics.mean(samples)
            aggregate = perf.get('aggregate_' + metric, default_aggregate)
            if _finite_number(aggregate):
                metrics[metric] = {
                    'value': float(aggregate), 'samples': samples,
                    'statistic': 'median' if metric == 'client_ttft_ms' else 'ratio',
                    'request': 'pp512_tg32',
                }

    benches = selection.get('benchmarks') or {}
    gsm = (benches.get('gsm8k_sample') or {}).get('scores') or {}
    if _finite_number(gsm.get('gsm8k exact_match,strict-match')):
        val = float(gsm['gsm8k exact_match,strict-match'])
        metrics['gsm8k_exact_match'] = {'value': val, 'samples': [val], 'statistic': 'single', 'request': 'gsm8k_sample'}
        checks['gsm8k_gate'] = {
            'verdict': 'pass' if val >= 1.0 else 'fail',
            'request': 'gsm8k_sample',
            'detail': f'GSM8K strict exact match = {val:.4f} (sample_len={gsm.get("gsm8k sample_len")})',
        }

    ruler = (benches.get('ruler_sample') or {}).get('scores') or {}
    ruler_values = [v for k, v in ruler.items() if k.endswith('selected_sample_match')]
    if ruler_values and all(_finite_number(value) for value in ruler_values):
        ruler_scores = [float(value) for value in ruler_values]
        mean_r = float(statistics.mean(ruler_scores))
        metrics['ruler_match'] = {'value': mean_r, 'samples': ruler_scores, 'statistic': 'mean', 'request': 'ruler_sample'}
        checks['ruler_gate'] = {
            'verdict': 'pass' if all(s >= 1.0 for s in ruler_scores) else 'fail',
            'request': 'ruler_sample',
            'detail': f'RULER match = {mean_r:.4f} across {len(ruler_scores)} tasks',
        }

    infer = (benches.get('infer_check_sample') or {}).get('scores') or {}
    if _finite_number(infer.get('determinism_score_mean')):
        det = float(infer['determinism_score_mean'])
        metrics['determinism_score'] = {'value': det, 'samples': [det], 'statistic': 'single', 'request': 'infer_check_sample'}
        checks['determinism_gate'] = {
            'verdict': 'pass' if det >= 1.0 else 'fail',
            'request': 'infer_check_sample',
            'detail': f'infer-check determinism = {det:.4f} (identical={infer.get("fully_identical_prompts")}/{infer.get("prompts")})',
        }

    def measured(document: dict[str, Any], key: str) -> Any:
        from .bundle import merge_telemetry
        record = document.get(key) or {}
        if (not isinstance(record, dict)
                or record.get('measurement_kind') in {'simulation', 'diagnostic'}):
            return None
        records = record.get('observations', [record])
        if not isinstance(records, list):
            return None
        allowed = {f'runs/{rid}/telemetry.jsonl' for rid in eligible_runs
                   if (bundle_dir / 'runs' / rid / 'telemetry.jsonl').is_file()}
        records = [r for r in records if isinstance(r, dict) and r.get('status') == 'ok'
                   and r.get('measurement_kind') not in {'simulation', 'diagnostic'}
                   and r.get('evidence') in allowed]
        return merge_telemetry(key, records).get('value')

    gpu_ws = measured(coverage, 'M.gpu_working_set')
    if _finite_number(gpu_ws):
        metrics['gpu_working_set_gib'] = {'value': float(gpu_ws), 'samples': [float(gpu_ws)], 'statistic': 'single'}

    host_mem = measured(coverage, 'M.host_memory')
    if isinstance(host_mem, dict) and _finite_number(host_mem.get('anonymous')):
        anon = float(host_mem['anonymous'])
        metrics['host_anonymous_gib'] = {'value': anon, 'samples': [anon], 'statistic': 'single'}

    mem_min = measured(coverage, 'M.mem_available_min')
    if _finite_number(mem_min):
        metrics['mem_available_min_gib'] = {'value': float(mem_min), 'samples': [float(mem_min)], 'statistic': 'min'}

    ttr = measured(coverage, 'L0.time_to_ready')
    weight_load = measured(coverage, 'L0.weight_load')
    ready_record = coverage.get('L0.time_to_ready') or {}
    load_record = coverage.get('L0.weight_load') or {}
    # Readiness also measures warm starts. Require a matching, explicitly cold
    # weight-load observation from the same telemetry evidence.
    if (_finite_number(ttr) and ttr > 0 and isinstance(weight_load, dict)
            and weight_load.get('start') == 'cold'
            and _finite_number(weight_load.get('seconds')) and weight_load['seconds'] == ttr
            and isinstance(ready_record.get('evidence'), str) and ready_record['evidence']
            and ready_record['evidence'] == load_record.get('evidence')
            and 'warm start' not in str(ready_record.get('note', '')).lower()):
        metrics['cold_load_seconds'] = {'value': float(ttr), 'samples': [float(ttr)], 'statistic': 'single'}

    if _finite_number(gpu_ws) and _finite_number(mem_min):
        ok_mem = float(gpu_ws) <= 64.0 and float(mem_min) >= 8.0
        checks['memory_budget_gate'] = {
            'verdict': 'pass' if ok_mem else 'fail',
            'detail': f'gpu_working_set={gpu_ws} GiB, mem_available_min={mem_min} GiB',
        }

    trunc = measured(rev4_summary, 'L1.truncation_rate')
    if isinstance(trunc, dict):
        selected = trunc.get('selected')
        selected_total = selected.get('total') if isinstance(selected, dict) else None
        if isinstance(selected_total, dict) and _finite_number(selected_total.get('percent')):
            pct = float(selected_total['percent'])
            checks['zero_truncation_gate'] = {
                'verdict': 'pass' if pct == 0.0 else 'fail',
                'detail': f'selected formal truncation={selected_total.get("length", 0)}/{selected_total.get("requests", 0)} ({pct:.2f}%)',
            }

    disc = measured(coverage, 'L2.disconnect_recovery')
    if isinstance(disc, dict) and isinstance(disc.get('passed'), bool):
        checks['disconnect_recovery_gate'] = {
            'verdict': 'pass' if disc['passed'] else 'fail',
            'detail': f'L2.disconnect_recovery passed={disc["passed"]}',
        }

    storage = measured(rev4_summary, 'M.storage_read_split')
    if isinstance(storage, dict):
        for metric, key in (('storage_read_prefill_gb', 'prefill_read_GB_bounds'),
                            ('storage_read_decode_gb', 'decode_read_GB_bounds')):
            bounds = storage.get(key)
            if (isinstance(bounds, list) and len(bounds) == 2
                    and all(_finite_number(value) for value in bounds) and bounds[0] <= bounds[1]):
                metrics[metric] = {
                    'value': float(bounds[1]), 'samples': [float(value) for value in bounds],
                    'statistic': 'max', 'request': 'pp512_tg32',
                }

    profile_runs = [
        row for row in (handoff.get('runs') or [])
        if isinstance(row, dict) and row.get('profiler_attached') is True
    ]
    if profile_runs:
        completed_profiles = []
        for row in profile_runs:
            rid = row.get('run_id')
            if not isinstance(rid, str) or not rid or Path(rid).name != rid:
                raise ValueError('Unsafe profile run id in ifbench handoff')
            run = (bundle_dir / 'runs' / rid).resolve()
            if not run.is_relative_to((bundle_dir / 'runs').resolve()):
                raise ValueError('Profile run directory escapes ifbench bundle')
            if not (run / 'manifest.json').is_file() or not (run / 'report.json').is_file():
                continue
            manifest = _read_json(run / 'manifest.json')
            profile_report = _read_json(run / 'report.json')
            profiler = manifest.get('profiler')
            if (row.get('status') == 'completed' and row.get('comparable') is False
                    and profile_report.get('status') == 'completed' and profile_report.get('comparable') is False
                    and isinstance(profiler, dict) and profiler.get('tool') == 'Nsight Systems'):
                completed_profiles.append(row)
        checks['nsys_profile_gate'] = {
            'verdict': 'pass' if completed_profiles else 'fail',
            'detail': (
                f'Completed non-comparable Nsight Systems profile run(s): '
                f'{", ".join(str(r.get("run_id")) for r in completed_profiles)}'
                if completed_profiles else 'Profiler run incomplete or improperly marked comparable'
            ),
        }

    start_ts: float | None = None
    end_ts: float | None = None
    for rid in sorted(eligible_runs):
        req_path = bundle_dir / 'runs' / rid / 'requests.jsonl'
        if not req_path.is_file():
            continue
        for line in req_path.read_text(encoding='utf-8').splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            t_send = row.get('t_send_unix')
            t_done = row.get('t_done_unix')
            if not _finite_number(t_done) and _finite_number(t_send) and _finite_number(row.get('elapsed_s')):
                t_done = float(t_send) + float(row['elapsed_s'])
            if _finite_number(t_send):
                start_ts = float(t_send) if start_ts is None else min(start_ts, float(t_send))
            if _finite_number(t_done):
                end_ts = float(t_done) if end_ts is None else max(end_ts, float(t_done))

    timing: dict[str, str] = {}
    if start_ts is not None and end_ts is not None and end_ts >= start_ts:
        timing = {
            'started_at': datetime.fromtimestamp(start_ts, tz=timezone.utc).isoformat().replace('+00:00', 'Z'),
            'ended_at': datetime.fromtimestamp(end_ts, tz=timezone.utc).isoformat().replace('+00:00', 'Z'),
        }

    return {
        'handoff': handoff,
        'selection': selection,
        'coverage': coverage,
        'timing': timing,
        'metrics': metrics,
        'checks': checks,
    }


def build_lab_report(
    package: dict[str, Any],
    extracted: dict[str, Any] | None = None,
    *,
    extracted_by_arm: dict[str, dict[str, Any]] | None = None,
    runner_label: str = f'ifbench/{__version__}',
    deviations: list[str] | None = None,
    limits: list[str] | None = None,
) -> dict[str, Any]:
    """Build a report from measurements explicitly associated with each task arm.

    The positional ``extracted`` input is retained for single-arm callers only.
    Missing data stays missing; it is never supplied by another arm's result.
    """
    lab_task = package['lab_task']
    contract_doc = package['contract']['document']
    contract_metrics = (contract_doc.get('measurement') or {}).get('metrics') or {}
    task_arms = list(lab_task['arms'])
    if extracted is not None:
        if extracted_by_arm is not None:
            raise ValueError('Provide extracted or extracted_by_arm, not both')
        if len(task_arms) != 1:
            raise ValueError('A multi-arm task requires measurements by arm; use --arm-bundle')
        extracted_by_arm = {task_arms[0]: extracted}
    extracted_by_arm = extracted_by_arm or {}
    unknown = set(extracted_by_arm) - set(task_arms)
    if unknown:
        raise ValueError('Unknown measurement arm(s): ' + ', '.join(sorted(unknown)))
    want_samples = bool((lab_task.get('deliverables') or {}).get('raw_samples'))

    results: list[dict[str, Any]] = []
    checks: list[dict[str, Any]] = []
    not_run: list[dict[str, Any]] = []

    for test in lab_task.get('tests', []):
        test_id = test['id']
        arms = list(test.get('arms') or [])
        test_requests = test.get('requests')
        missing_parts: list[str] = []

        for arm in arms:
            if arm not in extracted_by_arm:
                missing_parts.append(f'arm:{arm} (no bundle supplied)')
                continue
            arm_data = extracted_by_arm[arm]
            available_metrics = arm_data.get('metrics') or {}
            available_checks = arm_data.get('checks') or {}
            for metric_name in test.get('measure') or []:
                if metric_name not in available_metrics:
                    missing_parts.append(f'arm:{arm} metric:{metric_name}')
                    continue
                unit = (contract_metrics.get(metric_name) or {}).get('unit', '')
                sample_data = available_metrics[metric_name]
                req = sample_data.get('request')
                if req and test_requests is not None:
                    if req not in test_requests:
                        missing_parts.append(f'arm:{arm} metric:{metric_name} request(s):{",".join(test_requests)}')
                        continue
                row: dict[str, Any] = {
                    'test_id': test_id,
                    'arm': arm,
                    'metric': metric_name,
                    'unit': unit,
                    'value': sample_data['value'],
                }
                if sample_data.get('statistic'):
                    row['statistic'] = sample_data['statistic']
                if sample_data.get('samples') and (want_samples or len(sample_data['samples']) > 1):
                    row['samples'] = list(sample_data['samples'])
                elif want_samples:
                    row['samples'] = [sample_data['value']]
                if req:
                    row['request'] = req
                results.append(row)

            check_name = test.get('check')
            if check_name:
                if check_name not in available_checks:
                    missing_parts.append(f'arm:{arm} check:{check_name}')
                    continue
                verdict_info = available_checks[check_name]
                req = verdict_info.get('request')
                if req and test_requests is not None:
                    if req not in test_requests:
                        missing_parts.append(f'arm:{arm} check:{check_name} request(s):{",".join(test_requests)}')
                        continue
                entry: dict[str, Any] = {
                    'test_id': test_id,
                    'arm': arm,
                    'check': check_name,
                    'verdict': verdict_info['verdict'],
                }
                if verdict_info.get('detail'):
                    entry['detail'] = verdict_info['detail']
                checks.append(entry)

        if missing_parts:
            not_run.append({
                'test_id': test_id,
                'reason': 'Not available in arm bundle(s): ' + '; '.join(missing_parts),
            })

    has_not_run = bool(not_run) or any(c['verdict'] == 'not_run' for c in checks)
    outcome = 'partial' if has_not_run else 'completed'

    setup_block: dict[str, Any] = {
        'profile': (contract_doc.get('target') or {}).get('profile', 'spark-gb10'),
        'runner': runner_label,
        'deviations': list(deviations or []),
    }
    starts = [
        arm_data['timing']['started_at']
        for arm_data in extracted_by_arm.values()
        if isinstance(arm_data.get('timing'), dict) and arm_data['timing'].get('started_at')
    ]
    ends = [
        arm_data['timing']['ended_at']
        for arm_data in extracted_by_arm.values()
        if isinstance(arm_data.get('timing'), dict) and arm_data['timing'].get('ended_at')
    ]
    if starts and ends:
        setup_block['started_at'] = min(starts)
        setup_block['ended_at'] = max(ends)

    report: dict[str, Any] = {
        'outcome': outcome,
        'summary': (
            f'ifbench {__version__} lab report: {len(results)} metric result(s), '
            f'{sum(1 for c in checks if c["verdict"] == "pass")}/{len(checks)} check(s) passed, '
            f'{len(not_run)} test(s) not run.'
        ),
        'setup': setup_block,
        'results': results,
        'checks': checks,
        'not_run': not_run,
        'limits': list(limits or [
            'Compact text-only baseline sample; does not cover full benchmark suites or multimodal workloads.',
            'Native llama.cpp lacks T3 counters (L3.step_phase_split, L4.expert_selection, M.expert_tier_share, L5.fastpath_fallback_rate).',
        ]),
    }

    wanted_sections = (lab_task.get('deliverables') or {}).get('sections') or []
    if wanted_sections:
        measured_arms = sorted({row['arm'] for row in results + checks})
        verdict_counts = {verdict: sum(row['verdict'] == verdict for row in checks)
                          for verdict in ('pass', 'fail', 'not_run')}
        missing_summary = '; '.join(f'{row["test_id"]}: {row["reason"]}' for row in not_run) or 'none'
        section_summary = (
            f'Outcome: {outcome}. Measured arms: {", ".join(measured_arms) or "none"}. '
            f'{len(results)} metric result(s); {len(checks)} check(s): '
            f'{verdict_counts["pass"]} pass, {verdict_counts["fail"]} fail, '
            f'{verdict_counts["not_run"]} not_run. '
            f'Not run: {missing_summary}.'
        )
        report['sections'] = {
            sec: f'{sec}: {section_summary}'
            for sec in wanted_sections
        }
    return report


def _canonical_digest(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(encoded.encode('utf-8')).hexdigest()


def _control_plan_digest(plan: dict[str, Any]) -> str:
    """Match jiuwenswarm.factory.lab_control.verification.evidence_plan_digest."""
    return _canonical_digest({k: v for k, v in plan.items() if k not in {'context', 'plan_sha256'}})


def _normalize_telemetry_entry(metric_id: str, expected: dict[str, Any], coverage: dict[str, Any]) -> dict[str, Any]:
    """Normalize an ifbench coverage.json record into LabControl's strict three-state format."""
    if expected.get('status') == 'unavailable':
        hooks = expected.get('required_hooks') or []
        reason = (
            'Uninstrumented T3 hooks: ' + ', '.join(str(h) for h in hooks)
            if hooks else 'Uninstrumented T3 metric remains unavailable'
        )
        return {'status': 'unavailable', 'value': None, 'reason': reason}
    record = coverage.get(metric_id)
    if not isinstance(record, dict):
        return {'status': 'unavailable', 'value': None, 'reason': f'{metric_id} not present in ifbench coverage'}
    status = record.get('status')
    if status == 'ok' and record.get('value') is not None:
        try:
            json.dumps(record['value'], allow_nan=False)
        except (TypeError, ValueError):
            return {'status': 'unavailable', 'value': None, 'reason': f'{metric_id} value is not finite JSON'}
        entry: dict[str, Any] = {'status': 'ok', 'value': record['value']}
        if isinstance(record.get('source'), str) and record['source'].strip():
            entry['source'] = record['source'].strip()
        return entry
    normalized_status = status if status in {'unavailable', 'not_applicable'} else 'unavailable'
    reason = str(record.get('reason') or record.get('note') or f'{metric_id} {normalized_status}').strip()
    return {'status': normalized_status, 'value': None, 'reason': reason or f'{metric_id} {normalized_status}'}


def _build_control_evidence(
    package: dict[str, Any],
    report: dict[str, Any],
    extracted_by_arm: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Build factory.lab-control-evidence/1 attachment for LabControl.collect()."""
    lab_task = package['lab_task']
    plan = lab_task['extensions']['factory.lab-control']
    context = plan.get('context') or {}
    contract_doc = package['contract']['document']
    roles = {arm['id']: arm['role'] for arm in contract_doc.get('arms') or []}
    candidate_arms = [
        arm_id for arm_id in lab_task['arms']
        if roles.get(arm_id) in {'candidate', 'combined'} and arm_id in extracted_by_arm
    ]
    primary_arm = candidate_arms[0] if candidate_arms else next(iter(extracted_by_arm))
    coverage = extracted_by_arm[primary_arm].get('coverage') or {}

    telemetry = {
        metric_id: _normalize_telemetry_entry(metric_id, spec if isinstance(spec, dict) else {}, coverage)
        for metric_id, spec in (plan.get('expected_telemetry') or {}).items()
    }

    smoke_tests = set((plan.get('smoke_gate') or {}).get('tests') or [])
    failed_checks = [row for row in (report.get('checks') or []) if row.get('verdict') == 'fail']
    if any(row.get('test_id') in smoke_tests for row in failed_checks):
        failure_class = 'smoke_failed'
    elif failed_checks:
        failure_class = 'test_failed'
    else:
        failure_class = 'none'

    paired_samples: list[dict[str, Any]] = []
    if plan.get('purpose') == 'acceptance_validation':
        scored_tests = {
            test_id
            for run in (plan.get('passes') or [])
            if not run.get('profiled')
            for test_id in (run.get('test_ids') or [])
        }
        order_mode = (contract_doc.get('measurement') or {}).get('protocol', {}).get('order', 'ABBA')
        run_id = str(context.get('run_id') or 'run')
        baseline_version_id = context.get('baseline_version_id')
        base_release_digest = context.get('baseline_release_digest')
        results_by_cell: dict[tuple[str, str, str, str | None], list[float]] = {}
        for row in report.get('results') or []:
            key = (row['test_id'], row['arm'], row['metric'], row.get('request'))
            results_by_cell.setdefault(key, []).extend(row.get('samples') or [])
        for test in lab_task.get('tests') or []:
            compare = test.get('compare')
            if not compare or test['id'] not in scored_tests:
                continue
            base_arm, cand_arm = compare['base'], compare['candidate']
            for metric in test.get('measure') or []:
                for req in (test.get('requests') or [None]):
                    base_vals = results_by_cell.get((test['id'], base_arm, metric, req), [])
                    cand_vals = results_by_cell.get((test['id'], cand_arm, metric, req), [])
                    n_pairs = min(len(base_vals), len(cand_vals))
                    for idx in range(n_pairs):
                        order_label = 'AB' if (order_mode == 'AB' or idx % 2 == 0) else 'BA'
                        entry = {
                            'test_id': test['id'],
                            'metric': metric,
                            'base_arm': base_arm,
                            'candidate_arm': cand_arm,
                            'repeat': idx,
                            'order': order_label,
                            'base': base_vals[idx],
                            'candidate': cand_vals[idx],
                            'base_execution_id': f'{run_id}-{test["id"]}-{metric}-{idx}-{base_arm}',
                            'candidate_execution_id': f'{run_id}-{test["id"]}-{metric}-{idx}-{cand_arm}',
                            'baseline_version_id': baseline_version_id,
                            'base_release_digest': base_release_digest,
                            'profiled': False,
                        }
                        if req is not None:
                            entry['request'] = req
                        paired_samples.append(entry)

    return {
        'schema': 'factory.lab-control-evidence/1',
        'version_id': context.get('version_id'),
        'run_id': context.get('run_id'),
        'target_id': context.get('target_id'),
        'proposal_id': context.get('proposal_id'),
        'plan_sha256': _control_plan_digest(plan),
        'telemetry': telemetry,
        'failure_class': failure_class,
        'readiness': 'ready',
        'paired_samples': paired_samples,
    }


def _validate_bundle_identity(package: dict[str, Any], arm: str, bundle: Path,
                              payloads: dict[str, Any]) -> None:
    """Bind the measured engine and weights to the requested arm; unknown is an error."""
    from .bundle import digest
    subject_name = package['lab_task']['arms'][arm]['subject']
    subject = package['subjects'][subject_name]
    requested = package['lab_task']['subjects'][subject_name]
    if subject.get('identity') != requested.get('identity') or subject.get('kind') != requested.get('kind'):
        raise ValueError(f'{arm}: sealed subject identity differs from lab task')
    payload = subject.get('payload')
    if payload:
        local = payloads.get(subject_name) or {}
        path = Path(local.get('path', ''))
        if (not path.is_file() or digest(path) != payload['sha256']
                or path.stat().st_size != payload['size'] or local.get('sha256') != payload['sha256']):
            raise ValueError(f'{arm}: subject payload is missing or differs from sealed bytes')
    identity = subject.get('identity') or {}
    release = package.get('release') or {}
    document = release.get('document') or {}
    subject_is_released = bool(release) and (
        len(package['lab_task']['arms']) == 1 or subject_name == 'candidate'
    )
    expected_files = (package['contract']['document'].get('subject', {}).get('model') or {}).get('files') or []
    receipt_path = os.environ.get('FACTORY_LAB_ADMISSION')
    receipt = _read_json(Path(receipt_path)) if receipt_path and release else None
    if receipt and (receipt.get('decision') != 'admitted'
                    or receipt.get('release_digest') != release.get('digest')
                    or receipt.get('package_id') != package['package_id']
                    or receipt.get('contract_sha256') != package['contract']['sha256']):
        raise ValueError(f'{arm}: admission identity differs from the package')
    formal = 0
    for row in _read_json(bundle / 'handoff.json').get('runs', []):
        if (row.get('status') != 'completed' or row.get('comparable') is not True
                or row.get('profiler_attached') is not False):
            continue
        rid = row.get('run_id')
        run = (bundle / 'runs' / str(rid)).resolve()
        if not rid or not run.is_relative_to((bundle / 'runs').resolve()):
            raise ValueError('Unsafe run identity path')
        manifest = _read_json(run / 'manifest.json')
        report = _read_json(run / 'report.json')
        if (report.get('status') != 'completed' or report.get('comparable') is not True
                or report.get('profile') is not None or manifest.get('profiler')):
            continue
        formal += 1
        engine = manifest.get('engine') or {}
        if not isinstance(engine, dict):
            raise ValueError(f'{arm}: missing engine identity')
        executable = identity.get('executable_sha256')
        image = identity.get('id') if subject['kind'] == 'container_image' else None
        build = (payloads.get(subject_name) or {}).get('build') or {}
        executable = executable or build.get('executable_sha256')
        image = image or build.get('image_id')
        released_exe = ((document.get('engine') or {}).get('executable') or {}).get('sha256') if subject_is_released else None
        released_image = ((document.get('engine') or {}).get('config') or {}).get('digest') if subject_is_released else None
        if subject['kind'] == 'source' and subject_is_released and not (executable or image):
            executable = released_exe
            image = released_image
        source_tree = identity.get('head_tree') if subject['kind'] == 'source' else None
        if not (executable or image or (source_tree and engine.get('source_head_tree'))):
            raise ValueError(f'{arm}: subject has no verifiable executable or image identity')
        if source_tree and engine.get('source_head_tree') and engine.get('source_head_tree') != source_tree:
            raise ValueError(f'{arm}: bundle source_head_tree does not match requested subject')
        if executable and engine.get('executable_sha256') != executable:
            raise ValueError(f'{arm}: bundle executable identity does not match requested subject')
        if image and engine.get('image') != image:
            raise ValueError(f'{arm}: bundle image identity does not match requested subject')
        hashes = (manifest.get('checkpoint') or {}).get('sha256') or {}
        if not isinstance(hashes, dict):
            raise ValueError(f'{arm}: missing checkpoint identity hashes')
        def filename(name):
            return str(name).replace('\\', '/').rsplit('/', 1)[-1]
        observed = {filename(name): value for name, value in hashes.items()}
        if len(observed) != len(hashes):
            raise ValueError(f'{arm}: ambiguous checkpoint identity filenames')
        pack_members = ((document.get('pack') or {}).get('members') or []) if subject_is_released else []
        for label, files in [('contract model', expected_files), ('release pack', pack_members)]:
            if files and observed != {filename(f['name']): f['sha256'] for f in files}:
                raise ValueError(f'{arm}: checkpoint identity differs from {label}')
        if subject_is_released:
            if manifest.get('release_digest') != release.get('digest'):
                raise ValueError(f'{arm}: bundle release identity is missing or mismatched')
            if released_exe and engine.get('executable_sha256') != released_exe:
                raise ValueError(f'{arm}: executable identity differs from release')
            if released_image and engine.get('image') != released_image:
                raise ValueError(f'{arm}: image identity differs from release')
            if receipt and receipt.get('executable_sha256') and engine.get('executable_sha256') != receipt['executable_sha256']:
                raise ValueError(f'{arm}: executable identity differs from admission')
    if not formal and (bundle / 'preflight/final-baseline-selection.json').exists():
        raise ValueError(f'{arm}: curated bundle has no eligible run proving subject identity')


def run_command_adapter(
    package_path: Path,
    output_dir: Path,
    payloads_path: Path | None = None,
    *,
    bundle_dir: Path | None = None,
    rev4_dir: Path | None = None,
    arm_bundles: dict[str, Path] | None = None,
    arm_rev4_dirs: dict[str, Path] | None = None,
    config_path: Path | None = None,
    set_name: str = 'compact',
) -> dict[str, Any]:
    """Execute the CommandAdapter contract: read package, write report.json + files/."""
    package = _read_json(package_path)
    control_plan = (package['lab_task'].get('extensions') or {}).get('factory.lab-control')
    allowed_deliverables = {'ifbench_summary.json', 'report.json'}
    if isinstance(control_plan, dict):
        allowed_deliverables.add('control-evidence.json')
    wanted_files = (package['lab_task'].get('deliverables') or {}).get('files') or []
    names = [item['name'] for item in wanted_files] or ['ifbench_summary.json']
    if any(name not in allowed_deliverables for name in names):
        raise ValueError(
            'Unsupported deliverable: compact adapter supports only '
            + ', '.join(sorted(allowed_deliverables))
        )
    payloads = _read_json(payloads_path) if payloads_path else {}
    if not isinstance(payloads, dict):
        raise ValueError('payloads must map subject names to local payload records')
    task_arms = list(package['lab_task']['arms'])
    bundles = dict(arm_bundles or {})
    supplements = dict(arm_rev4_dirs or {})
    if len(task_arms) != 1 and (bundle_dir is not None or rev4_dir is not None or config_path is not None):
        raise ValueError('A multi-arm task requires --arm-bundle arm=PATH (and --arm-rev4 arm=PATH); '
                         '--bundle, --rev4 and --config are single-arm options')
    contract_doc = (package.get('contract') or {}).get('document') or {}
    contract_id = (package.get('contract') or {}).get('id')
    if contract_id != 'muse-nvfp4-spark-v2' and 'factory.ifbench' not in (contract_doc.get('extensions') or {}):
        raise ValueError(
            'This adapter implements muse-nvfp4-spark-v2 or contracts declaring extensions.factory.ifbench'
        )
    if config_path is not None and set_name != 'compact':
        raise ValueError('Live lab adapter supports --set compact only; use standalone ifbench for other sets')
    if bundles and (bundle_dir is not None or config_path is not None or rev4_dir is not None):
        raise ValueError('Use either per-arm bundles/supplements or single-arm --bundle/--config/--rev4')
    unknown = (set(bundles) | set(supplements)) - set(task_arms)
    if unknown:
        raise ValueError('Unknown input arm(s): ' + ', '.join(sorted(unknown)))
    if set(supplements) - set(bundles):
        raise ValueError('Each --arm-rev4 requires a matching --arm-bundle')

    def unique_paths(paths: dict[str, Path], label: str) -> dict[str, Path]:
        resolved: dict[str, Path] = {}
        for arm, path in paths.items():
            source = Path(path).resolve()
            if source in resolved.values():
                raise ValueError(f'The same {label} cannot supply multiple arms: {source}')
            resolved[arm] = source
        return resolved

    bundles = unique_paths(bundles, 'bundle')
    supplements = unique_paths(supplements, 'rev4 supplement')
    owners: dict[Path, str] = {}
    for arm, source in [*bundles.items(), *supplements.items()]:
        if source in owners and owners[source] != arm:
            raise ValueError(f'The same source cannot supply multiple arms: {source}')
        owners[source] = arm
    out = Path(output_dir)
    files_dir = out / 'files'

    if not bundles and bundle_dir is None and config_path is not None:
        from .bundle import pack
        from .run import run as run_ifbench
        from .engine import execution_budget
        run_root = out / 'ifbench-runs'
        run_root.mkdir(parents=True, exist_ok=True)
        budget = (package['lab_task'].get('constraints') or {}).get('wall_clock_s', 6 * 3600)
        with execution_budget(budget):
            run_ifbench(str(config_path), set_name, str(run_root))
            run_dirs = sorted(p for p in run_root.iterdir() if p.is_dir() and not p.name.startswith('.'))
            packed = pack([str(p) for p in run_dirs], str(out / 'ifbench-bundle'), scope='lab-agent command run')
        bundle_dir = Path(packed['bundle'])

    if bundle_dir is not None:
        bundles[task_arms[0]] = Path(bundle_dir).resolve()
        if rev4_dir is not None:
            supplements[task_arms[0]] = Path(rev4_dir).resolve()
    if not bundles:
        raise ValueError('Provide --arm-bundle / IFBENCH_ARM_BUNDLES, '
                         '--bundle / IFBENCH_BUNDLE or --config / IFBENCH_CONFIG')

    for arm, path in bundles.items():
        _validate_bundle_identity(package, arm, path, payloads)
    extracted_by_arm = {
        arm: _extract_bundle_metrics(path, rev4_dir=supplements.get(arm))
        for arm, path in bundles.items()
    }
    report = build_lab_report(package, extracted_by_arm=extracted_by_arm)

    # Write requested deliverable files (or default summary attachment)
    summary_payload = {
        'ifbench_version': __version__,
        'arms': {
            arm: {
                'bundle': str(bundles[arm]),
                'rev4': str(supplements[arm]) if arm in supplements else None,
                'metrics': data['metrics'],
                'checks': data['checks'],
            }
            for arm, data in extracted_by_arm.items()
        },
        'missing_arms': [arm for arm in task_arms if arm not in bundles],
    }
    # Preserve the previous summary fields for single-arm consumers.
    if len(task_arms) == 1:
        summary_payload.update(metrics=extracted_by_arm[task_arms[0]]['metrics'],
                               checks=extracted_by_arm[task_arms[0]]['checks'])
    control_evidence = (
        _build_control_evidence(package, report, extracted_by_arm)
        if isinstance(control_plan, dict) else None
    )
    files_dir.mkdir(parents=True, exist_ok=True)
    for name in names:
        if name == 'report.json':
            payload = report
        elif name == 'control-evidence.json' and control_evidence is not None:
            payload = control_evidence
        else:
            payload = summary_payload
        (files_dir / name).write_text(json.dumps(payload, indent=2) + '\n', encoding='utf-8')

    (out / 'report.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    return report


def _arm_paths(environment: str, assignments: list[str]) -> dict[str, Path]:
    """Parse a JSON environment map, with explicit CLI assignments taking precedence."""
    def unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f'{environment}: duplicate arm {key!r}')
            result[key] = value
        return result

    raw = json.loads(os.environ.get(environment) or '{}', object_pairs_hook=unique_pairs)
    if not isinstance(raw, dict) or any(not key or not isinstance(value, str) or not value.strip()
                                        for key, value in raw.items()):
        raise ValueError(f'{environment} must be a JSON object mapping arm names to nonempty paths')
    seen = set()
    for assignment in assignments:
        arm, separator, path = assignment.partition('=')
        if not separator or not arm or not path.strip():
            raise ValueError(f'Expected arm=PATH, got {assignment!r}')
        if arm in seen:
            raise ValueError(f'Duplicate arm assignment: {arm}')
        seen.add(arm)
        raw[arm] = path
    return {arm: Path(path) for arm, path in raw.items()}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog='python -m benchmarks.ifbench.lab_adapter',
        description='M2 LabAgent CommandAdapter bridge for ifbench.',
    )
    parser.add_argument('package', type=Path, help='Path to sealed factory.lab-package/1 JSON')
    parser.add_argument('output', type=Path, help='Output directory for report.json and files/')
    parser.add_argument('payloads', type=Path, nargs='?', help='Optional payloads.json from LabAgent')
    parser.add_argument('--bundle', type=Path, default=Path(os.environ['IFBENCH_BUNDLE']) if os.environ.get('IFBENCH_BUNDLE') else None,
                        help='Pre-collected verified ifbench bundle directory')
    parser.add_argument('--rev4', type=Path, default=Path(os.environ['IFBENCH_REV4_DIR']) if os.environ.get('IFBENCH_REV4_DIR') else None,
                        help='Optional rev4 offline supplement directory')
    parser.add_argument('--arm-bundle', action='append', default=[], metavar='ARM=PATH',
                        help='Bundle for one arm; repeat for multiple arms (env: IFBENCH_ARM_BUNDLES JSON)')
    parser.add_argument('--arm-rev4', action='append', default=[], metavar='ARM=PATH',
                        help='rev4 supplement for one arm (env: IFBENCH_ARM_REV4_DIRS JSON)')
    parser.add_argument('--config', type=Path, default=Path(os.environ['IFBENCH_CONFIG']) if os.environ.get('IFBENCH_CONFIG') else None,
                        help='ifbench TOML config for live execution mode')
    parser.add_argument('--set', dest='set_name', default=os.environ.get('IFBENCH_SET', 'compact'),
                        help='ifbench config set name for live execution mode')
    args = parser.parse_args(argv)
    try:
        run_command_adapter(
            args.package,
            args.output,
            args.payloads,
            bundle_dir=args.bundle,
            rev4_dir=args.rev4,
            arm_bundles=_arm_paths('IFBENCH_ARM_BUNDLES', args.arm_bundle),
            arm_rev4_dirs=_arm_paths('IFBENCH_ARM_REV4_DIRS', args.arm_rev4),
            config_path=args.config,
            set_name=args.set_name,
        )
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

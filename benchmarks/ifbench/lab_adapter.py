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
import copy
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import zipfile
from pathlib import Path
import statistics
import sqlite3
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


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _nonneg_number(value: Any) -> float | None:
    if not _finite_number(value) or value < 0:
        return None
    return float(value)


def _contract_policy(contract_doc: dict[str, Any] | None, contract_id: str | None = None) -> dict[str, Any]:
    """Derive workload, threshold, memory, and live-set policies from a contract.

    Legacy direct callers passing ``contract_doc=None`` and contracts with
    ``contract_id == 'muse-nvfp4-spark-v2'`` preserve the frozen Muse compact
    defaults unless overridden in ``extensions.factory.ifbench``.
    """
    doc = contract_doc if isinstance(contract_doc, dict) else None
    cid = contract_id or (doc.get('contract_id') if doc else None)
    is_muse = (doc is None) or (cid == 'muse-nvfp4-spark-v2')

    extensions = (doc.get('extensions') or {}) if doc else {}
    ifb = extensions.get('factory.ifbench') if isinstance(extensions.get('factory.ifbench'), dict) else {}
    lab_ctrl = extensions.get('factory.lab-control') if isinstance(extensions.get('factory.lab-control'), dict) else {}
    lab_ctrl_thresholds = lab_ctrl.get('thresholds') if isinstance(lab_ctrl.get('thresholds'), dict) else {}
    ifb_gates = ifb.get('gates') if isinstance(ifb.get('gates'), dict) else {}
    ifb_thresholds = ifb.get('thresholds') if isinstance(ifb.get('thresholds'), dict) else {}
    limits = (doc.get('limits') or {}) if doc else {}
    protocol = ((doc.get('measurement') or {}).get('protocol') or {}) if doc else {}
    equivalence = ((doc.get('correctness') or {}).get('equivalence')) if doc else None

    requests_list = [
        row for row in (((doc.get('workload') or {}).get('requests') or []) if doc else [])
        if isinstance(row, dict) and isinstance(row.get('id'), str)
    ]
    requests_by_id = {row['id']: row for row in requests_list}

    def find_request(explicit_id: Any, default_id: str, prefixes: tuple[str, ...], *, exclude_suffixes: tuple[str, ...] = ()) -> tuple[str, dict[str, Any]]:
        if isinstance(explicit_id, str) and explicit_id:
            return explicit_id, requests_by_id.get(explicit_id) or {}
        if default_id in requests_by_id:
            return default_id, requests_by_id[default_id]
        for row in requests_list:
            rid = row['id']
            if any(rid.endswith(suf) for suf in exclude_suffixes):
                continue
            if any(rid == pref or rid.startswith(pref) for pref in prefixes):
                return rid, row
        return default_id, {}

    def gate_min(gate_name: str, metric_name: str, muse_default: float | None, non_muse_default: float | None = None) -> float | None:
        gate_cfg = ifb_gates.get(gate_name)
        if isinstance(gate_cfg, dict) and 'min' in gate_cfg:
            val = gate_cfg['min']
            return float(val) if _finite_number(val) else None
        if _finite_number(gate_cfg):
            return float(gate_cfg)
        for key in (gate_name, metric_name):
            entry = ifb_thresholds.get(key)
            if isinstance(entry, dict) and 'min' in entry:
                val = entry['min']
                return float(val) if _finite_number(val) else None
            if _finite_number(entry):
                return float(entry)
        lc_entry = lab_ctrl_thresholds.get(metric_name)
        if isinstance(lc_entry, dict) and _finite_number(lc_entry.get('min')):
            return float(lc_entry['min'])
        return muse_default if is_muse else non_muse_default

    # --- Performance ---
    ifb_perf = ifb.get('performance') if isinstance(ifb.get('performance'), dict) else {}
    perf_req_id, perf_req = find_request(
        ifb_perf.get('request_id'), 'pp512_tg32', ('pp', 'llama_benchy', 'perf', 'speed'),
        exclude_suffixes=('_warmup', '_probe'),
    )
    if not perf_req and requests_list:
        for row in requests_list:
            rid = row['id']
            params = row.get('params') or {}
            if (not rid.endswith(('_warmup', '_probe'))
                    and any(k in params for k in ('prompt_tokens', 'n_predict'))
                    and not any(k in params for k in ('questions', 'tasks', 'positions'))):
                perf_req_id, perf_req = rid, row
                break
    perf_params = (perf_req.get('params') or {}) if isinstance(perf_req, dict) else {}
    perf_expect = (perf_req.get('expect') or {}) if isinstance(perf_req, dict) else {}
    perf_prompt_tokens = next(
        (v for v in (
            _positive_int(ifb_perf.get('prompt_tokens')),
            _positive_int(perf_expect.get('input_tokens')),
            _positive_int(perf_expect.get('rendered_prompt_tokens')),
            _positive_int(perf_params.get('prompt_tokens')),
            512 if is_muse else None,
        ) if v is not None),
        None,
    )
    # A chat benchmark's logical input size excludes the server-side template.
    # Keep the tool's prompt size separate from the exact rendered engine usage.
    perf_tool_prompt_tokens = next((v for v in (
        _positive_int(ifb_perf.get('prompt_tokens')),
        _positive_int(perf_params.get('prompt_tokens')),
        perf_prompt_tokens,
    ) if v is not None), None)
    perf_rendered_prompt_tokens = next((v for v in (
        _positive_int(ifb_perf.get('rendered_prompt_tokens')),
        _positive_int(perf_expect.get('rendered_prompt_tokens')),
        _positive_int(perf_params.get('rendered_prompt_tokens')),
    ) if v is not None), None)
    if perf_rendered_prompt_tokens is not None:
        perf_prompt_tokens = perf_rendered_prompt_tokens
    perf_output_tokens = next(
        (v for v in (
            _positive_int(ifb_perf.get('output_tokens')),
            _positive_int(perf_expect.get('output_tokens')),
            _positive_int(perf_params.get('max_tokens')),
            _positive_int(perf_params.get('n_predict')),
            32 if is_muse else None,
        ) if v is not None),
        None,
    )
    perf_max_tokens = next(
        (v for v in (
            _positive_int(ifb_perf.get('max_tokens')),
            _positive_int(perf_params.get('max_tokens')),
            _positive_int(perf_params.get('n_predict')),
            perf_output_tokens,
        ) if v is not None),
        None,
    )
    perf_repeats = next(
        (v for v in (
            _positive_int(ifb_perf.get('repeats')),
            _positive_int(perf_params.get('repeats')),
            _positive_int(protocol.get('repeats')),
            3 if is_muse else None,
        ) if v is not None),
        None,
    )
    perf_temp_raw = ifb_perf.get('temperature', perf_params.get('temperature', 0))
    perf_temperature = float(perf_temp_raw) if _finite_number(perf_temp_raw) else 0.0
    perf_tol_raw = ifb_perf.get('prompt_token_tolerance', perf_expect.get('input_tokens_tolerance', 0))
    perf_tolerance = int(perf_tol_raw) if (not isinstance(perf_tol_raw, bool) and isinstance(perf_tol_raw, int) and perf_tol_raw >= 0) else 0
    if perf_rendered_prompt_tokens is not None:
        perf_tolerance = 0  # An explicitly pinned rendered count is exact.
    if 'require_cache_prompt_false' in ifb_perf:
        perf_req_cache_false = bool(ifb_perf['require_cache_prompt_false'])
    elif 'cache_prompt' in perf_params:
        perf_req_cache_false = perf_params['cache_prompt'] is False
    else:
        perf_req_cache_false = is_muse
    perf_request_ids = {perf_req_id}
    if is_muse:
        perf_request_ids.add('pp512_tg32')

    # --- GSM8K ---
    ifb_gsm = ifb.get('gsm8k') if isinstance(ifb.get('gsm8k'), dict) else {}
    gsm_req_id, gsm_req = find_request(ifb_gsm.get('request_id'), 'gsm8k_sample', ('gsm8k',), exclude_suffixes=('_smoke',))
    gsm_params = (gsm_req.get('params') or {}) if isinstance(gsm_req, dict) else {}
    gsm_expect = (gsm_req.get('expect') or {}) if isinstance(gsm_req, dict) else {}
    gsm_questions = next(
        (v for v in (
            _positive_int(ifb_gsm.get('questions')),
            _positive_int(ifb_gsm.get('limit')),
            _positive_int(gsm_params.get('questions')),
            _positive_int(gsm_params.get('limit')),
            3 if is_muse else None,
        ) if v is not None),
        None,
    )
    gsm_max_tokens = next(
        (v for v in (
            _positive_int(ifb_gsm.get('max_tokens')),
            _positive_int(gsm_params.get('max_tokens')),
            1024 if is_muse else None,
        ) if v is not None),
        None,
    )
    gsm_temp_raw = ifb_gsm.get('temperature', gsm_params.get('temperature', 0))
    gsm_temperature = float(gsm_temp_raw) if _finite_number(gsm_temp_raw) else 0.0
    gsm_natural_stop = bool(ifb_gsm.get('natural_stop', gsm_expect.get('natural_stop', True)))
    if 'require_cache_prompt_false' in ifb_gsm:
        gsm_req_cache_false = bool(ifb_gsm['require_cache_prompt_false'])
    elif 'cache_prompt' in gsm_params:
        gsm_req_cache_false = gsm_params['cache_prompt'] is False
    else:
        gsm_req_cache_false = is_muse

    # --- RULER ---
    ifb_ruler = ifb.get('ruler') if isinstance(ifb.get('ruler'), dict) else {}
    ruler_req_id, ruler_req = find_request(ifb_ruler.get('request_id'), 'ruler_sample', ('ruler',), exclude_suffixes=('_smoke',))
    ruler_params = (ruler_req.get('params') or {}) if isinstance(ruler_req, dict) else {}
    ruler_expect = (ruler_req.get('expect') or {}) if isinstance(ruler_req, dict) else {}
    raw_tasks = ifb_ruler.get('tasks', ruler_params.get('tasks'))
    if isinstance(raw_tasks, list) and raw_tasks and all(isinstance(t, str) and t for t in raw_tasks):
        ruler_tasks: list[str] | None = list(raw_tasks)
    elif is_muse:
        ruler_tasks = ['niah_single_2', 'ruler_qa_hotpot']
    else:
        ruler_tasks = None
    ruler_max_tokens = next(
        (v for v in (
            _positive_int(ifb_ruler.get('max_tokens')),
            _positive_int(ruler_params.get('max_tokens')),
            128 if is_muse else None,
        ) if v is not None),
        None,
    )
    if 'min_input_tokens' in ifb_ruler:
        ruler_min_in = _positive_int(ifb_ruler.get('min_input_tokens'))
    elif 'min_input_tokens' in ruler_expect:
        ruler_min_in = _positive_int(ruler_expect.get('min_input_tokens'))
    else:
        ruler_min_in = 1800 if is_muse else None
    if 'max_input_tokens' in ifb_ruler:
        ruler_max_in = _positive_int(ifb_ruler.get('max_input_tokens'))
    elif 'max_input_tokens' in ruler_expect:
        ruler_max_in = _positive_int(ruler_expect.get('max_input_tokens'))
    else:
        ruler_max_in = 2306 if is_muse else None
    if 'stop' in ifb_ruler:
        ruler_stop = ifb_ruler['stop']
    elif 'stop' in ruler_params:
        ruler_stop = ruler_params['stop']
    else:
        ruler_stop = ['\nQuestion:'] if is_muse else None
    if 'allow_truncation' in ifb_ruler:
        ruler_allow_truncation = bool(ifb_ruler['allow_truncation'])
    elif 'natural_stop' in ruler_expect:
        ruler_allow_truncation = not bool(ruler_expect['natural_stop'])
    else:
        ruler_allow_truncation = False
    ruler_temp_raw = ifb_ruler.get('temperature', ruler_params.get('temperature', 0))
    ruler_temperature = float(ruler_temp_raw) if _finite_number(ruler_temp_raw) else 0.0
    if 'require_cache_prompt_false' in ifb_ruler:
        ruler_req_cache_false = bool(ifb_ruler['require_cache_prompt_false'])
    elif 'cache_prompt' in ruler_params:
        ruler_req_cache_false = ruler_params['cache_prompt'] is False
    else:
        ruler_req_cache_false = is_muse
    if 'match_frozen_prompts' in ifb_ruler:
        ruler_match_frozen = bool(ifb_ruler['match_frozen_prompts'])
    else:
        ruler_match_frozen = is_muse
    ruler_inputs_file = ifb_ruler.get('inputs_file') if isinstance(ifb_ruler.get('inputs_file'), str) else None

    # --- Determinism ---
    ifb_det = ifb.get('determinism') if isinstance(ifb.get('determinism'), dict) else {}
    det_req_id, det_req = find_request(ifb_det.get('request_id'), 'infer_check_sample', ('infer_check',), exclude_suffixes=('_smoke',))
    det_params = (det_req.get('params') or {}) if isinstance(det_req, dict) else {}
    det_expect = (det_req.get('expect') or {}) if isinstance(det_req, dict) else {}
    det_prompts = next(
        (v for v in (
            _positive_int(ifb_det.get('prompts')),
            _positive_int(det_params.get('prompts')),
            1 if is_muse else None,
        ) if v is not None),
        None,
    )
    det_repeats = next(
        (v for v in (
            _positive_int(ifb_det.get('repeats')),
            _positive_int(det_params.get('repeats')),
            2 if is_muse else None,
        ) if v is not None),
        None,
    )
    det_max_tokens = next(
        (v for v in (
            _positive_int(ifb_det.get('max_tokens')),
            _positive_int(det_params.get('max_tokens')),
            512 if is_muse else None,
        ) if v is not None),
        None,
    )
    if 'seed' in ifb_det:
        det_seed = ifb_det['seed'] if _finite_number(ifb_det['seed']) else None
    elif 'seed' in det_params:
        det_seed = det_params['seed'] if _finite_number(det_params['seed']) else None
    else:
        det_seed = 1234 if is_muse else None
    if 'reasoning_effort' in ifb_det:
        det_reasoning_effort = ifb_det['reasoning_effort']
    elif 'reasoning_effort' in det_params:
        det_reasoning_effort = det_params['reasoning_effort']
    else:
        det_reasoning_effort = 'low' if is_muse else None
    det_temp_raw = ifb_det.get('temperature', det_params.get('temperature', 0))
    det_temperature = float(det_temp_raw) if _finite_number(det_temp_raw) else 0.0
    det_natural_stop = bool(ifb_det.get('natural_stop', det_expect.get('natural_stop', True)))
    if 'require_cache_prompt_false' in ifb_det:
        det_req_cache_false = bool(ifb_det['require_cache_prompt_false'])
    elif 'cache_prompt' in det_params:
        det_req_cache_false = det_params['cache_prompt'] is False
    else:
        det_req_cache_false = is_muse

    # --- Gates ---
    ruler_gate_cfg = ifb_gates.get('ruler_gate') if isinstance(ifb_gates.get('ruler_gate'), dict) else {}
    ruler_mode = ruler_gate_cfg.get('mode') if ruler_gate_cfg.get('mode') in {'all', 'mean'} else ('all' if is_muse else 'mean')
    trunc_gate_cfg = ifb_gates.get('zero_truncation_gate') if isinstance(ifb_gates.get('zero_truncation_gate'), dict) else {}
    trunc_max_pct = _nonneg_number(trunc_gate_cfg.get('max_percent'))
    # None retains legacy rev4 evidence. An explicit but invalid scope is []:
    # it must never be rescued by an unrelated summary or a partial workload.
    trunc_requests = None
    trunc_tests = [test for test in (ifb.get('tests') or [])
                   if isinstance(test, dict) and test.get('check') == 'zero_truncation_gate']
    if any('requests' in test for test in trunc_tests):
        scopes = [test.get('requests') for test in trunc_tests]
        quality_ids = [gsm_req_id, ruler_req_id, det_req_id]
        valid = all(isinstance(scope, list) and scope
                    and all(isinstance(name, str) and name for name in scope)
                    and len(set(scope)) == len(scope)
                    and all(quality_ids.count(name) == 1
                            and sum(row['id'] == name for row in requests_list) == 1 for name in scope)
                    for scope in scopes)
        trunc_requests = sorted(scopes[0]) if valid and all(set(scope) == set(scopes[0]) for scope in scopes) else []
    det_non_muse_default = 1.0 if equivalence in {'byte_identical_output', 'bit_exact_tokens'} else None

    # --- Memory budget ---
    ifb_mem = ifb.get('memory_budget') if isinstance(ifb.get('memory_budget'), dict) else {}
    ifb_mem_gate = ifb_gates.get('memory_budget_gate') if isinstance(ifb_gates.get('memory_budget_gate'), dict) else {}
    if 'max_gpu_working_set_gib' in ifb_mem:
        max_gpu_gib = _nonneg_number(ifb_mem['max_gpu_working_set_gib'])
    elif 'max_gpu_working_set_gib' in ifb_mem_gate:
        max_gpu_gib = _nonneg_number(ifb_mem_gate['max_gpu_working_set_gib'])
    elif isinstance(lab_ctrl_thresholds.get('gpu_working_set_gib'), dict) and 'max' in lab_ctrl_thresholds['gpu_working_set_gib']:
        max_gpu_gib = _nonneg_number(lab_ctrl_thresholds['gpu_working_set_gib']['max'])
    elif is_muse:
        max_gpu_gib = 64.0
    elif _finite_number(limits.get('memory_bytes')) and limits['memory_bytes'] > 0:
        max_gpu_gib = float(limits['memory_bytes']) / (1024 ** 3)
    else:
        max_gpu_gib = None

    if 'min_mem_available_gib' in ifb_mem:
        min_mem_gib = _nonneg_number(ifb_mem['min_mem_available_gib'])
    elif 'min_mem_available_gib' in ifb_mem_gate:
        min_mem_gib = _nonneg_number(ifb_mem_gate['min_mem_available_gib'])
    elif isinstance(lab_ctrl_thresholds.get('mem_available_min_gib'), dict) and 'min' in lab_ctrl_thresholds['mem_available_min_gib']:
        min_mem_gib = _nonneg_number(lab_ctrl_thresholds['mem_available_min_gib']['min'])
    elif is_muse:
        min_mem_gib = 8.0
    elif _finite_number(limits.get('watchdog_available_bytes')) and limits['watchdog_available_bytes'] >= 0:
        min_mem_gib = float(limits['watchdog_available_bytes']) / (1024 ** 3)
    else:
        min_mem_gib = None

    # --- Live sets ---
    raw_allowed_sets = ifb.get('allowed_sets')
    if isinstance(raw_allowed_sets, list) and all(isinstance(s, str) and s.strip() for s in raw_allowed_sets):
        allowed_sets: set[str] | None = set(raw_allowed_sets)
    elif is_muse:
        allowed_sets = {'compact'}
    else:
        allowed_sets = None

    return {
        'is_muse': is_muse,
        'contract_id': cid,
        'allowed_sets': allowed_sets,
        'truncation_requests': trunc_requests,
        'performance': {
            'request_id': perf_req_id,
            'request_ids': perf_request_ids,
            'prompt_tokens': perf_prompt_tokens,
            'tool_prompt_tokens': perf_tool_prompt_tokens,
            'rendered_prompt_tokens': perf_rendered_prompt_tokens,
            'output_tokens': perf_output_tokens,
            'max_tokens': perf_max_tokens,
            'repeats': perf_repeats,
            'temperature': perf_temperature,
            'prompt_token_tolerance': perf_tolerance,
            'require_cache_prompt_false': perf_req_cache_false,
        },
        'gsm8k': {
            'request_id': gsm_req_id,
            'questions': gsm_questions,
            'max_tokens': gsm_max_tokens,
            'temperature': gsm_temperature,
            'natural_stop': gsm_natural_stop,
            'require_cache_prompt_false': gsm_req_cache_false,
        },
        'ruler': {
            'request_id': ruler_req_id,
            'tasks': ruler_tasks,
            'max_tokens': ruler_max_tokens,
            'max_seq_len': _positive_int(ifb_ruler.get('max_seq_len')) or _positive_int(ruler_params.get('max_seq_len')),
            'min_input_tokens': ruler_min_in,
            'max_input_tokens': ruler_max_in,
            'stop': ruler_stop,
            'allow_truncation': ruler_allow_truncation,
            'temperature': ruler_temperature,
            'require_cache_prompt_false': ruler_req_cache_false,
            'match_frozen_prompts': ruler_match_frozen,
            'inputs_file': ruler_inputs_file,
        },
        'determinism': {
            'request_id': det_req_id,
            'prompts': det_prompts,
            'repeats': det_repeats,
            'max_tokens': det_max_tokens,
            'seed': det_seed,
            'reasoning_effort': det_reasoning_effort,
            'temperature': det_temperature,
            'natural_stop': det_natural_stop,
            'require_cache_prompt_false': det_req_cache_false,
        },
        'gates': {
            'gsm8k_min': gate_min('gsm8k_gate', 'gsm8k_exact_match', 1.0, None),
            'ruler_min': gate_min('ruler_gate', 'ruler_match', 1.0, None),
            'ruler_mode': ruler_mode,
            'determinism_min': gate_min('determinism_gate', 'determinism_score', 1.0, det_non_muse_default),
            'truncation_max_percent': 0.0 if trunc_max_pct is None else trunc_max_pct,
        },
        'memory_budget': {
            'max_gpu_working_set_gib': max_gpu_gib,
            'min_mem_available_gib': min_mem_gib,
        },
    }


def _cache_prompt_ok(body: dict[str, Any], require_explicit_false: bool) -> bool:
    if 'cache_prompt' in body:
        return body['cache_prompt'] is False
    return not require_explicit_false


def _performance_window(run_dir: Path, benchmark: dict[str, Any], policy: dict[str, Any] | None = None) -> dict[str, Any]:
    """Recover one complete performance measurement from raw requests.

    A probe, an engine/client rate summary or a successful subset of a failed
    group cannot establish the contract's aggregate timing measurements.
    Engines without llama.cpp ``timings`` degrade gracefully to client-observed
    ``e2e_output_tok_s`` and ``client_ttft_ms`` without fabricating engine rates.
    """
    perf_cfg = (policy or _contract_policy(None))['performance']
    expected_prompt = perf_cfg['prompt_tokens']
    expected_output = perf_cfg['output_tokens']
    expected_max_tokens = perf_cfg['max_tokens']
    expected_repeats = perf_cfg['repeats']
    expected_temp = perf_cfg['temperature']
    prompt_tol = perf_cfg['prompt_token_tolerance']
    req_cache_false = perf_cfg['require_cache_prompt_false']

    start, end = benchmark.get('t_start'), benchmark.get('t_end')
    request_path = run_dir / 'requests.jsonl'
    if not (_finite_number(start) and _finite_number(end) and end > start and request_path.is_file()):
        return {}
    rows = [json.loads(line) for line in request_path.read_text(encoding='utf-8').splitlines() if line.strip()]
    # Missing timestamps prevent assigning a request to (or excluding it from) this group.
    if any(not isinstance(row, dict) or not _finite_number(row.get('t_send_unix')) for row in rows):
        return {}
    group = [row for row in rows if start <= row['t_send_unix'] <= end]
    if not group or (expected_repeats is not None and len(group) != expected_repeats):
        return {}
    for row in group:
        body = row.get('request')
        if not isinstance(body, dict):
            return {}
        in_tok = row.get('input_tokens')
        out_tok = row.get('output_tokens')
        req_max = body.get('max_tokens')
        if (row.get('ok') is not True or row.get('http_status') != 200 or row.get('error')
                or body.get('stream') is not True or not _cache_prompt_ok(body, req_cache_false)
                or body.get('logprobs') is not None
                or not _finite_number(body.get('temperature')) or body['temperature'] != expected_temp
                or not _finite_number(req_max) or req_max <= 0
                or (expected_max_tokens is not None and req_max != expected_max_tokens)
                or not _finite_number(in_tok) or in_tok <= 0
                or (expected_prompt is not None and abs(in_tok - expected_prompt) > prompt_tol)
                or not _finite_number(out_tok) or out_tok <= 0
                or (expected_output is not None and out_tok != expected_output)
                or not _finite_number(row.get('elapsed_s')) or row['elapsed_s'] <= 0
                or not _finite_number(row.get('t_send_monotonic'))
                or row['t_send_unix'] + row['elapsed_s'] > end
                or (row.get('stream_completed') is not True and row.get('finish_reason') is None)):
            return {}
    group.sort(key=lambda row: row['t_send_monotonic'])
    # Contract concurrency is one. Do not aggregate overlapping or repeated rows.
    if any(left['t_send_monotonic'] + left['elapsed_s'] > right['t_send_monotonic']
           for left, right in zip(group, group[1:])):
        return {}
    duration = group[-1]['t_send_monotonic'] + group[-1]['elapsed_s'] - group[0]['t_send_monotonic']
    if not (_finite_number(duration) and duration > 0):
        return {}

    has_ttft = all(
        _finite_number(row.get('ttft_s')) and 0 <= row['ttft_s'] <= row['elapsed_s']
        for row in group
    )
    has_engine_decode = all(
        isinstance(row.get('timings'), dict)
        and _finite_number(row['timings'].get('prompt_n'))
        and row['timings']['prompt_n'] == row['input_tokens']
        and _finite_number(row['timings'].get('predicted_n'))
        and row['timings']['predicted_n'] == row['output_tokens']
        and row['output_tokens'] > 1
        and _finite_number(row['timings'].get('predicted_ms'))
        and row['timings']['predicted_ms'] > 0
        and row['timings']['predicted_ms'] / 1000 > 0
        and row['timings']['predicted_ms'] / 1000 <= row['elapsed_s']
        for row in group
    )
    has_prefill = has_engine_decode and all(
        _finite_number(row['timings'].get('prompt_ms'))
        and row['timings']['prompt_ms'] > 0
        and row['timings']['prompt_ms'] / 1000 > 0
        and row['timings']['prompt_ms'] / 1000 <= row['elapsed_s']
        for row in group
    )

    request_rows = []
    for row in group:
        item: dict[str, Any] = {'e2e_output_tok_s': row['output_tokens'] / row['elapsed_s']}
        if has_ttft:
            item['first_nonempty_event_s'] = row['ttft_s']
        if has_engine_decode:
            item['engine_decode_tok_s'] = (row['output_tokens'] - 1) / (row['timings']['predicted_ms'] / 1000)
        if has_prefill:
            item['engine_prefill_tok_s'] = row['timings']['prompt_n'] / (row['timings']['prompt_ms'] / 1000)
        request_rows.append(item)

    out: dict[str, Any] = {
        'request': benchmark.get('benchmark') or perf_cfg['request_id'],
        'aggregate_e2e_output_tok_s': sum(row['output_tokens'] for row in group) / duration,
        'requests': request_rows,
    }
    if has_engine_decode:
        decode_seconds = sum(row['timings']['predicted_ms'] / 1000 for row in group)
        if _finite_number(decode_seconds) and decode_seconds > 0:
            out['aggregate_engine_decode_tok_s'] = sum(row['output_tokens'] - 1 for row in group) / decode_seconds
    if has_prefill:
        prefill_seconds = sum(row['timings']['prompt_ms'] / 1000 for row in group)
        if _finite_number(prefill_seconds) and prefill_seconds > 0:
            out['aggregate_engine_prefill_tok_s'] = sum(row['timings']['prompt_n'] for row in group) / prefill_seconds
    out['tool_metrics'] = _benchy_metrics(run_dir, benchmark, perf_cfg, len(group))
    return out



def _benchy_metrics(run_dir, benchmark, perf_cfg, count):
    """Read actual llama-benchy 0.4 samples after the request window is verified."""
    path = run_dir / 'bench' / str(benchmark.get('benchmark')) / 'result.json'
    try:
        data = _read_json(path)
        rows = data.get('benchmarks') or []
        if data.get('version') != '0.4.0' or len(rows) != 1:
            return {}
        row = rows[0]
        expected = {'prompt_size': perf_cfg.get('tool_prompt_tokens', perf_cfg['prompt_tokens']), 'response_size': perf_cfg['output_tokens'],
                    'context_size': 0, 'concurrency': 1}
        if row.get('is_context_prefill_phase') is not False or any(
                type(row.get(key)) is not int or row[key] != value for key, value in expected.items() if value is not None):
            return {}
        metrics = {}
        for name, field in [('llama_benchy_prefill_tok_s', 'pp_throughput'),
                            ('llama_benchy_decode_tok_s', 'tg_throughput'),
                            ('llama_benchy_ttft_ms', 'e2e_ttft')]:
            summary = row.get(field) or {}
            values = summary.get('values')
            if (not isinstance(values, list) or len(values) != count
                    or not all(_finite_number(value) and value > 0 for value in values)
                    or not _finite_number(summary.get('mean'))
                    or not math.isclose(statistics.mean(values), summary['mean'], rel_tol=1e-8, abs_tol=1e-9)):
                return {}
            metrics[name] = {'value': summary['mean'], 'samples': values, 'statistic': 'mean',
                             'request': benchmark['benchmark']}
        return metrics
    except (OSError, ValueError, TypeError, KeyError):
        return {}


def _profile_complete(run, report):
    """A declaration of completion cannot substitute for a captured CUDA trace."""
    if (not isinstance(report, dict) or report.get('status') != 'completed'
            or report.get('comparable') is not False):
        return False
    trace, database, summary_path = (run / 'nsys' / name for name in
                                     ('profile.nsys-rep', 'profile.sqlite', 'profile_summary.json'))
    try:
        if any(path.is_symlink() or not path.is_file() or path.stat().st_size == 0
               for path in (trace, database, summary_path)):
            return False
        with database.open('rb') as stream:
            if stream.read(16) != b'SQLite format 3\0':
                return False
        with sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True) as db:
            if not db.execute('SELECT 1 FROM CUPTI_ACTIVITY_KIND_KERNEL WHERE end > start LIMIT 1').fetchone():
                return False
        summary = _read_json(summary_path)
        windows = summary.get('windows') or {}
        if (not isinstance(windows, dict) or summary.get('clock') not in
                {'TARGET_INFO_SESSION_START_TIME', 'server launch time (approximate)'}):
            return False
        requests = report.get('profile')
        if not isinstance(requests, list) or not requests:
            return False
        labels = set()
        for row in requests:
            if not isinstance(row, dict) or row.get('ok') is not True:
                return False
            label = row.get('label')
            times = [row.get(key) for key in ('t0', 't_first', 't_last', 't1')]
            if (not isinstance(label, str) or not label.strip() or label in labels
                    or not all(_finite_number(value) for value in times)
                    or not 0 < times[0] < times[1] <= times[2] <= times[3]
                    or type(row.get('tokens')) is not int or row['tokens'] < 1
                    or (row['tokens'] > 1 and times[2] <= times[1])):
                return False
            labels.add(label)
            # profile.analyze names each measured interval "<request> <phase>".
            # A one-token response may have no post-first-token decode interval.
            phases = ['prefill'] + (['decode'] if times[2] > times[1] else [])
            for phase in phases:
                window = windows.get(f'{label} {phase}')
                if (not isinstance(window, dict) or not _finite_number(window.get('kernels'))
                        or window['kernels'] <= 0):
                    return False
        return True
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return False


def _quality_window(run_dir: Path, benchmark: dict[str, Any], kind: str, policy: dict[str, Any] | None = None) -> dict[str, Any]:
    """Cross-check quality/determinism benchmark scores against raw requests."""
    from .benchmarks import scores as tool_scores

    pol = policy or _contract_policy(None)
    name = benchmark['benchmark']
    cfg = pol[kind]
    max_tokens = cfg['max_tokens']
    expected_temp = cfg['temperature']
    req_cache_false = cfg['require_cache_prompt_false']
    if kind == 'ruler':
        require_natural_stop = not cfg['allow_truncation']
    else:
        require_natural_stop = cfg['natural_stop']

    start, end = benchmark.get('t_start'), benchmark.get('t_end')
    path = run_dir / 'requests.jsonl'
    if not (_finite_number(start) and _finite_number(end) and end > start and path.is_file()):
        return {}
    rows = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]
    if any(not isinstance(row, dict) or not _finite_number(row.get('t_send_unix')) for row in rows):
        return {}
    group = [row for row in rows if start <= row['t_send_unix'] <= end]
    if not group or len({row.get('request_id') for row in group}) != len(group):
        return {}
    allowed_finish = {'stop'} if require_natural_stop else {'stop', 'length'}
    for row in group:
        body = row.get('request')
        req_max = body.get('max_tokens') if isinstance(body, dict) else None
        if (not isinstance(body, dict) or row.get('ok') is not True
                or row.get('http_status') != 200 or row.get('error')
                or row.get('finish_reason') not in allowed_finish
                or not _finite_number(row.get('elapsed_s')) or row['elapsed_s'] <= 0
                or not _finite_number(row.get('t_done_unix')) or row['t_done_unix'] > end
                or row['t_done_unix'] <= row['t_send_unix']
                or not _finite_number(row.get('input_tokens')) or row['input_tokens'] <= 0
                or not _finite_number(req_max) or req_max <= 0
                or (max_tokens is not None and req_max != max_tokens)
                or not _finite_number(row.get('output_tokens')) or not 0 < row['output_tokens'] <= req_max
                or not _cache_prompt_ok(body, req_cache_false)
                or not _finite_number(body.get('temperature')) or body['temperature'] != expected_temp):
            return {}
    scores = benchmark.get('scores')
    raw_scores = tool_scores(name, str(run_dir / 'bench' / name))
    if not isinstance(scores, dict) or not isinstance(raw_scores, dict):
        return {}

    def score(key: str) -> bool:
        value = scores.get(key)
        return (_finite_number(value) and 0 <= value <= 1
                and _finite_number(raw_scores.get(key)) and raw_scores[key] == value)

    if kind == 'gsm8k':
        expected_count = cfg['questions']
        if expected_count is not None and len(group) != expected_count:
            return {}
        count = len(group)
        key = 'gsm8k exact_match,strict-match'
        prompts = [row['request'].get('prompt') or row['request'].get('messages') for row in group]
        if (not score(key) or any(not prompt for prompt in prompts)
                or len({_canonical_json(prompt) for prompt in prompts}) != count):
            return {}
        # lm-eval versions differ: sample_len may be absent, but an explicit
        # contradictory count is never replaced by a count inferred from requests.
        for values in (scores, raw_scores):
            if 'gsm8k sample_len' in values and (not _finite_number(values['gsm8k sample_len'])
                                                or values['gsm8k sample_len'] != count):
                return {}
        for result in (run_dir / 'bench' / name).rglob('results_*.json'):
            samples = (_read_json(result).get('n-samples') or {}).get('gsm8k')
            if samples is not None and (not isinstance(samples, dict)
                    or not _finite_number(samples.get('effective')) or samples['effective'] != count):
                return {}
        return {**benchmark, 'scores': {key: scores[key], 'gsm8k sample_len': count}}

    if kind == 'ruler':
        min_in, max_in = cfg['min_input_tokens'], cfg['max_input_tokens']
        expected_stop = cfg['stop']
        allow_trunc = cfg['allow_truncation']
        expected_tasks = cfg['tasks']

        if cfg['match_frozen_prompts']:
            inputs_path = Path(cfg['inputs_file']) if cfg['inputs_file'] else (Path(__file__).with_name('data') / 'compact-ruler-inputs.jsonl')
            if not inputs_path.is_file():
                return {}
            tasks = {row['prompt']: row['task'] for row in
                     (json.loads(line) for line in inputs_path.read_text(encoding='utf-8').splitlines() if line.strip())}
            if expected_tasks is not None and len(group) != len(expected_tasks):
                return {}
            observed: set[str] = set()
            for row in group:
                body = row['request']
                task = tasks.get(body.get('prompt')) if isinstance(body.get('prompt'), str) else None
                if (task is None or task in observed
                        or (expected_tasks is not None and task not in expected_tasks)
                        or (min_in is not None and row['input_tokens'] < min_in)
                        or (max_in is not None and row['input_tokens'] > max_in)
                        or (expected_stop is not None and body.get('stop') != expected_stop)
                        or not score(f'{task} selected_sample_match')
                        or not _finite_number(raw_scores.get(f'{task} actual_input_tokens'))
                        or raw_scores[f'{task} actual_input_tokens'] != row['input_tokens']
                        or (not allow_trunc and raw_scores.get(f'{task} truncated') != 0)):
                    return {}
                observed.add(task)
            if expected_tasks is not None and observed != set(expected_tasks):
                return {}
            return {**benchmark, 'scores': {f'{task} selected_sample_match': scores[f'{task} selected_sample_match']
                                           for task in sorted(observed)}}

        # Native lm-eval RULER reports one 0..1 metric per sequence length;
        # unselected lengths are -1. Only the contract's explicit length is used.
        native_length = cfg.get('max_seq_len')
        metric = str(native_length) if native_length is not None else 'selected_sample_match'
        suffix = ' ' + metric
        task_names = list(expected_tasks) if expected_tasks is not None else sorted(
            k[:-len(suffix)] for k in raw_scores if k.endswith(suffix)
        )
        if native_length is not None:
            result_files = list((run_dir / 'bench' / name).rglob('results_*.json'))
            if len(result_files) != 1:
                return {}
            native_result = _read_json(result_files[0])
            counts = native_result.get('n-samples') or {}
            for task in task_names:
                count = counts.get(task) or {}
                value = (native_result.get('results', {}).get(task) or {}).get(metric + ',none')
                if (not _finite_number(count.get('effective')) or count['effective'] != 1
                        or not _finite_number(value) or not 0 <= value <= 1):
                    return {}
        if not task_names or len(group) != len(task_names):
            return {}
        for row in group:
            body = row['request']
            if (not (body.get('prompt') or body.get('messages'))
                    or (min_in is not None and row['input_tokens'] < min_in)
                    or (max_in is not None and row['input_tokens'] > max_in)
                    or (expected_stop is not None and body.get('stop') != expected_stop)):
                return {}
        recorded_tokens: list[int | float] = []
        for task in task_names:
            if not score(f'{task} {metric}'):
                return {}
            if not allow_trunc and f'{task} truncated' in raw_scores and raw_scores[f'{task} truncated'] != 0:
                return {}
            if f'{task} actual_input_tokens' in raw_scores:
                tok = raw_scores[f'{task} actual_input_tokens']
                if not _finite_number(tok):
                    return {}
                recorded_tokens.append(tok)
        if recorded_tokens and sorted(recorded_tokens) != sorted(row['input_tokens'] for row in group):
            return {}
        return {**benchmark, 'scores': {f'{task} {metric}': scores[f'{task} {metric}']
                                       for task in sorted(task_names)}}

    # kind == 'determinism'
    key = 'determinism_score_mean'
    if not score(key):
        return {}
    expected_prompts = cfg['prompts']
    if expected_prompts is None:
        raw_p = raw_scores.get('prompts')
        if not _finite_number(raw_p) or int(raw_p) != raw_p or raw_p < 1:
            return {}
        expected_prompts = int(raw_p)
    if any(not _finite_number(values.get('prompts')) or values['prompts'] != expected_prompts
           for values in (scores, raw_scores)):
        return {}
    expected_repeats = cfg['repeats']
    if expected_repeats is None:
        if len(group) % expected_prompts != 0 or len(group) // expected_prompts < 2:
            return {}
        expected_repeats = len(group) // expected_prompts
    if len(group) != expected_prompts * expected_repeats:
        return {}

    buckets: dict[str, list[dict[str, Any]]] = {}
    for row in group:
        body = row['request']
        if (cfg['seed'] is not None and (not _finite_number(body.get('seed')) or body['seed'] != cfg['seed'])):
            return {}
        if (cfg['reasoning_effort'] is not None and body.get('reasoning_effort') != cfg['reasoning_effort']):
            return {}
        if not (body.get('prompt') or body.get('messages')):
            return {}
        if not isinstance(row.get('text'), str) or not row['text']:
            return {}
        buckets.setdefault(_canonical_json(body), []).append(row)
    if len(buckets) != expected_prompts or any(len(items) != expected_repeats for items in buckets.values()):
        return {}
    if scores[key] == 1 and any(len({item['text'] for item in items}) != 1 for items in buckets.values()):
        return {}
    return benchmark


def _standard_selection(bundle_dir: Path, handoff: dict[str, Any], policy: dict[str, Any] | None = None) -> tuple[dict[str, Any], set[str]]:
    """Read standard pack output without inventing a curated baseline selection."""
    pol = policy or _contract_policy(None)
    quality_names = {
        pol['gsm8k']['request_id']: 'gsm8k',
        pol['ruler']['request_id']: 'ruler',
        pol['determinism']['request_id']: 'determinism',
    }
    perf_ids = pol['performance']['request_ids']

    benchmarks: dict[str, list[tuple[Path, dict[str, Any], str]]] = {}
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
            if not isinstance(benchmark, dict):
                continue
            name = benchmark.get('benchmark')
            if not isinstance(name, str):
                continue
            if name in quality_names:
                kind = quality_names[name]
                benchmarks.setdefault(kind, []).append((run_dir, benchmark, name))
            elif (benchmark.get('outcome') == 'ok' and (name in perf_ids
                  or (name.startswith('llama_benchy') and not name.endswith(('_warmup', '_probe'))))):
                performance_windows.append((run_dir, benchmark))
    # Repeated sources cannot be assigned an unambiguous workload by name alone.
    selected_benchmarks = {}
    validated_windows = {}
    for kind, rows in benchmarks.items():
        if len(rows) != 1:
            continue
        run_dir, bench, bench_name = rows[0]
        if bench.get('outcome') != 'ok':
            continue
        validated = _quality_window(run_dir, bench, kind, pol)
        if validated:
            selected_benchmarks[bench_name] = validated
            validated_windows[bench_name] = (run_dir, bench)
    selection: dict[str, Any] = {'benchmarks': selected_benchmarks}
    truncation = _formal_truncation(validated_windows, pol.get('truncation_requests'))
    if truncation:
        selection['truncation'] = truncation
    if len(performance_windows) == 1:
        selection['performance'] = _performance_window(*performance_windows[0], pol)
    return selection, eligible_runs


def _formal_truncation(windows: dict[str, tuple[Path, dict[str, Any]]], scope: list[str] | None) -> dict[str, Any]:
    """Count only complete, unambiguous contract-selected quality windows."""
    if not scope or any(name not in windows for name in scope):
        return {}
    seen: set[str] = set()
    count = length = 0
    evidence = []
    for name in scope:
        run_dir, benchmark = windows[name]
        rows = [json.loads(line) for line in (run_dir / 'requests.jsonl').read_text(encoding='utf-8').splitlines() if line.strip()]
        group = [row for row in rows if benchmark['t_start'] <= row['t_send_unix'] <= benchmark['t_end']]
        other_windows = [row for row in _read_json(run_dir / 'report.json').get('benchmarks', [])
                         if isinstance(row, dict) and row != benchmark
                         and _finite_number(row.get('t_start')) and _finite_number(row.get('t_end'))]
        for row in group:
            request_id = row.get('request_id')
            if (not isinstance(request_id, str) or not request_id or request_id in seen
                    or sum(item.get('request_id') == request_id for item in rows) != 1
                    or row.get('finish_reason') not in {'stop', 'length'}
                    or any(other['t_start'] <= row['t_send_unix'] <= other['t_end'] for other in other_windows)):
                return {}
            seen.add(request_id)
            count += 1
            length += row['finish_reason'] == 'length'
        evidence.append(f'runs/{run_dir.name}/requests.jsonl')
    if not count:
        return {}
    return {'requests': count, 'length': length, 'percent': 100.0 * length / count,
            'workloads': scope, 'evidence': sorted(set(evidence))}


def _extract_bundle_metrics(
    bundle_dir: Path,
    rev4_dir: Path | None = None,
    *,
    contract_doc: dict[str, Any] | None = None,
    contract_id: str | None = None,
) -> dict[str, Any]:
    """Extract canonical metrics and check verdicts from a verified ifbench bundle."""
    pol = _contract_policy(contract_doc, contract_id)
    bundle_dir = Path(bundle_dir)
    if (bundle_dir / 'checksums.json').is_file():
        from .bundle import verify
        verification = verify(bundle_dir)
        if not verification['ok']:
            raise ValueError(f'Invalid bundle {bundle_dir}: {verification["errors"]}')
    handoff = _read_json(bundle_dir / 'handoff.json')
    selection_path = bundle_dir / 'preflight' / 'final-baseline-selection.json'
    standard_selection, eligible_runs = _standard_selection(bundle_dir, handoff, pol)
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
    perf_request = perf.get('request') or pol['performance']['request_id'] or 'pp512_tg32'
    metrics.update(perf.get('tool_metrics') or {})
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
                    'request': perf_request,
                }

    benches = selection.get('benchmarks') or {}
    gates = pol['gates']

    gsm_req = pol['gsm8k']['request_id']
    gsm_entry = benches.get(gsm_req) or benches.get('gsm8k_sample') or {}
    gsm_used_req = gsm_req if gsm_req in benches else ('gsm8k_sample' if 'gsm8k_sample' in benches else gsm_req)
    gsm = gsm_entry.get('scores') or {}
    if _finite_number(gsm.get('gsm8k exact_match,strict-match')):
        val = float(gsm['gsm8k exact_match,strict-match'])
        metrics['gsm8k_exact_match'] = {'value': val, 'samples': [val], 'statistic': 'single', 'request': gsm_used_req}
        gsm_min = gates['gsm8k_min']
        passed = (val >= gsm_min) if gsm_min is not None else (val > 0.0)
        threshold_note = f'min={gsm_min:.4f}' if gsm_min is not None else 'threshold=unfrozen (>0 baseline)'
        checks['gsm8k_gate'] = {
            'verdict': 'pass' if passed else 'fail',
            'request': gsm_used_req,
            'detail': f'GSM8K strict exact match = {val:.4f} (sample_len={gsm.get("gsm8k sample_len")}, {threshold_note})',
        }

    ruler_req = pol['ruler']['request_id']
    ruler_entry = benches.get(ruler_req) or benches.get('ruler_sample') or {}
    ruler_used_req = ruler_req if ruler_req in benches else ('ruler_sample' if 'ruler_sample' in benches else ruler_req)
    ruler = ruler_entry.get('scores') or {}
    ruler_suffix = ' ' + str(pol['ruler']['max_seq_len']) if pol['ruler'].get('max_seq_len') else ' selected_sample_match'
    ruler_values = [v for k, v in ruler.items() if k.endswith(ruler_suffix)]
    if ruler_values and all(_finite_number(value) for value in ruler_values):
        ruler_scores = [float(value) for value in ruler_values]
        mean_r = float(statistics.mean(ruler_scores))
        metrics['ruler_match'] = {'value': mean_r, 'samples': ruler_scores, 'statistic': 'mean', 'request': ruler_used_req}
        ruler_min = gates['ruler_min']
        ruler_mode = gates['ruler_mode']
        if ruler_min is not None:
            passed = all(s >= ruler_min for s in ruler_scores) if ruler_mode == 'all' else (mean_r >= ruler_min)
            threshold_note = f'min={ruler_min:.4f}, mode={ruler_mode}'
        else:
            passed = all(s > 0.0 for s in ruler_scores) if ruler_mode == 'all' else (mean_r > 0.0)
            threshold_note = f'threshold=unfrozen (>0 baseline, mode={ruler_mode})'
        checks['ruler_gate'] = {
            'verdict': 'pass' if passed else 'fail',
            'request': ruler_used_req,
            'detail': f'RULER match = {mean_r:.4f} across {len(ruler_scores)} tasks ({threshold_note})',
        }

    det_req = pol['determinism']['request_id']
    det_entry = benches.get(det_req) or benches.get('infer_check_sample') or {}
    det_used_req = det_req if det_req in benches else ('infer_check_sample' if 'infer_check_sample' in benches else det_req)
    infer = det_entry.get('scores') or {}
    if _finite_number(infer.get('determinism_score_mean')):
        det = float(infer['determinism_score_mean'])
        metrics['determinism_score'] = {'value': det, 'samples': [det], 'statistic': 'single', 'request': det_used_req}
        det_min = gates['determinism_min']
        passed = (det >= det_min) if det_min is not None else (det > 0.0)
        threshold_note = f'min={det_min:.4f}' if det_min is not None else 'threshold=unfrozen (>0 baseline)'
        checks['determinism_gate'] = {
            'verdict': 'pass' if passed else 'fail',
            'request': det_used_req,
            'detail': f'infer-check determinism = {det:.4f} (identical={infer.get("fully_identical_prompts")}/{infer.get("prompts")}, {threshold_note})',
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

    max_gpu_gib = pol['memory_budget']['max_gpu_working_set_gib']
    min_mem_gib = pol['memory_budget']['min_mem_available_gib']
    has_gpu = _finite_number(gpu_ws)
    has_mem = _finite_number(mem_min)
    if has_gpu and has_mem:
        ok_gpu = True if max_gpu_gib is None else (float(gpu_ws) <= max_gpu_gib)
        ok_mem = True if min_mem_gib is None else (float(mem_min) >= min_mem_gib)
        cap_desc = (
            f'caps: max_gpu={f"{max_gpu_gib:.2f} GiB" if max_gpu_gib is not None else "unbounded"}, '
            f'min_mem={f"{min_mem_gib:.2f} GiB" if min_mem_gib is not None else "unbounded"}'
        )
        checks['memory_budget_gate'] = {
            'verdict': 'pass' if (ok_gpu and ok_mem) else 'fail',
            'detail': f'gpu_working_set={gpu_ws} GiB, mem_available_min={mem_min} GiB ({cap_desc})',
        }
    elif has_mem and not has_gpu:
        if max_gpu_gib is None:
            ok_mem = True if min_mem_gib is None else (float(mem_min) >= min_mem_gib)
            min_desc = f'{min_mem_gib:.2f} GiB' if min_mem_gib is not None else 'unbounded'
            checks['memory_budget_gate'] = {
                'verdict': 'pass' if ok_mem else 'fail',
                'detail': f'gpu_working_set=unavailable (not constrained), mem_available_min={mem_min} GiB (min_mem={min_desc})',
            }
        elif min_mem_gib is not None and float(mem_min) < min_mem_gib:
            checks['memory_budget_gate'] = {
                'verdict': 'fail',
                'detail': f'gpu_working_set=unavailable (max_gpu={max_gpu_gib:.2f} GiB), mem_available_min={mem_min} GiB < {min_mem_gib:.2f} GiB',
            }
    elif has_gpu and not has_mem and min_mem_gib is None:
        ok_gpu = True if max_gpu_gib is None else (float(gpu_ws) <= max_gpu_gib)
        max_desc = f'{max_gpu_gib:.2f} GiB' if max_gpu_gib is not None else 'unbounded'
        checks['memory_budget_gate'] = {
            'verdict': 'pass' if ok_gpu else 'fail',
            'detail': f'gpu_working_set={gpu_ws} GiB (max_gpu={max_desc}), mem_available_min=unavailable (not constrained)',
        }

    if pol['truncation_requests'] is not None:
        # Use the raw, validated standard windows even when a curated selection
        # or a legacy summary is also present. Missing evidence stays not_run.
        selected_total = standard_selection.get('truncation')
    else:
        trunc = measured(rev4_summary, 'L1.truncation_rate')
        selected = trunc.get('selected') if isinstance(trunc, dict) else None
        selected_total = selected.get('total') if isinstance(selected, dict) else None
    if isinstance(selected_total, dict) and _finite_number(selected_total.get('percent')):
        pct = float(selected_total['percent'])
        max_pct = gates['truncation_max_percent']
        checks['zero_truncation_gate'] = {
            'verdict': 'pass' if pct <= max_pct else 'fail',
            'detail': f'selected formal truncation={selected_total.get("length", 0)}/{selected_total.get("requests", 0)} ({pct:.2f}%, max={max_pct:.2f}%)',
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
                    'statistic': 'max', 'request': perf_request,
                }

    # A single-arm capture is evidence, not a model-to-model probability comparison.
    captures = []
    for rid in sorted(eligible_runs):
        run = bundle_dir / 'runs' / rid
        run_report = _read_json(run / 'report.json')
        token_run = next((row for row in run_report.get('benchmarks', []) if row.get('benchmark') == 'token_probs'), None)
        path = run / 'token_probs.jsonl'
        if token_run is None or not path.is_file():
            continue
        rows = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]
        valid = []
        for row in rows:
            top = row.get('top_logprobs') if isinstance(row, dict) else None
            valid.append(isinstance(top, list) and bool(top) and not row.get('error') and all(
                isinstance(position, dict) and bool(position)
                and all(isinstance(token, str) and _finite_number(value) for token, value in position.items())
                for position in top))
        captures.append((token_run, rows, valid))
    if len(captures) == 1:
        token_run, rows, valid = captures[0]
        token_request = next((row for row in ((contract_doc or {}).get('workload') or {}).get('requests', [])
                              if row.get('id') == 'token_probs'), {})
        params = token_request.get('params') or {}
        expected = _positive_int(params.get('n_prompts')) or _positive_int(params.get('prompts'))
        complete = bool(rows) and all(valid) and token_run.get('outcome') == 'ok' and (expected is None or len(rows) == expected)
        metrics['token_probs_recorded'] = {'value': sum(valid), 'samples': [sum(valid)], 'statistic': 'single', 'request': 'token_probs'}
        checks['token_probs_capture_gate'] = {'verdict': 'pass' if complete else 'fail', 'request': 'token_probs',
            'detail': f'Valid probability captures: {sum(valid)}/{len(rows)}; independent capture only, no cross-model comparison.'}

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
                    and isinstance(profiler, dict) and profiler.get('tool') == 'Nsight Systems'
                    and _profile_complete(run, profile_report)):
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
        'profile': (contract_doc.get('target') or {}).get('profile', 'unknown'),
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

    contract_id = (package.get('contract') or {}).get('id') or contract_doc.get('contract_id')
    if limits is not None:
        report_limits = list(limits)
    elif contract_id == 'muse-nvfp4-spark-v2':
        report_limits = [
            'Compact text-only baseline sample; does not cover full benchmark suites or multimodal workloads.',
            'Native llama.cpp lacks T3 counters (L3.step_phase_split, L4.expert_selection, M.expert_tier_share, L5.fastpath_fallback_rate).',
        ]
    else:
        excludes = [str(item) for item in ((contract_doc.get('scope') or {}).get('excludes') or []) if str(item).strip()]
        report_limits = list(excludes) if excludes else [
            'Evaluation scope and exclusions follow the bound factory contract.',
        ]
        report_limits.append(
            'Uninstrumented engine-internal counters and optional metrics are reported as unavailable or not_applicable rather than fabricated.'
        )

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
        'limits': report_limits,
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
        profiled = row.get('profiler_attached') is True
        if row.get('status') != 'completed' or (not profiled and row.get('comparable') is not True):
            continue
        rid = row.get('run_id')
        run = (bundle / 'runs' / str(rid)).resolve()
        if not rid or not run.is_relative_to((bundle / 'runs').resolve()):
            raise ValueError('Unsafe run identity path')
        manifest = _read_json(run / 'manifest.json')
        report = _read_json(run / 'report.json')
        if report.get('status') != 'completed':
            continue
        if profiled:
            if report.get('comparable') is not False or not manifest.get('profiler'):
                raise ValueError(f'{arm}: profile identity has inconsistent execution semantics')
        elif report.get('comparable') is not True or report.get('profile') is not None or manifest.get('profiler'):
            continue
        else:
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
            if files:
                expected_map = {filename(f['name']): f.get('sha256') for f in files}
                if set(observed) != set(expected_map) or any(
                    sha is not None and observed[fname] != sha
                    for fname, sha in expected_map.items()
                ):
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



@contextmanager
def _sealed_launch_environment(package, config_path):
    """Apply the sealed single-arm launch environment while the runner owns it."""
    release = (package.get('release') or {}).get('document') or {}
    launch = (release.get('launch') or {}).get('arms') or {}
    arms = list(package['lab_task']['arms'])
    env = {}
    if release:
        if len(arms) != 1 or arms[0] not in launch:
            raise ValueError('Live ifbench requires the sealed single-arm launch')
        env = launch[arms[0]].get('env') or {}
        if not isinstance(env, dict) or any(not isinstance(k, str) or not isinstance(v, str)
                                            or '\0' in k + v or '=' in k for k, v in env.items()):
            raise ValueError('Invalid sealed launch environment')
    previous = {key: os.environ.get(key) for key in env}
    os.environ.update(env)
    try:
        expected = ((release.get('engine') or {}).get('executable') or {}).get('sha256')
        if expected:
            from .run import load
            from .bundle import digest
            command = load(config_path)['server']['command']
            argv = shlex.split(command) if isinstance(command, str) else command
            executable = shutil.which(argv[0]) if argv else None
            if not executable or not Path(executable).is_file() or digest(Path(executable)) != expected:
                raise ValueError('Configured ifbench executable differs from the sealed release')
        yield hashlib.sha256(_canonical_json(env).encode()).hexdigest()
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _evidence_zip(bundles, target):
    """Return only bounded regular evidence files; never follow external links."""
    maximum = int(os.environ.get('FACTORY_LAB_IFBENCH_EVIDENCE_MAX_BYTES', str(256 << 20)))
    entries, total = [], 0
    for arm, root in bundles.items():
        root = root.resolve()
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', arm):
            raise ValueError('Unsafe evidence arm name')
        for path in sorted(root.rglob('*')):
            if path.is_symlink() or not path.resolve().is_relative_to(root):
                raise ValueError('ifbench evidence contains an unsafe link')
            if path.is_file():
                total += path.stat().st_size
                if total > maximum:
                    raise ValueError('ifbench evidence exceeds the host attachment budget')
                entries.append((path, arm + '/' + path.relative_to(root).as_posix()))
    # Source archives may normalize mtimes to the Unix epoch, before ZIP's range.
    with zipfile.ZipFile(target, 'w', compression=zipfile.ZIP_DEFLATED, strict_timestamps=False) as archive:
        for path, name in entries:
            archive.write(path, name)


def _execution_plan(bundles, package, live, launch_env_sha256=None):
    """Compact allowlisted identities and actual tool outcomes, never commands or prompts."""
    doc = package['contract']['document']
    extension = (doc.get('extensions') or {}).get('factory.ifbench') or {}
    plan = {'schema': 'factory.lab-execution/1', 'package_id': package.get('package_id'),
            'contract_sha256': package.get('contract', {}).get('sha256'),
            'evidence_mode': 'live' if live else 'imported',
            'execution_mode': extension.get('execution_mode', 'ifbench_server'),
            'launch_env_sha256': launch_env_sha256, 'subjects': [], 'benchmarks': []}
    gpu = None
    if live:
        try:
            gpu = subprocess.check_output(['nvidia-smi', '--query-gpu=name', '--format=csv,noheader'],
                                          text=True, timeout=5).strip()[:160]
        except (OSError, subprocess.SubprocessError):
            pass
    requests = {row['id']: row.get('params') or {} for row in (doc.get('workload') or {}).get('requests', [])}
    numeric = {'prompt_tokens', 'rendered_prompt_tokens', 'n_predict', 'max_tokens', 'repeats', 'runs', 'questions',
               'sample_count', 'context', 'max_seq_len', 'num_prompts'}
    for arm, root in bundles.items():
        for entry in _read_json(root / 'handoff.json').get('runs', []):
            rid = entry.get('run_id')
            if not isinstance(rid, str) or Path(rid).name != rid:
                raise ValueError('Unsafe execution-plan run identity')
            run = root / 'runs' / rid
            manifest, report = _read_json(run / 'manifest.json'), _read_json(run / 'report.json')
            engine, environment = manifest.get('engine') or {}, manifest.get('environment') or {}
            hashes = (manifest.get('checkpoint') or {}).get('sha256') or {}
            plan['subjects'].append({'arm': arm, 'run_id': rid, 'source': 'runner-reported manifest',
                'model_files': [{'name': str(name).replace('\\', '/').rsplit('/', 1)[-1], 'sha256': value}
                                for name, value in hashes.items()],
                'engine': {key: engine.get(key) for key in ('name', 'image', 'executable_sha256')},
                'hardware': {'gpu': environment.get('gpu') or gpu, 'driver': environment.get('driver'),
                             'arch': environment.get('arch')}})
            evidence = f'ifbench-evidence.zip#{arm}/runs/{rid}/'
            raw_path = run / 'requests.jsonl'
            raw = [_read for line in raw_path.read_text(encoding='utf-8').splitlines() if line.strip()
                   if isinstance((_read := json.loads(line)), dict)] if raw_path.is_file() else []
            for row in report.get('benchmarks') or []:
                name = row.get('benchmark')
                command = row.get('command') or ''
                try:
                    argv = shlex.split(command)
                except ValueError:
                    argv = []
                executable = Path(argv[0]).name if argv else None
                if executable in ('llama-benchy', 'lm-eval', 'infer-check'):
                    tool = executable
                elif any(Path(arg).name == 'infer_check_launcher.py' for arg in argv):
                    tool = 'infer-check'
                elif any(Path(arg).name == 'compact_workloads.py' for arg in argv):
                    tool = 'compact_workloads:' + ('ruler' if 'ruler' in argv else 'performance')
                elif name == 'token_probs':
                    tool = 'ifbench token probabilities'
                else:
                    tool = 'unknown'
                start, end = row.get('t_start'), row.get('t_end')
                captured = [r for r in raw if _finite_number(start) and _finite_number(end)
                            and _finite_number(r.get('t_send_unix')) and start <= r['t_send_unix'] <= end]
                if name == 'token_probs' and (run / 'token_probs.jsonl').is_file():
                    captured = [json.loads(line) for line in (run / 'token_probs.jsonl').read_text(encoding='utf-8').splitlines() if line.strip()]
                plan['benchmarks'].append({'arm': arm, 'run_id': rid, 'benchmark': name, 'tool': tool,
                    'status': row.get('outcome', 'unknown'), 'sample_count': len(captured) if captured else None,
                    'diagnostic_only': bool(manifest.get('profiler')), 'evidence': evidence + 'report.json',
                    'requested_parameters': {key: value for key, value in requests.get(name, {}).items()
                                             if key in numeric and _finite_number(value)}})
            if manifest.get('profiler'):
                complete = (report.get('status') == 'completed' and report.get('comparable') is False
                            and _profile_complete(run, report))
                plan['benchmarks'].append({'arm': arm, 'run_id': rid, 'benchmark': 'nsys_profile',
                    'tool': 'Nsight Systems', 'status': 'completed' if complete else 'unavailable',
                    'sample_count': len(report.get('profile') or []), 'diagnostic_only': True,
                    'evidence': evidence + 'nsys/profile.nsys-rep'})
    return plan


def _measurement_record(report, plan, sol_measurements):
    rows = []
    terms = {'engine_decode_tok_s': 'decode_rate', 'engine_prefill_tok_s': 'prefill_rate',
             'client_ttft_ms': 'ttft', 'llama_benchy_decode_tok_s': 'decode_rate',
             'llama_benchy_prefill_tok_s': 'prefill_rate', 'llama_benchy_ttft_ms': 'ttft'}
    for index, row in enumerate(report['results']):
        if row['metric'] == 'sol_kernel_latency_ms':
            continue
        samples = row.get('samples') or [row['value']]
        rows.append({'test_id': row['test_id'], 'arm': row['arm'], 'workload': row.get('request'),
                     'original_metric': row['metric'], 'unified_metric': terms.get(row['metric'], row['metric']),
                     'value': row['value'], 'unit': row.get('unit'), 'aggregation': row.get('statistic'),
                     'sample_count': len(samples), 'samples': samples, 'measurement_status': 'measured',
                     'timing_source': 'llama_benchy_official' if row['metric'].startswith('llama_benchy_') else 'ifbench_verified_bundle',
                     'boundary': 'ifbench_unprofiled_tool_window', 'memory_pool': None,
                     'report_pointer': f'/body/results/{index}'})
    rows.extend(sol_measurements)
    subject = next(iter(plan['subjects']), {})
    files = subject.get('model_files') or []
    hardware = subject.get('hardware') or {}
    return {'schema': 'factory.lab-measurement-record/1',
            'run_context': {'model': ','.join(row['name'] for row in files) or None,
                            'hardware': hardware.get('gpu'), 'environment': plan['execution_mode'],
                            'outcome': report['outcome']}, 'measurements': rows}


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
    profile_set_name: str | None = None,
) -> dict[str, Any]:
    """Execute the CommandAdapter contract: read package, write report.json + files/."""
    package = _read_json(package_path)
    contract_doc = package['contract']['document']
    extensions = contract_doc.get('extensions') or {}
    sol_spec = extensions.get('factory.sol-execbench')
    ifb_ext = extensions.get('factory.ifbench') or {}
    profile_set_name = profile_set_name or ifb_ext.get('profile_set')
    combined = sol_spec is not None or profile_set_name is not None
    control_plan = (package['lab_task'].get('extensions') or {}).get('factory.lab-control')
    allowed_deliverables = {'ifbench_summary.json', 'report.json'}
    if combined:
        allowed_deliverables.update({'ifbench-evidence.zip', 'evaluation-plan.json', 'measurement-record.json',
                                     'sol-execbench.json', 'sol-execbench-evidence.zip'})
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
    if (contract_doc.get('schema') != 'factory.contract/2'
            and contract_id != 'muse-nvfp4-spark-v2'
            and 'factory.ifbench' not in (contract_doc.get('extensions') or {})):
        raise ValueError(
            'This adapter requires a factory.contract/2 document, muse-nvfp4-spark-v2, '
            'or a contract declaring extensions.factory.ifbench'
        )
    policy = _contract_policy(contract_doc, contract_id)
    if sol_spec is not None:
        from deploy.lab_agent.sol_lab import normalize_submission, is_sol_test
        sol_spec = normalize_submission(sol_spec)
        if len(task_arms) != 1:
            raise ValueError('SOL-ExecBench requires exactly one submitted arm')
        if any(test.get('arms') != task_arms for test in package['lab_task']['tests'] if is_sol_test(test)):
            raise ValueError('SOL tests differ from the submitted arm')
    if profile_set_name and (config_path is None or bundle_dir is not None or bundles):
        raise ValueError('A requested profile_set requires a live ifbench config without imported bundles')
    if config_path is not None:
        if not isinstance(set_name, str) or not set_name.strip():
            raise ValueError('Live lab adapter requires a nonempty --set name')
        allowed_sets = policy['allowed_sets']
        if allowed_sets is not None and set_name not in allowed_sets:
            if allowed_sets == {'compact'}:
                raise ValueError('Live lab adapter supports --set compact only; use standalone ifbench for other sets')
            raise ValueError(
                f'Live lab adapter set {set_name!r} is not allowed by contract; allowed sets: '
                + ', '.join(sorted(allowed_sets))
            )
    if config_path is not None and ifb_ext.get('config_sha256'):
        from .bundle import digest
        if digest(Path(config_path)) != ifb_ext['config_sha256']:
            raise ValueError('ifbench config differs from its sealed digest')
    if profile_set_name:
        from .run import load
        cfg = load(config_path)
        selected = cfg.get('sets') or {}
        if (profile_set_name == set_name or selected.get(profile_set_name, {}).get('profile') is not True
                or selected.get(set_name, {}).get('profile')):
            raise ValueError('profile_set must select a separate profiling pass after an unprofiled set')
        if policy['allowed_sets'] is not None and profile_set_name not in policy['allowed_sets']:
            raise ValueError('profile_set is not allowed by the sealed contract')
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

    live = not bundles and bundle_dir is None and config_path is not None
    launch_env_sha256 = None
    if live:
        from .bundle import pack
        from .run import run as run_ifbench
        from .engine import execution_budget
        run_root = out / 'ifbench-runs'
        run_root.mkdir(parents=True, exist_ok=True)
        budget = (package['lab_task'].get('constraints') or {}).get('wall_clock_s', 6 * 3600)
        with _sealed_launch_environment(package, config_path) as launch_env_sha256, execution_budget(budget):
            run_ifbench(str(config_path), set_name, str(run_root))
            if profile_set_name:
                run_ifbench(str(config_path), profile_set_name, str(run_root))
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
        arm: _extract_bundle_metrics(
            path,
            rev4_dir=supplements.get(arm),
            contract_doc=contract_doc,
            contract_id=contract_id,
        )
        for arm, path in bundles.items()
    }
    report_package = copy.deepcopy(package)
    if sol_spec is not None:
        report_package['lab_task']['tests'] = [test for test in package['lab_task']['tests'] if not is_sol_test(test)]
    report = build_lab_report(report_package, extracted_by_arm=extracted_by_arm)
    files_dir.mkdir(parents=True, exist_ok=True)
    if combined:
        plan = _execution_plan(bundles, package, live, launch_env_sha256)
        _evidence_zip(bundles, files_dir / 'ifbench-evidence.zip')
        sol_measurements = []
        if sol_spec is not None:
            from deploy.lab_agent.sol_lab import execute
            sol = execute(sol_spec, out / 'sol-execbench', files_dir, package['lab_task'])
            for field in ('results', 'checks', 'not_run', 'limits'):
                report[field].extend(sol[field])
            sol_measurements = sol['measurements']
            report['summary'] += '; ' + sol['summary']
            result = sol['result']
            plan['benchmarks'].append({'arm': task_arms[0], 'benchmark': 'SOL-ExecBench', 'tool': 'sol-execbench',
                'status': result.get('status'), 'workload_count': len(sol_spec['workloads']),
                'definition': sol_spec['definition']['name'], 'solution': sol_spec['solution']['name'],
                'diagnostic_only': False, 'scope': 'standalone_kernel', 'evidence': 'sol-execbench.json'})
        if any(check.get('verdict') == 'fail' for check in report['checks']):
            report['outcome'] = 'failed'
        elif report['not_run'] or any(check.get('verdict') == 'not_run' for check in report['checks']):
            report['outcome'] = 'partial'
        report['summary'] = f"Combined Lab outcome={report['outcome']}; " + report['summary']
        for section in report.get('sections', {}):
            report['sections'][section] = report['summary']
        report.setdefault('limits', []).append('Nsight profiling is a separate diagnostic pass; its timings are excluded from speed metrics.')
        report['setup']['ended_at'] = datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')
        (files_dir / 'evaluation-plan.json').write_text(json.dumps(plan, indent=2) + '\n', encoding='utf-8')
        record = _measurement_record(report, plan, sol_measurements)
        (files_dir / 'measurement-record.json').write_text(json.dumps(record, indent=2) + '\n', encoding='utf-8')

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
        if name not in {'report.json', 'control-evidence.json', 'ifbench_summary.json'}:
            continue  # Written above by the corresponding evaluator/evidence producer.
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
    parser.add_argument('--profile-set', dest='profile_set_name', help='Separate profiling set in the same sealed config')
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
            profile_set_name=args.profile_set_name,
        )
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

"""Data contracts, capability statuses, IE/h metrics, and cross-loop lineage for the 3-Loop Cockpit.

Schema IDs:
- ``factory.cockpit-snapshot/1``: top-level telemetry snapshot across Factory (Loop 1), Lab (Loop 2), and RSI (Loop 3)
- ``factory.cockpit-lineage/1``: cross-loop lineage graph & timeline for any Factory/Lab/RSI identifier
- ``factory.cockpit-slots/1``: extension slot registry listing
- ``factory.cockpit-slot-result/1``: standardized invocation response / 501 contract descriptor
"""
from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
import math
import time
from typing import Any

from .benchmark_evidence import client_stream, observed, receipt_model, receipt_target, target_name

SCHEMA_SNAPSHOT = 'factory.cockpit-snapshot/1'
SCHEMA_LINEAGE = 'factory.cockpit-lineage/1'
SCHEMA_SLOTS = 'factory.cockpit-slots/1'
SCHEMA_SLOT_RESULT = 'factory.cockpit-slot-result/1'
SCHEMA_LIVE_BENCHMARK = 'factory.cockpit-live-benchmark/1'

DEFAULT_ROOFLINE = {
    'score_pct': 100.0,
    'label': 'Hardware & Product Theoretical Roofline',
    'hardware_profile': 'hw/dgx-spark',
    'hardware_label': 'NVIDIA DGX Spark GB10 (arm64 · Blackwell · CUDA 13.0 · 127.25 GiB Unified RAM)',
    'dimension_ceilings': {
        'decode': {'label': 'Decode Throughput', 'unit': 'tok/s', 'ceiling': 54.8, 'higher_better': True},
        'ttft': {'label': 'Client TTFT', 'unit': 'ms', 'ceiling': 102.0, 'higher_better': False},
        'mem': {'label': 'Peak Memory (cgroup v2)', 'unit': 'GiB', 'ceiling': 108.0, 'higher_better': False},
        'quality': {'label': 'Quality & Exactness', 'unit': '%', 'ceiling': 100.0, 'higher_better': True},
        'p99': {'label': 'P99 & Stability', 'unit': 'ms', 'ceiling': 14.5, 'higher_better': False},
    },
}


class CapabilityStatus(str, Enum):
    """First-class availability state for every loop, panel, and future extension slot."""

    LIVE = 'live'
    DEGRADED_FILE_FALLBACK = 'degraded_file_fallback'
    DEGRADED_OFFLINE = 'degraded_offline'
    CLI_ONLY = 'cli_only'
    PLANNED_SLOT = 'planned_slot'
    READY_FOR_PR = 'ready_for_pr'


VALID_CAPABILITY_STATUSES = frozenset(item.value for item in CapabilityStatus)


def iso_utc(ts: float | int | None) -> str | None:
    if ts is None:
        return None
    try:
        value = float(ts)
        if not math.isfinite(value) or value <= 0:
            return None
        return datetime.fromtimestamp(value, tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def parse_timestamp(value: Any) -> float | None:
    """Coerce an epoch float/int or ISO-8601 string into UTC epoch seconds."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        fval = float(value)
        return fval if math.isfinite(fval) and fval > 0 else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            fval = float(text)
            if math.isfinite(fval) and fval > 0:
                return fval
        except ValueError:
            pass
        try:
            if text.endswith('Z'):
                text = text[:-1] + '+00:00'
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return None
    return None


def build_delivery_record(
    *,
    delivery_id: str,
    node_id: str = 'deliver',
    candidate_id: str | None = None,
    task_id: str | None = None,
    run_id: str | None = None,
    plan_id: str | None = None,
    intent_run_id: str | None = None,
    delivered_at: float | None = None,
    release_digest: str | None = None,
    lab_request_id: str | None = None,
    lab_state: str | None = None,
    report_sha256: str | None = None,
    verdict: str | None = None,
    valid: bool | None = None,
    metrics: dict[str, Any] | None = None,
    winner: bool = False,
) -> dict[str, Any]:
    """Normalize one Factory -> Lab delivery entry (native Multi-Delivery ready)."""
    ts = parse_timestamp(delivered_at)
    return {
        'delivery_id': str(delivery_id),
        'node_id': str(node_id or 'deliver'),
        'candidate_id': str(candidate_id) if candidate_id else None,
        'task_id': str(task_id) if task_id else None,
        'run_id': str(run_id) if run_id else None,
        'plan_id': str(plan_id) if plan_id else None,
        'intent_run_id': str(intent_run_id) if intent_run_id else None,
        'delivered_at': ts,
        'delivered_at_iso': iso_utc(ts),
        'release_digest': str(release_digest) if release_digest else None,
        'lab_request_id': str(lab_request_id) if lab_request_id else None,
        'lab_state': str(lab_state) if lab_state else None,
        'report_sha256': str(report_sha256) if report_sha256 else None,
        'verdict': str(verdict) if verdict else None,
        'valid': bool(valid) if valid is not None else None,
        'metrics': dict(metrics) if isinstance(metrics, dict) else {},
        'winner': bool(winner),
    }


def _is_winning_verdict(record: dict[str, Any]) -> bool:
    if record.get('winner'):
        return True
    if record.get('valid') is False:
        return False
    verdict = str(record.get('verdict') or '').strip().lower()
    return verdict in {'pass', 'passed', 'accept', 'accepted', 'win', 'improved', 'succeeded'}


def compute_ie_per_hour(
    deliveries: list[dict[str, Any]],
    *,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Compute IE/h (Inference Engines delivered per hour) over 1h, 24h, and total windows.

    Supports both today's single-delivery tasks and future Multi-Delivery fan-outs
    (``C1..Ck -> deliver_1..k``) by counting every distinct delivery record.
    """
    now_val = float(now_ts if now_ts is not None else time.time())

    def _window(hours: float) -> dict[str, Any]:
        cutoff = now_val - (hours * 3600.0)
        in_win = [
            d for d in deliveries
            if (parse_timestamp(d.get('delivered_at')) or 0.0) >= cutoff
        ]
        delivered_count = len(in_win)
        reported_count = sum(
            1 for d in in_win
            if d.get('report_sha256') or str(d.get('lab_state') or '').lower() == 'reported'
        )
        valid_count = sum(1 for d in in_win if d.get('valid') is True)
        winning_count = sum(1 for d in in_win if _is_winning_verdict(d))
        return {
            'hours': hours,
            'delivered_count': delivered_count,
            'reported_count': reported_count,
            'valid_count': valid_count,
            'winning_count': winning_count,
            'ie_per_hour': round(delivered_count / hours, 3),
            'valid_ie_per_hour': round(valid_count / hours, 3),
        }

    per_run_counts: dict[str, int] = {}
    for item in deliveries:
        key = str(item.get('run_id') or item.get('task_id') or item.get('delivery_id') or '')
        if key:
            per_run_counts[key] = per_run_counts.get(key, 0) + 1

    total_delivered = len(deliveries)
    total_reported = sum(
        1 for d in deliveries
        if d.get('report_sha256') or str(d.get('lab_state') or '').lower() == 'reported'
    )
    total_valid = sum(1 for d in deliveries if d.get('valid') is True)
    total_winning = sum(1 for d in deliveries if _is_winning_verdict(d))

    return {
        'window_1h': _window(1.0),
        'window_24h': _window(24.0),
        'total': {
            'delivered_count': total_delivered,
            'reported_count': total_reported,
            'valid_count': total_valid,
            'winning_count': total_winning,
        },
        'multi_delivery_runs': sum(1 for count in per_run_counts.values() if count >= 2),
    }


def build_lineage_chain(
    *,
    lineage_id: str,
    intent: dict[str, Any] | None = None,
    plan: dict[str, Any] | None = None,
    scheduler_run: dict[str, Any] | None = None,
    deliveries: list[dict[str, Any]] | None = None,
    lab_requests: list[dict[str, Any]] | None = None,
    rsi_handoffs: list[dict[str, Any]] | None = None,
    diagnoses: list[dict[str, Any]] | None = None,
    future_links: dict[str, Any] | None = None,
    timeline: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Assemble one canonical cross-loop lineage chain connecting Loop 1 -> Loop 2 -> Loop 3."""
    deliveries = list(deliveries or [])
    lab_requests = list(lab_requests or [])
    rsi_handoffs = list(rsi_handoffs or [])
    diagnoses = list(diagnoses or [])

    anchors: list[str] = []

    def _add_anchor(value: Any) -> None:
        if isinstance(value, str):
            text = value.strip()
            if text and text not in anchors:
                anchors.append(text)

    _add_anchor(lineage_id)
    if intent:
        _add_anchor(intent.get('id'))
        _add_anchor(intent.get('contract_id'))
    if plan:
        _add_anchor(plan.get('id'))
        _add_anchor(plan.get('intent_run_id'))
        _add_anchor(plan.get('requirements_id'))
    if scheduler_run:
        _add_anchor(scheduler_run.get('run_id'))
        _add_anchor(scheduler_run.get('task_id'))
        _add_anchor(scheduler_run.get('source_plan_id'))
        _add_anchor(scheduler_run.get('source_intent_id'))
    for item in deliveries:
        for key in ('delivery_id', 'lab_request_id', 'release_digest', 'report_sha256', 'task_id', 'run_id'):
            _add_anchor(item.get(key))
    for req in lab_requests:
        for key in ('request_id', 'release_digest', 'report_sha256', 'task_id', 'package_id'):
            _add_anchor(req.get(key))
    for handoff in rsi_handoffs:
        for key in ('receipt_sha256', 'report_sha256', 'request_id', 'run_id', 'task_id'):
            _add_anchor(handoff.get(key))
    for diag in diagnoses:
        for key in ('diagnosis_key', 'key', 'request_id', 'report_sha256'):
            _add_anchor(diag.get(key))

    events = list(timeline or [])
    events.sort(key=lambda e: (parse_timestamp(e.get('timestamp')) or 0.0, str(e.get('loop') or ''), str(e.get('event') or '')))

    return {
        'schema': SCHEMA_LINEAGE,
        'lineage_id': str(lineage_id),
        'intent_run_id': (intent or {}).get('id') or (plan or {}).get('intent_run_id') or (scheduler_run or {}).get('source_intent_id'),
        'plan_id': (plan or {}).get('id') or (scheduler_run or {}).get('source_plan_id'),
        'scheduler_run_id': (scheduler_run or {}).get('run_id'),
        'task_id': (scheduler_run or {}).get('task_id') or (intent or {}).get('contract_id') or (plan or {}).get('requirements_id'),
        'intent': intent,
        'plan': plan,
        'scheduler_run': scheduler_run,
        'deliveries': deliveries,
        'lab_requests': lab_requests,
        'rsi_handoffs': rsi_handoffs,
        'diagnoses': diagnoses,
        'future_links': dict(future_links or {'child_intent_ids': [], 'admitted_cc_versions': []}),
        'timeline': events,
        'anchors': anchors,
    }


def build_connections(
    *,
    factory_loop: dict[str, Any],
    lab_loop: dict[str, Any],
    rsi_loop: dict[str, Any],
    deliveries: list[dict[str, Any]],
    slots: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Build the 7 canonical inter-loop pipe descriptors (4 solid live + 3 dashed reserved)."""
    slot_map = {s['id']: s for s in slots}
    lab_requests = lab_loop.get('requests') or []
    diag_count = sum(int(r.get('diagnosis_count') or 0) for r in lab_requests)
    reported_count = sum(1 for r in lab_requests if str(r.get('state') or '').lower() == 'reported')
    rsi_handoff_count = int((rsi_loop.get('summary') or {}).get('handoff_count') or 0)
    rsi_diag_count = int((rsi_loop.get('summary') or {}).get('diagnosis_count') or 0)

    def _pipe_status(loop_status: str, fallback: str = CapabilityStatus.DEGRADED_OFFLINE.value) -> str:
        return loop_status if loop_status in VALID_CAPABILITY_STATUSES else fallback

    return [
        {
            'id': 'factory_to_lab_delivery',
            'kind': 'solid',
            'from_loop': 'factory',
            'to_loop': 'lab',
            'label': 'deliver -> Lab Request (factory.release/1)',
            'status': _pipe_status(lab_loop.get('status', CapabilityStatus.DEGRADED_OFFLINE.value)),
            'count': len(deliveries),
        },
        {
            'id': 'lab_to_factory_report',
            'kind': 'solid',
            'from_loop': 'lab',
            'to_loop': 'factory',
            'label': 'lab_report (factory.lab-report/1)',
            'status': _pipe_status(lab_loop.get('status', CapabilityStatus.DEGRADED_OFFLINE.value)),
            'count': reported_count,
        },
        {
            'id': 'factory_lab_to_rsi_observer',
            'kind': 'solid',
            'from_loop': 'factory',
            'to_loop': 'rsi',
            'label': 'Observer & Report Handoff',
            'status': _pipe_status(rsi_loop.get('status', CapabilityStatus.DEGRADED_OFFLINE.value)),
            'count': rsi_handoff_count,
        },
        {
            'id': 'lab_to_rsi_diagnosis',
            'kind': 'solid',
            'from_loop': 'lab',
            'to_loop': 'rsi',
            'label': 'Lab Diagnosis Request (GET /diagnoses)',
            'status': _pipe_status(rsi_loop.get('status', CapabilityStatus.DEGRADED_OFFLINE.value)),
            'count': max(diag_count, rsi_diag_count),
        },
        {
            'id': 'rsi_approved_fix_to_iteration',
            'kind': 'dashed',
            'from_loop': 'rsi',
            'to_loop': 'lab',
            'label': 'Approved Fix -> Reproduce / Iterate',
            'slot_id': 'rsi.approved_fix_to_iteration',
            'status': (slot_map.get('rsi.approved_fix_to_iteration') or {}).get('status', CapabilityStatus.CLI_ONLY.value),
            'count': 0,
        },
        {
            'id': 'rsi_a2_a4_to_factory_writeback',
            'kind': 'dashed',
            'from_loop': 'rsi',
            'to_loop': 'factory',
            'label': 'A2-A4 Writeback -> New Intent / CC Admission',
            'slot_id': 'rsi.a2_a4_factory_writeback',
            'status': (slot_map.get('rsi.a2_a4_factory_writeback') or {}).get('status', CapabilityStatus.PLANNED_SLOT.value),
            'count': 0,
        },
        {
            'id': 'rsi_diagnosis_reply_to_lab',
            'kind': (
                'solid'
                if (slot_map.get('rsi.diagnosis_reply_to_lab') or {}).get('status') == CapabilityStatus.LIVE.value
                else 'dashed'
            ),
            'from_loop': 'rsi',
            'to_loop': 'lab',
            'label': 'RSI Diagnosis Advisory -> Lab Thread',
            'slot_id': 'rsi.diagnosis_reply_to_lab',
            'status': (slot_map.get('rsi.diagnosis_reply_to_lab') or {}).get('status', CapabilityStatus.PLANNED_SLOT.value),
            'count': sum(int(r.get('advisory_count') or 0) for r in lab_requests),
        },
    ]


def _coerce_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        fval = float(value)
        return fval if math.isfinite(fval) else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        token = text.split()[0].rstrip('%')
        try:
            fval = float(token)
            return fval if math.isfinite(fval) else None
        except ValueError:
            return None
    return None


def _pick_metric(metrics: dict[str, Any], keys: tuple[str, ...]) -> Any:
    if not isinstance(metrics, dict):
        return None
    for key in keys:
        if key in metrics and metrics[key] is not None:
            return metrics[key]
    lowered = {str(k).lower(): v for k, v in metrics.items() if v is not None}
    for key in keys:
        if key.lower() in lowered:
            return lowered[key.lower()]
    return None


def _unmeasured_dim() -> dict[str, Any]:
    return {
        'pct': None,
        'raw_value': None,
        'raw_display': 'N/A (unmeasured)',
        'delta': None,
        'measured': False,
        'guard_failed': False,
        'provenance': {'kind': 'unavailable'},
    }


_BENCHMARK_OBSERVATIONS = {
    'decode': (('decode_tokens_per_second', 'decode_tok_s', 'decode_rate', 'decode', 'c-decode', 'tokens_per_second'),
               ('tokens/s', 'tok/s')),
    'ttft': (('client_ttft_ms', 'ttft_ms'), ('ms',)),
    'mem': (('sampled_peak_memory_bytes', 'peak_memory_bytes', 'cgroup_peak_memory_bytes', 'peak_memory',
             'cgroup_peak_memory_gib', 'sampled_peak_memory_gib', 'peak_memory_gib'), ('bytes', 'GiB')),
    'quality': (('bit_exact_parity', 'parity', 'quality_pct', 'quality_score'), ('ratio', '%', 'bool')),
    'p99': (('p99_tail_latency_ms', 'p99_tail_latency', 'p99_latency_ms', 'p99_ms', 'client_p99_ms'), ('ms',)),
}
_CANDIDATE_ARMS = {'candidate', 'changed', 'patched', 'new', 'experiment', 'target'}


def _verified_benchmark_metrics(delivery, request, report_sha):
    """Choose observations from the bound Lab receipt before normalizing any units."""
    request = request or {}
    if not report_sha or request.get('report_valid') is False or delivery.get('report_valid') is False:
        return {}, {}
    if any(delivery.get(key) and request.get(key) and delivery[key] != request[key]
           for key in ('run_id', 'candidate_id', 'report_sha256', 'package_id')):
        return {}, {}
    metrics = (request or delivery).get('metrics') or {}
    if not observed(delivery, request, metrics):
        return {}, {}
    rows = [row for row in (metrics.get('benchmark_observations') or []) if isinstance(row, dict)] if request else []
    target_profile = target_name(request.get('accepted_profile')) or receipt_target(request)
    model = receipt_model(request)
    if ((target_profile and receipt_target(metrics) not in (None, target_profile))
            or (model and receipt_model(metrics) not in (None, model))):
        return {}, {}
    target_profile = target_profile or receipt_target(metrics)
    model = model or receipt_model(metrics)
    legacy_metrics = metrics.get('benchmark_legacy_metrics', {} if rows else metrics)
    picked = {}
    provenance = {}
    candidate_id = delivery.get('candidate_id') or request.get('candidate_id')
    paired_arm = request.get('paired_candidate_arm')
    if paired_arm:
        # The index prefixes the tool, while the raw report names only the request.
        scope = request['benchmark_workload']
        warm_id = scope.removeprefix('llama-server:')
        rows = [
            dict(row, role='candidate', workload=scope) for row in rows
            if row.get('arm') == paired_arm and row.get('role') in (None, 'candidate')
            and (row.get('request') or row.get('workload'))
            and row.get('request', warm_id) == warm_id and row.get('workload', scope) == scope
        ]
    report_rows = {row['report_pointer']: row for row in rows
                   if row.get('receipt') == 'lab_report' and row.get('report_pointer')}
    expected_workload = delivery.get('benchmark_workload') or request.get('benchmark_workload')
    selected_workload = expected_workload
    for dimension, (names, units) in _BENCHMARK_OBSERVATIONS.items():
        if paired_arm and dimension == 'decode':
            names = (*names, 'warm_decode_tok_s')
        observations = [row for row in rows if (row.get('original_metric') or row.get('metric')) in names]
        if observations:
            valid = []
            for row in observations:
                metric = row.get('original_metric') or row.get('metric')
                matched = report_rows.get(row.get('report_pointer'), {}) if row.get('receipt') == 'lab_measurement_index' else {}
                matched_metric = matched.get('original_metric') or matched.get('metric')
                arm = str(row.get('arm') or '').lower()
                workload = row.get('workload') or row.get('request')
                if paired_arm and row.get('receipt') == 'lab_measurement_index' and matched_metric != metric:
                    continue
                if metric == 'warm_decode_tok_s':
                    if any(r.get('stream', True) is not True
                           or r.get('timing_source') not in (None, 'client_stream_token_arrivals')
                           or r.get('boundary') not in (None, 'first_to_last_token')
                           for r in (request, metrics, row, matched)):
                        continue
                    row = dict(row, timing_source='client_stream_token_arrivals', boundary='first_to_last_token')
                value = row.get('value')
                if (not observed(row, matched)
                        or (matched and (matched_metric not in names or matched.get('unit') != row.get('unit')))
                        or (target_profile and receipt_target(row) not in (None, target_profile))
                        or (model and receipt_model(row) not in (None, model))
                        or (request.get('target_id') and row.get('target_id') not in (None, request['target_id']))
                        or row.get('unit') not in units
                        or (not paired_arm and arm not in {*_CANDIDATE_ARMS, '', str(candidate_id or '').lower()})
                        or row.get('role') in {'stock', 'control', 'baseline'}
                        or (row.get('candidate_id') and candidate_id and row['candidate_id'] != candidate_id)
                        or (selected_workload and workload and workload != selected_workload)
                        or (row.get('report_sha256') and row['report_sha256'] != report_sha)
                        or (row.get('factory_run_id') and request.get('run_id')
                            and row['factory_run_id'] != request['run_id'])):
                    continue
                unit_field = {'decode': 'decode_unit', 'mem': 'memory_unit'}.get(dimension)
                if unit_field and any(receipt.get(unit_field) not in (None, row.get('unit'))
                                      for receipt in (request, metrics, row)):
                    continue
                if dimension == 'ttft':
                    source = row.get('timing_source')
                    if (not client_stream(request, metrics, matched, row)
                            or (metric != 'client_ttft_ms' and source != 'client_stream_first_token')):
                        continue
                if dimension != 'quality' and (type(value) not in (float, int)
                                               or _coerce_float(value) is None or value <= 0):
                    continue
                valid.append((row, workload))
            # Explicit client observations outrank ambiguous aliases. An absent
            # workload selector cannot pick an arbitrary element from a sweep.
            if dimension == 'ttft' and any((row.get('original_metric') or row.get('metric')) == 'client_ttft_ms'
                                           for row, _ in valid):
                valid = [(row, workload) for row, workload in valid
                         if (row.get('original_metric') or row.get('metric')) == 'client_ttft_ms']
            indexed = {row.get('report_pointer'): (row, workload) for row, workload in valid
                       if row.get('receipt') == 'lab_measurement_index' and row.get('report_pointer')}
            valid = [(row, workload) for row, workload in valid
                     if row.get('receipt') == 'lab_measurement_index'
                     or row.get('report_pointer') not in indexed
                     or row.get('value') != indexed[row['report_pointer']][0].get('value')]
            signatures = {(workload, receipt_target(row) or target_profile,
                           receipt_model(row) or model, str(row.get('value')), row.get('unit'),
                           row.get('aggregation') or row.get('statistic')) for row, workload in valid}
            if len(signatures) != 1:
                provenance[dimension] = {
                    'kind': 'unavailable', 'reason': 'Ambiguous measurement scope or unsupported telemetry',
                }
                continue
            obs, workload = min(valid, key=lambda pair: pair[0].get('receipt') != 'lab_measurement_index')
            if dimension == 'decode' and workload:
                selected_workload = workload
            unit = obs['unit']
            value = obs['value']
        elif paired_arm:
            continue
        else:
            # Retained reports predate structured measurements. Named fields
            # with a defined unit can still attest those dimensions. Legacy TTFT
            # aliases with dual server/client semantics require a structured row.
            legacy_names = ('client_ttft_ms',) if dimension == 'ttft' else (
                tuple(name for name in names if name.endswith(('_bytes', '_gib'))) if dimension == 'mem' else names
            )
            keys = [f'{arm}:{name}' for arm in ('candidate', 'changed') for name in legacy_names] + list(legacy_names)
            if dimension == 'ttft' and (rows or not client_stream(request, metrics)):
                continue
            key = next((key for key in keys if legacy_metrics.get(key) is not None), None)
            if key is None:
                continue
            value = legacy_metrics[key]
            if dimension != 'quality' and (type(value) not in (float, int)
                                           or _coerce_float(value) is None or value <= 0):
                continue
            unit = ('GiB' if key.endswith('_gib') else 'bytes') if dimension == 'mem' else units[0]
            obs = {'receipt': request.get('source') or 'lab_report', 'metric': key}
            specific_unit = metrics.get({'decode': 'decode_unit', 'mem': 'memory_unit'}.get(dimension))
            if (specific_unit is not None and specific_unit not in units
                    or metrics.get('unit') not in (None, *units)):
                continue
        key = 'cgroup_peak_memory_gib' if dimension == 'mem' and unit == 'GiB' else names[0]
        picked[key] = value
        provenance[dimension] = {
            **{key: value for key, value in obs.items() if key != 'value'},
            'kind': 'historical_measured', 'unit': unit, 'report_sha256': report_sha,
            'target_profile': receipt_target(obs) or target_profile,
            'model': receipt_model(obs) or model,
            'target_id': obs.get('target_id') or request.get('target_id'),
            'recorded_at': obs.get('recorded_at') or request.get('reported_at_iso'),
            **({'timing_source': 'client_stream_first_token', 'boundary': 'client_request_to_first_token'}
               if dimension == 'ttft' else {}),
        }
    measured = [obs for obs in provenance.values() if obs['kind'] == 'historical_measured']
    if any(len({obs.get(key) for obs in measured}) > 1 for key in ('target_profile', 'model', 'target_id')):
        return {}, {}
    return picked, provenance


def _benchmark_scope(request, provenance):
    request = request or {}
    scopes = [value for value in provenance.values() if value['kind'] == 'historical_measured']
    targets = {value['target_profile'] for value in scopes if value.get('target_profile')}
    models = {value['model'] for value in scopes if value.get('model')}
    target = target_name(request.get('accepted_profile')) or receipt_target(request)
    model = receipt_model(request)
    if target:
        targets.add(target)
    if model:
        models.add(model)
    return (
        next(iter(targets)) if len(targets) == 1 else None,
        next(iter(models)) if len(models) == 1 else None,
    )


def _normalize_benchmark_dimensions(metrics: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Normalize available M2 Lab report metrics to 0..100% of theoretical Roofline.

    Unmeasured dimensions remain explicitly unmeasured (``measured=False``, ``pct=None``);
    nothing is fabricated when a contract does not collect a dimension.
    """
    dims: dict[str, dict[str, Any]] = {}

    # 1. Decode throughput (tok/s, higher is better, Roofline = 54.8 tok/s)
    raw_decode = _coerce_float(
        _pick_metric(
            metrics,
            (
                'candidate:decode_tokens_per_second',
                'changed:decode_tokens_per_second',
                'candidate:decode_rate',
                'changed:decode_rate',
                'candidate:decode',
                'changed:c-decode',
                'decode_tokens_per_second',
                'decode_rate',
                'decode',
                'c-decode',
                'decode_tok_s',
                'tokens_per_second',
            ),
        )
    )
    if raw_decode is not None and raw_decode > 0:
        pct = round(max(0.0, min(100.0, (raw_decode / 54.8) * 100.0)), 1)
        dims['decode'] = {
            'pct': pct,
            'raw_value': round(raw_decode, 2),
            'raw_display': f'{raw_decode:.1f} tok/s',
            'delta': None,
            'measured': True,
            'guard_failed': False,
        }
    else:
        dims['decode'] = _unmeasured_dim()

    # 2. Client TTFT (ms, lower is better, Roofline floor = 102.0 ms)
    raw_ttft = _coerce_float(
        _pick_metric(
            metrics,
            ('client_ttft_ms',),
        )
    )
    if raw_ttft is not None and raw_ttft > 0:
        pct = round(max(0.0, min(100.0, (102.0 / raw_ttft) * 100.0)), 1)
        dims['ttft'] = {
            'pct': pct,
            'raw_value': round(raw_ttft, 2),
            'raw_display': f'{raw_ttft:.2f} ms',
            'delta': None,
            'measured': True,
            'guard_failed': False,
        }
    else:
        dims['ttft'] = _unmeasured_dim()

    # 3. Peak Memory (cgroup v2 peak GiB, memory_pool: null, hard guard <= 108.0 GiB)
    raw_mem = _coerce_float(
        _pick_metric(
            metrics,
            (
                'candidate:sampled_peak_memory_bytes',
                'changed:sampled_peak_memory_bytes',
                'candidate:peak_memory_bytes',
                'candidate:cgroup_peak_memory_bytes',
                'candidate:peak_memory',
                'changed:peak_memory',
                'sampled_peak_memory_bytes',
                'peak_memory_bytes',
                'cgroup_peak_memory_bytes',
                'peak_memory',
                'candidate:cgroup_peak_memory_gib',
                'cgroup_peak_memory_gib',
                'candidate:sampled_peak_memory_gib',
                'sampled_peak_memory_gib',
                'peak_memory_gib',
            ),
        )
    )
    if raw_mem is not None and raw_mem > 0:
        mem_gib = raw_mem if metrics.get('cgroup_peak_memory_gib') is not None else raw_mem / float(1024 ** 3)
        guard_failed = mem_gib > 108.0
        if not guard_failed:
            pct = round(max(0.0, min(100.0, 100.0 - max(0.0, (mem_gib - 96.0) * 2.0))), 1)
        else:
            pct = round(max(10.0, min(49.0, 50.0 - (mem_gib - 108.0) * 1.5)), 1)
        dims['mem'] = {
            'pct': pct,
            'raw_value': round(mem_gib, 2),
            'raw_display': f'{mem_gib:.1f} GiB' + (' (OVER 108G)' if guard_failed else ''),
            'delta': 'OVER 108G' if guard_failed else '<= 108 GiB',
            'measured': True,
            'guard_failed': guard_failed,
        }
    else:
        dims['mem'] = _unmeasured_dim()

    # 4. Quality & Exactness (bit-exact parity or quality score %)
    raw_qual = _pick_metric(
        metrics,
        (
            'candidate:bit_exact_parity',
            'bit_exact_parity',
            'candidate:parity',
            'parity',
            'candidate:quality_pct',
            'quality_pct',
            'quality_score',
        ),
    )
    if raw_qual is not None:
        if isinstance(raw_qual, bool):
            pct = 100.0 if raw_qual else 0.0
            dims['quality'] = {
                'pct': pct,
                'raw_value': raw_qual,
                'raw_display': 'Bit-Exact' if raw_qual else 'Mismatch',
                'delta': 'parity ok' if raw_qual else 'parity fail',
                'measured': True,
                'guard_failed': not raw_qual,
            }
        elif isinstance(raw_qual, str) and raw_qual.strip().lower() in {
            'bit-exact', 'bit_exact', 'exact', 'pass', 'passed', 'true', 'ok', 'reference',
        }:
            dims['quality'] = {
                'pct': 100.0,
                'raw_value': raw_qual,
                'raw_display': 'Bit-Exact',
                'delta': 'parity ok',
                'measured': True,
                'guard_failed': False,
            }
        elif isinstance(raw_qual, str) and raw_qual.strip().lower() in {'fail', 'failed', 'false', 'mismatch'}:
            dims['quality'] = {
                'pct': 0.0,
                'raw_value': raw_qual,
                'raw_display': 'Mismatch',
                'delta': 'parity fail',
                'measured': True,
                'guard_failed': True,
            }
        else:
            qnum = _coerce_float(raw_qual)
            if qnum is not None:
                pct = round(max(0.0, min(100.0, qnum * 100.0 if 0.0 <= qnum <= 1.0 else qnum)), 1)
                dims['quality'] = {
                    'pct': pct,
                    'raw_value': round(qnum, 3),
                    'raw_display': f'{pct:.1f}%',
                    'delta': None,
                    'measured': True,
                    'guard_failed': pct < 99.0,
                }
            else:
                dims['quality'] = _unmeasured_dim()
    else:
        dims['quality'] = _unmeasured_dim()

    # 5. Stability & P99 Tail Latency (ms, lower is better, Roofline floor = 14.5 ms)
    raw_p99 = _coerce_float(
        _pick_metric(
            metrics,
            (
                'candidate:p99_tail_latency_ms',
                'candidate:p99_tail_latency',
                'candidate:p99_latency_ms',
                'candidate:p99_ms',
                'p99_tail_latency_ms',
                'p99_tail_latency',
                'p99_latency_ms',
                'p99_ms',
                'client_p99_ms',
            ),
        )
    )
    if raw_p99 is not None and raw_p99 > 0:
        pct = round(max(0.0, min(100.0, (14.5 / raw_p99) * 100.0)), 1)
        dims['p99'] = {
            'pct': pct,
            'raw_value': round(raw_p99, 2),
            'raw_display': f'{raw_p99:.1f} ms',
            'delta': None,
            'measured': True,
            'guard_failed': False,
        }
    else:
        dims['p99'] = _unmeasured_dim()

    return dims


def build_live_benchmark_series(
    *,
    deliveries: list[dict[str, Any]],
    lab_requests: list[dict[str, Any]] | None = None,
    rsi_diagnoses: list[dict[str, Any]] | None = None,
    measurement_index_available: bool = False,
) -> dict[str, Any]:
    """Build the ``live_benchmark`` Roofline series directly from real Lab reports & deliveries.

    Reuses Loop 2 Lab ``factory.lab-report/1`` metrics with zero duplication and strict honesty:
    unmeasured dimensions stay ``measured=False`` and in-flight runs without Lab reports stay
    ``status='running'`` (``measured=False``) so no synthetic scores are ever invented.
    """
    lab_by_id = {
        str(r['request_id']): r
        for r in (lab_requests or [])
        if isinstance(r, dict) and r.get('request_id')
    }
    diag_by_ref: dict[str, dict[str, Any]] = {}
    for dg in rsi_diagnoses or []:
        if not isinstance(dg, dict):
            continue
        for key in ('request_id', 'report_sha256', 'run_id'):
            val = dg.get(key)
            if isinstance(val, str) and val:
                diag_by_ref[val] = dg

    ordered = sorted(
        [d for d in deliveries if isinstance(d, dict)],
        key=lambda d: (
            parse_timestamp(d.get('delivered_at')) or 0.0,
            str(d.get('delivery_id') or d.get('lab_request_id') or ''),
        ),
    )[-30:]

    series: list[dict[str, Any]] = []
    baseline_by_scope = {}
    previous_by_scope = {}
    measured_count = 0
    in_flight_count = 0

    for idx, d in enumerate(ordered, start=1):
        lrid = d.get('lab_request_id')
        lr = lab_by_id.get(str(lrid)) if lrid else None
        report_sha = d.get('report_sha256') or (lr or {}).get('report_sha256')
        metrics, provenance = _verified_benchmark_metrics(d, lr, report_sha)
        target_profile, model = _benchmark_scope(lr, provenance)
        scope = (target_profile, model)
        # Unknown receipts remain independent even when their display labels are the same.
        scope_key = scope if all(scope) else (lrid or idx, idx) if any(scope) else (None, None)
        baseline_dims = baseline_by_scope.setdefault(scope_key, {})
        prev_composite, prev_had_diag = previous_by_scope.get(scope_key, (None, False))
        dims = _normalize_benchmark_dimensions(metrics)
        for key, dimension in dims.items():
            if key in provenance:
                dimension['provenance'] = provenance[key]
        measured_pcts = [dim['pct'] for dim in dims.values() if dim['measured'] and dim['pct'] is not None]
        delivery_state = str(d.get('lab_state') or '').strip().lower()
        request_state = str((lr or {}).get('state') or '').strip().lower()
        terminal_states = {'reported', 'completed', 'succeeded', 'blocked', 'failed', 'cancelled'}
        lab_state = request_state if request_state in terminal_states else delivery_state or request_state
        verdict = str(d.get('verdict') or (lr or {}).get('verdict') or '').strip().lower()
        valid_flag = d.get('valid') if d.get('valid') is not None else (lr or {}).get('valid')
        outcome = str((lr or {}).get('outcome') or '').strip().lower()
        terminal = (lab_state in terminal_states or outcome in terminal_states
                    or bool(report_sha and (not lab_state or measured_pcts)))

        any_guard_fail = any(dim['guard_failed'] for dim in dims.values())
        guard_passed = (
            not any_guard_fail
            and valid_flag is not False
            and lab_state not in {'blocked', 'failed', 'cancelled'}
            and outcome not in {'failed', 'blocked', 'cancelled'}
            and verdict not in {'fail', 'failed', 'blocked', 'guard_fail', 'rejected', 'error'}
        )

        is_measured = bool(terminal and measured_pcts)
        composite_pct: float | None = None
        headroom_pct: float | None = None
        delta_pct: float | None = None
        direction = 'flat'

        # Annotate per-dimension delta vs baseline when numeric
        if is_measured:
            measured_count += 1
            composite_pct = round(sum(measured_pcts) / len(measured_pcts), 1)
            headroom_pct = round(max(0.0, 100.0 - composite_pct), 1)
            for dim_key, dim_val in dims.items():
                if not dim_val['measured'] or not isinstance(dim_val['raw_value'], (int, float)):
                    continue
                cur_num = float(dim_val['raw_value'])
                if dim_key not in baseline_dims:
                    baseline_dims[dim_key] = cur_num
                    if dim_val['delta'] is None:
                        dim_val['delta'] = 'baseline'
                else:
                    base_num = baseline_dims[dim_key]
                    if dim_key == 'mem':
                        diff_gib = cur_num - base_num
                        if not dim_val['guard_failed']:
                            dim_val['delta'] = f'{diff_gib:+.1f} GiB'
                    elif base_num > 0:
                        rel_pct = ((cur_num - base_num) / base_num) * 100.0
                        dim_val['delta'] = f'{rel_pct:+.1f}%'

            if prev_composite is not None:
                delta_pct = round(composite_pct - prev_composite, 1)
                if delta_pct > 0.05:
                    direction = 'up'
                elif delta_pct < -0.05:
                    direction = 'down'
        elif not terminal:
            in_flight_count += 1

        # Match RSI diagnosis driver if present
        matched_diag = None
        for ref in (lrid, d.get('report_sha256'), d.get('run_id')):
            if ref and str(ref) in diag_by_ref:
                matched_diag = diag_by_ref[str(ref)]
                break

        rsi_driver = None
        if matched_diag:
            dkey = str(matched_diag.get('diagnosis_key') or matched_diag.get('key') or matched_diag.get('id') or 'rsi-diag')
            summary = str(matched_diag.get('summary') or matched_diag.get('finding') or matched_diag.get('status') or 'Lab diagnosis linked')
            rsi_driver = {'diagnosis_key': dkey, 'summary': summary}

        if not terminal:
            status = 'running'
            tag = 'In Flight'
            driver = {'loop': 'factory', 'label': f'Awaiting Lab ({lab_state or "queued"})'}
        elif not guard_passed:
            status = 'guard_blocked'
            tag = 'Lab Blocked Dip' if is_measured else 'Lab Blocked'
            diff_str = f' ({delta_pct:+.1f}pt)' if delta_pct is not None else ''
            driver = {'loop': 'lab', 'label': f'Lab Guard Blocked{diff_str}'}
        elif not is_measured:
            status = 'completed'
            tag = 'Completed · no eligible measurement'
            driver = {'loop': 'lab', 'label': tag}
        elif prev_composite is None:
            status = 'baseline'
            tag = 'Baseline'
            driver = {'loop': 'factory', 'label': 'Baseline Sealed'}
        elif delta_pct is not None and delta_pct < 0:
            status = 'regression_dip'
            tag = 'Regression Dip'
            driver = {'loop': 'lab', 'label': f'Regression ({delta_pct:+.1f}pt)'}
        elif prev_had_diag and delta_pct is not None and delta_pct > 0:
            status = 'certified'
            tag = 'RSI-Guided Rebound'
            driver = {'loop': 'rsi', 'label': f'RSI Diagnosis -> Rebound (+{delta_pct:.1f}pt)'}
        else:
            status = 'certified'
            tag = 'Factory Opt'
            diff_str = f' +{delta_pct:.1f}pt' if delta_pct is not None and delta_pct > 0 else ''
            driver = {'loop': 'factory', 'label': f'Factory Certified{diff_str}'}

        ts = parse_timestamp(d.get('delivered_at'))
        diagnostic = (lr or {}).get('kernel_profile')
        if not (isinstance(diagnostic, dict) and report_sha and
                (diagnostic.get('context') or {}).get('parent_sha256') == report_sha):
            diagnostic = None
        series.append({
            **({'kernel_profile': diagnostic} if diagnostic else {}),
            'cycle': idx,
            'generation_label': f'Gen #{idx:02d}',
            'tag': tag,
            'delivery_id': d.get('delivery_id'),
            'task_id': d.get('task_id'),
            'run_id': d.get('run_id'),
            'plan_id': d.get('plan_id'),
            'intent_run_id': d.get('intent_run_id'),
            'release_digest': d.get('release_digest'),
            'lab_request_id': lrid,
            'target_profile': target_profile,
            'model': model,
            'target_id': next((obs['target_id'] for obs in provenance.values() if obs.get('target_id')), (lr or {}).get('target_id')),
            'lab_state': lab_state or None,
            'report_sha256': report_sha,
            'timestamp': ts,
            'timestamp_iso': iso_utc(ts),
            'composite_pct': composite_pct,
            'headroom_pct': headroom_pct,
            'delta_pct': delta_pct,
            'direction': direction,
            'guard_passed': guard_passed,
            'measured': is_measured,
            'status': status,
            'dimensions': dims,
            'driver': driver,
            'rsi_driver': rsi_driver,
        })

        if is_measured and composite_pct is not None:
            previous_by_scope[scope_key] = composite_pct, bool(rsi_driver or not guard_passed)

    # A recorded peak competes only with observations in its own scope.
    passing_by_scope = {}
    for point in series:
        if point['measured'] and point['guard_passed'] and point['composite_pct'] is not None:
            scope = (point['target_profile'], point['model'])
            passing_by_scope.setdefault(scope, []).append(point)
    for points in passing_by_scope.values():
        if len(points) < 2:
            continue
        peak = max(reversed(points), key=lambda point: point['composite_pct'])
        if peak['status'] != 'baseline':
            peak['status'] = 'live_peak'
            peak['tag'] = 'Recorded Peak'
            peak['driver'] = {'loop': 'lab', 'label': f"All-Metric Peak · {peak['headroom_pct']:.1f}% gap"}

    measured_points = [pt for pt in series if pt['measured']]
    latest = measured_points[-1] if measured_points else None
    latest_scorecard = {
        'cycle': latest['cycle'] if latest else None,
        'generation_label': latest['generation_label'] if latest else None,
        'composite_pct': latest['composite_pct'] if latest else None,
        'headroom_pct': latest['headroom_pct'] if latest else None,
        'delta_pct': latest['delta_pct'] if latest else None,
        'measured_dimension_count': (
            sum(1 for dim in latest['dimensions'].values() if dim['measured'])
            if latest else 0
        ),
        'dimensions': latest['dimensions'] if latest else {
            k: _unmeasured_dim() for k in ('decode', 'ttft', 'mem', 'quality', 'p99')
        },
    }

    return {
        'schema': SCHEMA_LIVE_BENCHMARK,
        'source': 'lab_measurement_index' if measurement_index_available else 'lab_reports',
        'roofline': DEFAULT_ROOFLINE,
        'latest_scorecard': latest_scorecard,
        'series': series,
        'measured_count': measured_count,
        'in_flight_count': in_flight_count,
    }


def build_backend_seams(
    *,
    factory_loop: dict[str, Any],
    lab_loop: dict[str, Any],
    rsi_loop: dict[str, Any],
    live_benchmark: dict[str, Any],
    slots: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Build explicit backend wiring & pending-seam descriptors across all 3 loops."""
    f_status = str(factory_loop.get('status') or CapabilityStatus.DEGRADED_OFFLINE.value)
    l_status = str(lab_loop.get('status') or CapabilityStatus.DEGRADED_OFFLINE.value)
    r_status = str(rsi_loop.get('status') or CapabilityStatus.DEGRADED_OFFLINE.value)
    gw_caps = lab_loop.get('gateway_capabilities') if isinstance(lab_loop.get('gateway_capabilities'), dict) else {}
    slot_map = {str(s.get('id')): s for s in slots if isinstance(s, dict) and s.get('id')}
    score_dims = (live_benchmark.get('latest_scorecard') or {}).get('dimensions') or {}

    def _slot_status(sid: str, default: str) -> str:
        st = str((slot_map.get(sid) or {}).get('status') or default)
        return st if st in VALID_CAPABILITY_STATUSES else default

    p99_measured = bool((score_dims.get('p99') or {}).get('measured'))
    qual_measured = bool((score_dims.get('quality') or {}).get('measured'))

    return [
        {
            'id': 'factory.pipeline_services',
            'loop': 'factory',
            'title': 'Intent / Planner / Scheduler & Store Pipeline',
            'endpoint': '/api/factory/{intents,plans,scheduler} + factory.sqlite',
            'status': f_status if f_status in VALID_CAPABILITY_STATUSES else CapabilityStatus.DEGRADED_OFFLINE.value,
            'wired': f_status == CapabilityStatus.LIVE.value,
            'note': 'Direct read-only attachment to Studio Stage 1–3 services and sealed factory.release/1 SQLite observations.',
        },
        {
            'id': 'factory.multi_delivery_feed',
            'loop': 'factory',
            'title': 'Multi-Delivery Fan-out (C1..Ck -> deliver_1..k)',
            'endpoint': 'POST /api/factory/cockpit/slots/factory.multi_delivery_feed/invoke',
            'status': _slot_status('factory.multi_delivery_feed', CapabilityStatus.LIVE.value),
            'wired': _slot_status('factory.multi_delivery_feed', '') == CapabilityStatus.LIVE.value,
            'note': (
                'Live Multi-Delivery IE/h feed wired to Planner/Scheduler deliveries and per-run fan-out counter.'
                if _slot_status('factory.multi_delivery_feed', '') == CapabilityStatus.LIVE.value
                else 'Cockpit IE/h aggregator already counts >=2 deliveries/run; awaiting upstream Planner fan-out emission.'
            ),
        },
        {
            'id': 'lab.mailbox_and_custody',
            'loop': 'lab',
            'title': 'Lab Mailbox, Thread Folding & Custody Export',
            'endpoint': 'GET /v1/{health,requests} (:19220 / :8790) + lab_report_custody',
            'status': l_status if l_status in VALID_CAPABILITY_STATUSES else CapabilityStatus.DEGRADED_OFFLINE.value,
            'wired': l_status in {CapabilityStatus.LIVE.value, CapabilityStatus.DEGRADED_FILE_FALLBACK.value},
            'note': f"Source: {lab_loop.get('source') or 'none'}. Separates envelope report_valid from execution outcome.",
        },
        {
            'id': 'lab.gateway_targets_and_index',
            'loop': 'lab',
            'title': 'N-Spark Target Readiness & SQLite Measurement Index',
            'endpoint': 'GET :19220/v1/{targets,queue,measurements?measurement_status=measured}',
            'status': (
                CapabilityStatus.LIVE.value
                if (gw_caps.get('targets') or gw_caps.get('measurements'))
                else CapabilityStatus.DEGRADED_OFFLINE.value
            ),
            'wired': bool(gw_caps.get('targets') or gw_caps.get('measurements')),
            'note': (
                'Connected to lab_loop_manager.py (:19220) target registry and measurement-index.sqlite.'
                if (gw_caps.get('targets') or gw_caps.get('measurements'))
                else 'Not advertised by current Lab endpoint (point FACTORY_LAB_MANAGER_URL at :19220 lab_loop_manager.py to enable).'
            ),
        },
        {
            'id': 'lab.sla_p99_and_parity_metrics',
            'loop': 'lab',
            'title': '5-Metric Roofline Coverage (Quality Parity & Cold-Start P99)',
            'endpoint': 'factory.lab-report/1::{checks[bit_exact_parity], results[p99_tail_latency_ms]}',
            'status': (
                CapabilityStatus.LIVE.value
                if (p99_measured and qual_measured)
                else CapabilityStatus.PLANNED_SLOT.value
            ),
            'wired': bool(p99_measured and qual_measured),
            'note': (
                'All 5 Roofline dimensions reported in latest Lab receipt.'
                if (p99_measured and qual_measured)
                else 'Uncollected dimensions remain honestly null / N/A (unmeasured) until emitted by contract & Lab adapter.'
            ),
        },
        {
            'id': 'rsi.observer_and_orchestrator',
            'loop': 'rsi',
            'title': 'RSI Observer, Report Handoff & Manual/Auto Approval Proxy',
            'endpoint': 'GET :19207/status.json + POST :19207/operator/orchestration',
            'status': r_status if r_status in VALID_CAPABILITY_STATUSES else CapabilityStatus.DEGRADED_OFFLINE.value,
            'wired': r_status in {CapabilityStatus.LIVE.value, CapabilityStatus.DEGRADED_FILE_FALLBACK.value},
            'note': f"Source: {rsi_loop.get('source') or 'none'}. Server-side X-RSI-Operator token isolated from browser.",
        },
        {
            'id': 'rsi.approved_fix_to_iteration',
            'loop': 'rsi',
            'title': 'Approved Fix -> RSI Reproduce / Iterate Trigger',
            'endpoint': 'cockpit_slots::rsi.approved_fix_to_iteration',
            'status': _slot_status('rsi.approved_fix_to_iteration', CapabilityStatus.CLI_ONLY.value),
            'wired': _slot_status('rsi.approved_fix_to_iteration', '') == CapabilityStatus.LIVE.value,
            'note': 'Approval currently records governance decision; reproduce/iterate runs via CLI until daemon hook lands.',
        },
        {
            'id': 'rsi.a2_a4_factory_writeback',
            'loop': 'rsi',
            'title': 'RSI A2–A4 Referee, CCv2 Admission & Factory Writeback',
            'endpoint': 'cockpit_slots::rsi.a2_a4_factory_writeback',
            'status': _slot_status('rsi.a2_a4_factory_writeback', CapabilityStatus.PLANNED_SLOT.value),
            'wired': _slot_status('rsi.a2_a4_factory_writeback', '') == CapabilityStatus.LIVE.value,
            'note': 'Reserved for controller.js signed Referee qualification, CC admission, and next-round Intent dispatch.',
        },
        {
            'id': 'rsi.diagnosis_reply_to_lab',
            'loop': 'rsi',
            'title': 'RSI Diagnosis Advisory -> Lab Thread Reply',
            'endpoint': 'POST /v1/requests/<id>/messages (role=rsi, type=diagnosis_advisory)',
            'status': _slot_status('rsi.diagnosis_reply_to_lab', CapabilityStatus.LIVE.value),
            'wired': _slot_status('rsi.diagnosis_reply_to_lab', '') == CapabilityStatus.LIVE.value,
            'note': (
                'Scoped non-state-mutating diagnosis_advisory enabled for role=rsi in lab_mailbox.py, lab_http.py, and :19220 gateway.'
                if _slot_status('rsi.diagnosis_reply_to_lab', '') == CapabilityStatus.LIVE.value
                else 'RSI Lab token is currently GET-only (/diagnoses); awaits scoped advisory POST role on Lab Manager.'
            ),
        },
    ]


def build_cockpit_snapshot(
    *,
    factory_loop: dict[str, Any],
    lab_loop: dict[str, Any],
    rsi_loop: dict[str, Any],
    deliveries: list[dict[str, Any]],
    lineages: list[dict[str, Any]],
    slots: list[dict[str, Any]],
    cdr_waves: dict[str, Any] | None = None,
    continuous_runs: dict[str, Any] | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Assemble the unified ``factory.cockpit-snapshot/1`` payload."""
    generated = float(now_ts if now_ts is not None else time.time())
    ie_stats = compute_ie_per_hour(deliveries, now_ts=generated)
    f_sum = factory_loop.get('summary') or {}
    l_sum = lab_loop.get('summary') or {}
    r_sum = rsi_loop.get('summary') or {}

    connections = build_connections(
        factory_loop=factory_loop,
        lab_loop=lab_loop,
        rsi_loop=rsi_loop,
        deliveries=deliveries,
        slots=slots,
    )
    gw_caps = lab_loop.get('gateway_capabilities') if isinstance(lab_loop.get('gateway_capabilities'), dict) else {}
    live_benchmark = build_live_benchmark_series(
        deliveries=deliveries,
        lab_requests=lab_loop.get('requests') or [],
        rsi_diagnoses=rsi_loop.get('diagnoses') or [],
        measurement_index_available=bool(gw_caps.get('measurements')),
    )
    backend_seams = build_backend_seams(
        factory_loop=factory_loop,
        lab_loop=lab_loop,
        rsi_loop=rsi_loop,
        live_benchmark=live_benchmark,
        slots=slots,
    )
    sealed_release_count = sum(1 for d in deliveries if isinstance(d, dict) and d.get('release_digest'))

    return {
        'schema': SCHEMA_SNAPSHOT,
        'generated_at': generated,
        'generated_at_iso': iso_utc(generated),
        'kpi': {
            'ie_per_hour': ie_stats,
            'factory': {
                'status': factory_loop.get('status', CapabilityStatus.LIVE.value),
                'active_intents': int(f_sum.get('active_intents') or 0),
                'active_plans': int(f_sum.get('active_plans') or 0),
                'active_schedulers': int(f_sum.get('active_schedulers') or 0),
                'total_runs': int(f_sum.get('total_scheduler_runs') or 0),
                'delivery_count': int(f_sum.get('delivery_count') or len(deliveries)),
                'sealed_release_count': int(f_sum.get('sealed_release_count') or sealed_release_count),
                'tlc_pass_rate': f_sum.get('tlc_pass_rate'),
            },
            'lab': {
                'status': lab_loop.get('status', CapabilityStatus.DEGRADED_OFFLINE.value),
                'queue_depth': int(l_sum.get('queue_depth') or 0),
                'running_count': int(l_sum.get('running_count') or 0),
                'reported_valid_count': int(l_sum.get('reported_valid_count') or 0),
                'online_devices': int(l_sum.get('online_devices') or 0),
                'diagnosis_requests': int(l_sum.get('diagnosis_requests') or 0),
            },
            'rsi': {
                'status': rsi_loop.get('status', CapabilityStatus.DEGRADED_OFFLINE.value),
                'autonomy_level': r_sum.get('autonomy_level') or 'A0',
                'mode': r_sum.get('mode') or 'Manual',
                'pending_approvals': int(r_sum.get('pending_approvals') or 0),
                'codex_tokens_remaining': r_sum.get('codex_tokens_remaining'),
                'diagnosis_count': int(r_sum.get('diagnosis_count') or 0),
            },
        },
        'live_benchmark': live_benchmark,
        'loops': {
            'factory': factory_loop,
            'lab': lab_loop,
            'rsi': rsi_loop,
        },
        'connections': connections,
        'backend_seams': backend_seams,
        'deliveries': deliveries,
        'lineages': lineages,
        'slots': slots,
        'cdr_waves': cdr_waves or {'waves': [], 'carryover_progression': [], 'active_profile': None},
        'continuous_runs': continuous_runs or {'active_campaign_id': None, 'campaigns': []},
    }

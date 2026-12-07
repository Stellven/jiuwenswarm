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

SCHEMA_SNAPSHOT = 'factory.cockpit-snapshot/1'
SCHEMA_LINEAGE = 'factory.cockpit-lineage/1'
SCHEMA_SLOTS = 'factory.cockpit-slots/1'
SCHEMA_SLOT_RESULT = 'factory.cockpit-slot-result/1'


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
            'kind': 'dashed',
            'from_loop': 'rsi',
            'to_loop': 'lab',
            'label': 'RSI Diagnosis Advisory -> Lab Thread',
            'slot_id': 'rsi.diagnosis_reply_to_lab',
            'status': (slot_map.get('rsi.diagnosis_reply_to_lab') or {}).get('status', CapabilityStatus.PLANNED_SLOT.value),
            'count': 0,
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
        'loops': {
            'factory': factory_loop,
            'lab': lab_loop,
            'rsi': rsi_loop,
        },
        'connections': connections,
        'deliveries': deliveries,
        'lineages': lineages,
        'slots': slots,
    }

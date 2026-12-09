"""Declarative registry of reserved future extension slots for the 3-Loop Software Factory Cockpit.

Each slot models a future cross-loop or intra-loop capability (Multi-Delivery IE/h,
autonomous Lab daemon, general benchmark validators, CLI-to-daemon RSI iteration,
A2-A4 Factory writeback, and RSI -> Lab diagnosis reply). When not yet promoted to
``live``, invoking a slot fails cleanly with HTTP 501 and a machine-readable contract
descriptor so downstream UI panels and sibling teams can wire handlers incrementally.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from . import lab_observed_report
from .cockpit_schema import (
    CapabilityStatus,
    SCHEMA_SLOTS,
    SCHEMA_SLOT_RESULT,
    compute_ie_per_hour,
)

SlotHandler = Callable[[dict[str, Any], dict[str, Any] | None], dict[str, Any]]


class SlotNotFoundError(KeyError):
    """Raised when a requested slot ID is not registered."""


class SlotNotReadyError(RuntimeError):
    """Raised when a registered slot is not yet ``live`` or has no attached handler."""

    def __init__(self, slot: dict[str, Any], message: str | None = None):
        self.slot = dict(slot)
        self.status_code = 501
        self.message = message or (
            f"Extension slot {slot['id']!r} is currently in state {slot['status']!r} "
            "and does not yet have an active live handler."
        )
        super().__init__(self.message)

    def to_payload(self) -> dict[str, Any]:
        return {
            'schema': SCHEMA_SLOT_RESULT,
            'slot_id': self.slot['id'],
            'status': self.slot['status'],
            'implemented': False,
            'message': self.message,
            'contract_schema': self.slot.get('contract_schema'),
            'prerequisites': list(self.slot.get('prerequisites') or []),
            'code_anchors': list(self.slot.get('code_anchors') or []),
        }


@dataclass
class SlotSpec:
    id: str
    title: str
    loop: str
    direction: str
    status: str
    description: str
    contract_schema: str
    prerequisites: list[str] = field(default_factory=list)
    code_anchors: list[str] = field(default_factory=list)
    handler: SlotHandler | None = None

    def to_public(self) -> dict[str, Any]:
        return {
            'id': self.id,
            'title': self.title,
            'loop': self.loop,
            'direction': self.direction,
            'status': self.status,
            'invocable': self.status == CapabilityStatus.LIVE.value and self.handler is not None,
            'description': self.description,
            'contract_schema': self.contract_schema,
            'prerequisites': list(self.prerequisites),
            'code_anchors': list(self.code_anchors),
        }


def _handle_multi_delivery_feed(payload: dict[str, Any], context: dict[str, Any] | None) -> dict[str, Any]:
    """Live Slot 1 handler: expose multi-delivery fan-out records and IE/h throughput."""
    factory_adapter = (context or {}).get('factory_adapter')
    deliveries: list[dict[str, Any]] = []
    if factory_adapter is not None:
        collected = factory_adapter.collect()
        deliveries = list(collected.get('deliveries') or [])

    task_filter = payload.get('task_id')
    run_filter = payload.get('run_id')
    if isinstance(task_filter, str) and task_filter.strip():
        deliveries = [d for d in deliveries if str(d.get('task_id') or '') == task_filter.strip()]
    if isinstance(run_filter, str) and run_filter.strip():
        deliveries = [d for d in deliveries if str(d.get('run_id') or '') == run_filter.strip()]

    per_run_counts: dict[str, int] = {}
    for item in deliveries:
        key = str(item.get('run_id') or item.get('task_id') or item.get('delivery_id') or '')
        if key:
            per_run_counts[key] = per_run_counts.get(key, 0) + 1

    ie_stats = compute_ie_per_hour(deliveries)
    return {
        'schema': 'factory.multi-delivery-feed/1',
        'delivery_count': len(deliveries),
        'multi_delivery_runs': ie_stats['multi_delivery_runs'],
        'per_run_counts': per_run_counts,
        'ie_per_hour': ie_stats,
        'deliveries': deliveries,
    }


def _handle_lab_autonomous_daemon(payload: dict[str, Any], context: dict[str, Any] | None) -> dict[str, Any]:
    """Live Slot 2 handler: inspect or trigger N-Spark Lab Loop Manager (:19220) daemon operations."""
    lab_adapter = (context or {}).get('lab_adapter')
    if lab_adapter is None:
        raise ValueError('LabBridgeAdapter is not attached to Cockpit context')

    action = str(payload.get('action') or 'status').strip().lower()
    if action == 'status':
        lab_data = lab_adapter.collect()
        return {
            'schema': 'factory.lab-daemon-claim/1',
            'action': 'status',
            'status': lab_data.get('status'),
            'source': lab_data.get('source'),
            'degraded_reason': lab_data.get('degraded_reason'),
            'gateway_capabilities': lab_data.get('gateway_capabilities'),
            'targets': lab_data.get('targets') or [],
            'queue': lab_data.get('queue') or {'deliveries': [], 'unavailable_targets': []},
            'online_devices': (lab_data.get('summary') or {}).get('online_devices', 0),
        }
    if action == 'submit_experiment':
        spec = payload.get('experiment')
        if spec is None:
            spec = {k: v for k, v in payload.items() if k != 'action'}
        submitted = lab_adapter.submit_gateway_experiment(spec)
        return {
            'schema': 'factory.lab-daemon-claim/1',
            'action': 'submit_experiment',
            'submission': submitted,
        }
    if action == 'retry_request':
        spec = payload.get('retry')
        if spec is None:
            spec = {k: v for k, v in payload.items() if k != 'action'}
        retried = lab_adapter.retry_gateway_request(spec)
        return {
            'schema': 'factory.lab-daemon-claim/1',
            'action': 'retry_request',
            'retry': retried,
        }
    raise ValueError("Unsupported Lab daemon action; expected 'status', 'submit_experiment', or 'retry_request'")


def _handle_lab_general_benchmark_validator(payload: dict[str, Any], context: dict[str, Any] | None) -> dict[str, Any]:
    """Live Slot 3 handler: run pluggable benchmark validators and emit a digest-bound receipt."""
    report = payload.get('report')
    request_id = payload.get('request_id')
    rules = payload.get('rules')
    if rules is not None and not isinstance(rules, dict):
        raise ValueError('Validator rules must be a JSON object')

    if report is None and isinstance(request_id, str) and request_id.strip():
        lab_adapter = (context or {}).get('lab_adapter')
        factory_adapter = (context or {}).get('factory_adapter')
        if lab_adapter is None:
            raise ValueError('LabBridgeAdapter is not attached to Cockpit context')
        detail = lab_adapter.get_request_detail(request_id.strip(), factory_adapter=factory_adapter)
        if detail is None or not isinstance(detail.get('report'), dict):
            raise ValueError(f'No Lab report found for request {request_id.strip()!r}')
        report = detail['report']

    if report is None:
        return {
            'schema': lab_observed_report.VALIDATOR_RECEIPT_SCHEMA,
            'mode': 'catalog',
            'validated': False,
            'available_validators': sorted(lab_observed_report.BENCHMARK_VALIDATOR_REGISTRY.keys()),
        }
    if not isinstance(report, dict):
        raise ValueError('Benchmark validator requires a JSON object report')
    return lab_observed_report.validate_benchmark_report(report, rules=rules)


def _handle_rsi_diagnosis_reply_to_lab(payload: dict[str, Any], context: dict[str, Any] | None) -> dict[str, Any]:
    """Live Slot 6 handler: post a scoped, non-state-mutating RSI diagnosis_advisory to a Lab thread."""
    lab_adapter = (context or {}).get('lab_adapter')
    if lab_adapter is None:
        raise ValueError('LabBridgeAdapter is not attached to Cockpit context')

    if not payload:
        return {
            'schema': 'factory.lab-diagnosis-advisory/1',
            'mode': 'capability',
            'scoped_role': 'rsi',
            'allowed_message_type': 'diagnosis_advisory',
            'rsi_token_configured': bool(lab_adapter._resolved_rsi_token()),
            'mailbox_configured': bool(lab_adapter._resolved_url() or lab_adapter._resolved_mailbox_dir()),
        }

    req_id = str(payload.get('request_id') or '').strip()
    diagnosis_key = str(payload.get('diagnosis_key') or '').strip()
    report_sha256 = str(payload.get('report_sha256') or '').strip()
    advisory = str(payload.get('advisory') or '').strip()
    if not req_id or not diagnosis_key or not report_sha256 or not advisory:
        raise ValueError('diagnosis_advisory requires request_id, diagnosis_key, report_sha256, and advisory')

    posted = lab_adapter.post_diagnosis_advisory(
        req_id,
        diagnosis_key=diagnosis_key,
        report_sha256=report_sha256,
        advisory=advisory,
        proposed_fix=payload.get('proposed_fix'),
        confidence=payload.get('confidence'),
        run_id=payload.get('run_id'),
    )
    return {
        'schema': 'factory.lab-diagnosis-advisory/1',
        'request_id': req_id,
        **posted,
    }


def _builtin_slot_specs() -> list[SlotSpec]:
    return [
        SlotSpec(
            id='factory.multi_delivery_feed',
            title='Multi-Delivery Candidate Feed (IE/h)',
            loop='factory',
            direction='loop1_internal',
            status=CapabilityStatus.LIVE.value,
            description=(
                'Consumes multi-candidate fan-out graphs (C1..Ck -> deliver_1..k) from the Planner '
                'and tracks per-candidate delivery and IE/h throughput.'
            ),
            contract_schema='factory.multi-delivery-feed/1',
            prerequisites=[
                'Planner Multi-Delivery fan-out PR merged into M2',
                'Scheduler emits per-delivery release & lab_request observations',
            ],
            code_anchors=[
                'jiuwenswarm/factory/plan_compile.py',
                'jiuwenswarm/factory/cockpit_schema.py::compute_ie_per_hour',
            ],
            handler=_handle_multi_delivery_feed,
        ),
        SlotSpec(
            id='lab.autonomous_daemon',
            title='Autonomous Multi-Request Lab Daemon',
            loop='lab',
            direction='loop2_internal',
            status=CapabilityStatus.LIVE.value,
            description=(
                'Connects to the N-Spark Lab Loop Manager (:19220) to inspect live fleet targets/queue '
                'and dispatch autonomous experiments or retries across Spark devices.'
            ),
            contract_schema='factory.lab-daemon-claim/1',
            prerequisites=[
                'N-Spark Lab Loop Manager (:19220) running at FACTORY_LAB_MANAGER_URL',
                'Spark device fleet registration and lease heartbeat in lab_agent',
            ],
            code_anchors=[
                'deploy/lab_agent/lab_loop_manager.py',
                'jiuwenswarm/factory/lab_http.py',
            ],
            handler=_handle_lab_autonomous_daemon,
        ),
        SlotSpec(
            id='lab.general_benchmark_validator',
            title='General Benchmark Validator Plugin',
            loop='lab',
            direction='loop2_internal',
            status=CapabilityStatus.LIVE.value,
            description=(
                'Runs pluggable benchmark validators (decode throughput, TTFT, cgroup peak memory, '
                'bit-exact parity, and P99 tail latency) and returns digest-bound receipts.'
            ),
            contract_schema='factory.lab-validator-plugin/1',
            prerequisites=[
                'Pluggable check registry in lab_observed_report.py',
                'Digest-bound validator receipts aligned with contract.measurement.observed',
            ],
            code_anchors=[
                'jiuwenswarm/factory/lab_observed_report.py::validate_benchmark_report',
                'jiuwenswarm/factory/lab_report_markdown.py',
            ],
            handler=_handle_lab_general_benchmark_validator,
        ),
        SlotSpec(
            id='rsi.approved_fix_to_iteration',
            title='Approved Fix -> RSI Reproduce / Iterate Trigger',
            loop='rsi',
            direction='loop3_to_loop2',
            status=CapabilityStatus.CLI_ONLY.value,
            description=(
                'Dispatches an operator-approved RSI proposed_fix directly into rsi reproduce or '
                'rsi iterate under the shared cgroup/token budget instead of logging approval only.'
            ),
            contract_schema='software-factory-rsi/iteration-trigger/1',
            prerequisites=[
                'RSI orchestrator daemon wired to reproduction-host.js and iteration-host.js',
                'Unified human allowance covering both codex_tokens and spark_time_h',
            ],
            code_anchors=[
                'packages/software-factory-rsi/operations/orchestrator.mjs',
                'packages/software-factory-rsi/integrations/m2/reproduction-host.js',
                'packages/software-factory-rsi/integrations/m2/iteration-host.js',
            ],
        ),
        SlotSpec(
            id='rsi.a2_a4_factory_writeback',
            title='RSI A2-A4 Factory Writeback & CC Admission',
            loop='rsi',
            direction='loop3_to_loop1',
            status=CapabilityStatus.PLANNED_SLOT.value,
            description=(
                'Connects RSI controller A2-A4 actions (create_child, request_qualification via '
                'independent Referee, admit_child into CC Library, submit_factory_attempt, promote, roll_back) to M2.'
            ),
            contract_schema='software-factory-rsi/factory-writeback/1',
            prerequisites=[
                'Independent signed Referee verification keypair and admission verifier',
                'M2 adapter implementing create_child / admit_child / submit_factory_attempt',
            ],
            code_anchors=[
                'packages/software-factory-rsi/rsi/core/controller.js',
                'jiuwenswarm/factory/cc_factory.py',
            ],
        ),
        SlotSpec(
            id='rsi.diagnosis_reply_to_lab',
            title='RSI Diagnosis Advisory -> Lab Thread Reply',
            loop='rsi',
            direction='loop3_to_loop2',
            status=CapabilityStatus.LIVE.value,
            description=(
                'Posts a structured, non-state-mutating diagnosis_advisory back onto the originating '
                'Lab request thread using the scoped RSI bearer role.'
            ),
            contract_schema='factory.lab-diagnosis-advisory/1',
            prerequisites=[
                'Scoped write role for advisory-only RSI messages in lab_http.py / lab_mailbox.py',
                'Correlated diagnosis_key and report_sha256 verification on Lab receipt',
            ],
            code_anchors=[
                'jiuwenswarm/factory/lab_mailbox.py',
                'jiuwenswarm/factory/lab_http.py',
                'deploy/lab_agent/lab_loop_manager.py',
            ],
            handler=_handle_rsi_diagnosis_reply_to_lab,
        ),
    ]


class SlotRegistry:
    """In-memory declarative registry for 3-Loop Cockpit extension slots."""

    def __init__(self, specs: list[SlotSpec] | None = None):
        initial = specs if specs is not None else _builtin_slot_specs()
        self._slots: dict[str, SlotSpec] = {spec.id: spec for spec in initial}

    def list_slots(self) -> list[dict[str, Any]]:
        return [spec.to_public() for spec in self._slots.values()]

    def list_envelope(self) -> dict[str, Any]:
        items = self.list_slots()
        return {
            'schema': SCHEMA_SLOTS,
            'count': len(items),
            'slots': items,
        }

    def get_slot(self, slot_id: str) -> SlotSpec:
        if slot_id not in self._slots:
            raise SlotNotFoundError(f'Unknown extension slot: {slot_id!r}')
        return self._slots[slot_id]

    def register_handler(
        self,
        slot_id: str,
        handler: SlotHandler,
        *,
        status: str = CapabilityStatus.LIVE.value,
    ) -> dict[str, Any]:
        spec = self.get_slot(slot_id)
        spec.handler = handler
        spec.status = status
        return spec.to_public()

    def invoke_slot(
        self,
        slot_id: str,
        payload: dict[str, Any] | None = None,
        *,
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        spec = self.get_slot(slot_id)
        if spec.status != CapabilityStatus.LIVE.value or spec.handler is None:
            raise SlotNotReadyError(spec.to_public())
        result = spec.handler(dict(payload or {}), context)
        return {
            'schema': SCHEMA_SLOT_RESULT,
            'slot_id': spec.id,
            'status': spec.status,
            'implemented': True,
            'result': result,
        }


def default_slot_registry() -> SlotRegistry:
    return SlotRegistry()

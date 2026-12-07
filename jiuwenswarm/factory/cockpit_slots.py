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

from .cockpit_schema import CapabilityStatus, SCHEMA_SLOTS, SCHEMA_SLOT_RESULT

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


def _builtin_slot_specs() -> list[SlotSpec]:
    return [
        SlotSpec(
            id='factory.multi_delivery_feed',
            title='Multi-Delivery Candidate Feed (IE/h)',
            loop='factory',
            direction='loop1_internal',
            status=CapabilityStatus.READY_FOR_PR.value,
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
        ),
        SlotSpec(
            id='lab.autonomous_daemon',
            title='Autonomous Multi-Request Lab Daemon',
            loop='lab',
            direction='loop2_internal',
            status=CapabilityStatus.PLANNED_SLOT.value,
            description=(
                'Replaces single-request manual muk_worker.py binding with a persistent Lab queue '
                'daemon claiming queued mailbox requests across one or more Spark devices.'
            ),
            contract_schema='factory.lab-daemon-claim/1',
            prerequisites=[
                'Persistent multi-request claim lock in lab_mailbox.py / lab_http.py',
                'Spark device fleet registration and lease heartbeat in lab_agent',
            ],
            code_anchors=[
                'jiuwenswarm/lab_agent/muk_worker.py',
                'jiuwenswarm/factory/lab_http.py',
            ],
        ),
        SlotSpec(
            id='lab.general_benchmark_validator',
            title='General Benchmark Validator Plugin',
            loop='lab',
            direction='loop2_internal',
            status=CapabilityStatus.PLANNED_SLOT.value,
            description=(
                'Extends lab_observed_report.py beyond tokens_present and version_memory_bound to '
                'validate general TTFT, decode throughput, memory ceiling, and IFBench quality plugins.'
            ),
            contract_schema='factory.lab-validator-plugin/1',
            prerequisites=[
                'Pluggable check registry in lab_observed_report.py',
                'Signed validator receipts aligned with contract.measurement.observed',
            ],
            code_anchors=[
                'jiuwenswarm/factory/lab_observed_report.py',
                'jiuwenswarm/factory/lab_report_markdown.py',
            ],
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
            status=CapabilityStatus.PLANNED_SLOT.value,
            description=(
                'Posts a structured rsi_diagnosis_advisory back onto the originating Lab request thread '
                'once Lab bearer role permissions allow scoped advisory replies.'
            ),
            contract_schema='factory.lab-diagnosis-advisory/1',
            prerequisites=[
                'Scoped write role for advisory-only RSI messages in lab_http.py / lab_mailbox.py',
                'Correlated diagnosis_key and report_sha256 verification on Lab receipt',
            ],
            code_anchors=[
                'jiuwenswarm/factory/lab_http.py',
                'packages/software-factory-rsi/operations/lab-diagnosis.mjs',
            ],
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

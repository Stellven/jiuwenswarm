"""Live step-by-step Scheduler IR snapshot recorder for Demo Video Scenes 4 & 5 (#253).

Captures real TaskGraph node execution transitions, per-node Actor -> Checker -> Verifier
evidence & retry loops, and C x D x R dimensional slot mixing & pruning funnels directly
to JSON artifacts consumed by ``engineering_report.py``.
"""
from __future__ import annotations

import json
from pathlib import Path
import time
from typing import Any


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


class IRRecorder:
    """Append-only, atomically persisted step-by-step IR recorder for one Factory wave."""

    def __init__(self, run_dir: Path | str, *, campaign_id: str, target_profile: str):
        self.run_dir = Path(run_dir)
        self.campaign_id = str(campaign_id)
        self.target_profile = str(target_profile)
        self.snapshots: list[dict[str, Any]] = []
        self.node_contracts: list[dict[str, Any]] = []
        self.signoffs: list[dict[str, Any]] = []
        self.rsi_rationale: dict[str, Any] = {}

    def record_node_contract(
        self,
        node_id: str,
        *,
        role: str,
        bound_cc: str,
        cc_version: str = "1.0.0",
        acceptance_gate: str = "",
        depends_on: list[str] | tuple[str, ...] = (),
        status: str = "proposed",
    ) -> dict[str, Any]:
        entry = {
            "node_id": node_id,
            "depends_on": list(depends_on),
            "role": role,
            "bound_cc": bound_cc,
            "cc_version": cc_version,
            "acceptance_gate": acceptance_gate,
            "status": status,
        }
        self.node_contracts = [n for n in self.node_contracts if n["node_id"] != node_id]
        self.node_contracts.append(entry)
        _atomic_write_json(self.run_dir / "scheduler_dag_ir.json", {
            "format": "factory.scheduler-dag-ir/1",
            "campaign_id": self.campaign_id,
            "target_profile": self.target_profile,
            "nodes": self.node_contracts,
        })
        return entry

    def record_signoff(
        self,
        candidate_id: str,
        *,
        binary_sha256: str,
        build_status: str,
        verifier_status: str,
        correction_trace: str = "none",
        signoff: str = "APPROVED",
    ) -> dict[str, Any]:
        rec = {
            "candidate_id": candidate_id,
            "binary_sha256": binary_sha256,
            "build_status": build_status,
            "verifier_status": verifier_status,
            "correction_trace": correction_trace,
            "signoff": signoff,
            "recorded_at": round(time.time(), 3),
        }
        self.signoffs = [r for r in self.signoffs if r["candidate_id"] != candidate_id]
        self.signoffs.append(rec)
        _atomic_write_json(self.run_dir / "build_verify_signoff.json", {
            "format": "factory.build-signoff/1",
            "campaign_id": self.campaign_id,
            "records": self.signoffs,
        })
        return rec

    def record_step(
        self,
        title: str,
        *,
        summary: str = "",
        nodes: list[str] | None = None,
        completed_nodes: list[str] = (),
        active_nodes: list[str] = (),
        node_triads: list[dict[str, Any]] = (),
        slot_mixing: dict[str, Any] | None = None,
        code_diffs: list[dict[str, Any]] = (),
        ir_excerpt: Any = None,
    ) -> dict[str, Any]:
        snap = {
            "step": len(self.snapshots) + 1,
            "timestamp": round(time.time(), 3),
            "title": title,
            "summary": summary,
            "nodes": list(nodes) if nodes is not None else [n["node_id"] for n in self.node_contracts],
            "completed_nodes": list(completed_nodes),
            "active_nodes": list(active_nodes),
            "node_triads": list(node_triads),
            "slot_mixing": dict(slot_mixing) if slot_mixing else None,
            "code_diffs": list(code_diffs),
            "ir_excerpt": ir_excerpt,
        }
        self.snapshots.append(snap)
        _atomic_write_json(self.run_dir / "ir_snapshots.json", {
            "format": "factory.ir-snapshots/1",
            "campaign_id": self.campaign_id,
            "target_profile": self.target_profile,
            "snapshots": self.snapshots,
        })
        return snap

    def record_rsi_rationale(
        self,
        summary: str,
        *,
        cc_attribution: list[dict[str, Any]] = (),
        recommended_next_parent: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        self.rsi_rationale = {
            "format": "factory.rsi-selection-rationale/1",
            "campaign_id": self.campaign_id,
            "target_profile": self.target_profile,
            "summary": summary,
            "cc_attribution": list(cc_attribution),
            "recommended_next_parent": dict(recommended_next_parent) if recommended_next_parent else None,
        }
        _atomic_write_json(self.run_dir / "rsi_selection_rationale.json", self.rsi_rationale)
        return self.rsi_rationale

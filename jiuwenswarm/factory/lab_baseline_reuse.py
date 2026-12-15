"""Reusable stock, parent, and cross-quantization baseline evaluation (#143).

Keeps baseline selection and shared-measurement deduplication strictly separate
from delivery custody (#145/#127). A compatible verified receipt is reused
without launching stock again; missing or incompatible evidence records the
exact mismatch reasons and schedules at most ONE shared measurement request
across all applicable candidate arms.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import threading
from typing import Any

from .lab_mailbox import canonical

SCHEMA = "factory.lab-baseline-reuse/1"
REFERENCE_ROLES = frozenset({"stock", "parent", "cross_quant_reference"})


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256_canonical(obj: Any) -> str:
    return hashlib.sha256(canonical(obj).encode("utf-8")).hexdigest()


def normalize_launch_fingerprint(launch: dict | None) -> dict:
    """Return a canonical launch-settings summary and digest."""
    raw = dict(launch or {})
    argv = [str(x) for x in (raw.get("argv") or [])]
    env = {str(k): str(v) for k, v in sorted((raw.get("env") or {}).items())}
    summary: dict[str, Any] = {
        "argv": argv,
        "env": env,
    }
    for key in ("context", "ngl", "batch", "ubatch", "threads"):
        if raw.get(key) is not None:
            summary[key] = raw[key]
    digest = raw.get("launch_digest") or _sha256_canonical(summary)
    return {"digest": str(digest), "settings": summary}


def normalize_workload_fingerprint(workload: dict | None) -> dict:
    """Return a canonical workload/decoding/scorer summary and digest."""
    raw = dict(workload or {})
    decoding = dict(raw.get("decoding") or {})
    summary: dict[str, Any] = {
        "requests": raw.get("requests") or [],
        "decoding": {
            "temperature": decoding.get("temperature"),
            "seed": decoding.get("seed"),
            "max_tokens": decoding.get("max_tokens"),
            "stream": decoding.get("stream"),
            "greedy": decoding.get("greedy"),
        },
        "scorer": raw.get("scorer"),
        "tool": raw.get("tool"),
    }
    digest = raw.get("workload_digest") or _sha256_canonical(summary)
    return {"digest": str(digest), "spec": summary}


def build_compatibility_profile(spec: dict) -> dict:
    """Extract the canonical compatibility dimensions required by #143."""
    model = dict(spec.get("model") or {})
    engine = dict(spec.get("engine") or {})
    hardware = dict(spec.get("hardware") or {})
    launch = normalize_launch_fingerprint(spec.get("launch"))
    workload = normalize_workload_fingerprint(spec.get("workload"))
    contract = dict(spec.get("contract") or {})

    profile = {
        "pack_manifest_sha256": model.get("pack_manifest_sha256") or spec.get("pack_manifest_sha256"),
        "model_id": model.get("id") or model.get("name") or spec.get("model_id"),
        "quantization": model.get("quantization") or spec.get("quantization"),
        "arm_id": spec.get("arm_id") or engine.get("arm_id") or "stock",
        "engine_revision": engine.get("revision") or engine.get("base_commit") or spec.get("engine_revision"),
        "head_tree": engine.get("head_tree") or spec.get("head_tree"),
        "executable_sha256": engine.get("executable_sha256") or spec.get("executable_sha256"),
        "recipe": engine.get("recipe") or spec.get("recipe"),
        "physical_device_id": hardware.get("physical_device_id") or spec.get("physical_device_id"),
        "target_profile": hardware.get("target_profile") or spec.get("target_profile"),
        "launch_digest": launch["digest"],
        "launch_settings": launch["settings"],
        "contract_id": contract.get("id") or spec.get("contract_id"),
        "contract_sha256": contract.get("sha256") or spec.get("contract_sha256"),
        "workload_digest": workload["digest"],
        "workload_spec": workload["spec"],
    }
    return profile


def compatibility_key_sha256(profile: dict, *, reference_role: str = "stock") -> str:
    """Deterministic key deduplicating shared baseline measurements across candidates."""
    key_material = {
        "reference_role": reference_role,
        "pack_manifest_sha256": profile.get("pack_manifest_sha256"),
        "quantization": profile.get("quantization"),
        "arm_id": profile.get("arm_id"),
        "engine_revision": profile.get("engine_revision"),
        "head_tree": profile.get("head_tree"),
        "executable_sha256": profile.get("executable_sha256"),
        "recipe": profile.get("recipe"),
        "physical_device_id": profile.get("physical_device_id"),
        "target_profile": profile.get("target_profile"),
        "launch_digest": profile.get("launch_digest"),
        "contract_sha256": profile.get("contract_sha256"),
        "workload_digest": profile.get("workload_digest"),
    }
    return _sha256_canonical(key_material)


def comparison_kind_for(reference_role: str) -> str:
    if reference_role == "cross_quant_reference":
        return "cross_quantization"
    if reference_role == "parent":
        return "parent_improvement"
    return "same_pack_stock_parity"


def _resident_screen(receipt: dict) -> bool:
    return receipt.get("schema") == "factory.resident-receipt/1" or "resident_comparison" in receipt


def evaluate_baseline_compatibility(
    expected_spec: dict,
    candidate_receipt: dict,
    *,
    reference_role: str = "stock",
    require_prefix_evidence: bool = True,
    require_raw_parity_and_ttft: bool = True,
) -> dict:
    """Strictly verify whether an existing baseline receipt is reusable for expected_spec.

    Returns {compatible, mismatches, reference_role, comparison_kind}.
    """
    if reference_role not in REFERENCE_ROLES:
        raise ValueError(f"Unsupported reference_role {reference_role!r}; expected one of {sorted(REFERENCE_ROLES)}")

    expected = build_compatibility_profile(expected_spec)
    actual = build_compatibility_profile(candidate_receipt.get("provenance") or candidate_receipt)
    mismatches: list[dict[str, Any]] = []

    def add_mismatch(field: str, code: str, exp: Any, act: Any, reason: str):
        mismatches.append({
            "field": field,
            "code": code,
            "expected": exp,
            "actual": act,
            "reason": reason,
        })

    if _resident_screen(candidate_receipt):
        add_mismatch("purpose", "screening_only", "independent baseline", "fast_screening",
                     "Resident screening requires an independent baseline")

    if not candidate_receipt.get("report_valid", True) or candidate_receipt.get("outcome") != "completed":
        add_mismatch(
            "report_status",
            "invalid_or_incomplete_report",
            {"report_valid": True, "outcome": "completed"},
            {"report_valid": candidate_receipt.get("report_valid"), "outcome": candidate_receipt.get("outcome")},
            "Baseline report is not a completed, valid report",
        )

    # 1. Exact model pack and quantization check (never allow MXFP4 <-> IQ2_XS reuse).
    exp_quant = expected.get("quantization")
    act_quant = actual.get("quantization")
    if exp_quant and act_quant and str(exp_quant).lower() != str(act_quant).lower():
        add_mismatch(
            "model.quantization",
            "cross_quantization_mismatch",
            exp_quant,
            act_quant,
            f"Quantization mismatch ({act_quant} cannot be reused for {exp_quant})",
        )
    exp_pack = expected.get("pack_manifest_sha256")
    act_pack = actual.get("pack_manifest_sha256")
    if not exp_pack or not act_pack or exp_pack != act_pack:
        add_mismatch(
            "model.pack_manifest_sha256",
            "model_pack_mismatch",
            exp_pack,
            act_pack,
            "Exact staged model pack manifest digest does not match",
        )

    # 2. Engine revision / build identity and recipe.
    for field, code, label in (
        ("engine_revision", "engine_revision_mismatch", "Engine revision / base commit"),
        ("head_tree", "engine_tree_mismatch", "Engine source head_tree"),
        ("executable_sha256", "executable_digest_mismatch", "Compiled executable SHA-256"),
        ("recipe", "recipe_mismatch", "Build recipe"),
    ):
        exp_val = expected.get(field)
        act_val = actual.get(field)
        if exp_val is not None and exp_val != act_val:
            add_mismatch(field, code, exp_val, act_val, f"{label} differs between contract and baseline receipt")

    # 3. Physical hardware and profile.
    for field, code, label in (
        ("target_profile", "target_profile_mismatch", "Target profile"),
        ("physical_device_id", "hardware_mismatch", "Physical hardware device"),
    ):
        exp_val = expected.get(field)
        act_val = actual.get(field)
        if exp_val is not None and exp_val != act_val:
            add_mismatch(field, code, exp_val, act_val, f"{label} does not match")

    # 4. Launch settings.
    if expected.get("launch_digest") != actual.get("launch_digest"):
        add_mismatch(
            "launch",
            "launch_settings_mismatch",
            expected.get("launch_settings"),
            actual.get("launch_settings"),
            "Launch arguments, environment, or runtime flags differ",
        )

    # 5. Contract / workload / decoding / scorer.
    if expected.get("contract_sha256") and expected.get("contract_sha256") != actual.get("contract_sha256"):
        add_mismatch(
            "contract.sha256",
            "contract_mismatch",
            expected.get("contract_sha256"),
            actual.get("contract_sha256"),
            "Evaluation contract digest differs",
        )
    exp_wl = expected.get("workload_spec") or {}
    act_wl = actual.get("workload_spec") or {}
    if exp_wl.get("decoding") != act_wl.get("decoding"):
        add_mismatch(
            "workload.decoding",
            "decoding_mismatch",
            exp_wl.get("decoding"),
            act_wl.get("decoding"),
            "Decoding settings (temperature/seed/max_tokens/stream/greedy) differ",
        )
    if exp_wl.get("scorer") != act_wl.get("scorer"):
        add_mismatch(
            "workload.scorer",
            "scorer_mismatch",
            exp_wl.get("scorer"),
            act_wl.get("scorer"),
            "Evaluation scorer differs",
        )
    if expected.get("workload_digest") != actual.get("workload_digest"):
        add_mismatch(
            "workload",
            "workload_mismatch",
            expected.get("workload_digest"),
            actual.get("workload_digest"),
            "Workload requests/prompts differ",
        )

    # 6. Raw parity / TTFT / exact-prefix evidence completeness.
    raw_ev = candidate_receipt.get("raw_evidence") or {}
    if require_raw_parity_and_ttft:
        ttft_samples = raw_ev.get("ttft_samples")
        if not isinstance(ttft_samples, list) or not ttft_samples:
            add_mismatch(
                "raw_evidence.ttft_samples",
                "missing_raw_ttft_samples",
                "non-empty numeric samples",
                ttft_samples,
                "Baseline report lacks raw TTFT sample evidence",
            )
        parity = raw_ev.get("greedy_parity")
        if not isinstance(parity, dict) or not parity.get("present", bool(parity)):
            add_mismatch(
                "raw_evidence.greedy_parity",
                "missing_raw_parity_evidence",
                "greedy parity outputs/hashes",
                parity,
                "Baseline report lacks raw greedy parity evidence",
            )
    if require_prefix_evidence:
        prefix = raw_ev.get("exact_prefix_reuse")
        if not isinstance(prefix, dict) or not prefix.get("verified"):
            add_mismatch(
                "raw_evidence.exact_prefix_reuse",
                "missing_prefix_evidence",
                {"verified": True},
                prefix,
                "Baseline report lacks verified exact-prefix reuse evidence",
            )

    return {
        "schema": SCHEMA,
        "compatible": len(mismatches) == 0,
        "reference_role": reference_role,
        "comparison_kind": comparison_kind_for(reference_role),
        "mismatches": mismatches,
        "expected_key_sha256": compatibility_key_sha256(expected, reference_role=reference_role),
    }


def compute_metric_comparison(
    candidate_metrics: dict[str, float],
    reference_metrics: dict[str, float],
    *,
    reference_role: str = "stock",
    reference_report_sha256: str | None = None,
    higher_is_better: dict[str, bool] | None = None,
) -> dict:
    """Compute per-metric deltas and ratios between a candidate and a reference receipt."""
    hib = {
        "decode_rate": True,
        "prefill_rate": True,
        "e2e_output_tok_s": True,
        "ttft": False,
        "client_ttft_ms": False,
        "peak_memory": False,
    }
    if higher_is_better:
        hib.update(higher_is_better)

    deltas: dict[str, dict[str, Any]] = {}
    for metric, cand_val in sorted(candidate_metrics.items()):
        if metric not in reference_metrics:
            continue
        ref_val = reference_metrics[metric]
        if not isinstance(cand_val, (int, float)) or not isinstance(ref_val, (int, float)):
            continue
        diff = round(float(cand_val) - float(ref_val), 6)
        ratio = round(float(cand_val) / float(ref_val), 6) if float(ref_val) != 0 else None
        is_higher_better = hib.get(metric, True)
        if ratio is None:
            speedup = None
            improved = None
        else:
            speedup = ratio if is_higher_better else round(float(ref_val) / float(cand_val), 6) if float(cand_val) != 0 else None
            improved = (cand_val > ref_val) if is_higher_better else (cand_val < ref_val)
        deltas[metric] = {
            "candidate": float(cand_val),
            "reference": float(ref_val),
            "delta": diff,
            "ratio": ratio,
            "speedup": speedup,
            "improved": improved,
            "higher_is_better": is_higher_better,
        }

    return {
        "reference_role": reference_role,
        "comparison_kind": comparison_kind_for(reference_role),
        "reference_report_sha256": reference_report_sha256,
        "metrics": deltas,
    }


class BaselineReuseRegistry:
    """Durable registry of reusable baseline receipts and deduplicated shared requests."""

    def __init__(self, state_path: Path):
        self.state_path = Path(state_path)
        self._lock = threading.RLock()
        self._receipts: dict[str, dict] = {}          # report_sha256 -> receipt
        self._shared_requests: dict[str, dict] = {}   # baseline_key_sha256 -> shared request record
        self._load()

    def _load(self):
        if not self.state_path.is_file():
            return
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(data, dict):
            self._receipts = dict(data.get("receipts") or {})
            self._shared_requests = dict(data.get("shared_requests") or {})

    def _save(self):
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(
                {
                    "schema": SCHEMA,
                    "receipts": self._receipts,
                    "shared_requests": self._shared_requests,
                },
                indent=2,
                sort_keys=True,
            ) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, self.state_path)

    def register_receipt(self, receipt: dict) -> dict:
        """Store a verified baseline receipt and satisfy any pending shared request for its key."""
        if _resident_screen(receipt):
            raise ValueError("Resident screening cannot register an independent baseline")
        report_sha = str(receipt.get("report_sha256") or "").strip()
        if not report_sha:
            raise ValueError("Baseline receipt requires report_sha256")
        role = str(receipt.get("reference_role") or "stock")
        if role not in REFERENCE_ROLES:
            raise ValueError(f"Unsupported reference_role {role!r}")

        profile = build_compatibility_profile(receipt.get("provenance") or receipt)
        key = compatibility_key_sha256(profile, reference_role=role)
        stored = dict(receipt)
        stored["reference_role"] = role
        stored["comparison_kind"] = comparison_kind_for(role)
        stored["compatibility_key_sha256"] = key
        stored.setdefault("registered_at", _utc_now())

        with self._lock:
            self._receipts[report_sha] = stored
            pending = self._shared_requests.get(key)
            if pending is not None and stored.get("report_valid", True) and stored.get("outcome") == "completed":
                pending["status"] = "completed"
                pending["fulfilled_by_report_sha256"] = report_sha
                pending["completed_at"] = _utc_now()
            self._save()
        return dict(stored)

    def list_state(self) -> dict:
        with self._lock:
            return {
                "schema": SCHEMA,
                "receipts": list(self._receipts.values()),
                "shared_requests": list(self._shared_requests.values()),
            }

    def resolve_or_schedule(
        self,
        expected_spec: dict,
        *,
        candidate_id: str,
        reference_role: str = "stock",
        baseline_report_sha256: str | None = None,
        require_prefix_evidence: bool = True,
        require_raw_parity_and_ttft: bool = True,
        schedule_fn=None,
    ) -> dict:
        """Return a reusable baseline receipt OR explicit mismatch + ONE shared measurement request.

        Multiple candidates sharing the same compatibility key receive the exact same
        shared measurement request instead of multiplying stock measurements by N.
        """
        if reference_role not in REFERENCE_ROLES:
            raise ValueError(f"Unsupported reference_role {reference_role!r}")

        profile = build_compatibility_profile(expected_spec)
        key = compatibility_key_sha256(profile, reference_role=reference_role)
        comp_kind = comparison_kind_for(reference_role)

        with self._lock:
            checked_mismatches: list[dict] = []
            inspected_reports: list[str] = []

            # 1. If a specific baseline report digest was pinned, validate it first.
            if baseline_report_sha256:
                pinned = self._receipts.get(baseline_report_sha256)
                if pinned is None:
                    checked_mismatches.append({
                        "field": "baseline_report_sha256",
                        "code": "baseline_report_not_found",
                        "expected": baseline_report_sha256,
                        "actual": None,
                        "reason": f"Pinned baseline report {baseline_report_sha256} is not in Lab Manager's verified store",
                    })
                else:
                    inspected_reports.append(baseline_report_sha256)
                    verdict = evaluate_baseline_compatibility(
                        expected_spec,
                        pinned,
                        reference_role=reference_role,
                        require_prefix_evidence=require_prefix_evidence,
                        require_raw_parity_and_ttft=require_raw_parity_and_ttft,
                    )
                    if verdict["compatible"]:
                        return {
                            "schema": SCHEMA,
                            "status": "reused",
                            "compatible": True,
                            "reference_role": reference_role,
                            "comparison_kind": comp_kind,
                            "compatibility_key_sha256": key,
                            "baseline_receipt": dict(pinned),
                            "mismatches": [],
                            "shared_measurement_request": None,
                            "launched_new_measurement": False,
                        }
                    checked_mismatches.extend(verdict["mismatches"])
            else:
                # 2. Search all registered receipts of matching role (newest first).
                candidates = sorted(
                    (
                        r for r in self._receipts.values()
                        if r.get("reference_role") == reference_role
                    ),
                    key=lambda r: str(r.get("registered_at") or ""),
                    reverse=True,
                )
                for rec in candidates:
                    inspected_reports.append(rec["report_sha256"])
                    verdict = evaluate_baseline_compatibility(
                        expected_spec,
                        rec,
                        reference_role=reference_role,
                        require_prefix_evidence=require_prefix_evidence,
                        require_raw_parity_and_ttft=require_raw_parity_and_ttft,
                    )
                    if verdict["compatible"]:
                        return {
                            "schema": SCHEMA,
                            "status": "reused",
                            "compatible": True,
                            "reference_role": reference_role,
                            "comparison_kind": comp_kind,
                            "compatibility_key_sha256": key,
                            "baseline_receipt": dict(rec),
                            "mismatches": [],
                            "shared_measurement_request": None,
                            "launched_new_measurement": False,
                        }
                    if not checked_mismatches:
                        checked_mismatches = list(verdict["mismatches"])

            if not checked_mismatches:
                checked_mismatches.append({
                    "field": "baseline_receipt",
                    "code": "no_compatible_baseline",
                    "expected": key,
                    "actual": None,
                    "reason": f"No verified {reference_role} baseline receipt exists for this compatibility profile",
                })

            # 3. Deduplicate: at most ONE shared measurement request per compatibility key.
            existing = self._shared_requests.get(key)
            launched = False
            if existing is None:
                shared_request_id = f"labreq-base-{key[:16]}"
                extra_meta: dict[str, Any] = {}
                if schedule_fn is not None:
                    scheduled = schedule_fn(key, profile, reference_role)
                    if isinstance(scheduled, dict):
                        if scheduled.get("request_id"):
                            shared_request_id = str(scheduled["request_id"])
                        extra_meta = dict(scheduled)
                existing = {
                    "compatibility_key_sha256": key,
                    "shared_request_id": shared_request_id,
                    "reference_role": reference_role,
                    "comparison_kind": comp_kind,
                    "status": "scheduled",
                    "created_at": _utc_now(),
                    "shared_by_candidates": [candidate_id],
                    "gap_reasons": checked_mismatches,
                    "profile": profile,
                    **({k: v for k, v in extra_meta.items() if k not in {"request_id"}}),
                }
                self._shared_requests[key] = existing
                launched = True
            else:
                if candidate_id not in existing["shared_by_candidates"]:
                    existing["shared_by_candidates"].append(candidate_id)
            self._save()

            return {
                "schema": SCHEMA,
                "status": "shared_measurement_scheduled",
                "compatible": False,
                "reference_role": reference_role,
                "comparison_kind": comp_kind,
                "compatibility_key_sha256": key,
                "baseline_receipt": None,
                "inspected_reports": inspected_reports,
                "mismatches": checked_mismatches,
                "shared_measurement_request": dict(existing),
                "launched_new_measurement": launched,
            }

#!/usr/bin/env python3
from __future__ import annotations

import json
import math
import sys

# Canonical hardware limits matching jiuwenswarm/factory/targets.py HARDWARE_SPECS
_CANONICAL_SPECS: dict[str, tuple[float, float]] = {
    "bluezone-sm89": (736.0, 16.0),
    "spark-gb10": (273.0, 121.69),
    "dgx-spark-gb10": (273.0, 121.69),
    "dgx-spark": (273.0, 121.69),
}


def _resolve_hw(target: object) -> tuple[float, float]:
    if not isinstance(target, str) or not target.strip():
        raise ValueError("target_profile must be a non-empty string")
    name = target.strip()
    try:
        from jiuwenswarm.factory.targets import hardware_spec
        spec = hardware_spec(name)
        return float(spec["peak_bw_gbs"]), float(spec["usable_vram_gib"])
    except KeyError:
        if name in _CANONICAL_SPECS:
            return _CANONICAL_SPECS[name]
        raise ValueError(f"unknown target_profile: {name}") from None
    except ImportError:
        if name in _CANONICAL_SPECS:
            return _CANONICAL_SPECS[name]
        raise ValueError(f"unknown target_profile: {name}") from None


def _req_pos_float(val: object, name: str) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"{name} must be a positive number")
    out = float(val)
    if not math.isfinite(out) or out <= 0.0:
        raise ValueError(f"{name} must be a finite positive number")
    return out


def _profile_decode(inp: dict) -> dict:
    target = inp.get("target_profile")
    peak_bw, _ = _resolve_hw(target)
    tok_s = _req_pos_float(inp.get("measured_tok_s"), "measured_tok_s")
    active_gb = _req_pos_float(inp.get("active_bytes_gb"), "active_bytes_gb")
    ai_raw = inp.get("arithmetic_intensity_ratio")
    ai_ratio = 0.45 if ai_raw is None else _req_pos_float(ai_raw, "arithmetic_intensity_ratio")

    tok_ms = 1000.0 / tok_s
    achieved_bw = tok_s * active_gb
    diagnostic = None
    if "kernel_profile" in inp:
        from jiuwenswarm.factory import kernel_profile as kp
        if not isinstance(inp.get("profile_context"), dict) or inp["profile_context"].get("target_profile") != target:
            raise ValueError("kernel_profile requires matching profile_context")
        diagnostic = kp.summary(kp.validate(inp["kernel_profile"], inp["profile_context"]))
        if diagnostic["achieved_bw_gb_s"] is not None:
            achieved_bw = diagnostic["achieved_bw_gb_s"]
        if diagnostic["counters"] == "completed":
            ai_ratio = diagnostic["measured_ai_ratio"]
    bw_util = achieved_bw / peak_bw
    ideal_bw_ms = (active_gb / peak_bw) * 1000.0
    launch_overhead_ms = max(0.0, tok_ms - ideal_bw_ms)

    if ai_ratio >= 1.0:
        bclass = "compute"
        recs = ["backend.build_quantized_matmul_kernel", "backend.build_moe_block_fuser"]
    elif bw_util < 0.45:
        bclass = "launch_overhead"
        recs = [
            "backend.build_between_kernel_fuser",
            "backend.build_cuda_graph_pipeline",
            "runtime.build_draft_spec_decode",
        ]
    else:
        bclass = "memory_bandwidth"
        recs = [
            "runtime.build_draft_spec_decode",
            "runtime.build_mamba_spec_rollback",
            "backend.build_quantized_matmul_kernel",
        ]

    profile = {
        "target_profile": str(target).strip(),
        "peak_bw_gb_s": round(peak_bw, 2),
        "measured_tok_s": round(tok_s, 3),
        "active_bytes_gb": round(active_gb, 4),
        "achieved_bw_gb_s": round(achieved_bw, 2),
        "bw_utilization": round(bw_util, 4),
        "token_latency_ms": round(tok_ms, 3),
        "ideal_bw_ms": round(ideal_bw_ms, 3),
        "launch_overhead_ms": round(launch_overhead_ms, 3),
        "arithmetic_intensity_ratio": round(ai_ratio, 3),
        "bottleneck_class": bclass,
    }
    if diagnostic:
        calibrated = diagnostic["counters"] == "completed"
        profile.update(
            context=diagnostic["context"], calibration="measured" if calibrated else "modeled",
            bandwidth_source="measured" if diagnostic["achieved_bw_gb_s"] is not None else "modeled",
            arithmetic_intensity_ratio=ai_ratio if calibrated else profile["arithmetic_intensity_ratio"],
            modeled_bandwidth_gb_s=round(tok_s * active_gb, 2),
            classification_source="heuristic",
            top_5_bottleneck_kernels=diagnostic["top_kernels"],
            modeled_launch_overhead_ms=profile["launch_overhead_ms"],
            launch_overhead_ms=diagnostic["launch_overhead_ms"],
            launch_source="nsys_exposed_api" if diagnostic["launch_overhead_ms"] is not None else "unknown",
            launches_per_tok=diagnostic["launches_per_tok"], cuda_graph=diagnostic["cuda_graph"],
            counters=diagnostic["counters"], counter_reason=diagnostic["counter_reason"],
        )
    return {"profile": profile, "recommended_ccs": recs}


def _verify(inp: dict) -> dict:
    prof = inp.get("profile")
    recs = inp.get("recommended_ccs")
    if not isinstance(prof, dict):
        return {"done": False, "checks": [{"name": "valid_profile_object", "ok": False}]}
    try:
        expected_peak, _ = _resolve_hw(prof.get("target_profile"))
        peak = _req_pos_float(prof.get("peak_bw_gb_s"), "peak_bw_gb_s")
        ach = _req_pos_float(prof.get("achieved_bw_gb_s"), "achieved_bw_gb_s")
        pos_ok = True
        peak_matches = abs(peak - expected_peak) <= 0.5
    except ValueError:
        peak, ach, pos_ok, peak_matches = 0.0, 0.0, False, False
    bclass = prof.get("bottleneck_class")
    checks = [
        {"name": "positive_bandwidth", "ok": pos_ok},
        {"name": "peak_matches_target_profile", "ok": peak_matches},
        {"name": "physical_ceiling_plausible", "ok": pos_ok and peak_matches and ach <= peak * 1.15},
        {"name": "valid_bottleneck_class", "ok": isinstance(bclass, str) and bclass in {"launch_overhead", "memory_bandwidth", "compute"}},
        {"name": "non_empty_recommendations", "ok": isinstance(recs, list) and len(recs) > 0 and all(isinstance(x, str) and x for x in recs)},
    ]
    return {"done": all(c["ok"] for c in checks), "checks": checks}


def _error(code: str, message: str) -> int:
    print(json.dumps({"outcome": "error", "error": {"code": code, "message": message}}))
    return 0


def main() -> int:
    try:
        req = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError as exc:
        return _error("invalid_json", str(exc))
    if not isinstance(req, dict):
        return _error("invalid_json", "request must be a JSON object")
    cap = req.get("capability")
    inp = req.get("inputs") or {}
    if not isinstance(inp, dict):
        return _error("invalid_input", "inputs must be a JSON object")
    try:
        if cap == "profile_decode":
            out = _profile_decode(inp)
        elif cap == "verify":
            out = _verify(inp)
        else:
            return _error("unknown_capability", f"unknown capability: {cap}")
    except ValueError as exc:
        return _error("invalid_input", str(exc))
    print(json.dumps({"outcome": "ok", "outputs": out}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

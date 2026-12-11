#!/usr/bin/env python3
from __future__ import annotations

import json
import sys
from pathlib import Path

_FALLBACK_SPECS = {
    "bluezone-sm89": (736.0, 16.0),
    "dgx-spark-gb10": (273.0, 121.69),
    "dgx-spark": (273.0, 121.69),
}


def _resolve_hw(target: str) -> tuple[float, float]:
    try:
        from jiuwenswarm.factory.targets import resolve_hardware_spec
        s = resolve_hardware_spec(target)
        return float(s.peak_bandwidth_gb_s), float(s.vram_gib)
    except Exception:
        return _FALLBACK_SPECS.get(target, (736.0, 16.0))


def _profile_decode(inp: dict) -> dict:
    target = str(inp.get("target_profile") or "bluezone-sm89")
    peak_bw, _ = _resolve_hw(target)
    tok_s = float(inp["measured_tok_s"])
    active_gb = float(inp["active_bytes_gb"])
    ai_ratio = float(inp.get("arithmetic_intensity_ratio") or 0.45)
    if tok_s <= 0 or active_gb <= 0:
        raise ValueError("measured_tok_s and active_bytes_gb must be positive")

    tok_ms = 1000.0 / tok_s
    achieved_bw = tok_s * active_gb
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
        "target_profile": target,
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
    out_path = inp.get("out_path")
    if out_path:
        p = Path(str(out_path))
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"profile": profile, "recommended_ccs": recs}, indent=2), encoding="utf-8")
    return {"profile": profile, "recommended_ccs": recs}


def _verify(inp: dict) -> dict:
    prof = inp.get("profile") or {}
    recs = inp.get("recommended_ccs") or []
    peak = float(prof.get("peak_bw_gb_s") or 0.0)
    ach = float(prof.get("achieved_bw_gb_s") or 0.0)
    bclass = prof.get("bottleneck_class")
    checks = [
        {"name": "positive_bandwidth", "ok": peak > 0 and ach > 0},
        {"name": "physical_ceiling_plausible", "ok": peak > 0 and ach <= peak * 1.15},
        {"name": "valid_bottleneck_class", "ok": bclass in {"launch_overhead", "memory_bandwidth", "compute"}},
        {"name": "non_empty_recommendations", "ok": isinstance(recs, list) and len(recs) > 0},
    ]
    return {"done": all(c["ok"] for c in checks), "checks": checks}


def main() -> int:
    req = json.loads(sys.stdin.read() or "{}")
    cap = req.get("capability")
    inp = req.get("inputs") or {}
    if cap == "profile_decode":
        out = _profile_decode(inp)
    elif cap == "verify":
        out = _verify(inp)
    else:
        print(json.dumps({"outcome": "error", "error": f"unknown capability: {cap}"}))
        return 1
    print(json.dumps({"outcome": "ok", "outputs": out}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

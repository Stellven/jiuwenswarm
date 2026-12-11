#!/usr/bin/env python3
from __future__ import annotations

import json
import sys

_FALLBACK_SPECS = {
    "bluezone-sm89": (736.0, 16.0),
    "dgx-spark-gb10": (273.0, 121.69),
    "dgx-spark": (273.0, 121.69),
}


def _vram_limit_mib(target: str) -> int:
    try:
        from jiuwenswarm.factory.targets import resolve_hardware_spec
        return int(resolve_hardware_spec(target).vram_gib * 1024)
    except Exception:
        return int(_FALLBACK_SPECS.get(target, (736.0, 16.0))[1] * 1024)


def _plan_draft_spec(inp: dict) -> dict:
    target = str(inp.get("target_profile") or "bluezone-sm89")
    vram_limit_mib = _vram_limit_mib(target)
    traits = list(inp.get("compute_traits") or [])
    draft_path = str(inp.get("draft_model_path") or "").strip()
    draft_max = int(inp.get("draft_max") or 5)
    total_vram = int(inp.get("target_vram_mib") or 0) + int(inp.get("draft_vram_mib") or 0)

    if "C:mamba_rollback" not in traits:
        return {
            "admissible": False,
            "reason": "missing_required_trait:C:mamba_rollback",
            "runtime_option": {},
        }
    if not draft_path:
        return {"admissible": False, "reason": "missing_draft_model_path", "runtime_option": {}}
    if total_vram > vram_limit_mib:
        return {
            "admissible": False,
            "reason": f"vram_exceeds_limit:{total_vram}>{vram_limit_mib}",
            "runtime_option": {},
        }

    opt = {
        "id": f"draft_spec_k{draft_max}",
        "requires_traits": ["C:mamba_rollback"],
        "cdr_traits": ["R:spec_draft"],
        "launch_flags": [
            "--model-draft", draft_path,
            "--draft-max", str(draft_max),
            "--draft-min", "1",
            "--draft-p-min", "0.75",
        ],
        "env_flags": {
            "LLAMA_M6_MAMBA_SPEC": "1",
            "LLAMA_DRAFT_SPEC_ROLLBACK": "1",
        },
        "expected_al_multiplier": round(1.0 + 0.22 * min(draft_max, 6), 2),
        "total_vram_mib": total_vram,
    }
    return {"admissible": True, "reason": "ok", "runtime_option": opt}


def _verify(inp: dict) -> dict:
    target = str(inp.get("target_profile") or "bluezone-sm89")
    vram_limit_mib = _vram_limit_mib(target)
    traits = set(inp.get("compute_traits") or [])
    opt = inp.get("runtime_option") or {}
    total_vram = int(inp.get("total_vram_mib") or 0)
    flags = list(opt.get("launch_flags") or [])
    draft_max = 0
    if "--draft-max" in flags:
        idx = flags.index("--draft-max")
        if idx + 1 < len(flags):
            draft_max = int(flags[idx + 1])
    checks = [
        {"name": "has_mamba_rollback_trait", "ok": "C:mamba_rollback" in traits},
        {"name": "draft_max_in_bounds", "ok": 1 <= draft_max <= 12},
        {"name": "fits_target_vram", "ok": 0 < total_vram <= vram_limit_mib},
        {"name": "enables_mamba_spec_env", "ok": (opt.get("env_flags") or {}).get("LLAMA_M6_MAMBA_SPEC") == "1"},
    ]
    return {"done": all(c["ok"] for c in checks), "checks": checks}


def main() -> int:
    req = json.loads(sys.stdin.read() or "{}")
    cap = req.get("capability")
    inp = req.get("inputs") or {}
    if cap == "plan_draft_spec":
        out = _plan_draft_spec(inp)
    elif cap == "verify":
        out = _verify(inp)
    else:
        print(json.dumps({"outcome": "error", "error": f"unknown capability: {cap}"}))
        return 1
    print(json.dumps({"outcome": "ok", "outputs": out}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

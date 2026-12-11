#!/usr/bin/env python3
from __future__ import annotations

import json
import sys

_CANONICAL_SPECS: dict[str, tuple[float, float]] = {
    "bluezone-sm89": (736.0, 16.0),
    "spark-gb10": (273.0, 121.69),
    "dgx-spark-gb10": (273.0, 121.69),
    "dgx-spark": (273.0, 121.69),
}


def _vram_limit_mib(target: object) -> int:
    if not isinstance(target, str) or not target.strip():
        raise ValueError("target_profile must be a non-empty string")
    name = target.strip()
    try:
        from jiuwenswarm.factory.targets import hardware_spec
        return int(float(hardware_spec(name)["usable_vram_gib"]) * 1024)
    except (KeyError, ImportError):
        if name in _CANONICAL_SPECS:
            return int(_CANONICAL_SPECS[name][1] * 1024)
        raise ValueError(f"unknown target_profile: {name}") from None


def _req_pos_int(val: object, name: str) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"{name} must be a positive integer")
    if val <= 0:
        raise ValueError(f"{name} must be > 0")
    return val


def _is_safe_model_path(p: object) -> bool:
    if not isinstance(p, str) or not p:
        return False
    if p.startswith("-") or "\x00" in p or any(ch.isspace() for ch in p):
        return False
    return True


def _plan_draft_spec(inp: dict) -> dict:
    vram_limit_mib = _vram_limit_mib(inp.get("target_profile"))
    traits = inp.get("compute_traits")
    if not isinstance(traits, list) or not all(isinstance(t, str) for t in traits):
        raise ValueError("compute_traits must be a list of strings")

    target_vram = _req_pos_int(inp.get("target_vram_mib"), "target_vram_mib")
    draft_vram = _req_pos_int(inp.get("draft_vram_mib"), "draft_vram_mib")
    draft_max = 5 if "draft_max" not in inp else _req_pos_int(inp.get("draft_max"), "draft_max")
    draft_path = inp.get("draft_model_path")

    if "C:mamba_rollback" not in traits:
        return {"admissible": False, "reason": "missing_required_trait:C:mamba_rollback", "runtime_option": {}}
    if not _is_safe_model_path(draft_path):
        return {"admissible": False, "reason": "invalid_draft_model_path", "runtime_option": {}}
    if not (1 <= draft_max <= 12):
        return {"admissible": False, "reason": f"draft_max_out_of_range:{draft_max}", "runtime_option": {}}

    total_vram = target_vram + draft_vram
    if total_vram > vram_limit_mib:
        return {"admissible": False, "reason": f"vram_exceeds_limit:{total_vram}>{vram_limit_mib}", "runtime_option": {}}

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
    vram_limit_mib = _vram_limit_mib(inp.get("target_profile"))
    traits = inp.get("compute_traits")
    opt = inp.get("runtime_option")
    total_vram = _req_pos_int(inp.get("total_vram_mib"), "total_vram_mib")
    if not isinstance(traits, list) or not all(isinstance(t, str) for t in traits) or not isinstance(opt, dict):
        return {"done": False, "checks": [{"name": "valid_inputs", "ok": False}]}

    flags = opt.get("launch_flags")
    argv_ok = False
    draft_max = 0
    if isinstance(flags, list) and len(flags) == 8 and all(isinstance(x, str) for x in flags):
        if (
            flags[0] == "--model-draft" and _is_safe_model_path(flags[1])
            and flags[2] == "--draft-max" and flags[3].isascii() and flags[3].isdigit()
            and flags[4] == "--draft-min" and flags[5] == "1"
            and flags[6] == "--draft-p-min" and flags[7] == "0.75"
        ):
            draft_max = int(flags[3])
            argv_ok = True

    opt_vram = opt.get("total_vram_mib")
    vram_match = (not isinstance(opt_vram, bool)) and isinstance(opt_vram, int) and opt_vram == total_vram
    env_flags = opt.get("env_flags") if isinstance(opt.get("env_flags"), dict) else {}

    checks = [
        {"name": "has_mamba_rollback_trait", "ok": "C:mamba_rollback" in traits},
        {"name": "safe_argv_structure", "ok": argv_ok},
        {"name": "draft_max_in_bounds", "ok": 1 <= draft_max <= 12},
        {"name": "vram_matches_option_and_fits", "ok": vram_match and 0 < total_vram <= vram_limit_mib},
        {"name": "enables_mamba_spec_env", "ok": env_flags.get("LLAMA_M6_MAMBA_SPEC") == "1"},
        {"name": "enables_draft_rollback_env", "ok": env_flags.get("LLAMA_DRAFT_SPEC_ROLLBACK") == "1"},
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
        if cap == "plan_draft_spec":
            out = _plan_draft_spec(inp)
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

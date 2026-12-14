#!/usr/bin/env python3
"""Executable CCv2 implementation for scheduler.dispatch_cdr_matrix."""
from __future__ import annotations

import json
from pathlib import Path
import sys

from jiuwenswarm.factory.variant_matrix import export_sealed_wave_bundle
from jiuwenswarm.factory.variant_matrix import SlotOption, SlotSpec, VariantCombo


def prepare_dispatch(payload: dict) -> dict:
    out_dir = Path(str(payload["output_dir"]))
    slots_by_name = {}
    for s in payload.get("slots") or []:
        opts = tuple(
            SlotOption(
                name=str(o["name"]),
                env_flags=dict(o.get("env_flags") or {}),
                launch_flags=dict(o.get("launch_flags") or {}),
                cdr_traits=tuple(o.get("cdr_traits") or ()),
                gate_policy=o.get("gate_policy") or "bit_exact",
                prediction_inputs=dict(o.get("prediction_inputs") or {}),
            )
            for o in s.get("options", [])
        )
        spec = SlotSpec(
            name=str(s["name"]),
            owned_paths=tuple(s.get("owned_paths") or ()),
            options=opts,
            dimension=s.get("dimension"),
        )
        slots_by_name[spec.name] = (spec, {o.name: o for o in opts})

    combos = []
    for ch in payload.get("selected_choices") or []:
        cmap = ch.get("choices") if isinstance(ch, dict) and "choices" in ch else ch
        sels = []
        for k, v in sorted(cmap.items()):
            if k not in slots_by_name:
                raise ValueError(f"Unknown slot in selected_choices: {k!r}")
            if v not in slots_by_name[k][1]:
                raise ValueError(f"Unknown option {v!r} for slot {k!r}")
            sels.append((slots_by_name[k][0], slots_by_name[k][1][v]))
        if sels:
            combos.append(VariantCombo(tuple(sels)))

    export_sealed_wave_bundle(
        out_dir,
        campaign_id=str(payload["campaign_id"]),
        target_profile=str(payload["target_profile"]),
        dimension_shape=payload.get("dimension_shape") or {"C": len(combos), "D": 1, "R": 1},
        parent_winner=payload.get("parent_winner"),
        combos=combos,
        model_packs=payload.get("model_packs") or {},
        compiled_receipts=payload.get("compiled_receipts"),
        profiling={k: payload[k] for k in ("kernel_profile", "profile_tier", "finalists", "strict") if k in payload},
    )
    return {
        "bundle_dir": str(out_dir),
        "delivery_count": len(combos),
        "files": ["wave-handoff.json", "comparison-plan.json"],
    }


def verify(payload: dict) -> dict:
    bdir = Path(str(payload["bundle_dir"]))
    expected = int(payload.get("expected_count") or 1)
    wh = bdir / "wave-handoff.json"
    cp = bdir / "comparison-plan.json"
    checks = [
        {"name": "wave_handoff_exists", "status": "pass" if wh.is_file() else "fail", "detail": str(wh)},
        {"name": "comparison_plan_exists", "status": "pass" if cp.is_file() else "fail", "detail": str(cp)},
    ]
    wh_data = None
    if wh.is_file():
        try:
            wh_data = json.loads(wh.read_text(encoding="utf-8"))
            arms = wh_data.get("deliveries") or wh_data.get("arms") or wh_data.get("combos") or []
            checks.append({
                "name": "delivery_count_matches",
                "status": "pass" if len(arms) == expected else "fail",
                "detail": f"found {len(arms)}, expected {expected}",
            })
        except Exception as exc:
            checks.append({"name": "wave_handoff_valid_json", "status": "fail", "detail": str(exc)})
    if cp.is_file():
        try:
            cp_data = json.loads(cp.read_text(encoding="utf-8"))
            valid_cp = isinstance(cp_data, dict) and bool(cp_data.get("arms") or cp_data.get("comparisons") or cp_data.get("format"))
            if "profiling" in cp_data or "profiling" in ((wh_data or {}).get("comparison_plan") or {}):
                from jiuwenswarm.factory.kernel_delivery import verify_wave
                import hashlib
                verify_wave(wh_data)
                valid_cp = valid_cp and hashlib.sha256(cp.read_bytes()).hexdigest() == wh_data["comparison_plan_sha256"]
            checks.append({
                "name": "comparison_plan_valid",
                "status": "pass" if valid_cp else "fail",
                "detail": f"keys={sorted(cp_data.keys()) if isinstance(cp_data, dict) else type(cp_data).__name__}",
            })
        except Exception as exc:
            checks.append({"name": "comparison_plan_valid", "status": "fail", "detail": str(exc)})
    return {"done": all(c["status"] == "pass" for c in checks), "checks": checks}


def main() -> None:
    req = json.loads(sys.stdin.read() or "{}")
    cap = req.get("capability")
    args = req.get("inputs") if "inputs" in req else (req.get("arguments") or {})
    if cap == "prepare_dispatch":
        res = prepare_dispatch(args)
    elif cap == "verify":
        res = verify(args)
    else:
        print(json.dumps({"outcome": "error", "error": f"unknown capability: {cap}"}))
        return
    print(json.dumps({"outcome": "ok", "outputs": res}))


if __name__ == "__main__":
    main()

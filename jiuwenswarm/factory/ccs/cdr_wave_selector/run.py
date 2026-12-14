#!/usr/bin/env python3
"""Executable CCv2 implementation for scheduler.select_cdr_wave."""
from __future__ import annotations

import json
import sys

from jiuwenswarm.factory.rsi_predictor_bridge import DefaultRooflinePredictor
from jiuwenswarm.factory.variant_matrix import SlotOption, SlotSpec, plan_dimensional_wave


def _parse_slots(raw_slots: list[dict]) -> list[SlotSpec]:
    out = []
    for s in raw_slots:
        opts = tuple(
            SlotOption(
                name=str(o["name"]),
                cdr_traits=tuple(o.get("cdr_traits") or ()),
                requires_traits=tuple(o.get("requires_traits") or ()),
                conflicts_with_traits=tuple(o.get("conflicts_with_traits") or ()),
                prediction_inputs=dict(o.get("prediction_inputs") or {}),
            )
            for o in s.get("options", [])
        )
        out.append(SlotSpec(
            name=str(s["name"]),
            owned_paths=tuple(s.get("owned_paths") or ()),
            options=opts,
            dimension=s.get("dimension"),
            cc_id=s.get("cc_id"),
        ))
    return out


def select_wave(payload: dict) -> dict:
    slots = _parse_slots(payload.get("slots") or [])
    target_profile = str(payload.get("target_profile") or "bluezone-sm89")
    max_combos = int(payload.get("max_combos") or 32)
    parent_winner = payload.get("parent_winner")
    tactics_rules = payload.get("tactics_rules") or ()
    ranking_mode = str(payload.get("ranking_mode") or "post_cartesian")
    pred = DefaultRooflinePredictor()
    telemetry: dict = {}
    combos = plan_dimensional_wave(
        slots,
        parent_winner=parent_winner,
        max_combos=max_combos,
        tactics_ledger=tactics_rules,
        predictor=lambda c: pred.score(c, target_profile=target_profile).predicted_tok_s,
        ranking_mode=ranking_mode,
        include_stock_control=(parent_winner is None),
        telemetry_out=telemetry,
        kernel_profile=payload.get("kernel_profile"),
        kernel_profile_path=payload.get("kernel_profile_path"),
    )
    return {
        "selected": [{"choices": dict(c.choices)} for c in combos],
        "telemetry": telemetry,
    }


def verify(payload: dict) -> dict:
    selected = payload.get("selected") or []
    max_combos = int(payload.get("max_combos") or 32)
    expected_anchor = payload.get("expected_anchor")
    checks = [
        {
            "name": "budget_bound",
            "status": "pass" if len(selected) <= max_combos else "fail",
            "detail": f"{len(selected)} <= {max_combos}",
        },
        {
            "name": "non_empty",
            "status": "pass" if len(selected) >= 1 else "fail",
            "detail": f"{len(selected)} deliveries selected",
        },
    ]
    if expected_anchor:
        has_anchor = any((s.get("choices") == expected_anchor) for s in selected if isinstance(s, dict))
        checks.append({
            "name": "anchor_present",
            "status": "pass" if has_anchor else "fail",
            "detail": f"anchor={expected_anchor}",
        })
    return {"done": all(c["status"] == "pass" for c in checks), "checks": checks}


def main() -> None:
    req = json.loads(sys.stdin.read() or "{}")
    cap = req.get("capability")
    args = req.get("inputs") if "inputs" in req else (req.get("arguments") or {})
    if cap == "select_wave":
        res = select_wave(args)
    elif cap == "verify":
        res = verify(args)
    else:
        print(json.dumps({"outcome": "error", "error": f"unknown capability: {cap}"}))
        return
    print(json.dumps({"outcome": "ok", "outputs": res}))


if __name__ == "__main__":
    main()

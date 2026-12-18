#!/usr/bin/env python3
"""Executable CCv2 implementation for scheduler.select_cdr_wave."""
from __future__ import annotations

import base64
import json
import sys

from jiuwenswarm.factory import cdr_pipeline
from jiuwenswarm.factory.rsi_predictor_bridge import DefaultRooflinePredictor
from jiuwenswarm.factory.variant_matrix import SlotOption, SlotSpec, plan_dimensional_wave


def _parse_slots(raw_slots: list[dict]) -> list[SlotSpec]:
    out = []
    for s in raw_slots:
        opts = []
        for o in s.get("options", []):
            raw_patch = b""
            if o.get("patch_b64"):
                raw_patch = base64.b64decode(o["patch_b64"])
            elif isinstance(o.get("patch"), str) and o["patch"]:
                raw_patch = o["patch"].encode("utf-8")
            opts.append(SlotOption(
                name=str(o["name"]),
                patch=raw_patch,
                patch_sha256=o.get("patch_sha256"),
                env_flags=dict(o.get("env_flags") or {}),
                launch_flags=dict(o.get("launch_flags") or {}),
                tactic_ids=tuple(o.get("tactic_ids") or ()),
                cdr_traits=tuple(o.get("cdr_traits") or ()),
                gate_policy=o.get("gate_policy", "bit_exact"),
                requires_traits=tuple(o.get("requires_traits") or ()),
                conflicts_with_traits=tuple(o.get("conflicts_with_traits") or ()),
                prediction_inputs=dict(o.get("prediction_inputs") or {}),
                matrix_identity=dict(o.get("matrix_identity") or {}),
            ))
        out.append(SlotSpec(
            name=str(s["name"]),
            owned_paths=tuple(s.get("owned_paths") or ()),
            options=tuple(opts),
            dimension=s.get("dimension"),
            cc_id=s.get("cc_id"),
            cc_release=s.get("cc_release"),
        ))
    return out


def select_wave(payload: dict, *, matrix_prediction=None) -> dict:
    slots = _parse_slots(payload.get("slots") or [])
    target_profile = str(payload.get("target_profile") or "bluezone-sm89")
    max_combos = 32 if payload.get("max_combos") is None else int(payload["max_combos"])
    parent_winner = payload.get("parent_winner")
    tactics_rules = payload.get("tactics_rules") or ()
    ranking_mode = str(payload.get("ranking_mode") or "post_cartesian")
    wave_id = str(payload.get("wave_id") or "")
    pred = DefaultRooflinePredictor()
    pred_fn = lambda c: pred.score(c, target_profile=target_profile).predicted_tok_s

    if wave_id:
        combos, cdr_report, heatmap = cdr_pipeline.run_cdr_selection(
            slots,
            wave_id=wave_id,
            target_profile=target_profile,
            deliveries_budget=max_combos,
            dimension_shape=payload.get("dimension_shape"),
            parent_winner=parent_winner,
            tactics_ledger=tactics_rules,
            tactic_history=payload.get("tactic_history"),
            predictor=pred_fn,
            kernel_profile=payload.get("kernel_profile"),
            model_fully_resident=payload.get("model_fully_resident"),
            base_commit=payload.get("base_commit"),
            matrix_prediction=matrix_prediction,
        )
        return {
            "selected": [{"choices": dict(c.choices)} for c in combos],
            "telemetry": cdr_report.get("funnel") or {},
            "cdr_report": cdr_report,
            "heatmap": heatmap,
        }

    telemetry: dict = {}
    combos = plan_dimensional_wave(
        slots,
        parent_winner=parent_winner,
        dimension_shape=payload.get("dimension_shape"),
        target_profile=target_profile,
        max_combos=max_combos,
        tactics_ledger=tactics_rules,
        tactic_history=payload.get("tactic_history"),
        kernel_profile=payload.get("kernel_profile"),
        model_fully_resident=payload.get("model_fully_resident"),
        quality_authority=(None, None, payload.get("model_id")),
        predictor=pred_fn,
        ranking_mode="post_cartesian" if matrix_prediction is not None else ranking_mode,
        base_commit=payload.get("base_commit"),
        matrix_prediction=matrix_prediction,
        include_stock_control=(parent_winner is None),
        telemetry_out=telemetry,
    )
    return {
        "selected": [{"choices": dict(c.choices)} for c in combos],
        "telemetry": telemetry,
    }


def verify(payload: dict) -> dict:
    selected = payload.get("selected") or []
    max_combos = 32 if payload.get("max_combos") is None else int(payload["max_combos"])
    expected_anchor = payload.get("expected_anchor")
    choices = [row.get("choices") for row in selected if isinstance(row, dict)]
    valid_choices = len(choices) == len(selected) and all(
        isinstance(choice, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in choice.items())
        for choice in choices
    )
    unique = valid_choices and len({tuple(sorted(choice.items())) for choice in choices}) == len(selected)
    checks = [
        {
            "name": "budget_bound",
            "status": "pass" if len(selected) <= max_combos else "fail",
            "detail": f"{len(selected)} <= {max_combos}",
        },
        {
            "name": "non_empty",
            "status": "pass" if selected or max_combos == 0 else "fail",
            "detail": f"{len(selected)} deliveries selected",
        },
        {
            "name": "unique_choices",
            "status": "pass" if unique else "fail",
            "detail": "Each delivery must supply a distinct slot-to-option map.",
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

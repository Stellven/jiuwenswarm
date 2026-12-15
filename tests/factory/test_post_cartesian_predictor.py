"""Tests for target-aware perf_predictor, post-Cartesian joint selection (#256), and 100%-new carryover."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from jiuwenswarm.factory import kernel_profile, perf_predictor, scheduler, tactics_ledger, targets
from jiuwenswarm.factory.rsi_predictor_bridge import DefaultRooflinePredictor
from jiuwenswarm.factory.variant_matrix import SlotOption, SlotSpec, plan_dimensional_wave


def test_target_aware_perf_predictor_uses_bluezone_not_spark_constants():
    bz = perf_predictor.predict_candidate(
        {"id": "q2k", "quant_family": "Q2_K", "size_gb": 2.41, "active_params_b": 1.0},
        target_profile="bluezone-sm89",
    )
    sp = perf_predictor.predict_candidate(
        {"id": "q2k", "quant_family": "Q2_K", "size_gb": 2.41, "active_params_b": 1.0},
        target_profile="spark-gb10",
    )
    assert bz["target_profile"] == "bluezone-sm89"
    assert sp["target_profile"] == "spark-gb10"
    assert bz["fits_ram"] is True
    # 736 GB/s Bluezone must predict significantly higher throughput than 273 GB/s Spark
    assert bz["predicted_decode_tok_s"] > sp["predicted_decode_tok_s"] * 2.0
    # Compute kernel delta changes score cleanly
    bz_fused = perf_predictor.predict_candidate(
        {"id": "q2k", "quant_family": "Q2_K", "size_gb": 2.41, "active_params_b": 1.0},
        target_profile="bluezone-sm89",
        bw_eff_multiplier=1.25,
        launch_ms_delta=-0.10,
    )
    assert bz_fused["predicted_decode_tok_s"] > bz["predicted_decode_tok_s"]
    assert targets.hardware_spec("bluezone-sm89")["peak_bw_gbs"] == 736.0


def test_post_cartesian_retains_interaction_winner_that_per_dimension_drops():
    """Interaction proof (#256): spec_m6 regresses on stock, but wins when paired with bigjump + Q2_K."""
    slots = (
        SlotSpec("C_kernel", (), (
            SlotOption("stock"),
            SlotOption("micro_ok", prediction_inputs={"bw_eff_multiplier": 1.05}),
            SlotOption("bigjump", cdr_traits=("C:mamba_rollback",), prediction_inputs={"bw_eff_multiplier": 1.30}),
        ), dimension="C"),
        SlotSpec("D_pack", (), (
            SlotOption("stock", prediction_inputs={"pack": {"quant_family": "Q4_K_M", "size_gb": 3.94, "active_params_b": 1.0}}),
            SlotOption("Q2_K", prediction_inputs={"pack": {"quant_family": "Q2_K", "size_gb": 2.41, "active_params_b": 1.0}}),
        ), dimension="D"),
        SlotSpec("R_runtime", (), (
            SlotOption("stock"),
            SlotOption("fa_on", prediction_inputs={"launch_ms_delta": -0.05}),
            SlotOption("spec_m6", cdr_traits=("R:spec_requires_rollback",),
                       prediction_inputs={"speculative_k": 4, "speculative_al": 1.55}),
        ), dimension="R"),
    )
    pred = DefaultRooflinePredictor(active_params_b=1.0)
    scorer = lambda c: pred.score(c, target_profile="bluezone-sm89").predicted_tok_s

    # Per-dimension with R capped to 2 evaluates spec_m6 on stock (where it gets 0.55x penalty) and drops it!
    per_dim = plan_dimensional_wave(
        slots, dimension_shape={"C": 2, "D": 2, "R": 2}, predictor=scorer, ranking_mode="per_dimension",
    )
    assert not any(c.choices["R_runtime"] == "spec_m6" for c in per_dim)

    # Post-Cartesian scores full (C, D, R) tuples jointly -> retains (bigjump, Q2_K, spec_m6) at the top!
    telemetry = {}
    post_cart = plan_dimensional_wave(
        slots, dimension_shape={"C": 2, "D": 2, "R": 2}, max_combos=6,
        predictor=scorer, ranking_mode="post_cartesian", telemetry_out=telemetry,
    )
    assert any(
        c.choices == {"C_kernel": "bigjump", "D_pack": "Q2_K", "R_runtime": "spec_m6"}
        for c in post_cart
    )
    assert telemetry["ranking_mode"] == "post_cartesian"
    assert telemetry["raw_cartesian_count"] == 18


def test_carryover_spends_100pct_of_N_on_new_candidates_plus_anchor():
    slots = (
        SlotSpec("C_kernel", (), (SlotOption("stock"), SlotOption("bj10"), SlotOption("bj12"), SlotOption("bj14")), dimension="C"),
        SlotSpec("D_pack", (), (SlotOption("stock"), SlotOption("Q2_K")), dimension="D"),
        SlotSpec("R_runtime", (), (SlotOption("stock"), SlotOption("spec_m6")), dimension="R"),
    )
    pred = DefaultRooflinePredictor(active_params_b=1.0)
    parent = {"C_kernel": "bj10", "D_pack": "Q2_K", "R_runtime": "stock"}
    telemetry = {}
    batch = scheduler.plan_matrix_batch(
        slots,
        dimension_shape={"C": 4, "D": 2, "R": 2},
        parent_winner=parent,
        max_combos=5,
        rsi_predictor=pred,
        ranking_mode="post_cartesian",
        target_profile="bluezone-sm89",
        telemetry_out=telemetry,
    )
    assert len(batch) == 5
    # Anchor (parent_winner) is included, stock is NOT re-run, and remaining 4 slots are 100% new candidates
    assert batch[0].choices == parent
    assert not any(c.choices == {"C_kernel": "stock", "D_pack": "stock", "R_runtime": "stock"} for c in batch)
    assert telemetry["anchor_count"] == 1
    assert telemetry["new_candidate_count"] == 4


def wave_slot(name, *options):
    return SlotSpec(name, (), (SlotOption("stock"), *options), dimension=name[0])


def measured_profile(bottleneck):
    return {
        "schema": kernel_profile.SCHEMA,
        "profiler_tier": "tier3b_ncu",
        "bottleneck_class": bottleneck,
        "provenance": {"target_profile": "bluezone-sm89"},
        "top_kernels": [
            {"name": "matmul", "op_type": "MUL_MAT", "total_us": 40, "pct_of_decode": 40, "calls_per_tok": 1},
        ],
        "recommended_cc_targets": [],
    }


def test_scheduler_filters_exact_negative_history_in_scope_and_accepts_a_newer_win(store):
    slots = (
        wave_slot("C_kernel", SlotOption("fuse"), SlotOption("tile"), SlotOption("repack")),
        wave_slot("D_pack", SlotOption("small", prediction_inputs={"pack": {"id": "small"}})),
        wave_slot("R_runtime", SlotOption("graph")),
    )
    scope = {"target_profile": "bluezone-sm89", "model_id": "lfm"}
    failed = {"C_kernel": "fuse", "D_pack": "small", "R_runtime": "graph"}
    flat = {"C_kernel": "tile", "R_runtime": "graph"}
    restored = {"C_kernel": "repack", "D_pack": "stock", "R_runtime": "stock"}
    for choices, outcome, extra in (
        (failed, "build_failed", {"pack_id": "small"}),
        (flat, "neutral", {"decode_gain_pct": 0}),
        (restored, "regressed", {}),
        (restored, "winner", {}),
        (failed, "winner", {"model_id": "other"}),
    ):
        tactics_ledger.record_tactic(store, "t", {
            **scope, **extra, "matrix_options": choices, "outcome": outcome,
        })

    telemetry = {}
    selected = scheduler.plan_matrix_batch(
        slots, task={"constraints": scope}, tactics_store=store, dimension_shape="4x2x2",
        ranking_mode="post_cartesian", telemetry_out=telemetry,
    )
    choices = [combo.choices for combo in selected]
    assert failed not in choices
    assert {**flat, "D_pack": "stock"} not in choices
    assert {**failed, "R_runtime": "stock"} in choices
    assert {**flat, "D_pack": "small"} in choices
    assert restored in choices
    assert telemetry["history_pruned_count"] == 2


@pytest.mark.parametrize(("bottleneck", "expected"), [
    ("memory_bw", "bandwidth"), ("launch_overhead", "launch"), ("compute", "tile"),
])
def test_measured_class_changes_the_first_ranked_challenger(bottleneck, expected):
    slots = (wave_slot("C_kernel",
                       SlotOption("bandwidth", prediction_inputs={"bw_eff_multiplier": 1.2}),
                       SlotOption("launch", prediction_inputs={"launch_ms_delta": -0.15}),
                       SlotOption("tile", prediction_inputs={"target_bottleneck": "compute"})),)
    batch = plan_dimensional_wave(
        slots, dimension_shape="2x1x1", ranking_mode="post_cartesian", kernel_profile=measured_profile(bottleneck),
    )
    assert [combo.choices["C_kernel"] for combo in batch] == ["stock", expected]


def test_changed_profile_reopens_only_aligned_performance_attempts():
    slots = (wave_slot("C_kernel", *(
        SlotOption(name, prediction_inputs={"target_bottleneck": bottleneck})
        for name, bottleneck in (("flat", "compute"), ("broken", "compute"), ("bandwidth", "memory_bw"))
    )),)
    previous = {"target_profile": "bluezone-sm89", "kernel_bottleneck": "memory_bw"}
    history = [
        {**previous, "matrix_options": {"C_kernel": name}, "outcome": outcome}
        for name, outcome in (("flat", "zero_gain"), ("broken", "gate_failed"), ("bandwidth", "regressed"))
    ]
    for bottleneck, expected in (("memory_bw", ["stock"]), ("compute", ["stock", "flat"])):
        telemetry = {}
        batch = plan_dimensional_wave(
            slots, dimension_shape="4x1x1", ranking_mode="post_cartesian", tactic_history=history,
            kernel_profile=measured_profile(bottleneck), telemetry_out=telemetry,
        )
        assert [combo.choices["C_kernel"] for combo in batch] == expected
        assert telemetry["history_revisited_count"] == len(expected) - 1


def test_small_wave_rotates_compute_choices_and_keeps_best_interaction():
    slots = (
        wave_slot("C_kernel", *(SlotOption(name) for name in ("best", "middle", "slow"))),
        wave_slot("R_runtime", *(SlotOption(name) for name in ("r1", "r2", "r3"))),
    )

    def score(combo):
        compute = {"best": 40, "middle": 30, "slow": 20, "stock": 10}
        runtime = {"r1": 3, "r2": 2, "r3": 1, "stock": 0}
        return compute[combo.choices["C_kernel"]] + runtime[combo.choices["R_runtime"]]

    batch = plan_dimensional_wave(
        slots, dimension_shape="4x1x4", max_combos=4, predictor=score, ranking_mode="post_cartesian",
    )
    assert batch[1].choices == {"C_kernel": "best", "R_runtime": "r1"}
    assert [combo.choices["C_kernel"] for combo in batch] == ["stock", "best", "middle", "slow"]


def test_single_delivery_keeps_parent_before_optional_stock_control():
    slots = (wave_slot("C_kernel", SlotOption("parent")),)
    parent = {"C_kernel": "parent"}
    batch = plan_dimensional_wave(
        slots, dimension_shape="2x1x1", max_combos=1, ranking_mode="post_cartesian",
        parent_winner=parent, include_stock_control=True,
    )
    assert [combo.choices for combo in batch] == [parent]


def test_bounded_single_dimension_can_find_fresh_option_beyond_known_failure():
    slots = (wave_slot("C_kernel", SlotOption("failed"), SlotOption("fresh"), SlotOption("other")),)
    batch = plan_dimensional_wave(
        slots, dimension_shape="2x1x1", cartesian_cap=2, ranking_mode="post_cartesian",
        tactic_history=[{"matrix_options": {"C_kernel": "failed"}, "outcome": "build_failed"}],
        predictor=lambda combo: {"stock": 0, "failed": 3, "fresh": 2, "other": 1}[combo.choices["C_kernel"]],
    )
    assert [combo.choices["C_kernel"] for combo in batch] == ["stock", "fresh"]


def test_post_cartesian_resident_memory_guard_accounts_for_runtime_reserve():
    slots = (wave_slot("D_pack",
                       SlotOption("over", prediction_inputs={"pack": {"size_gb": 15}}),
                       SlotOption("fits", prediction_inputs={"pack": {"size_gb": 14.5}})),)
    telemetry = {}
    batch = plan_dimensional_wave(
        slots, dimension_shape="1x3x1", ranking_mode="post_cartesian", target_profile="bluezone-sm89",
        model_fully_resident=True, telemetry_out=telemetry,
    )
    assert [combo.choices["D_pack"] for combo in batch] == ["stock", "fits"]
    assert telemetry["memory_pruned_count"] == 1


def test_selector_capsule_reads_wave_evidence_and_checks_unique_choices(tmp_path, monkeypatch):
    from jiuwenswarm.ccv2.ccv2 import Host
    from jiuwenswarm.factory.scheduler_brief import ccs_root

    # The selected virtualenv can have an editable install from another worktree.
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[2]), prepend=os.pathsep)
    host = Host(tmp_path / "ccstore")
    release = host.seal(ccs_root() / "cdr_wave_selector")
    inputs = {
        "slots": [{"name": "C_kernel", "options": [
            {"name": "stock"}, {"name": "failed"}, {"name": "other"},
            {"name": "tile", "prediction_inputs": {"target_bottleneck": "compute"}},
        ]}],
        "target_profile": "bluezone-sm89",
        "max_combos": 2,
        "dimension_shape": "2x1x1",
        "kernel_profile": measured_profile("compute"),
        "tactic_history": [{"matrix_options": {"C_kernel": "failed"}, "outcome": "build_failed"}],
    }
    receipt = host.call(release, "select_wave", inputs, grants=["process.exec"])
    assert receipt["state"] == "succeeded", receipt["diagnostics"]
    selected = receipt["outputs"]["selected"]
    assert selected == [{"choices": {"C_kernel": "stock"}}, {"choices": {"C_kernel": "tile"}}]
    assert receipt["outputs"]["telemetry"]["history_pruned_count"] == 1
    duplicate = host.call(release, "verify", {"selected": [selected[0]] * 2, "max_combos": 2},
                          grants=["process.exec"])
    assert duplicate["outputs"]["done"] is False

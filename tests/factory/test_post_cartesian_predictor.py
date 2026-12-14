"""Tests for target-aware perf_predictor, post-Cartesian joint selection (#256), and 100%-new carryover."""
from __future__ import annotations

from jiuwenswarm.factory import perf_predictor, scheduler, targets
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

"""Tests for scheduler.select_cdr_wave, scheduler.dispatch_cdr_matrix CCs and live IRRecorder."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import jsonschema
import pytest
import yaml

from jiuwenswarm.factory import cc_roster
from jiuwenswarm.factory.engineering_report import render_engineering_report
from jiuwenswarm.factory.ir_recorder import IRRecorder

REPO = Path(__file__).resolve().parents[2]
CCS = REPO / "jiuwenswarm" / "factory" / "ccs"
SCHEMA = json.loads((REPO / "jiuwenswarm" / "ccv2" / "schemas" / "cc.schema.json").read_text(encoding="utf-8"))


def _load_mod(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_scheduler_selector_and_dispatch_ccs_are_valid_and_executable(tmp_path):
    for dirname, cid in (
        ("cdr_wave_selector", "scheduler.select_cdr_wave"),
        ("cdr_matrix_dispatch", "scheduler.dispatch_cdr_matrix"),
    ):
        decl = yaml.safe_load((CCS / dirname / "cc.yaml").read_text(encoding="utf-8"))
        jsonschema.validate(decl, SCHEMA)
        assert decl["id"] == cid
        assert cid in cc_roster.profile_cc_ids("bluezone_granite_all")

    sel_mod = _load_mod(CCS / "cdr_wave_selector" / "run.py", "sel_cc_run")
    disp_mod = _load_mod(CCS / "cdr_matrix_dispatch" / "run.py", "disp_cc_run")

    raw_slots = [
        {"name": "C_kernel", "dimension": "C", "options": [{"name": "stock"}, {"name": "moe_fuse", "prediction_inputs": {"bw_eff_multiplier": 1.2}}]},
        {"name": "D_pack", "dimension": "D", "options": [{"name": "stock"}, {"name": "Q2_K", "prediction_inputs": {"pack": {"quant_family": "Q2_K", "size_gb": 2.41}}}]},
        {"name": "R_runtime", "dimension": "R", "options": [{"name": "stock"}, {"name": "fa_on"}]},
    ]
    sel_out = sel_mod.select_wave({"slots": raw_slots, "target_profile": "bluezone-sm89", "max_combos": 4})
    assert len(sel_out["selected"]) == 4
    ver_sel = sel_mod.verify({"selected": sel_out["selected"], "max_combos": 4})
    assert ver_sel["done"] is True

    disp_out = disp_mod.prepare_dispatch({
        "output_dir": str(tmp_path / "wave1"),
        "campaign_id": "run5-1",
        "target_profile": "bluezone-sm89",
        "slots": raw_slots,
        "selected_choices": sel_out["selected"],
    })
    assert disp_out["delivery_count"] == 4
    ver_disp = disp_mod.verify({"bundle_dir": disp_out["bundle_dir"], "expected_count": 4})
    assert ver_disp["done"] is True


def test_live_ir_recorder_and_cross_run_hill_climb_svg(tmp_path):
    w1 = tmp_path / "run5-1"
    w2 = tmp_path / "run5-2"
    rec = IRRecorder(w1, campaign_id="run5-1", target_profile="bluezone-sm89")
    rec.record_node_contract("n1_select", role="Scheduler", bound_cc="scheduler.select_cdr_wave", status="signed")
    rec.record_signoff("moe_fuse__Q2_K", binary_sha256="abcdef0123456789", build_status="pass", verifier_status="pass")
    rec.record_step(
        "Slot Mixing & Pruning",
        completed_nodes=["n1_select"],
        slot_mixing={"compute_pool": ["stock", "moe_fuse"], "data_pool": ["Q4_K_M", "Q2_K"], "runtime_pool": ["stock"], "raw_cartesian_count": 4, "pruned_count": 1, "surviving_count": 3},
        node_triads=[{"node_id": "n1_select", "bound_cc": "scheduler.select_cdr_wave", "actor": "Selected 3", "checker": "budget ok", "verifier": "APPROVED", "status": "APPROVED"}],
        code_diffs=[{"candidate_id": "moe_fuse", "bound_cc": "backend.build_moe_block_fuser", "file_summary": "ggml-cuda.cu", "loc_added": 48, "loc_removed": 6, "diff_excerpt": "@@ -10,3 +10,5 @@\n+__global__ void fused_moe_silu() {}\n-old_call();"}],
    )
    rec.record_rsi_rationale("RSI selected moe_fuse + Q2_K for Run 5.2 carryover.")
    (w1 / "run5-1-leaderboard.json").write_text(json.dumps({"results": [
        {"id": "stock", "quant": "Q4_K_M", "fresh_decode_mean": 295.0, "vram_peak_mib": 4900, "parity_vs_quant_stock": True},
        {"id": "moe_fuse__Q2_K", "quant": "Q2_K", "fresh_decode_mean": 390.0, "vram_peak_mib": 3100, "parity_vs_quant_stock": True, "speedup_vs_same_gpu_stock": 1.32, "ci95_vs_same_gpu_stock": [1.30, 1.34]},
    ]}), encoding="utf-8")
    w2.mkdir(parents=True)
    (w2 / "run5-2-leaderboard.json").write_text(json.dumps({"results": [
        {"id": "moe_mamba__Q2_K", "quant": "Q2_K", "fresh_decode_mean": 465.0, "vram_peak_mib": 3200, "parity_vs_quant_stock": True, "speedup_vs_same_gpu_stock": 1.57, "ci95_vs_same_gpu_stock": [1.54, 1.60]},
    ]}), encoding="utf-8")

    html_out = tmp_path / "report.html"
    md_out = tmp_path / "report.md"
    render_engineering_report([w1, w2], output_html=html_out, output_md=md_out, title="Run 5.1 -> 5.2 Hill Climb")
    html = html_out.read_text(encoding="utf-8")
    assert 'id="hill-climb-trajectory"' in html
    assert 'id="snap-dag-0-0"' in html
    assert 'id="slot-mixing-0-0"' in html
    assert "scheduler.select_cdr_wave" in html
    assert "fused_moe_silu" in html
    assert "diff-add" in html


def test_codex_p1_fixes_roles_envelope_dispatch_and_carryover(tmp_path):
    from jiuwenswarm.factory import cc_roles
    from jiuwenswarm.factory.rsi_predictor_bridge import resolve_previous_best
    import os, subprocess, sys

    # 1. factory-roles/2 admission + native inputs -> outcome/outputs envelope
    for dirname, actor_cap in (("cdr_wave_selector", "select_wave"), ("cdr_matrix_dispatch", "prepare_dispatch")):
        cdir = CCS / dirname
        decl = yaml.safe_load((cdir / "cc.yaml").read_text(encoding="utf-8"))
        ak = cc_roles.release_kit(decl, cdir, "actor")
        ck = cc_roles.release_kit(decl, cdir, "checker")
        assert actor_cap in ak["capabilities"]
        assert "verify" in ck["capabilities"]

    proc = subprocess.run(
        [sys.executable, str(CCS / "cdr_wave_selector" / "run.py")],
        input=json.dumps({"capability": "verify", "inputs": {"selected": [{"choices": {"C": "stock"}}], "max_combos": 4}}),
        text=True, capture_output=True, check=True, env={**os.environ, "PYTHONPATH": str(REPO)},
    )
    env = json.loads(proc.stdout)
    assert env["outcome"] == "ok" and env["outputs"]["done"] is True

    # 2. Dispatch checker rejects malformed comparison-plan.json
    bad_dir = tmp_path / "bad_bundle"
    bad_dir.mkdir()
    (bad_dir / "wave-handoff.json").write_text(json.dumps({"deliveries": [{}]}), encoding="utf-8")
    (bad_dir / "comparison-plan.json").write_text("NOT VALID JSON", encoding="utf-8")
    disp_mod = _load_mod(CCS / "cdr_matrix_dispatch" / "run.py", "disp_cc_p1")
    assert disp_mod.verify({"bundle_dir": str(bad_dir), "expected_count": 1})["done"] is False

    # 3. resolve_previous_best reads measured_decode_tok_s and enforces strict target_profile scoping
    class _FakeStore:
        pass
    from unittest.mock import patch
    fake_records = [
        {"values": {"outcome": "winner", "target_profile": "spark-gb10", "measured_decode_tok_s": 999.0, "matrix_options": {"C": "spark_only"}}},
        {"values": {"outcome": "winner", "target_profile": "bluezone-sm89", "measured_decode_tok_s": 493.0, "matrix_options": {"C": "bj12"}}},
        {"values": {"outcome": "winner", "target_profile": "bluezone-sm89", "measured_decode_tok_s": 310.0, "matrix_options": {"C": "old_slow"}}},
    ]
    with patch("jiuwenswarm.factory.tactics_ledger.list_tactics", return_value=fake_records):
        best = resolve_previous_best(_FakeStore(), target_profile="bluezone-sm89")
        assert best == {"C": "bj12"}


def test_previous_best_requires_quality_for_measured_candidate(tmp_path, monkeypatch):
    from jiuwenswarm.factory import lab_quality_report, scheduler, tactics_ledger
    from jiuwenswarm.factory.rsi_predictor_bridge import resolve_previous_best
    from jiuwenswarm.factory.store import Store
    from jiuwenswarm.factory.variant_matrix import SlotOption, SlotSpec

    control = {'C': 'fused'}
    candidate = {'D': 'new_precision'}
    another = {'D': 'history_reduction'}
    identity = {'candidate_id': 'candidate', 'engine_sha256': 'a' * 64,
                'model_sha256': 'b' * 64, 'launch_sha256': 'c' * 64}
    other_identity = {**identity, 'engine_sha256': 'd' * 64}
    retained = {
        'measured-candidate': {'identity': identity, 'choices': candidate, 'cdr_traits': ['D:D1.precision'],
                               'gate_policy': 'bit_exact'},
        'measured-other': {'identity': other_identity, 'choices': another, 'cdr_traits': [],
                           'gate_policy': 'quality_non_inferiority'},
    }
    monkeypatch.setattr(lab_quality_report, 'retained_candidate', lambda store, task, req: retained[req])

    with Store(tmp_path / 'factory') as store:
        def winner(name, score, choices, **values):
            task = f'task-{name}'
            store.create_task({'task_id': task, 'objective': 'Fixture tactic'})
            return tactics_ledger.record_tactic(store, task, dict(
                tactic_id=name, target_profile='bluezone-sm89', model_id='granite', outcome='winner',
                measured_decode_tok_s=score, matrix_options=choices, **values,
            ))

        winner('ordinary', 90, control)
        winner('declared', 110, candidate, gate_policy='quality_non_inferiority')
        winner('trait', 120, candidate, cdr_traits=['D:D5.kv'], quality_evidence_id='inline-pass')
        winner('hidden-policy', 125, candidate, candidate_request_id='measured-candidate')

        def resolve(**lookup):
            return resolve_previous_best(store, target_profile='bluezone-sm89', model_id='granite', **lookup)

        assert resolve() == control
        slots = [SlotSpec('D', (), (SlotOption('stock'), SlotOption('new_precision', cdr_traits=('D:D1.precision',))),
                          dimension='D')]
        winner('undeclared', 115, candidate)
        assert resolve(slots=slots) == control
        assert resolve(slots=slots, choices=candidate) is None
        winner('replayed', 130, another, candidate_request_id='measured-other', quality_evidence_id='passing-proof')
        winner('verified', 100, candidate, candidate_request_id='measured-candidate', quality_evidence_id='passing-proof')

        def passes(_store, task, evidence_id, *, candidate_id, choices, candidate_identity):
            return (evidence_id == 'passing-proof' and candidate_id == 'candidate'
                    and candidate_identity == identity and choices == candidate and task == 'task-verified')

        monkeypatch.setattr(lab_quality_report, 'retained_quality_passes', passes)
        assert resolve(slots=slots) == control
        assert resolve(slots=slots, choices=candidate) is None
        assert resolve(slots=slots, expected_quality_identity=identity) == candidate
        assert resolve(slots=slots, choices=candidate, expected_quality_identity=identity) == candidate
        assert resolve(slots=slots, choices=candidate,
                       expected_quality_identity={**identity, 'model_sha256': 'e' * 64}) is None

        # A lane cap can freeze a parent as a control. It still needs the matching quality receipt.
        batch = dict(slots=slots, dimension_shape='1x2x1', tactics_store=store, target_profile='bluezone-sm89',
                     include_stock_control=True, active_lane_cap=1)
        with pytest.raises(ValueError, match='passing retained'):
            scheduler.plan_matrix_batch(**batch, parent_winner=candidate, quality_parent_identity=other_identity)
        selected = scheduler.plan_matrix_batch(**batch, parent_winner='latest', quality_parent_identity=identity)
        choices = [combo.choices for combo in selected]
        assert len(choices) == 2 and candidate in choices and {'D': 'stock'} in choices


@pytest.mark.parametrize("policy", [
    {"cdr_traits": ["D:D1.quant"]}, {"cdr_traits": ["D5"]}, {"cdr_traits": ["D8.history"]},
    {"gate_policy": "quality_non_inferiority"},
])
def test_direct_tools_reject_uncertified_parent_but_allow_exploration(tmp_path, monkeypatch, policy):
    monkeypatch.delenv("FACTORY_QUALITY_PARENT", raising=False)
    selector = _load_mod(CCS / "cdr_wave_selector" / "run.py", "selector_quality")
    dispatch = _load_mod(CCS / "cdr_matrix_dispatch" / "run.py", "dispatch_quality")
    parent = {"D_pack": "variant"}
    slots = [dict(name="D_pack", dimension="D", options=[dict(name="stock"), dict(name="variant", **policy)])]
    inputs = dict(slots=slots, target_profile="bluezone-sm89", max_combos=2)
    assert dict(choices=parent) in selector.select_wave(inputs)["selected"]
    forged = dict(inputs, parent_winner=parent, quality_receipt={"verdict": "pass"}, quality_passed=True)
    with pytest.raises(ValueError, match="passing retained"):
        selector.select_wave(forged)
    with pytest.raises(ValueError, match="passing retained"):
        dispatch.prepare_dispatch(dict(forged, output_dir=str(tmp_path), campaign_id="carry",
                                       selected_choices=[{"choices": parent}]))
    assert not (tmp_path / "wave-handoff.json").exists()

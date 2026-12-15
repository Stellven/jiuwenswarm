"""Verify the standalone report against producer output and legacy wave evidence."""

import json
from pathlib import Path
import re
import subprocess
import sys
import xml.etree.ElementTree as ET

import pytest

from jiuwenswarm.factory.engineering_report import render_engineering_report
from jiuwenswarm.factory.variant_matrix import SlotOption, SlotSpec, export_sealed_wave_bundle, plan_dimensional_wave


def write_json(directory, filename, value):
    directory.mkdir(exist_ok=True, parents=True)
    (directory / filename).write_text(json.dumps(value), encoding="utf-8")


def render(tmp_path, *runs, **kwargs):
    outputs = render_engineering_report(
        runs, output_html=tmp_path / "out/report.html", output_md=tmp_path / "out/report.md", **kwargs,
    )
    return tuple(path.read_text(encoding="utf-8") for path in outputs)


def test_mixed_wave_pipeline_and_pruning(tmp_path):
    wave = tmp_path / "sealed"
    shape = {"C": 2, "D": 2, "R": 1}
    slots = (
        SlotSpec("C_kernel", (), (SlotOption("stock"), SlotOption("fuse")), dimension="C"),
        SlotSpec("D_pack", (), (SlotOption("stock"),
                                SlotOption("Q2_K", prediction_inputs={"pack": {"id": "Q2_K"}})), dimension="D"),
    )
    export_sealed_wave_bundle(
        wave, campaign_id="followup", target_profile="bluezone-sm89",
        dimension_shape=shape, parent_winner=None, combos=plan_dimensional_wave(slots, dimension_shape=shape),
        model_packs={"Q2_K": {"quant": "Q2_K", "active_weight_gb_per_token": [0.4, 0.45]}},
    )
    write_json(wave, "intent.json", {
        "objective": "Measure fused decode", "parent_wave": "discovery",
        "actors": [{"slot": "C_kernel", "cc": "backend.fuse@1.2.0", "allowed_files": ["src/kernel.cpp"]}],
    })
    write_json(wave, "planner_handoff.json", {"slots": ["C_kernel", "D_pack"], "disjointness_verified": True})
    write_json(wave, "plan.json", {
        "format": "factory.plan/1", "nodes": [
            {"node_id": "inspect", "depends_on": []},
            {"node_id": "deliver", "depends_on": ["inspect"]},
        ],
    })
    write_json(wave, "verification.json", {"passed": True})
    write_json(wave, "pruned-candidates.json", [
        {"candidate_id": "incompatible", "missing_traits": ["R:graphs"],
         "conflicting_traits": ["R:graphs_off"], "reason": "Gate precondition failed"},
    ])
    write_json(wave, "tactics_ledger.json", {"records": [
        {"kind": "tactic_record", "values": {
            "tactic_id": "ngram-cache M6", "outcome": "regressed",
            "lesson": "−41% and parity failed", "matrix_options": {"R_spec": "ngram-cache"},
        }},
        {"tactic_id": "winning-tactic", "outcome": "winner"},
    ]})
    write_json(wave, "sealed-leaderboard.json", {"results": [
        {"id": "stock", "quant": "Q4_K_M", "fresh_decode_mean": 300, "vram_peak_mib": 4900, "stage1_ok": True},
        {"id": "Q2_K", "fresh_decode_mean": 325, "vram_peak_mib": 3100, "fresh_ttft_mean_ms": 41,
         "stage1_markers_ok": True, "parity_vs_quant_stock": True, "markers_found": {"fuse: active": True},
         "speedup_vs_same_quant": 1.07, "ci95_vs_same_quant": [1.05, 1.09]},
    ]})
    discovery = tmp_path / "legacy"
    write_json(discovery, "learning-leaderboard.json", {"campaign_id": "discovery", "results": [
        {"id": "q4k_graphs_off", "quant": "Q4_K_M", "fresh_decode_mean": 242, "vram_peak_mib": 4800,
         "speedup_fresh_vs_q4": .819, "ci95_fresh_vs_q4": [.81, .83],
         "greedy_parity_vs_quant_stock": True, "env": {"GGML_CUDA_DISABLE_GRAPHS": "1"}},
        {"id": "faster_but_wrong", "quant": "Q2_K", "fresh_decode_mean": 350, "vram_peak_mib": 3000,
         "greedy_parity_vs_quant_stock": False, "stage1_ok": False},
    ]})
    html, md = render(tmp_path, discovery, wave, wave / ".")
    for output in (html, md.replace("\\", "")):
        assert "TLC Verified" in output
        assert "backend.fuse@1.2.0" in output
        assert "src/kernel.cpp" in output
        assert "2 × 2 × 1 = 4" in output
        assert "1.070× [1.050, 1.090]× vs same-quant stock" in output
        assert "36.7%" in output
        assert "66.7%" in output and "2/3 reported · 1 unreported" in output
        assert "2 measured waves" in output and "325.00" in output
        assert "requires_traits" in output and "conflicts_with_traits" in output
        assert "Gate precondition failed" in output and "R:graphs_off" in output
        assert "ngram-cache M6" in output and "−41% and parity failed" in output
        assert "Lab observation" in output and "-18.1%" in output
        assert "fuse: active (seen)" in output and "CUDA graphs off" in output
        assert "winning-tactic" not in output
    assert "| followup | 2 × 2 × 1 = 4 | 1 | 2 | 2 | TLC Verified |" in md
    assert "| Deliveries evaluated | 4 |" in md
    assert "| followup | Q2\\_K | 325.00 | 3,100 |" in md
    assert "| Q2\\_K | Q2\\_K | 130.0–146.2 | 18%–20% | artifact estimate |" in md
    assert md.count("```mermaid") == 2 and "n0 --> n1" in md
    assert 'id="taskgraph-1"' in html and "6 of 6 deliveries" in html
    assert 'data-parity="Fail" data-stage1="Fail"' in html
    assert 'data-quant="Q2_K"' in html and 'data-filter="wave"' in html


def test_offline_svg_frontier_and_supplied_roofline(tmp_path):
    run = tmp_path / "run"
    write_json(run, "results-leaderboard.json", {"results": [
        {"id": "low_memory", "quant": "Q2_K", "fresh_decode_mean": 200, "vram_peak_mib": 3000},
        {"id": "high_speed", "quant": "Q4_K_M", "fresh_decode_mean": 300, "vram_peak_mib": 4000},
        {"id": "same_point", "fresh_decode_mean": 300, "vram_peak_mib": 4000},
        {"id": "dominated", "fresh_decode_mean": 250, "vram_peak_mib": 4500},
        {"id": "failed", "fresh_decode_mean": 800, "vram_peak_mib": 1000, "parity_vs_stock": False},
        {"id": "missing_vram", "fresh_decode_mean": 280},
    ]})
    html, md = render(tmp_path, run, active_weight_gb_per_token={"Q4_K_M": 0.7})
    charts = {svg.attrib["id"]: svg for svg in map(ET.fromstring, re.findall(r"<svg\b.*?</svg>", html, re.S))}
    assert {"architecture", "pareto-frontier", "roofline-bandwidth"} == charts.keys()
    pareto = charts["pareto-frontier"]
    assert len(pareto.findall("./polyline[@class='frontier']")) == 1
    points = [node.text.split(" · ")[0] for node in pareto.findall("./circle[@class='pareto-point']/title")]
    assert set(points) == {"low_memory", "high_speed", "same_point"}
    assert pareto.find("./circle[@class='failed-point']/title").text.startswith("failed")
    assert pareto.find("./circle[@class='point']/title").text.startswith("dominated")
    gauge = charts["roofline-bandwidth"]
    assert "736 GB/s RTX 4080 SUPER peak" in "".join(gauge.itertext())
    assert "210.0–210.0 GB/s · 29%–29% of peak" in "".join(gauge.itertext())
    assert "supplied estimate" in md
    assert "https://" not in html and "<script src" not in html
    assert 'id="matrix-search"' in html and "row.hidden" in html


def test_comparison_only_cli_in_stdlib_environment(tmp_path):
    run = tmp_path / "inputs"
    write_json(run, "comparison-plan.json", {
        "arms": [{"id": "stock", "role": "baseline"}, {"id": "<candidate>|", "role": "candidate"}],
        "tests": [{"id": "decode", "compare": {"base": "stock", "candidate": "<candidate>|"}, "requests": ["decode"]}],
    })
    html_path, md_path = tmp_path / "a/report.html", tmp_path / "b/report.md"
    result = subprocess.run([
        sys.executable, "-S", "-m", "jiuwenswarm.factory.engineering_report",
        "--run-dir", str(run), "--out-html", str(html_path), "--out-md", str(md_path),
        "--title", "Wave <script>alert(1)</script>",
    ], cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    html = html_path.read_text(encoding="utf-8")
    md = md_path.read_text(encoding="utf-8")
    assert "<script>alert(1)</script>" not in html and "&lt;candidate&gt;|" in html
    assert "&lt;candidate&gt;\\|" in md
    assert "TLC unreported" in html and "2 of 2 deliveries" in html
    assert "| Deliveries evaluated | 0 |" in md
    assert "Active-weight traffic estimate unavailable" in html and "No frontier" in md


def test_quality_gated_pareto_requires_the_matching_sealed_receipt(tmp_path):
    from jiuwenswarm.factory.lab_quality import build_quality_receipt

    run = tmp_path / "quality-wave"
    cases = [dict(id=f"case-{i}", correct=i % 2 == 0) for i in range(400)]
    candidate = dict(candidate_id="quality-passed", engine_sha256="a" * 64, model_sha256="b" * 64, launch_sha256="c" * 64)
    reference = dict(candidate, candidate_id="stock", model_sha256="d" * 64)
    digests = dict(dataset_sha256="e" * 64, scorer_sha256="f" * 64, corpus_sha256="1" * 64)
    plan = dict(candidate=candidate, reference=reference, case_ids=[row['id'] for row in cases],
                corpus_token_count=100, perplexity_max_ratio=1.05, **digests)
    from jiuwenswarm.factory.release import digest_of

    tool = dict(perplexity_sha256='4' * 64)
    plan['protocol'] = dict(version='ifbench-ppl/2', reference=tool, candidate=tool, context=102, batch=102, chunks=2)
    arm = dict(cases=cases, perplexity=dict(value=4, token_count=100), **digests,
               protocol_sha256=digest_of(plan['protocol']), requests_sha256='8' * 64)
    receipt = build_quality_receipt(plan, reference=dict(arm, identity=reference), candidate=dict(arm, identity=candidate))
    quality = dict(cdr_traits=["D:D1.quant"], stage1_ok=True, vram_peak_mib=100)
    write_json(run, "wave-leaderboard.json", {"results": [
        dict(quality, id="quality-pending", decode_tok_s=999),
        dict(quality, id="quality-passed", decode_tok_s=500, quality_identity=candidate, quality_receipt=receipt),
        dict(quality, id="wrong-identity", decode_tok_s=950, quality_identity=candidate, quality_receipt=receipt),
        dict(quality, id="leaderboard-role-override", role="baseline", decode_tok_s=990),
    ]})
    html, md = render(tmp_path, run)
    matrix, frontier = md.split("## Pareto frontier", 1)
    assert "Pending" in matrix and "Invalid evidence" in matrix and "+0.00 pp" in matrix
    assert "Unverified (pass)" in matrix and "quality-passed" not in frontier
    assert "leaderboard-role-override" not in frontier
    assert "Quality gate" in html

    shape = {"C": 1, "D": 2, "R": 1}
    slots = (SlotSpec("D_weights", (), (SlotOption("stock"), SlotOption("quality-passed", cdr_traits=("D:D1.quant",)))),)
    handoff_args = dict(campaign_id="quality-wave", target_profile="bluezone-sm89", dimension_shape=shape,
                        parent_winner=None, combos=plan_dimensional_wave(slots, dimension_shape=shape), model_packs={})
    handoff = export_sealed_wave_bundle(run, **handoff_args,
                                        compiled_receipts={"quality-passed": {"quality_identity": candidate}})
    _, md = render(tmp_path, run)
    frontier = md.split("## Pareto frontier", 1)[1]
    assert "| quality-wave | quality-passed | 500.00 | 100 | Pass | +0.00 pp | 1.000× |" in frontier
    assert "quality-pending" not in frontier and "wrong-identity" not in frontier

    handoff["sha256"] = "0" * 64
    write_json(run, "wave-handoff.json", handoff)
    _, md = render(tmp_path, run)
    assert "Unverified (pass)" in md
    assert "quality-passed" not in md.split("## Pareto frontier", 1)[1]

    wrong_model = dict(candidate, model_sha256="2" * 64)
    export_sealed_wave_bundle(run, **handoff_args,
                              compiled_receipts={"quality-passed": {"quality_identity": wrong_model}})
    _, md = render(tmp_path, run)
    assert any("quality-passed" in line and "Invalid evidence" in line for line in md.splitlines())
    assert "quality-passed" not in md.split("## Pareto frontier", 1)[1]


def test_failed_tlc_and_malformed_artifact(tmp_path):
    run = tmp_path / "run"
    write_json(run, "planner_handoff.json", {
        "graph": {"nodes": [{"node_id": "deliver", "depends_on": ["missing"]}],
                  "verification": {"tlc": {"passed": False}}},
        "disjointness_verified": True,
    })
    html, md = render(tmp_path, run)
    assert "TLC failed" in html and "TLC failed" in md
    assert "Graph layout unavailable" in html and "missing" in md
    (run / "intent.json").write_text("{invalid!", encoding="utf-8")
    with pytest.raises(ValueError, match="intent.json"):
        render(tmp_path, run)


def test_scene4_contracts_signoffs_and_memory_constraint_pareto(tmp_path):
    run = tmp_path / "burst1"
    write_json(run, "scheduler_dag_ir.json", {
        "nodes": [
            {"node_id": "build_moe", "depends_on": ["plan"], "role": "Build Agent",
             "bound_cc": "backend.build_moe_block_fuser", "cc_version": "1.0.0",
             "acceptance_gate": "cuda_build + parity=True", "status": "signed"},
        ],
    })
    write_json(run, "build_verify_signoff.json", {
        "records": [
            {"candidate_id": "bj12_plus_lmhead", "binary_sha256": "deadbeef1234567890",
             "build_status": "pass", "verifier_status": "pass",
             "correction_trace": "attempt1: OOB guard -> attempt2: pass", "signoff": "APPROVED"},
        ],
    })
    write_json(run, "rsi_selection_rationale.json", {
        "summary": "RSI selected bj12 + M6 spec rollback + Q2_K as Pareto winner.",
        "cc_attribution": [
            {"component": "backend.build_moe_block_fuser", "dimension": "C",
             "delta_tok_s": "+64.2", "speedup_contribution": "+21.5%",
             "mechanism": "Fused top-8 MoE gate+up+silu+down"},
        ],
    })
    write_json(run, "burst1-leaderboard.json", {"results": [
        {"id": "stock__q4__stock", "quant": "Q4_K_M", "fresh_decode_mean": 295.0, "vram_peak_mib": 4900, "parity_vs_quant_stock": True},
        {"id": "bj12__q2__spec_m6", "quant": "Q2_K", "fresh_decode_mean": 495.0, "vram_peak_mib": 3560,
         "parity_vs_quant_stock": True, "speedup_vs_same_gpu_stock": 1.678, "ci95_vs_same_gpu_stock": [1.62, 1.73]},
    ]})
    html, md = render(tmp_path, run)
    assert 'id="memory-constraint-pareto"' in html
    assert 'id="ci-forest"' in html
    assert "backend.build_moe_block_fuser" in html
    assert "deadbeef12345678" in html
    assert "attempt1: OOB guard" in html
    assert "RSI selected bj12" in html


def test_ir_snapshots_step_by_step_actor_checker_verifier_and_slot_mixing(tmp_path):
    run = tmp_path / "burst1_snap"
    write_json(run, "ir_snapshots.json", {
        "snapshots": [
            {
                "step": 1,
                "title": "Node Execution (Actor -> Checker -> Verifier)",
                "nodes": ["n1_intent", "n2_plan", "n3_build", "n4_lab"],
                "completed_nodes": ["n1_intent", "n2_plan"],
                "active_nodes": ["n3_build"],
                "node_triads": [
                    {
                        "node_id": "n3_build",
                        "bound_cc": "backend.build_moe_block_fuser",
                        "actor": "Generated moe_block_fuse.patch (+182 LOC)",
                        "checker": "nvcc sm89 build ok, marker found",
                        "verifier": "SHA-256 sealed + greedy parity=True",
                        "status": "APPROVED",
                    }
                ],
                "slot_mixing": {
                    "compute_pool": ["stock", "bj10", "bj12"],
                    "data_pool": ["Q4_K_M", "Q2_K"],
                    "runtime_pool": ["rt_stock", "rt_spec_m6"],
                    "raw_cartesian_count": 12,
                    "pruned_count": 2,
                    "surviving_count": 10,
                    "pruning_rules": [
                        {"rule": "tactics_ledger", "dropped": 2, "reason": "graphs_off_bad regressed -18%"}
                    ],
                },
                "ir_excerpt": {"shape": {"C": 3, "D": 2, "R": 2}},
            }
        ]
    })
    html, md = render(tmp_path, run)
    assert "Step-by-Step IR Progression" in html
    assert 'id="snap-dag-0-0"' in html
    assert 'id="slot-mixing-0-0"' in html
    assert "Generated moe_block_fuse.patch" in html
    assert "tactics_ledger" in html


def test_standalone_plan_cannot_promote_a_gated_candidate_to_baseline(tmp_path):
    from jiuwenswarm.factory.engineering_report import _read_wave

    run = tmp_path / "tampered"
    shape = {"C": 1, "D": 2, "R": 1}
    slots = (SlotSpec("D_pack", (), (SlotOption("stock"), SlotOption("q2", cdr_traits=("D1",)))),)
    export_sealed_wave_bundle(run, campaign_id="quality", target_profile="bluezone-sm89", dimension_shape=shape,
                              parent_winner=None, combos=plan_dimensional_wave(slots, dimension_shape=shape), model_packs={})
    write_json(run, "test-leaderboard.json", {"results": [
        dict(id="q2", stage1_ok=True, decode_tok_s=500, vram_peak_mib=100, gate_policy="bit_exact")]})
    plan = json.loads((run / "comparison-plan.json").read_bytes())
    next(row for row in plan["arms"] if row["id"] == "q2")["role"] = "baseline"
    write_json(run, "comparison-plan.json", plan)
    row = next(r for r in _read_wave(run, set()).candidates if r.id == "q2")
    assert row.quality[0] == "Pending" and not row.eligible
    assert "| q2 |" not in render(tmp_path, run)[1].split("## Pareto frontier", 1)[1]


def test_measured_gate_survives_older_bit_exact_handoff(tmp_path):
    from jiuwenswarm.factory.engineering_report import _read_wave

    run = tmp_path / "strict"
    shape = {"C": 1, "D": 2, "R": 1}
    slots = (SlotSpec("D_pack", (), (SlotOption("stock"), SlotOption("q2"))),)
    export_sealed_wave_bundle(run, campaign_id="quality", target_profile="bluezone-sm89", dimension_shape=shape,
                              parent_winner=None, combos=plan_dimensional_wave(slots, dimension_shape=shape), model_packs={})
    write_json(run, "test-leaderboard.json", {"results": [
        dict(id="q2", stage1_ok=True, decode_tok_s=500, vram_peak_mib=100, gate_policy="quality_non_inferiority")]})
    row = next(r for r in _read_wave(run, set()).candidates if r.id == "q2")
    assert row.quality[0] == "Pending" and not row.eligible

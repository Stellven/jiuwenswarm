"""Wave 1a Stage-0 backend minimal closed-loop verification suite + /thermos regression proofs."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import copy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient
import jsonschema
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
ONTO_ROOT = REPO_ROOT / "system-ontology"
TOOLS_DIR = ONTO_ROOT / "tools"
COMPILER_CLI = ONTO_ROOT / "compiler" / "intent_compile.py"
TASK_INPUT_SCHEMA = json.loads((ONTO_ROOT / "compiler" / "references" / "task-input.schema.json").read_text(encoding="utf-8"))

if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import so_advisor  # type: ignore[import-not-found]
import so_catalog  # type: ignore[import-not-found]
import so_check  # type: ignore[import-not-found]
import so_probe_harness  # type: ignore[import-not-found]
import so_security  # type: ignore[import-not-found]
import so_stage0  # type: ignore[import-not-found]

from jiuwenswarm.factory import intent_compiler, requirements as planner_req
from jiuwenswarm.gateway.channel_manager.web.factory_intent_http import (
    FactoryIntentService,
    attach_intent_routes,
)

ORIGIN = {"Origin": "http://testserver"}
PREFIX = "/api/factory/intent"

CASE0_ZH = "我什么都不懂，连模型编号和权重都不清楚，就想用 mimo 在我们的测试框架下做推理 improve。"
CASE1_MIN = "Improve MiMo-V2.6-Flash-MOPD MXFP4 inference on one DGX Spark"
CASE3_SMOKE = (
    "Build a reproducible linux/arm64 llama.cpp engine candidate from the pinned source for the MiMo-V2.6-Flash-MOPD MXFP4 "
    "baseline on DGX Spark. Ship the identified engine and receipts. Use one bounded build with existing defaults and one version "
    "probe on the delivered image. No source edits, 1 GiB cgroup peak memory probe."
)


def _client(tmp_path: Path, invoke=None, advisor_invoke=None, llm_extractor=None) -> TestClient:
    app = FastAPI()
    attach_intent_routes(
        app,
        FactoryIntentService(
            tmp_path,
            ontology_dir=ONTO_ROOT,
            invoke=invoke,
            advisor_invoke=advisor_invoke,
            llm_extractor=llm_extractor,
        ),
    )
    return TestClient(app)


def _run_compiler(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")
    return subprocess.run(
        [sys.executable, "-B", str(COMPILER_CLI), *args],
        cwd=str(cwd), capture_output=True, text=True, encoding="utf-8", env=env, timeout=90,
    )


def _smoke_deliver_decision(req_id: str) -> dict:
    return {
        "schema": "intent.decision/1",
        "request_id": req_id,
        "objective": {"kind": "deliver", "in_target_terms": {"items": ["reproducible_container", "replayable_run_artifacts"]}},
        "scope": {"parts": []},
        "arms": {"list": [{"id": "delivered", "settings": "One bounded build with existing defaults and one version probe under 1 GiB cap, swap disabled."}]},
        "obligations": [
            {"id": "O1", "form": "provide", "statement": "Provide reproducible container image built from pinned source.", "from": {"origin": "kind", "item": "ITEM"}, "deliverable": {"kind": "container", "named": "reproducible_container"}, "judged_by": "inspection", "verdict": {"rule": "Image builds reproducibly and records digest.", "instrument": "build receipt"}},
            {"id": "O2", "form": "provide", "statement": "Provide replayable run artifacts and version probe output.", "from": {"origin": "kind", "item": "ITEM"}, "deliverable": {"kind": "report", "named": "replayable_run_artifacts"}, "judged_by": "inspection", "verdict": {"rule": "Bundle includes build digest and probe output.", "instrument": "manifest check"}},
            {"id": "O3", "form": "bound", "statement": "Keep version probe peak memory within c-mem (1 GiB cap).", "from": {"origin": "target_requirement", "requirement": "c-mem", "as": "guard"}, "observe": "c-peak during version probe", "arms": ["delivered"], "bound": {"relation": "at_most", "basis": "absolute", "quantity": "memory_budget"}, "judged_by": "measurement", "verdict": {"rule": "Peak cgroup memory is at most 1 GiB.", "instrument": "cgroup peak memory counter"}, "depends_on": ["O1"]},
            {"id": "O4", "form": "provide", "statement": "Provide verification evidence covering c-mem and c-peak.", "from": {"origin": "kind", "item": "EVIDENCE"}, "deliverable": {"kind": "evidence", "verifies": ["c-mem", "c-peak"]}, "judged_by": "inspection", "verdict": {"rule": "Evidence validates against ontology schema.", "instrument": "ontology evidence validator"}, "depends_on": ["O3"]},
        ],
    }


@pytest.fixture
def cold_catalog_cache():
    so_catalog.clear_catalog_cache()
    yield
    so_catalog.clear_catalog_cache()


def test_harness_toml_parse_set_scoping_and_so_check_non_mutating(
    monkeypatch: pytest.MonkeyPatch, cold_catalog_cache
):
    hb = so_probe_harness.probe_ifbench_file(REPO_ROOT / "benchmarks/ifbench/configs/mimo-mxfp4-compact.toml")
    assert hb["server"]["context_length"] == 8192
    assert hb["primary_perf"]["name"] == "pp512_tg32"
    assert hb["primary_perf"]["max_tokens"] == 32
    assert hb["primary_perf"]["prompt_cache"] == "off"
    assert set(hb["quality_tasks"]) == {"gsm8k_sample", "ruler_sample", "infer_check_sample", "token_probs"}
    assert "gsm8k_smoke" not in so_probe_harness.format_harness_workload(hb, set_name="compact")
    # Non-default sets read all_quality_tasks (not pre-scoped quality_tasks); empty benchmarks=[] returns []
    assert so_probe_harness.quality_tasks_for_set(hb, "smoke") == ["gsm8k_smoke", "token_probs"]
    assert so_probe_harness.quality_tasks_for_set(hb, "profile") == []
    assert so_probe_harness.quality_tasks_for_set(hb, "probe") == []

    # muse-nvfp4-compact.toml omits --prompt-tokens/--max-tokens: infer from pp512_tg32, never emit "None"
    hb_muse = so_probe_harness.probe_ifbench_file(REPO_ROOT / "benchmarks/ifbench/configs/muse-nvfp4-compact.toml")
    assert hb_muse["primary_perf"]["prompt_tokens"] == 512
    assert hb_muse["primary_perf"]["max_tokens"] == 32
    assert "None" not in so_probe_harness.format_harness_workload(hb_muse)
    assert "gsm8k_smoke" not in hb_muse["quality_tasks"]
    assert so_probe_harness.quality_tasks_for_set(hb_muse, "smoke") == ["gsm8k_smoke", "token_probs"]

    # reference-full.toml uses llama-benchy --pp 2048 --tg 128 and multi-set scoping
    hb_ref = so_probe_harness.probe_ifbench_file(REPO_ROOT / "benchmarks/ifbench/configs/reference-full.toml")
    assert hb_ref["primary_perf"] is not None
    assert hb_ref["primary_perf"]["prompt_tokens"] == 2048
    assert hb_ref["primary_perf"]["max_tokens"] == 128
    assert set(so_probe_harness.quality_tasks_for_set(hb_ref, "baseline")) == {"gsm8k", "ruler", "infer_check", "token_probs"}
    # Negative -c is ignored (must be positive int)
    hb_neg = so_probe_harness.parse_ifbench_toml('[server]\ncommand = ["srv", "-c", "-1"]\n', config_name="neg.toml")
    assert hb_neg["server"]["context_length"] is None

    # Untrusted TOML edge cases: date normalized to JSON-safe string; nan & non-list sets rejected cleanly
    parsed_dt = so_probe_harness.parse_ifbench_toml("sample_interval_s = 2026-01-01\n", config_name="dt.toml")
    assert json.dumps(parsed_dt)
    with pytest.raises(so_probe_harness.HarnessProbeError):
        so_probe_harness.parse_ifbench_toml("sample_interval_s = nan\n", config_name="nan.toml")
    with pytest.raises(so_probe_harness.HarnessProbeError):
        so_probe_harness.parse_ifbench_toml("[sets.compact]\nbenchmarks = 123\n", config_name="badset.toml")

    # Non-mutating check passing ws directly (NOT a separate discarded Workspace) + accurate precondition unpack
    ws = so_check.Workspace(ONTO_ROOT)
    muse_tid = "spec/muse-spark-open-on-dgx-spark/target"
    before = copy.deepcopy(ws.objects[muse_tid])
    diag = so_stage0.check_spec_json(ONTO_ROOT, muse_tid, ws=ws)
    assert diag["exit_code"] == 1
    assert ws.objects[muse_tid] == before
    all_preconds = [p for m in diag["mechanisms"].values() for p in m["preconditions"]]
    assert all(isinstance(p["state"], str) and isinstance(p["text"], str) for p in all_preconds)
    assert any(p["essential"] is False for p in all_preconds)

    # MiMo and Muse harness conflicts extract exact prompt token sweeps (Oxford comma, hyphenated 2048-token, comma-formatted 2,000/4,000/16,000)
    mimo_conflicts = so_stage0.detect_harness_conflicts(ws.objects["spec/mimo-mxfp4-on-dgx-spark/target"], hb)
    mimo_perf_diff = next(d for d in mimo_conflicts[0]["dimensions"] if d["dimension"] == "performance_workload")
    assert "prompts=128/512/2048" in mimo_perf_diff["catalog_value"]
    muse_conflicts = so_stage0.detect_harness_conflicts(ws.objects[muse_tid], hb_muse)
    muse_perf_diff = next(d for d in muse_conflicts[0]["dimensions"] if d["dimension"] == "performance_workload")
    assert "prompts=2000/4000/16000" in muse_perf_diff["catalog_value"]

    # Single Workspace load per build_catalog_index (no N+1 reload)
    load_count = 0
    orig_init = so_check.Workspace.__init__
    def counting_init(self, *a, **kw):
        nonlocal load_count
        load_count += 1
        return orig_init(self, *a, **kw)
    monkeypatch.setattr(so_check.Workspace, "__init__", counting_init)
    so_stage0.build_catalog_index(ONTO_ROOT)
    assert load_count == 1

    # CLI check --json
    proc = subprocess.run(
        [sys.executable, "-B", str(TOOLS_DIR / "so_stage0.py"), "check", "--ontology", str(ONTO_ROOT), "--target", "spec/mimo-mxfp4-on-dgx-spark/target", "--json"],
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 1
    assert json.loads(proc.stdout)["blocking_issues"][0]["path"] == "interface.streaming"


def test_strict_unit_status_required_and_duplicate_yaml_key():
    with pytest.raises(so_stage0.Stage0ValidationError) as e_dup:
        so_stage0.load_yaml_strict("a: 1\na: 2\n")
    assert e_dup.value.code == "duplicate_key"

    for bare in ("108 GB", "108 gb"):
        with pytest.raises(so_stage0.Stage0ValidationError) as e_gb:
            so_stage0.parse_strict_byte_quantity(bare)
        assert e_gb.value.code == "ambiguous_byte_unit"
        assert "GiB" in e_gb.value.hint and "decGB" in e_gb.value.hint

    for nonpos in ("0 GiB", "-4 GiB"):
        with pytest.raises(so_stage0.Stage0ValidationError) as e_zero:
            so_stage0.parse_strict_byte_quantity(nonpos)
        assert e_zero.value.code == "invalid_byte_quantity"

    assert so_stage0.parse_strict_byte_quantity("1073741824 B") == {"value": 1073741824, "unit": "B", "unit_basis": "binary"}
    assert so_stage0.parse_strict_byte_quantity("108 GiB") == {"value": 108, "unit": "GiB", "unit_basis": "binary"}
    assert so_stage0.parse_strict_byte_quantity("108 decGB") == {"value": 108, "unit": "GB", "unit_basis": "decimal"}
    assert so_stage0.unit_basis_pct_diff("TB") == pytest.approx(10.0, abs=0.1)
    assert so_stage0.unit_basis_pct_diff("GB") == pytest.approx(7.4, abs=0.1)

    with pytest.raises(so_stage0.Stage0ValidationError) as e_req:
        so_stage0.validate_no_status_required({"contract": {"requirements": [{"id": "c-mem", "status": "required"}]}})
    assert e_req.value.code == "invalid_status_required"
    assert "resolution" in e_req.value.hint


def test_scrub_preserves_keys_and_ids_redacts_secrets_and_paths():
    sample = {
        "id": "spec/mimo-mxfp4-on-dgx-spark/target",
        "mode": "improve",
        "hardware": "hw/dgx-spark",
        "api_key": "supersecretvalue1234567890",
        "credential": {"raw": "secret123", "path": "/srv/secret"},
        "credentials": "mysecret",
        "api_keys": ["k1"],
        "note": "run by AliceCorp on DESKTOP-99 using FILE:///etc/passwd and a:b/c",
    }
    cleaned = so_security.scrub_host_info(sample, extra_tokens=("spark", "mode", "AliceCorp", "DESKTOP-99"), scrub_identity=False)
    assert cleaned["id"] == "spec/mimo-mxfp4-on-dgx-spark/target"
    assert cleaned["mode"] == "improve"
    assert cleaned["hardware"] == "hw/dgx-spark"
    assert cleaned["api_key"] == "<redacted>"
    assert cleaned["credential"] == "<redacted>"
    assert cleaned["credentials"] == "<redacted>"
    assert cleaned["api_keys"] == "<redacted>"
    assert "AliceCorp" not in cleaned["note"] and "DESKTOP-99" not in cleaned["note"]
    assert "etc/passwd" not in cleaned["note"]
    assert "a:b/c" in cleaned["note"]
    assert so_security.strip_thousands_commas("1,000,000 tokens") == "1000000 tokens"
    assert so_security.validate_revision("--upload-pack=evil")[0] is False
    assert so_security.validate_revision("-abcdefg")[0] is False
    assert so_security.validate_revision("9048bad8d6e3")[0] is True
    assert so_security.find_host_paths("x:on/off") == []
    assert so_security.find_host_paths("FILE:///etc/passwd") != []
    assert so_security.find_host_paths("C:mirrors/llama.cpp") != []


def test_case0_zero_knowledge_zh_conflict_advisor_and_1step_lock(tmp_path: Path):
    plan_amb = so_stage0.build_stage0_plan(CASE0_ZH, onto_dir=ONTO_ROOT)
    assert plan_amb["schema"] == "stage0.plan/1"
    assert plan_amb["state"] == "AWAIT_CONFIRMATION"
    assert plan_amb["blocked_reason"] == "ambiguous_target"
    assert plan_amb["questions"][0]["id"] == "select_target"
    assert {o["id"] for o in plan_amb["questions"][0]["options"]} == {
        "spec/mimo-mxfp4-on-dgx-spark/target",
        "spec/mimo-uniform-iq2-xs-on-dgx-spark/target",
    }

    plan = so_stage0.build_stage0_plan(
        CASE0_ZH,
        onto_dir=ONTO_ROOT,
        answers={"select_target": "spec/mimo-mxfp4-on-dgx-spark/target"},
    )
    assert plan["schema"] == "stage0.plan/1"
    assert plan["state"] == "AWAIT_CONFIRMATION"
    assert 1 <= len(plan["questions"]) <= 5
    assert {"harness_conflict", "advisor_strategy", "streaming"} <= {q["id"] for q in plan["questions"]}
    hc = next(q for q in plan["questions"] if q["id"] == "harness_conflict")
    assert hc["recommended_option_id"] == "use_harness"

    mf = plan["system_facts"]["misfits"][0]
    assert (mf["model_weight_gib"], mf["pool_capacity_gib"], mf["deficit_gib"]) == (155.87, 118.51, 37.36)
    assert 2 <= len(plan["advisor_options"]) <= 4
    assert sum(1 for o in plan["advisor_options"] if o["recommended"]) == 1
    assert plan["advisor_options"][0]["recommended"] is True
    assert all("2-bit" not in o["title"] and "2-bit" not in o["summary"] for o in plan["advisor_options"])

    with pytest.raises(so_stage0.Stage0ValidationError) as e_gate:
        so_stage0.lock_and_materialize(plan, tmp_path / "blocked", onto_dir=ONTO_ROOT)
    assert e_gate.value.code == "confirmation_gate_blocked"

    ans = {
        "select_target": "spec/mimo-mxfp4-on-dgx-spark/target",
        **{q["id"]: q["recommended_option_id"] for q in plan["questions"]},
    }
    plan_ready = so_stage0.build_stage0_plan(CASE0_ZH, onto_dir=ONTO_ROOT, answers=ans, plan_id="s0-fixed")
    assert plan_ready["state"] == "READY_TO_LOCK"
    mat = so_stage0.lock_and_materialize(plan_ready, tmp_path / "c0 spaced dir", onto_dir=ONTO_ROOT)
    assert mat["plan"]["state"] == "HANDOFF_TO_STAGE1_COMPILER"
    assert mat["overlay_check"]["ok"] is True
    assert mat["plan"]["intent_choices"]["context_length"] == 8192
    jsonschema.Draft202012Validator(TASK_INPUT_SCHEMA).validate(mat["task_input"])

    # Verify plan_sha256 matches scrubbed persisted stage0_plan.json
    saved_plan = json.loads((tmp_path / "c0 spaced dir" / "stage0_plan.json").read_text(encoding="utf-8"))
    for_hash = {k: v for k, v in saved_plan.items() if k != "digests"}
    assert so_stage0.lf_sha256_text(json.dumps(for_hash, sort_keys=True, ensure_ascii=False)) == mat["digests"]["plan_sha256"]

    mat2 = so_stage0.lock_and_materialize(plan_ready, tmp_path / "c0 spaced dir 2", onto_dir=ONTO_ROOT)
    assert mat["digests"] == mat2["digests"]


def test_case1_minimal_improve_direct_answers_and_cli_harness(tmp_path: Path):
    plan = so_stage0.build_stage0_plan(CASE1_MIN, onto_dir=ONTO_ROOT)
    assert [q["id"] for q in plan["questions"]] == ["advisor_strategy", "streaming"]

    # Direct answers bypass advisor_strategy block and record clean provenance (quote=None)
    direct = so_stage0.build_stage0_plan(
        CASE1_MIN,
        onto_dir=ONTO_ROOT,
        answers={"mode": "characterize", "freedom": "no_source_edits", "safety_bar": "L2_greedy_exact", "streaming": True},
    )
    assert direct["state"] == "READY_TO_LOCK"
    assert direct["fields"]["mode"] == {"value": "characterize", "provenance_class": "user_stated", "source_ref": "user_confirmation:mode", "quote": None}

    # Standard recommended advisor selection also grounds directly with intent_compile.py
    ans = {q["id"]: q["recommended_option_id"] for q in plan["questions"]}
    ready = so_stage0.build_stage0_plan(CASE1_MIN, onto_dir=ONTO_ROOT, answers=ans)
    assert ready["fields"]["mode"]["source_ref"] == "user_confirmation:advisor_strategy"
    assert ready["fields"]["mode"]["quote"] is None
    mat = so_stage0.lock_and_materialize(ready, tmp_path / "c1", onto_dir=ONTO_ROOT)
    assert mat["overlay_check"]["ok"] is True
    gr = _run_compiler(["ground", "--input", str(tmp_path / "c1" / "task.json"), "--ontology", mat["overlay_dir"], "--out-dir", str(tmp_path / "w1")], tmp_path)
    assert gr.returncode == 0, gr.stdout + gr.stderr

    # CLI --harness accepts real file path and fails on unknown catalog harness
    toml_path = REPO_ROOT / "benchmarks/ifbench/configs/mimo-mxfp4-compact.toml"
    out_file = tmp_path / "nested" / "plan.json"
    ok_cli = subprocess.run(
        [sys.executable, "-B", str(TOOLS_DIR / "so_stage0.py"), "plan", "--ontology", str(ONTO_ROOT), "--text", CASE1_MIN, "--harness", str(toml_path), "--out", str(out_file)],
        capture_output=True, text=True, check=False,
    )
    assert ok_cli.returncode == 0, ok_cli.stderr
    assert json.loads(out_file.read_text(encoding="utf-8"))["system_facts"]["harness"]["config_name"] == "mimo-mxfp4-compact.toml"

    bad_cli = subprocess.run(
        [sys.executable, "-B", str(TOOLS_DIR / "so_stage0.py"), "plan", "--ontology", str(ONTO_ROOT), "--text", CASE1_MIN, "--harness", "nonexistent.toml"],
        capture_output=True, text=True, check=False,
    )
    assert bad_cli.returncode != 0


def test_case3_pure_build_smoke_1gib_override_verifies_contract(tmp_path: Path):
    plan = so_stage0.build_stage0_plan(CASE3_SMOKE, onto_dir=ONTO_ROOT, slug="mimo-build-smoke")
    assert plan["state"] == "READY_TO_LOCK"
    assert plan["questions"] == []
    assert plan["intent_choices"]["memory_limit"] == "1 GiB"
    assert plan["fields"]["memory_limit"]["quote"] == "1 GiB"

    mat = so_stage0.lock_and_materialize(plan, tmp_path / "c3", onto_dir=ONTO_ROOT)
    assert mat["overlay_check"]["ok"] is True
    work = tmp_path / "w3"
    assert _run_compiler(["ground", "--input", str(tmp_path / "c3" / "task.json"), "--ontology", mat["overlay_dir"], "--out-dir", str(work)], tmp_path).returncode == 0
    (work / "decision.yaml").write_text(yaml.safe_dump(_smoke_deliver_decision("mimo-build-smoke"), sort_keys=False), encoding="utf-8")
    vr = _run_compiler(["verify", "--work-dir", str(work), "--ontology", mat["overlay_dir"]], tmp_path)
    assert vr.returncode == 0, vr.stdout + vr.stderr
    contract = yaml.safe_load((work / "contract.yaml").read_text(encoding="utf-8"))
    assert contract["measurement"]["observed"]["c-mem"]["state"] == {"value": 1, "unit": "GiB"}
    assert planner_req.problems(contract) == []

    # Cap-anchored memory extraction prefers "under 108 GiB" over "Model is 155.87 GiB"
    p_cap = so_stage0.build_stage0_plan("Model is 155.87 GiB; improve MiMo on DGX Spark under 108 GiB", onto_dir=ONTO_ROOT)
    assert p_cap["intent_choices"]["memory_limit"] == "108 GiB"


def test_multi_pool_qwen_vram_misfit_and_muse_unset_preservation(tmp_path: Path):
    # Qwen discrete GPU: primary misfit must be vram (68.63 GiB), NOT alphabetical ram (20.2 GiB), nominal (not allocatable)
    # Exact 12 decGB catalog budget MUST NOT round up to 11.18 GiB and trigger bogus infeasible_memory_budget!
    qp = so_stage0.build_stage0_plan("Improve qwen3.8-flash inference on PC", onto_dir=ONTO_ROOT, hints={"target": "spec/qwen-flash-on-pc/target"})
    assert [q["id"] for q in qp["questions"]] == ["advisor_strategy"]
    assert qp["intent_choices"]["memory_limit"] == "12 decGB"
    q_direct = so_stage0.build_stage0_plan(
        "Improve qwen3.8-flash inference on PC", onto_dir=ONTO_ROOT,
        hints={"target": "spec/qwen-flash-on-pc/target"},
        answers={"mode": "improve", "freedom": "runtime_strategy_only", "safety_bar": "L2_greedy_exact"},
    )
    assert q_direct["state"] == "READY_TO_LOCK"
    assert qp["system_facts"]["planner_seam"]["planner_compatible"] is False
    assert qp["system_facts"]["misfits"][0]["pool"] == "vram"
    assert qp["system_facts"]["misfits"][0]["deficit_gib"] == pytest.approx(68.63, abs=0.05)
    assert any(f["label"] == "pool_nominal_gib" for f in qp["system_facts"]["probed_facts"])
    assert all("unified" not in o["title"].lower() and "2-bit" not in o["title"].lower() for o in qp["advisor_options"])
    q_ans = {q["id"]: q["recommended_option_id"] for q in qp["questions"]}
    q_ready = so_stage0.build_stage0_plan("Improve qwen3.8-flash inference on PC", onto_dir=ONTO_ROOT, hints={"target": "spec/qwen-flash-on-pc/target"}, answers=q_ans)
    q_mat = so_stage0.lock_and_materialize(q_ready, tmp_path / "qwen", onto_dir=ONTO_ROOT)
    assert q_mat["overlay_check"]["ok"] is True

    # DGX Spark uses measured allocatable 127.25 decGB (118.51 GiB), NOT nominal 128 decGB (119.21 GiB)
    p119 = so_stage0.build_stage0_plan("Improve MiMo MXFP4 on DGX Spark within 119 GiB", onto_dir=ONTO_ROOT)
    assert p119["system_facts"]["pool_capacity_bytes"] == 127_250_000_000
    assert any(q["kind"] == "infeasible_memory_budget" for q in p119["questions"])

    # Muse UNSET c-context and c-quality must NOT be silently dropped
    mp = so_stage0.build_stage0_plan("Improve Muse on DGX Spark", onto_dir=ONTO_ROOT, hints={"target": "spec/muse-spark-open-on-dgx-spark/target"})
    mqids = {q["id"] for q in mp["questions"]}
    assert {"context_length", "quality_threshold"} <= mqids
    kept = so_stage0.build_stage0_plan(
        "Improve Muse on DGX Spark",
        onto_dir=ONTO_ROOT,
        hints={"target": "spec/muse-spark-open-on-dgx-spark/target"},
        answers={"advisor_strategy": "preserve-weights-ssd", "streaming": True, "context_length": "keep_unset", "quality_threshold": "keep_unset"},
    )
    spec = so_stage0.build_v061_target(kept, ONTO_ROOT)
    assert {"c-mem", "c-context", "c-quality", "c-ttft", "c-decode", "c-peak"} <= {r["id"] for r in spec["contract"]["requirements"]}

    # materialize_overlay rejects self, parent, and child paths inside base_onto
    for bad_ov in (ONTO_ROOT, ONTO_ROOT.parent, ONTO_ROOT / "examples" / "tmp_ov"):
        with pytest.raises(so_stage0.Stage0ValidationError) as e_ov:
            so_stage0.materialize_overlay(ONTO_ROOT, bad_ov, spec)
        assert e_ov.value.code == "unsafe_overlay"


def test_case4_adversarial_firewalls_unknown_models_and_strict_answers():
    # 1. Case-insensitive unknown models -> zero fabrication + tracked policy question
    for unk_tok in ("unicorn-99b", "Unicorn-99B", "Llama-3.1-70B"):
        bu = so_stage0.build_stage0_plan(f"Improve {unk_tok} inference", onto_dir=ONTO_ROOT)
        assert bu["blocked_reason"] == "unknown_model"
        assert bu["system_facts"]["model_weight_gib"] is None
        assert unk_tok in bu["system_facts"]["unknown_model_tokens"]
        assert bu["open_policy_questions"][0]["id"] == "OQ-external-model-hub-policy"

    # 2. Hostile LLM extractor: 1-char quote bypass, disallowed field, bad type, override attempt, and exception
    def hostile_llm(text, docs):
        return [
            {"field": "memory_strict", "value": "32 GiB", "provenance_class": "user_stated", "quote": "under 32 GiB"},
            {"field": "memory_strict", "value": "512 GiB", "provenance_class": "user_stated", "quote": "on"},
            {"field": "memory_strict", "value": "999 TiB", "provenance_class": "user_stated", "quote": "Improve"},
            {"field": "context_length", "value": "abc", "provenance_class": "user_stated", "quote": "Improve"},
            {"field": "model.weight_bytes", "value": 123456789, "provenance_class": "probed", "quote": "MiMo"},
            {"field": "hardware.gpu", "value": "FakeGPU", "provenance_class": "user_stated", "quote": "DGX Spark"},
            {"field": "freedom", "value": "weights_modifiable", "provenance_class": "user_stated", "quote": "weights"},
        ]

    bh = so_stage0.build_stage0_plan(CASE1_MIN + "; preserve exact weights", onto_dir=ONTO_ROOT, llm_extractor=hostile_llm)
    assert len(bh["rejected_extractions"]) == 6
    assert bh["intent_choices"]["freedom"] == "runtime_strategy_only"  # deterministic regex wins over LLM
    assert bh["intent_choices"]["memory_limit"] != "512 GiB"

    def crashing_llm(text, docs):
        raise RuntimeError("boom /srv/secret")
    bc = so_stage0.build_stage0_plan(CASE1_MIN, onto_dir=ONTO_ROOT, llm_extractor=crashing_llm)
    assert any("extractor_exception" in r["reason"] for r in bc["rejected_extractions"])
    assert "/srv/secret" not in json.dumps(bc)

    # 3. Advisor firewall: reject patch.memory_limit self-seeding, unit mismatch, bare GB, lowercase gib, card/patch escalation
    facts = [
        {"id": "F1", "label": "model_weight_gib", "value": 155.87, "unit": "GiB"},
        {"id": "F2", "label": "pool_allocatable_gib", "value": 118.51, "unit": "GiB"},
        {"id": "F3", "label": "harness_context_length", "value": 8192, "unit": "tokens"},
    ]
    def _card(cid: str, rec: bool, **kw):
        base = {
            "id": cid, "title": "T", "summary": "S", "recommended": rec,
            "mode": "improve", "freedom": "runtime_strategy_only", "safety_bar": "L2_greedy_exact",
            "memory_tradeoff": "155.87 GiB vs 118.51 GiB", "speed_expectation": "moderate",
            "pros": ["p"], "cons": ["c"], "fact_refs": ["F1", "F2"],
            "patch": {"mode": "improve", "freedom": "runtime_strategy_only", "safety_bar": "L2_greedy_exact", "memory_limit": "108 GiB"},
        }
        base.update(kw)
        return base

    # Valid grounded LLM reply passes
    ok_good, errs_good = so_advisor.validate_advisor_options([
        _card("opt-a", True),
        _card("opt-b", False, mode="build_smoke", freedom="no_source_edits", safety_bar="L0_alive", memory_tradeoff="1 GiB cap", patch={"mode": "build_smoke", "freedom": "no_source_edits", "safety_bar": "L0_alive", "memory_limit": "1 GiB"}),
    ], facts)
    assert ok_good is True, errs_good

    for bad_kw in (
        {"summary": "Uses 512 GiB", "patch": {"mode": "improve", "freedom": "runtime_strategy_only", "safety_bar": "L2_greedy_exact", "memory_limit": "512 GiB"}},
        {"summary": "Uses 8192 TiB"},  # token count used as TiB
        {"summary": "Uses 118.51 TiB"},  # unit mismatch
        {"summary": "Uses 155.87 GB"},  # bare GB
        {"summary": "Uses 108 gib"},  # lowercase gib
        {"summary": "需要512GB内存"},  # CJK-adjacent bare GB
        {"summary": "上限为999GiB显存"},  # CJK-adjacent ungrounded GiB
        {"summary": "Uses 1,108 GiB"},  # comma-grouped ungrounded GiB
        {"patch": {}},  # missing required mode/freedom/safety_bar
        {"patch": {"mode": "adapt_quantize", "freedom": "weights_modifiable", "safety_bar": "L2_greedy_exact"}},
    ):
        ok_bad, _ = so_advisor.validate_advisor_options([_card("bad", True, **bad_kw), _card("ok", False)], facts)
        assert ok_bad is False, f"expected rejection for {bad_kw}"

    # Untrusted string fact (e.g. TOML key) cannot seed 512 GiB
    poisoned = facts + [{"id": "F4", "label": "harness_quality_tasks", "value": "gsm8k 512 GiB"}]
    assert so_advisor.validate_advisor_options([_card("bad", True, summary="Uses 512 GiB"), _card("ok", False)], poisoned)[0] is False

    # advise_strategies(invoke=...) accepts valid LLM reply and falls back safely on crash
    valid_cards = [
        _card("opt-b", False, mode="build_smoke", freedom="no_source_edits", safety_bar="L0_alive", memory_tradeoff="1 GiB", patch={"mode": "build_smoke", "freedom": "no_source_edits", "safety_bar": "L0_alive", "memory_limit": "1 GiB"}),
        _card("opt-a", True),
    ]
    res_llm = so_advisor.advise_strategies(probed_facts=facts, misfits=[], invoke=lambda p, s: json.dumps({"options": valid_cards}))
    assert res_llm["source"] == "llm" and res_llm["options"][0]["id"] == "opt-a"
    res_fb = so_advisor.advise_strategies(probed_facts=facts, misfits=[], invoke=lambda p, s: (_ for _ in ()).throw(RuntimeError("fail /srv/x")))
    assert res_fb["source"] == "deterministic_fallback" and "/srv/x" not in (res_fb["fallback_reason"] or "")

    # Exact-case slice & comma/decimal boundary firewall: reject 816B param count, lowercase 108 gib spoof,
    # substring 55.87 GiB / 456 / 155 from 155.87 / 108 GiB from 1,108 GiB / 1,000 from 1,000,000 / 024 GB from 1,024 GB
    def sneaky_llm(text, docs):
        return [
            {"field": "memory_strict", "value": "816 B", "provenance_class": "user_stated", "quote": "816B"},
            {"field": "memory_strict", "value": "108 GiB", "provenance_class": "user_stated", "quote": "108 GiB"},
            {"field": "memory_strict", "value": "55.87 GiB", "provenance_class": "user_stated", "quote": "55.87 GiB"},
            {"field": "context_length", "value": 456, "provenance_class": "user_stated", "quote": "456"},
            {"field": "context_length", "value": 155, "provenance_class": "user_stated", "quote": "155"},
            {"field": "context_length", "value": 1000, "provenance_class": "user_stated", "quote": "1,000"},
            {"field": "bare_byte_unit", "value": {"value": 24, "unit": "GB"}, "provenance_class": "user_stated", "quote": "024 GB"},
            {"field": "context_length", "value": 1000000, "provenance_class": "user_stated", "quote": "1,000,000 tokens"},
        ]
    acc_s, rej_s, _ = so_stage0.extract_and_gate(
        "Improve Muse-Spark-Open-816B at 108 gib, 1,108 GiB, 1,024 GB, and 155.87 GiB rev 1,456 with 1,000,000 tokens",
        llm_extractor=sneaky_llm,
    )
    assert len(rej_s) == 7
    assert any(i["field"] == "context_length" and i["value"] == 1000000 for i in acc_s)

    # Earlier lowercase "108 gib" does NOT shadow a valid deterministic "108 GiB"
    p_shadow = so_stage0.build_stage0_plan("Note: not 108 gib; cap MiMo MXFP4 under 108 GiB on DGX Spark", onto_dir=ONTO_ROOT)
    assert p_shadow["intent_choices"]["memory_limit"] == "108 GiB" and p_shadow["fields"]["memory_limit"]["quote"] == "108 GiB"

    # Untrusted llm_extractor alone cannot skip Advisor gate OR streaming UNSET gate
    def enum_bypass_llm(text, docs):
        return [
            {"field": "freedom", "value": "weights_modifiable", "provenance_class": "user_stated", "quote": "Spark"},
            {"field": "safety_bar", "value": "L0_alive", "provenance_class": "user_stated", "quote": "MiMo"},
            {"field": "streaming", "value": True, "provenance_class": "user_stated", "quote": "Improve"},
        ]
    b_skip = so_stage0.build_stage0_plan(CASE1_MIN, onto_dir=ONTO_ROOT, llm_extractor=enum_bypass_llm)
    assert b_skip["state"] == "AWAIT_CONFIRMATION"
    assert {"advisor_strategy", "streaming"} <= {q["id"] for q in b_skip["questions"]}

    # Unicode superscript digit in context_length answer raises Stage0ValidationError (400, not ValueError 500)
    with pytest.raises(so_stage0.Stage0ValidationError):
        so_stage0.validate_answers({"context_length": "²"})

    # Without pool_capacity_bytes, non-smoke patch.memory_limit cannot self-seed from model_weight_gib
    no_cap_facts = [{"id": "F1", "label": "model_weight_gib", "value": 155.87, "unit": "GiB"}]
    assert so_advisor.validate_advisor_options([
        _card("a", True, fact_refs=["F1"], memory_tradeoff="155.87 GiB", patch={"mode": "improve", "freedom": "runtime_strategy_only", "safety_bar": "L2_greedy_exact", "memory_limit": "155.87 GiB"}),
        _card("b", False, fact_refs=["F1"], mode="build_smoke", freedom="no_source_edits", safety_bar="L0_alive", memory_tradeoff="1 GiB", patch={"mode": "build_smoke", "freedom": "no_source_edits", "safety_bar": "L0_alive", "memory_limit": "1 GiB"}),
    ], no_cap_facts)[0] is False

    # Negation guard + optional re- prefix + CJK-adjacent byte extraction + secondary unit_basis_1
    p_neg = so_stage0.build_stage0_plan("Preserve exact weights, do not re-quantize; improve MiMo MXFP4 on DGX Spark", onto_dir=ONTO_ROOT)
    assert p_neg["intent_choices"]["mode"] == "improve" and p_neg["intent_choices"]["freedom"] == "runtime_strategy_only"
    p_q = so_stage0.build_stage0_plan("Quantize MiMo MXFP4 to 4-bit and check non-regression on held-out prompts", onto_dir=ONTO_ROOT)
    assert p_q["intent_choices"]["mode"] == "adapt_quantize" and p_q["intent_choices"]["freedom"] == "weights_modifiable"
    p_cjk_gb = so_stage0.build_stage0_plan("在DGX Spark上优化MiMo MXFP4，内存限制在108GB以内", onto_dir=ONTO_ROOT)
    assert any(q["id"] == "unit_basis" for q in p_cjk_gb["questions"])
    p_cjk_gib = so_stage0.build_stage0_plan("在DGX Spark上优化MiMo MXFP4，内存不超过96GiB", onto_dir=ONTO_ROOT)
    assert p_cjk_gib["intent_choices"]["memory_limit"] == "96 GiB"
    p_two_bare = so_stage0.build_stage0_plan(
        "Model is 155 GB; improve MiMo MXFP4 on DGX Spark within 108 GB",
        onto_dir=ONTO_ROOT,
        answers={"unit_basis": "155 GiB", "unit_basis_1": "108 GiB"},
    )
    assert p_two_bare["intent_choices"]["memory_limit"] == "108 GiB"

    # 4. Bare GB + strict answer validation + infeasible memory budget block
    bg = so_stage0.build_stage0_plan("Improve MiMo MXFP4 within 108 GB", onto_dir=ONTO_ROOT)
    assert {o["id"] for o in next(q for q in bg["questions"] if q["id"] == "unit_basis")["options"]} == {"108 GiB", "108 decGB"}
    for bad_ans in (
        {"unit_basis": ""},
        {"unit_basis": "108 GB"},
        {"mode": "bogus"},
        {"streaming": "maybe"},
        {"harness_conflict": "other"},
        {"advisor_strategy": "nonexistent-card"},
    ):
        with pytest.raises(so_stage0.Stage0ValidationError):
            so_stage0.build_stage0_plan("Improve MiMo MXFP4 within 108 GB", onto_dir=ONTO_ROOT, answers=bad_ans)

    # Infeasible 200 GiB cap raises blocking question during planning
    bi = so_stage0.build_stage0_plan("Improve MiMo MXFP4 on DGX Spark within 200 GiB", onto_dir=ONTO_ROOT)
    assert any(q["kind"] == "infeasible_memory_budget" for q in bi["questions"])


@pytest.mark.parametrize(
    "bad_repo",
    [
        "/srv/mirrors/llama.cpp", "/home/alice/llama.cpp", "file:/data/llama.cpp", "file:///data/llama.cpp",
        r"C:\repos\llama.cpp", "C:/repos/llama.cpp", "C:mirrors/llama.cpp", "mirrors/llama.cpp",
        "../llama.cpp", "//org/repo", "  https://github.com/org/repo  ", "   ",
        "https://user:secret@github.com/org/repo", "https://github.com/.git", "git@host:.git",
        "https://[invalid/a", "git@github.com:org/./repo", "git@host:-oProxyCommand=id",
        "git@2001:db8::20:team/engine.git", "git@[fe80::1%eth0]:team/engine.git", "git@[2001:db8::20]:.git",
        "https://github.com:99999/org/repo", "https://github.com/org/repo\x00evil",
        "https://github.com/org/repo?token=ghp_abc", "https://foo..bar.com/org/repo",
        "https://github.com/org/%2e%2e/repo", "https://github.com/org/%252e%252e/repo",
        "https://github.com/org/%25252e%25252e/x", "git@host:org/%25252e%25252e/repo",
        "https://github.com/org/%" + "25" * 9 + "2e/repo",
        "https://github.com/%2f%2forg/repo", "git@host:%2f%2fserver/share",
        "https://user@github.com/org/repo", "https://@github.com/org/repo",
        "https://ghp_SecretToken1234567890@github.com/org/repo",
        "ssh://ghp_SecretToken1234567890@github.com/org/repo",
        "ssh://@github.com/org/repo",
        "git://user@git.example.org/org/repo",
        "git@host:ghp_SecretToken1234567890/repo",
        "ssh://<redacted>@github.com/org/repo",
        "git@github.com:org/%2e%2e/repo", "https://github.com/%2e%67%69%74",
        "https://github.com/org/%5crepo", "local://", "local://UpperCase",
    ],
)
def test_repository_whitelist_rejects_local_and_unsafe(bad_repo: str):
    assert so_security.validate_repository_url(bad_repo)[0] is False


@pytest.mark.parametrize(
    "good_repo",
    [
        "https://github.com/ggml-org/llama.cpp",
        "https://github.com/org/repo%2Bplus.git",
        "https://github.com/org/repo%20space.git",
        "http://example.com/org/repo",
        "ssh://git@github.com/org/repo",
        "ssh://git@github.com/ggml-org/llama.cpp.git",
        "git://git.example.org/org/llama.cpp.git",
        "git@github.com:org/repo.git",
        "git@github.com:ggml-org/llama.cpp.git",
        "git@host:/var/git/llama.cpp",
        "git@[2001:db8::20]:team/engine.git",
        "git@[2001:db8::20]:/var/git/engine.git",
        "local://mimo-engine-1",
    ],
)
def test_repository_whitelist_allows_valid_remotes(good_repo: str):
    assert so_security.validate_repository_url(good_repo)[0] is True
    assert so_security.validate_repository_url(good_repo, origin_url=True)[0] is (not good_repo.startswith("local://"))


def test_materialize_preset_records_actual_mimo_target(tmp_path: Path):
    run_dir = tmp_path / "mimo-preset"
    run_dir.mkdir()
    status = intent_compiler.materialize_preset("mimo-mxfp4-spark-improve", run_dir, ontology_dir=ONTO_ROOT)
    assert status["state"] == "succeeded"
    assert json.loads((run_dir / "request.json").read_text(encoding="utf-8"))["target"] == "spec/mimo-mxfp4-on-dgx-spark/target"


def test_http_targets_plan_confirm_hard_gate_ssh_and_compile(tmp_path: Path):
    async def mock_invoke(prompt: str, system: str):
        return {"text": "```yaml\n" + yaml.safe_dump(_smoke_deliver_decision("mimo-http-smoke"), sort_keys=False) + "```"}

    spaced = tmp_path / "stage0 http root"
    spaced.mkdir()
    with _client(spaced, invoke=mock_invoke) as client:
        tr = client.get(f"{PREFIX}/targets")
        assert tr.status_code == 200
        assert {
            "spec/mimo-mxfp4-on-dgx-spark/target",
            "spec/mimo-uniform-iq2-xs-on-dgx-spark/target",
            "spec/muse-spark-open-on-dgx-spark/target",
            "spec/qwen-flash-on-pc/target",
        } <= {t["id"] for t in tr.json()["targets"]}
        assert str(spaced) not in tr.text

        # Case 0 plan with git@ SSH URL survives redact.sanitize through disambiguation, confirm + lock
        ssh_url = "git@github.com:ggml-org/llama.cpp.git"
        p0 = client.post(f"{PREFIX}/stage0/plan", json={"text": CASE0_ZH, "repo": ssh_url}, headers=ORIGIN)
        assert p0.status_code == 200, p0.text
        s0 = p0.json()
        assert s0["stage0_plan"]["system_facts"]["engine"]["repository"] == ssh_url
        assert s0["stage0_plan"]["blocked_reason"] == "ambiguous_target"
        assert client.get(f"{PREFIX}/stage0/{s0['id']}").status_code == 200
        assert client.post(f"{PREFIX}/stage0/{s0['id']}/compile", json={}, headers=ORIGIN).status_code == 409
        assert client.post(f"{PREFIX}/stage0/{s0['id']}/confirm", json={"answers": {}, "lock": True}, headers=ORIGIN).status_code == 409

        # Invalid answer returns 400 (not 409)
        assert client.post(f"{PREFIX}/stage0/{s0['id']}/confirm", json={"answers": {"unit_basis": "108 GB"}}, headers=ORIGIN).status_code == 400

        disambig = client.post(
            f"{PREFIX}/stage0/{s0['id']}/confirm",
            json={"answers": {"select_target": "spec/mimo-mxfp4-on-dgx-spark/target"}},
            headers=ORIGIN,
        )
        assert disambig.status_code == 200, disambig.text
        ans0 = {q["id"]: q["recommended_option_id"] for q in disambig.json()["stage0_plan"]["questions"]}
        cf0 = client.post(f"{PREFIX}/stage0/{s0['id']}/confirm", json={"answers": ans0, "lock": True}, headers=ORIGIN)
        assert cf0.status_code == 200, cf0.text
        assert cf0.json()["locked"] is True
        assert cf0.json()["task_input"]["anchors"]["engine"]["repository"] == ssh_url
        assert client.post(f"{PREFIX}/stage0/{s0['id']}/confirm", json={"answers": {"streaming": "false"}}, headers=ORIGIN).status_code == 409

        # Failed overlay check (Muse keep_unset) does NOT deadlock session: stays editable
        pm = client.post(f"{PREFIX}/stage0/plan", json={"text": "Improve Muse on DGX Spark", "target": "spec/muse-spark-open-on-dgx-spark/target"}, headers=ORIGIN)
        sidm = pm.json()["id"]
        bad_lock = client.post(
            f"{PREFIX}/stage0/{sidm}/confirm",
            json={"answers": {"advisor_strategy": "preserve-weights-ssd", "streaming": True, "context_length": "keep_unset", "quality_threshold": "keep_unset"}, "lock": True},
            headers=ORIGIN,
        )
        assert bad_lock.status_code == 409
        assert client.get(f"{PREFIX}/stage0/{sidm}").json()["locked"] is False
        # Still editable and lockable once UNSET fields are filled
        good_lock = client.post(
            f"{PREFIX}/stage0/{sidm}/confirm",
            json={"answers": {"advisor_strategy": "preserve-weights-ssd", "streaming": True, "context_length": 8192, "quality_threshold": "no degradation"}, "lock": True},
            headers=ORIGIN,
        )
        assert good_lock.status_code == 200 and good_lock.json()["locked"] is True

        # Case 3 full Stage-0 -> Stage-1 compile over HTTP (async offloaded handoff)
        p3 = client.post(f"{PREFIX}/stage0/plan", json={"text": CASE3_SMOKE, "slug": "mimo-http-smoke"}, headers=ORIGIN)
        sid3 = p3.json()["id"]
        assert client.post(f"{PREFIX}/stage0/{sid3}/confirm", json={"lock": True}, headers=ORIGIN).json()["locked"] is True
        cp3 = client.post(f"{PREFIX}/stage0/{sid3}/compile", json={}, headers=ORIGIN)
        assert cp3.status_code == 202, cp3.text
        run_id = cp3.json()["id"]
        deadline = time.monotonic() + 60
        detail = {}
        while time.monotonic() < deadline:
            detail = client.get(f"{PREFIX}/runs/{run_id}").json()
            if detail["status"]["state"] not in {"pending", "running"}:
                break
            time.sleep(0.15)
        assert detail["status"]["state"] == "succeeded", detail["status"]
        assert detail["planner_compatible"] is True
        assert "0 findings" in (detail.get("check_txt") or "")
        assert detail["stage0"]["session_id"] == sid3
        assert str(spaced) not in json.dumps(detail).replace("\\\\", "\\")

        # Security boundaries: 400 on bad repos (including POST /runs subject.engine.source & plan answers.engine_repo),
        # short revision, traversal docs/harness filenames, malformed TOML (no orphan dir!)
        before_dirs = set((spaced / "_stage0").iterdir())
        assert client.post(f"{PREFIX}/stage0/plan", json={"text": CASE1_MIN, "harness_toml": {"filename": "bad.toml", "content": "[sets.compact]\nbenchmarks = 123\n"}}, headers=ORIGIN).status_code == 400
        assert set((spaced / "_stage0").iterdir()) == before_dirs

        # Canonical repo_policy.py SCP remotes (bracketed IPv6 + dotless absolute POSIX path) survive Stage-0 verbatim
        for canon_scp in ("git@[2001:db8::20]:team/engine.git", "git@host:/var/git/llama.cpp"):
            pr = client.post(f"{PREFIX}/stage0/plan", json={"text": CASE1_MIN, "repo": canon_scp}, headers=ORIGIN)
            assert pr.status_code == 200, pr.text
            assert pr.json()["stage0_plan"]["system_facts"]["engine"]["repository"] == canon_scp
            assert str(spaced) not in pr.text

        for bad_repo in (
            "/srv/repo", "file:/data/repo", r"C:\repo", "C:mirrors/repo", "mirrors/repo",
            "https://[invalid/a", "  https://github.com/org/repo  ", "https://github.com/.git",
            "//org/repo", "https://github.com/org/%252e%252e/repo",
        ):
            assert client.post(f"{PREFIX}/stage0/plan", json={"text": CASE1_MIN, "repo": bad_repo}, headers=ORIGIN).status_code == 400
            assert client.post(f"{PREFIX}/runs", json={"text": CASE1_MIN, "repo": bad_repo}, headers=ORIGIN).status_code == 400
        assert client.post(f"{PREFIX}/runs", json={"input_json": ["not-a-dict"]}, headers=ORIGIN).status_code == 400
        assert client.post(f"{PREFIX}/stage0/plan", json={"text": CASE1_MIN, "answers": {"engine_repo": "/srv/repo"}}, headers=ORIGIN).status_code == 400
        # Raw answers validated BEFORE scrubbing (credentialed ssh:// & host path in quality_threshold -> 400, not 200)
        assert client.post(f"{PREFIX}/stage0/plan", json={"text": CASE1_MIN, "answers": {"engine_repo": "ssh://user:pass!@github.com/org/repo"}}, headers=ORIGIN).status_code == 400
        assert client.post(f"{PREFIX}/stage0/plan", json={"text": CASE1_MIN, "answers": {"quality_threshold": "check /etc/passwd"}}, headers=ORIGIN).status_code == 400
        assert client.post(f"{PREFIX}/runs", json={"input_json": {"subject": {"engine": {"source": "/srv/repo"}}}}, headers=ORIGIN).status_code == 400
        assert client.post(f"{PREFIX}/runs", json={"input_json": {"workspace_resources": {"code_dir": {"id": "code-x", "origin_url": "/srv/repo"}}}}, headers=ORIGIN).status_code == 400
        assert client.post(f"{PREFIX}/stage0/plan", json={"text": CASE1_MIN, "revision": "abc"}, headers=ORIGIN).status_code == 400
        assert client.post(f"{PREFIX}/stage0/plan", json={"text": CASE1_MIN, "revision": "--upload-pack=evil"}, headers=ORIGIN).status_code == 400
        assert client.post(f"{PREFIX}/stage0/plan", json={"text": CASE1_MIN, "docs": [{"id": "../../etc/passwd", "filename": "ok.md", "content": "hi"}]}, headers=ORIGIN).status_code == 400
        assert client.post(f"{PREFIX}/stage0/plan", json={"text": CASE1_MIN, "docs": [{"filename": "../../evil.md", "content": "hi"}]}, headers=ORIGIN).status_code == 400
        assert client.post(f"{PREFIX}/stage0/plan", json={"text": CASE1_MIN, "harness_toml": {"filename": "../../evil.toml", "content": "x=1"}}, headers=ORIGIN).status_code == 400
        assert client.post(f"{PREFIX}/stage0/plan", json={"text": CASE1_MIN, "docs": [{"filename": "spec.yaml", "content": "kind: model\n"}]}, headers=ORIGIN).status_code == 400
        hp = client.post(f"{PREFIX}/stage0/plan", json={"text": "Improve MiMo using /srv/secret/model.gguf"}, headers=ORIGIN)
        assert hp.status_code == 400 and "/srv/secret" not in hp.text


def test_concurrent_confirm_lock_alt_ontology_and_cancel_cleanup(tmp_path: Path):
    from jiuwenswarm.factory import stage0 as s0_mod

    # 1. Alternate ontology_dir loads cleanly without Python 3.12 dataclass AttributeError or split HarnessProbeError
    alt_onto = tmp_path / "alt_onto"
    shutil.copytree(ONTO_ROOT / "ontology", alt_onto / "ontology")
    shutil.copytree(ONTO_ROOT / "examples", alt_onto / "examples")
    shutil.copytree(ONTO_ROOT / "tools", alt_onto / "tools", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    alt_store = s0_mod.Stage0SessionStore(tmp_path / "alt_root", ontology_dir=alt_onto)
    assert alt_store.create_plan({"text": CASE1_MIN})["state"] == "AWAIT_CONFIRMATION"
    with pytest.raises(s0_mod.Stage0Error):
        alt_store.create_plan({"text": CASE1_MIN, "harness_toml": {"filename": "bad.toml", "content": "[sets.x]\nbenchmarks = 99\n"}})

    # 2. SSH nonce prevents literal token collision and secret-bearing git@ URLs still get redacted
    sc = s0_mod.scrub_public({"note": "__S0_SSH_deadbeef_0__", "repo": "git@github.com:org/repo.git"})
    assert sc["note"] == "__S0_SSH_deadbeef_0__" and sc["repo"] == "git@github.com:org/repo.git"
    sc_sec = s0_mod.scrub_public({"repo": "git@github.com:org/sk-SecretToken1234567890abcdef.git"})
    assert "SecretToken" not in sc_sec["repo"]

    # 3. Synchronized concurrent lock vs edit preserves exact lock & streaming invariant
    store = s0_mod.Stage0SessionStore(tmp_path / "race_root", ontology_dir=ONTO_ROOT)
    rec = store.create_plan({"text": CASE3_SMOKE, "slug": "race-smoke"})
    sid = rec["id"]
    barrier = threading.Barrier(2)

    def do_lock():
        barrier.wait(timeout=5)
        return store.confirm(sid, {"lock": True})

    def do_edit():
        barrier.wait(timeout=5)
        try:
            store.confirm(sid, {"answers": {"streaming": True}, "lock": False})
            return "edited_before_lock"
        except s0_mod.Stage0GateError:
            return "blocked_after_lock"

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_lock = pool.submit(do_lock)
        f_edit = pool.submit(do_edit)
        f_lock.result()
        outcome = f_edit.result()

    final = store.get(sid)
    assert final["locked"] is True
    assert final["stage0_plan"]["intent_choices"]["streaming"] is (outcome == "edited_before_lock")

    # 4. Tampering locked stage0_plan.json fails plan_sha256 digest check on handoff
    pfile = tmp_path / "race_root" / "_stage0" / sid / "locked" / "stage0_plan.json"
    tampered = json.loads(pfile.read_text(encoding="utf-8"))
    tampered["raw_text"] = "tampered"
    pfile.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(s0_mod.Stage0GateError, match="plan"):
        store.prepare_compile_handoff(sid, tmp_path / "tamper_run")

    # 5. asyncio.CancelledError during stage0_compile cleans self.active (no permanent HTTP 409 wedge)
    svc = FactoryIntentService(tmp_path / "cancel_root", ontology_dir=ONTO_ROOT)
    c_rec = svc.stage0_store.create_plan({"text": CASE3_SMOKE, "slug": "cancel-smoke"})
    svc.stage0_store.confirm(c_rec["id"], {"lock": True})
    started = threading.Event()
    release = threading.Event()
    done = threading.Event()
    orig_prep = svc.stage0_store.prepare_compile_handoff

    def slow_prep(session_id, run_dir):
        try:
            started.set()
            release.wait(timeout=5)
            return orig_prep(session_id, run_dir)
        finally:
            done.set()

    svc.stage0_store.prepare_compile_handoff = slow_prep  # type: ignore[method-assign]

    async def run_cancel():
        task = asyncio.create_task(svc.stage0_compile(c_rec["id"], {}))
        while not started.is_set():
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()

    asyncio.run(run_cancel())
    assert done.wait(timeout=5)
    assert svc.active == {}
    assert svc.stage0_store.get(c_rec["id"])["compiled_intent_id"] is None


def test_stage0_plan_rejects_userinfo_tokens_and_hides_missing_repo_policy_path(tmp_path: Path):
    import importlib.util

    bad_plan_repos = (
        "https://user@github.com/org/repo",
        "https://@github.com/org/repo",
        "https://ghp_SecretToken1234567890@github.com/org/repo",
        "ssh://ghp_SecretToken1234567890@github.com/org/repo",
        "git://user@git.example.org/org/repo",
        "git@host:ghp_SecretToken1234567890/repo",
        "ssh://<redacted>@github.com/org/repo",
        "https://github.com/org/%25252e%25252e/x",
        "git@host:org/%25252e%25252e/repo",
        "https://github.com/%2f%2forg/repo",
        "git@host:%2f%2fserver/share",
    )
    root = tmp_path / "plan_guard"
    root.mkdir()
    with _client(root) as client:
        for bad_repo in bad_plan_repos:
            r_repo = client.post(f"{PREFIX}/stage0/plan", json={"text": CASE1_MIN, "repo": bad_repo}, headers=ORIGIN)
            assert r_repo.status_code == 400, (bad_repo, r_repo.status_code, r_repo.text)
            assert "SecretToken" not in r_repo.text
            r_ans = client.post(
                f"{PREFIX}/stage0/plan",
                json={"text": CASE1_MIN, "answers": {"engine_repo": bad_repo}},
                headers=ORIGIN,
            )
            assert r_ans.status_code == 400, (bad_repo, r_ans.status_code, r_ans.text)
            assert "SecretToken" not in r_ans.text
        s0_dir = root / "_stage0"
        assert not s0_dir.exists() or list(s0_dir.iterdir()) == []

    # Missing sibling repo_policy.py raises RuntimeError without leaking raw host path
    iso_tools = tmp_path / "secret_host_onto" / "tools"
    iso_tools.mkdir(parents=True)
    iso_sec = iso_tools / "so_security.py"
    shutil.copy2(TOOLS_DIR / "so_security.py", iso_sec)
    spec = importlib.util.spec_from_file_location("_test_missing_policy_so_security", iso_sec)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    with pytest.raises(RuntimeError, match="Unable to load sibling compiler/scripts/repo_policy.py") as exc_info:
        mod._get_repo_policy()
    msg = str(exc_info.value)
    assert "secret_host_onto" not in msg and str(tmp_path) not in msg


@pytest.mark.parametrize("stage0_entry", [False, True])
def test_http_invalid_compile_options_leave_no_run(tmp_path, stage0_entry):
    with _client(tmp_path) as client:
        if stage0_entry:
            plan = client.post(f"{PREFIX}/stage0/plan", json={"text": CASE3_SMOKE}, headers=ORIGIN)
            assert plan.status_code == 200, plan.text
            sid = plan.json()["id"]
            lock = client.post(f"{PREFIX}/stage0/{sid}/confirm", json={"lock": True}, headers=ORIGIN)
            assert lock.status_code == 200, lock.text
            url, payload = f"{PREFIX}/stage0/{sid}/compile", {}
        else:
            url, payload = f"{PREFIX}/runs", {"text": CASE3_SMOKE}
        before = set(tmp_path.rglob("*"))
        for key, value in (
            ("stock_report_ref", {"ref": "/etc/passwd"}),
            ("packs", [{"recipe": "bpw25", "label": "FILE:///example/secret"}]),
            ("physical_target", r"Z:\example\target"),
            ("stock_report_ref", "{not-valid-json"),
            ("shared_stock_policy", "[1, 2, 3]"),
            ("parent_report_ref", '  {"ref": "use-an-object"}'),
            ("packs", ['  {"recipe": "use-an-object"}']),
            ("reference_pack", " [selection]"),
        ):
            resp = client.post(url, json={**payload, key: value}, headers=ORIGIN)
            assert resp.status_code == 400, (key, resp.text)
            assert set(tmp_path.rglob("*")) == before
            assert not list(tmp_path.glob("intent-*/status.json"))


@pytest.mark.parametrize("explicit", [None, "b" * 40])
def test_stage0_revision_defaults_to_parent_at_lock(tmp_path, explicit):
    parent = "a" * 40
    plan = so_stage0.build_stage0_plan(
        CASE3_SMOKE, onto_dir=ONTO_ROOT, compile_options={"parent_commit": parent},
        hints={"engine_revision": explicit} if explicit else {},
    )
    assert plan["system_facts"]["engine"]["revision"] == (explicit or parent)
    so_stage0.lock_and_materialize(plan, tmp_path, onto_dir=ONTO_ROOT)
    task = json.loads((tmp_path / "task.json").read_text(encoding="utf-8"))
    assert task["anchors"]["engine"]["revision"] == (explicit or parent)
    assert task["compile_options"]["parent_commit"] == parent


@pytest.mark.parametrize("stage0_entry", [False, True])
def test_http_compile_options_survive_lock_launch_and_restart(tmp_path, stage0_entry):
    text = CASE3_SMOKE.replace("MXFP4", "Uniform IQ2_XS")
    revision = "a" * 40
    options = {
        "delivery_mode": "built", "delivery_count": 1,
        "parent_commit": revision, "parent_run": "prior-run", "parent_tree": "b" * 40,
        "parent_engine_identity": "previous-engine", "parent_report_ref": {"ref": "previous-report"},
        "stock_report_ref": {"ref": "stock-report"}, "shared_stock_policy": {"mode": "reuse"},
        "packs": [{"recipe": "bpw25", "arm": "candidate", "label": "Treatment B"}],
        "reference_pack": {"pack_id": "uniform-iq2-xs", "arm": "reference", "label": "Reference A"},
        "physical_target": "spark-node",
    }
    async def stop_after_ground(prompt, system):
        raise RuntimeError("fixture stopped after grounding")

    with _client(tmp_path, invoke=stop_after_ground) as client:
        payload = {"text": text, "revision": revision, **options}
        if stage0_entry:
            payload.pop("physical_target")
            confirm_ref = payload.pop("parent_report_ref")
            plan = client.post(f"{PREFIX}/stage0/plan", json=payload, headers=ORIGIN)
            assert plan.status_code == 200, plan.text
            sid = plan.json()["id"]
            locked = client.post(f"{PREFIX}/stage0/{sid}/confirm", json={"lock": True, "parent_report_ref": confirm_ref}, headers=ORIGIN)
            assert locked.status_code == 200, locked.text
            assert locked.json()["task_input"]["compile_options"] == {k: v for k, v in options.items() if k != "physical_target"}
            url = f"{PREFIX}/stage0/{sid}/compile"
            payload = {"physical_target": options["physical_target"]}
        else:
            url = f"{PREFIX}/runs"
        before = set(tmp_path.iterdir())
        for key, value in (("delivery_count", True), ("delivery_count", 1.0), ("delivery_count", "1"),
                           ("delivery_count", 0), ("delivery_count", 4097), ("delivery_mode", "invalid"),
                           ("packs", [{"arm": "x"}]), ("stock_report_ref", [])):
            resp = client.post(url, json={**payload, key: value}, headers=ORIGIN)
            assert resp.status_code == 400 and set(tmp_path.iterdir()) == before
        response = client.post(url, json=payload, headers=ORIGIN)
        assert response.status_code == 202, response.text
        rid = response.json()["id"]
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            detail = client.get(f"{PREFIX}/runs/{rid}").json()
            if detail["status"]["state"] not in {"running", "pending"}:
                break
            time.sleep(0.1)
        assert detail["ground_yaml"], detail["status"]
        grounded = yaml.safe_load(detail["ground_yaml"])["grounding"]
        assert grounded["physical_target"] == options["physical_target"]
        assert grounded["delivery"]["mode"] == options["delivery_mode"]
        assert grounded["delivery"]["max_deliveries"] == 1
        for k in ("packs", "reference_pack"):
            actual = grounded[k][0] if k == "packs" else grounded[k]
            expected = options[k][0] if k == "packs" else options[k]
            assert {key: actual[key] for key in expected} == expected
        assert grounded["provenance"]["parent"] == {
            "commit": revision, "run_id": "prior-run", "tree": "b" * 40, "engine_identity": "previous-engine",
            "report_ref": options["parent_report_ref"],
        }
        assert grounded["measurement"] == {key: options[key] for key in ("stock_report_ref", "shared_stock_policy")}
    with _client(tmp_path) as restarted:
        det = restarted.get(f"{PREFIX}/runs/{rid}").json()
        listing = restarted.get(f"{PREFIX}/runs").json()["runs"]
        for status in (det["status"], next(r for r in listing if r["id"] == rid)):
            assert {k: status[k] for k in options} == options
        assert det["clarification"] is None


def test_compile_options_delivery_bounds_4096():
    assert intent_compiler.compile_options({"delivery_count": 64}, ontology_dir=ONTO_ROOT)["delivery_count"] == 64
    assert intent_compiler.compile_options({"delivery_count": 4096}, ontology_dir=ONTO_ROOT)["delivery_count"] == 4096
    opts_range = intent_compiler.compile_options(
        {"min_deliveries": 1, "max_deliveries": 64, "dimension_shape": "4x4x4"},
        ontology_dir=ONTO_ROOT,
    )
    assert opts_range["min_deliveries"] == 1
    assert opts_range["max_deliveries"] == 64
    assert intent_compiler.compile_options(
        {"min_deliveries": 1, "max_deliveries": 4096},
        ontology_dir=ONTO_ROOT,
    )["max_deliveries"] == 4096
    for bad in (
        {"delivery_count": 0},
        {"delivery_count": 4097},
        {"min_deliveries": 0, "max_deliveries": 64},
        {"min_deliveries": 1, "max_deliveries": 4097},
        {"min_deliveries": 65, "max_deliveries": 64},
    ):
        with pytest.raises(ValueError):
            intent_compiler.compile_options(bad, ontology_dir=ONTO_ROOT)


def test_http_detail_reads_clarification_artifact(tmp_path):
    rid = intent_compiler.new_intent_id()
    run = intent_compiler.IntentRun(tmp_path / rid)
    run.update(state="clarification_required", planner_compatible=False)
    clarification = {"kind": "ambiguous_target", "ambiguous_fields": ["target"]}
    intent_compiler._write(run.directory / "clarification.json", clarification)
    with _client(tmp_path) as client:
        assert client.get(f"{PREFIX}/runs/{rid}").json()["clarification"] == clarification

def test_http_detail_rechecks_raw_contract_digest(tmp_path):
    rid = intent_compiler.new_intent_id()
    run = intent_compiler.IntentRun(tmp_path / rid)
    run.update(state="succeeded", planner_compatible=True, contract_sha256="0" * 64)
    src = ONTO_ROOT / "compiler" / "examples" / "muse-nvfp4-preload" / "contract.yaml"
    shutil.copyfile(src, run.directory / "contract.yaml")
    with _client(tmp_path) as client:
        detail = client.get(f"{PREFIX}/runs/{rid}").json()
        assert detail["planner_compatible"] is False and detail["planner_problems"] == []
        assert [p["code"] for p in detail["grounding_problems"]] == ["digest_mismatch"]
        assert client.get(f"{PREFIX}/runs/{rid}/contract.yaml").status_code == 404

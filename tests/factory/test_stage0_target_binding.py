"""Focused behavioral tests for Stage-0 & CLI target-binding resolution (`so_binding.py`)."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
ONTO_ROOT = REPO_ROOT / "system-ontology"
TOOLS_DIR = ONTO_ROOT / "tools"
COMPILER_CLI = ONTO_ROOT / "compiler" / "intent_compile.py"

if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import so_binding  # type: ignore[import-not-found]
import so_check  # type: ignore[import-not-found]
import so_packs  # type: ignore[import-not-found]
import so_security  # type: ignore[import-not-found]
import so_stage0  # type: ignore[import-not-found]

from jiuwenswarm.factory import stage0 as factory_stage0
from jiuwenswarm.gateway.channel_manager.web.factory_intent_http import (
    FactoryIntentService,
    attach_intent_routes,
)

ORIGIN = {"Origin": "http://testserver"}
PREFIX = "/api/factory/intent"
MUSE_TID = "spec/muse-spark-open-on-dgx-spark/target"
MIMO_TID = "spec/mimo-mxfp4-on-dgx-spark/target"
MIMO_IQ2_TID = "spec/mimo-uniform-iq2-xs-on-dgx-spark/target"
QWEN_TID = "spec/qwen-flash-on-pc/target"
CLARIFICATION_KEYS = {
    "disposition", "kind", "ambiguous_fields", "requested_models", "requested_packs",
    "target_id", "target_model", "target_model_title", "possible_bindings", "detail",
}
IQ2_PROMPT = (
    "For MiMo-V2.6-Flash-MOPD Uniform IQ2_XS on DGX Spark, start from stock llama.cpp 9048bad8 "
    "with the same weights and optimize inference throughput."
)
UNCAT_PACK_PROMPT = (
    "For MiMo-V2.6-Flash-MOPD UD-IQ2_XXS on DGX Spark, start from stock llama.cpp 9048bad8 "
    "with the same weights and optimize inference throughput."
)


@pytest.fixture(scope="module")
def stage0_catalog():
    return so_stage0.build_catalog_index(ONTO_ROOT)


@pytest.fixture(scope="module")
def binding_catalog():
    return so_binding.build_binding_catalog(so_check.Workspace(ONTO_ROOT))


def _client(tmp_path: Path) -> TestClient:
    app = FastAPI()
    attach_intent_routes(app, FactoryIntentService(tmp_path, ontology_dir=ONTO_ROOT))
    return TestClient(app)


def _run_compiler(args: list[str], cwd: Path, *, env_overrides: dict[str, str | None] | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")
    if env_overrides:
        for k, v in env_overrides.items():
            if v is None:
                env.pop(k, None)
            else:
                env[k] = v
    return subprocess.run(
        [sys.executable, "-B", str(COMPILER_CLI), *args],
        cwd=str(cwd), capture_output=True, text=True, encoding="utf-8", env=env, timeout=90,
    )


def _build_multi_hw_ontology(dest: Path) -> Path:
    for sub in ("ontology", "examples", "validation"):
        shutil.copytree(ONTO_ROOT / sub, dest / sub)
    (dest / "tools").mkdir()
    shutil.copy2(TOOLS_DIR / "so_check.py", dest / "tools" / "so_check.py")
    dup_src = (dest / "examples" / "specs" / "mimo-mxfp4-on-dgx-spark.target.yaml").read_text(encoding="utf-8")
    dup_dst = dest / "examples" / "specs" / "mimo-mxfp4-on-pc.target.yaml"
    dup_dst.write_text(
        dup_src.replace("spec/mimo-mxfp4-on-dgx-spark/target", "spec/mimo-mxfp4-on-pc/target")
        .replace("hw/dgx-spark", "hw/pc-12g-64g"),
        encoding="utf-8",
    )
    return dest


def test_run1_uniform_iq2_xs_resolves_and_uncataloged_packs_fail_closed(tmp_path: Path, binding_catalog):
    # 1. Grounded Uniform IQ2_XS resolves cleanly across so_binding, Stage-0, HTTP, and CLI.
    r_iq2 = so_binding.resolve_target_binding(IQ2_PROMPT, {}, {}, binding_catalog, default_target_id=MUSE_TID)
    assert r_iq2.status == "resolved" and r_iq2.target is not None and r_iq2.target["id"] == MIMO_IQ2_TID
    assert r_iq2.to_clarification() is None

    p_iq2 = so_stage0.build_stage0_plan(IQ2_PROMPT, onto_dir=ONTO_ROOT, hints={})
    assert p_iq2["system_facts"]["target"] == MIMO_IQ2_TID
    assert p_iq2["system_facts"]["model"] == "model/mimo-v2.6-flash-mopd-uniform-iq2-xs"
    assert p_iq2["system_facts"]["model_weight_bytes"] == 94_036_254_336
    assert p_iq2["system_facts"]["misfits"] == []
    assert p_iq2["blocked_reason"] not in ("model_pack_mismatch", "unknown_model", "ambiguous_target")

    out_iq2 = tmp_path / "cli_iq2_ok"
    proc_ok = _run_compiler(["ground", "--text", IQ2_PROMPT, "--out-dir", str(out_iq2)], tmp_path)
    assert proc_ok.returncode == 0, proc_ok.stdout + proc_ok.stderr
    assert json.loads((out_iq2 / "meta.json").read_text(encoding="utf-8"))["target"] == MIMO_IQ2_TID

    # Pinning Uniform IQ2_XS prompt to Muse or MiMo MXFP4 still fails closed and recommends MIMO_IQ2_TID.
    for wrong_tid in (MUSE_TID, MIMO_TID):
        p_wrong = so_stage0.build_stage0_plan(IQ2_PROMPT, onto_dir=ONTO_ROOT, hints={"target": wrong_tid})
        assert p_wrong["blocked_reason"] == "model_pack_mismatch"
        assert p_wrong["system_facts"]["target"] is None
        assert p_wrong["questions"][0]["recommended_option_id"] == MIMO_IQ2_TID
        out_w = tmp_path / f"cli_wrong_{wrong_tid.split('/')[1]}"
        proc_w = _run_compiler(["ground", "--text", IQ2_PROMPT, "--target", wrong_tid, "--out-dir", str(out_w)], tmp_path)
        assert proc_w.returncode == 2
        assert not (out_w / "meta.json").exists() and not (out_w / "ground.yaml").exists()

    # 2. Bare MiMo without pack is ambiguous and lists both MiMo Spark targets.
    r_bare = so_binding.resolve_target_binding("MiMo-V2.6-Flash on DGX Spark", {}, {}, binding_catalog, default_target_id=MUSE_TID)
    assert r_bare.status == "ambiguous" and r_bare.target is None
    assert {b["target_id"] for b in r_bare.possible_bindings} == {MIMO_TID, MIMO_IQ2_TID}
    assert all(b["exact_match"] for b in r_bare.possible_bindings)
    clar_bare = r_bare.to_clarification()
    assert clar_bare is not None and clar_bare["kind"] == "ambiguous_target"

    # 3. Uncataloged pack (UD-IQ2_XXS on MiMo) stays fail-closed across Stage-0, HTTP, and CLI.
    p_pin = so_stage0.build_stage0_plan(UNCAT_PACK_PROMPT, onto_dir=ONTO_ROOT, hints={"target": MUSE_TID})
    assert p_pin["state"] == "AWAIT_CONFIRMATION" and p_pin["blocked_reason"] == "model_pack_mismatch"
    assert p_pin["system_facts"]["target"] is None
    q_pin = p_pin["questions"][0]
    assert q_pin["id"] == "select_target" and q_pin["kind"] == "model_pack_mismatch" and q_pin["blocking"] is True
    assert q_pin["mismatched_target_id"] == MUSE_TID and q_pin["options"] == [] and q_pin["possible_bindings"]
    assert {"target", "subject.model", "subject.model.pack"} <= set(q_pin["ambiguous_fields"])
    assert any(oq["id"] == "OQ-external-model-hub-policy" for oq in p_pin["open_policy_questions"])
    with pytest.raises(so_stage0.Stage0ValidationError) as e_pin:
        so_stage0.lock_and_materialize(p_pin, tmp_path / "lock_pin", onto_dir=ONTO_ROOT)
    assert e_pin.value.code == "confirmation_gate_blocked"

    p_auto = so_stage0.build_stage0_plan(UNCAT_PACK_PROMPT, onto_dir=ONTO_ROOT, hints={})
    assert p_auto["state"] == "AWAIT_CONFIRMATION" and p_auto["blocked_reason"] == "model_pack_mismatch"
    assert p_auto["system_facts"]["target"] is None
    q_auto = p_auto["questions"][0]
    assert q_auto["kind"] == "model_pack_mismatch" and q_auto["mismatch_kind"] == "pack_mismatch"
    assert "UD-IQ2_XXS" in (q_auto["requested_pack"] or "")
    assert any(oq["id"] == "OQ-external-model-hub-policy" for oq in p_auto["open_policy_questions"])

    with _client(tmp_path / "http_mm") as client:
        r_plan = client.post(f"{PREFIX}/stage0/plan", json={"text": UNCAT_PACK_PROMPT, "target": MUSE_TID}, headers=ORIGIN)
        assert r_plan.status_code == 200
        sid = r_plan.json()["id"]
        assert r_plan.json()["stage0_plan"]["blocked_reason"] == "model_pack_mismatch"
        assert client.post(f"{PREFIX}/stage0/{sid}/confirm", json={"lock": True}, headers=ORIGIN).status_code == 409
        for forced in (MIMO_TID, MIMO_IQ2_TID):
            assert client.post(
                f"{PREFIX}/stage0/{sid}/confirm",
                json={"answers": {"select_target": forced}, "lock": True},
                headers=ORIGIN,
            ).status_code == 409

    for idx, extra in enumerate(([], ["--target", MUSE_TID], ["--target", MIMO_TID], ["--target", MIMO_IQ2_TID])):
        out_dir = tmp_path / f"cli_mm_{idx}"
        proc = _run_compiler(["ground", "--text", UNCAT_PACK_PROMPT, "--out-dir", str(out_dir), *extra], tmp_path)
        assert proc.returncode == 2, (extra, proc.returncode, proc.stdout, proc.stderr)
        assert not (out_dir / "meta.json").exists() and not (out_dir / "ground.yaml").exists()
        payload = json.loads(proc.stderr)
        assert CLARIFICATION_KEYS <= set(payload) and payload["disposition"] == "clarification"
        assert payload["ambiguous_fields"] and payload["possible_bindings"]


@pytest.mark.parametrize(
    ("prompt", "want_blocked", "want_cli_kind"),
    [
        ("Improve MiMo-V2-Pro MXFP4 inference on one DGX Spark", "model_pack_mismatch", "model_mismatch"),
        ("Improve MiMo Q4-K-M inference on DGX Spark", "model_pack_mismatch", "pack_mismatch"),
        ("Improve MiMo Q8-0 inference on DGX Spark", "model_pack_mismatch", "pack_mismatch"),
        ("Improve MiMo IQ3 inference on DGX Spark", "model_pack_mismatch", "pack_mismatch"),
        ("Optimize Qwen 3 32B inference on PC", "model_pack_mismatch", "model_mismatch"),
        ("Optimize MiMo 2 Pro inference on DGX Spark", "model_pack_mismatch", "model_mismatch"),
        ("Optimize MiMo Max inference on DGX Spark", "model_pack_mismatch", "model_mismatch"),
        ("Optimize MiMo Mini inference on DGX Spark", "model_pack_mismatch", "model_mismatch"),
        ("Optimize MiMo V2.6 Flash Mini inference on DGX Spark", "model_pack_mismatch", "model_mismatch"),
        ("improve mimo v2.6 pro on dgx spark", "model_pack_mismatch", "model_mismatch"),
        ("Improve MiMo V2.6 pro on DGX Spark", "model_pack_mismatch", "model_mismatch"),
        ("Improve mimo v2.6 pro on DGX Spark", "model_pack_mismatch", "model_mismatch"),
        ("Improve MiMo-V2.6 pro on DGX Spark", "model_pack_mismatch", "model_mismatch"),
        ("Improve mimo-v2.6 pro on DGX Spark", "model_pack_mismatch", "model_mismatch"),
        ("Improve mimo pro on DGX Spark", "model_pack_mismatch", "model_mismatch"),
        ("Optimize qwen3.8 coder on PC", "model_pack_mismatch", "model_mismatch"),
        ("Optimize qwen3.8 vl on PC", "model_pack_mismatch", "model_mismatch"),
        ("Optimize qwen coder on PC", "model_pack_mismatch", "model_mismatch"),
        ("improve mimo v2.6 max on dgx spark", "model_pack_mismatch", "model_mismatch"),
        ("Optimize MiMo-V2.6-Flash UD-IQ2_XXS flash attention on DGX Spark", "model_pack_mismatch", "pack_mismatch"),
        ("Optimize MiMo-V2.6-Flash UD-IQ2_XXS KV cache residency on DGX Spark", "model_pack_mismatch", "pack_mismatch"),
        ("Optimize MiMo-V2.6-Flash UD-IQ2_XS on DGX Spark", "model_pack_mismatch", "pack_mismatch"),
        ("Optimize Muse-Spark-Open MXFP4 flash attention on DGX Spark", "model_pack_mismatch", "pack_mismatch"),
        ("Optimize MiMo-V2.6-Flash NVFP4 attention on DGX Spark", "model_pack_mismatch", "pack_mismatch"),
        ("Improve KV cache of UD-IQ2_XXS on MiMo-V2.6-Flash", "model_pack_mismatch", "pack_mismatch"),
        ("Optimize MiMo-V2.6-Thinking inference on DGX Spark", "model_pack_mismatch", "model_mismatch"),
        ("Optimize Qwen2.5-72B-Instruct inference on PC", "model_pack_mismatch", "model_mismatch"),
        ("Optimize DeepSeek-V3 inference on DGX Spark", "unknown_model", "unknown_model"),
        ("Optimize DeepSeek-R1 inference on DGX Spark", "unknown_model", "unknown_model"),
        ("Optimize Kimi-K2 inference on DGX Spark", "unknown_model", "unknown_model"),
        ("Optimize GLM-4.5 inference on DGX Spark", "unknown_model", "unknown_model"),
        ("Optimize Mixtral-8x7B inference on DGX Spark", "unknown_model", "unknown_model"),
        ("Optimize Llama-3.1 70B inference on DGX Spark", "unknown_model", "unknown_model"),
        ("Optimize NVIDIA-Minitron-8B on DGX Spark", "unknown_model", "unknown_model"),
        ("Optimize Meta-Chameleon-34B on DGX Spark", "unknown_model", "unknown_model"),
        ("Optimize OpenAI-OSS-120B on DGX Spark", "unknown_model", "unknown_model"),
        ("Optimize Open-R1-32B on DGX Spark", "unknown_model", "unknown_model"),
        ("Optimize Open-Orca-13B on DGX Spark", "unknown_model", "unknown_model"),
    ],
)
def test_uncataloged_models_variants_and_packs_fail_closed(
    stage0_catalog, binding_catalog, prompt: str, want_blocked: str, want_cli_kind: str
):
    plan = so_stage0.build_stage0_plan(prompt, onto_dir=ONTO_ROOT, hints={}, catalog=stage0_catalog)
    assert plan["state"] == "AWAIT_CONFIRMATION"
    assert plan["blocked_reason"] == want_blocked
    assert plan["system_facts"]["target"] is None
    assert any(oq["id"] == "OQ-external-model-hub-policy" for oq in plan["open_policy_questions"])

    res = so_binding.resolve_target_binding(prompt, {}, {}, binding_catalog, default_target_id=MUSE_TID)
    assert res.target is None
    clar = res.to_clarification()
    assert clar is not None and CLARIFICATION_KEYS <= set(clar)
    assert clar["disposition"] == "clarification"
    assert clar["kind"] == want_cli_kind
    assert not any(b["exact_match"] for b in clar["possible_bindings"])


@pytest.mark.parametrize(
    "prompt",
    [
        "Optimize NVIDIA-Minitron-8B on DGX Spark",
        "Optimize Meta-Chameleon-34B on DGX Spark",
        "Optimize OpenAI-OSS-120B on DGX Spark",
        "Optimize Open-R1-32B on DGX Spark",
        "Optimize Open-Orca-13B on DGX Spark",
    ],
)
def test_vendor_prefixed_unknown_models_block_when_pinned_to_muse(stage0_catalog, binding_catalog, prompt: str):
    res = so_binding.resolve_target_binding(prompt, {"target": MUSE_TID}, {}, binding_catalog)
    assert res.status == "mismatch" and res.target is None
    clar = res.to_clarification()
    assert clar is not None and clar["kind"] == "model_mismatch"
    assert not any(b["exact_match"] for b in clar["possible_bindings"])

    plan = so_stage0.build_stage0_plan(prompt, onto_dir=ONTO_ROOT, hints={"target": MUSE_TID}, catalog=stage0_catalog)
    assert plan["blocked_reason"] == "model_pack_mismatch"
    assert plan["system_facts"]["target"] is None


@pytest.mark.parametrize(
    ("prompt", "want_target"),
    [
        ("Improve MiMo-V2.6-Flash MXFP4 with fp8 kv cache on DGX Spark", MIMO_TID),
        ("Improve MiMo-V2.6-Flash MXFP4 with bf16 norms and fp16 attention on DGX Spark", MIMO_TID),
        ("Improve MiMo-V2.6-Flash MXFP4 with q8_0 kv cache and int8 kv on DGX Spark", MIMO_TID),
        ("Improve MiMo-V2.6-Flash MXFP4 with q8_0/f16 kv cache on DGX Spark", MIMO_TID),
        ("Improve MiMo-V2.6-Flash MXFP4 with q8_0/q4_k_m kv cache on DGX Spark", MIMO_TID),
        ("Use kv cache in q8_0/q4_0 on MiMo-V2.6-Flash MXFP4", MIMO_TID),
        ("Quantize MiMo-V2.6-Flash MXFP4 to IQ2_XS on DGX Spark", MIMO_TID),
        ("Quantize MiMo-V2.6-Flash MXFP4 to Uniform IQ2_XS on DGX Spark", MIMO_TID),
        ("Quantize MiMo-V2.6-Flash MXFP4 to a Q4_K_M on DGX Spark", MIMO_TID),
        ("Quantize MiMo-V2.6-Flash MXFP4 to 4-bit Q4_K_M on DGX Spark", MIMO_TID),
        ("Convert MiMo MXFP4 to Q4_K_M on DGX Spark", MIMO_TID),
        ("在DGX Spark上将MiMo-V2.6-Flash MXFP4重新量化为Q4_K_M", MIMO_TID),
        ("Improve MiMo-V2.6-Flash MXFP4 with headroom-aware eviction on DGX Spark", MIMO_TID),
        ("Improve MiMo-V2.6-Flash Uniform IQ2_XS on DGX Spark", MIMO_IQ2_TID),
        ("Optimize MiMo-V2.6-Flash Uniform IQ2_XS flash attention on DGX Spark", MIMO_IQ2_TID),
        ("Optimize MiMo-V2.6-Flash Uniform IQ2_XS KV cache residency on DGX Spark", MIMO_IQ2_TID),
        ("Improve KV cache of Uniform IQ2_XS on MiMo-V2.6-Flash", MIMO_IQ2_TID),
        ("Improve MiMo reasoning latency with MXFP4 on DGX Spark", MIMO_TID),
        ("Benchmark MiMo thinking mode with MXFP4 on DGX Spark", MIMO_TID),
        ("Optimize Muse reasoning throughput on DGX Spark", MUSE_TID),
        ("Optimize Muse flash attention on DGX Spark", MUSE_TID),
        ("Optimize Muse 816B flash attention on DGX Spark", MUSE_TID),
        ("optimize muse 816b flash attention on dgx spark", MUSE_TID),
        ("Optimize Muse 816B Flash Attention on DGX Spark", MUSE_TID),
        ("Optimize MiMo-V2.6-Flash attention with MXFP4 on DGX Spark", MIMO_TID),
        ("Improve MiMo max throughput with MXFP4 on DGX Spark", MIMO_TID),
        ("Improve MiMo V2.6 max throughput with MXFP4 on DGX Spark", MIMO_TID),
        ("improve mimo v2.6 max throughput with mxfp4 on dgx spark", MIMO_TID),
        ("Improve mimo v2.6 max throughput with MXFP4 on DGX Spark", MIMO_TID),
        ("Improve MiMo V2.6 Flash max batch size with MXFP4 on DGX Spark", MIMO_TID),
        ("improve mimo v2.6 flash max batch size with mxfp4 on dgx spark", MIMO_TID),
        ("Improve MiMo-V2.6-Flash max batch size with MXFP4 on DGX Spark", MIMO_TID),
        ("Optimize MiMo-V2.6-Flash max throughput with MXFP4 on DGX Spark", MIMO_TID),
        ("mimo max throughput mxfp4", MIMO_TID),
        ("Optimize Qwen 3.8 max throughput on PC", QWEN_TID),
        ("optimize qwen 3.8 max throughput on pc", QWEN_TID),
        ("Improve MiMo ultra-low latency with MXFP4 on DGX Spark", MIMO_TID),
        ("Improve MiMo 4-bit MXFP4 on DGX Spark", MIMO_TID),
        ("Run MiMo 2-GPU with MXFP4 on DGX Spark", MIMO_TID),
        ("Run MiMo 4 hours with MXFP4 on DGX Spark", MIMO_TID),
        ("Run MiMo 1.5 hours with MXFP4 on DGX Spark", MIMO_TID),
        ("Run MiMo 10 epochs with MXFP4 on DGX Spark", MIMO_TID),
        ("Optimize MiMo 16-token prompt with MXFP4 on DGX Spark", MIMO_TID),
        ("Make MiMo 2.0 times faster with MXFP4 on DGX Spark", MIMO_TID),
        ("Speed up Muse 0.5 seconds TTFT on DGX Spark", MUSE_TID),
        ("Improve MiMo-V2.6-Flash MXFP4 using hugetlb-2m pages on DGX Spark", MIMO_TID),
        ("Improve MiMo-V2.6-Flash MXFP4 with align-64b buffers on DGX Spark", MIMO_TID),
        ("Improve MiMo-V2.6-Flash MXFP4 with bench-7b.toml on DGX Spark", MIMO_TID),
        ("Improve MiMo-V2.6-Flash MXFP4 inference on one DGX Spark with mimo-mxfp4-compact.toml", MIMO_TID),
        ("Optimize Muse-Spark-Open NVFP4 on DGX Spark", MUSE_TID),
        ("Optimize Qwen3.8-Flash on PC", QWEN_TID),
    ],
)
def test_valid_prompts_never_false_positive_block(stage0_catalog, binding_catalog, prompt: str, want_target: str):
    res = so_binding.resolve_target_binding(prompt, {}, {}, binding_catalog, default_target_id=MUSE_TID)
    assert res.status == "resolved"
    assert res.target is not None and res.target["id"] == want_target
    assert res.to_clarification() is None

    plan = so_stage0.build_stage0_plan(prompt, onto_dir=ONTO_ROOT, hints={}, catalog=stage0_catalog)
    assert plan["system_facts"]["target"] == want_target
    assert plan["system_facts"]["binding_mismatch"] is None
    assert plan["blocked_reason"] != "model_pack_mismatch"
    assert plan["blocked_reason"] != "unknown_model"


def test_redos_linear_time_and_target_resolution_invariant(binding_catalog):
    # ReDoS & high-match DoS timing regression: pathological inputs must finish in linear/log-linear time (< 0.5s).
    for payload, want_status in (
        ("." * 50_000, "unknown"),
        ("-" * 50_000, "unknown"),
        ("a-" * 50_000, "unknown"),
        ("mimo " * 50_000, "ambiguous"),
        ("a-7b " * 50_000, "unknown"),
        ("mimo" + " 1.0" * 50_000, "mismatch"),
        ("gpt 1 " * 40_000, "unknown"),
        ("fp8 kv" + " " * 50_000 + "x", "unknown"),
    ):
        t0 = time.perf_counter()
        res = so_binding.resolve_target_binding(payload, {}, {}, binding_catalog)
        elapsed = time.perf_counter() - t0
        assert elapsed < 0.5, f"DoS regression: {elapsed:.3f}s on {payload[:12]!r}"
        assert res.status == want_status
        assert (res.target is None) == (res.to_clarification() is not None)

    # Strict TargetResolution invariants: valid status, target <=> resolved/default_ok, mismatch <=> status=='mismatch'.
    unresolved = so_binding.resolve_target_binding("Optimize inference throughput", {}, {}, binding_catalog, default_target_id=None)
    assert unresolved.status == "unknown"
    assert unresolved.target is None
    clar = unresolved.to_clarification()
    assert clar is not None and clar["kind"] == "unknown_model"

    with pytest.raises(ValueError, match="TargetResolution invariant violated"):
        so_binding.TargetResolution(status="default_ok", target=None)
    with pytest.raises(ValueError, match="TargetResolution invariant violated"):
        so_binding.TargetResolution(status="invalid_status")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="TargetResolution invariant violated"):
        so_binding.TargetResolution(status="mismatch", mismatch=None)
    with pytest.raises(ValueError, match="TargetResolution invariant violated"):
        so_binding.TargetResolution(status="unknown", mismatch={"kind": "model_mismatch"})


def test_multiturn_merged_session_recovery_overrides_stale_select_target(tmp_path: Path):
    with _client(tmp_path / "http_recover") as client:
        # Turn 1: unspecified model -> user picks Muse via select_target (persisted in session answers).
        r1 = client.post(f"{PREFIX}/stage0/plan", json={"text": "Optimize inference on DGX Spark"}, headers=ORIGIN)
        assert r1.status_code == 200
        sid = r1.json()["id"]
        r2 = client.post(f"{PREFIX}/stage0/{sid}/confirm", json={"answers": {"select_target": MUSE_TID}}, headers=ORIGIN)
        assert r2.status_code == 200
        assert r2.json()["stage0_plan"]["system_facts"]["target"] == MUSE_TID

        # Turn 2: revise prompt to MiMo MXFP4 smoke -> stale select_target=muse triggers mismatch recommending MiMo.
        mimo_smoke = (
            "Build a reproducible linux/arm64 llama.cpp engine candidate from the pinned source for "
            "MiMo-V2.6-Flash MXFP4 on DGX Spark. Ship the identified engine and receipts. "
            "Use one bounded build with existing defaults and one version probe on the delivered image. "
            "No source edits, 1 GiB cgroup peak memory probe."
        )
        r3 = client.post(f"{PREFIX}/stage0/{sid}/confirm", json={"text": mimo_smoke}, headers=ORIGIN)
        assert r3.status_code == 200
        p3 = r3.json()["stage0_plan"]
        assert p3["blocked_reason"] == "model_pack_mismatch"
        assert p3["questions"][0]["id"] == "select_target"
        assert p3["questions"][0]["kind"] == "model_pack_mismatch"
        assert p3["questions"][0]["recommended_option_id"] == MIMO_TID

        # Turn 3: select_target=mimo overwrites stale persisted select_target=muse in place.
        r4 = client.post(
            f"{PREFIX}/stage0/{sid}/confirm",
            json={"answers": {"select_target": MIMO_TID}},
            headers=ORIGIN,
        )
        assert r4.status_code == 200, r4.text
        assert r4.json()["stage0_plan"]["system_facts"]["target"] == MIMO_TID
        assert r4.json()["stage0_plan"]["system_facts"]["binding_mismatch"] is None

        # Turn 4+: re-revising to Qwen and re-selecting select_target=qwen works cleanly without shadowing,
        # then revising back to MiMo smoke and locking succeeds.
        r5 = client.post(f"{PREFIX}/stage0/{sid}/confirm", json={"text": "Optimize Qwen3.8-Flash on PC"}, headers=ORIGIN)
        assert r5.status_code == 200
        p5 = r5.json()["stage0_plan"]
        assert p5["blocked_reason"] == "model_pack_mismatch"
        assert p5["questions"][0]["id"] == "select_target"
        assert p5["questions"][0]["recommended_option_id"] == QWEN_TID

        r6 = client.post(
            f"{PREFIX}/stage0/{sid}/confirm",
            json={"answers": {"select_target": QWEN_TID}},
            headers=ORIGIN,
        )
        assert r6.status_code == 200, r6.text
        assert r6.json()["stage0_plan"]["system_facts"]["target"] == QWEN_TID
        assert r6.json()["stage0_plan"]["system_facts"]["binding_mismatch"] is None

        r7 = client.post(
            f"{PREFIX}/stage0/{sid}/confirm",
            json={"text": mimo_smoke, "answers": {"select_target": MIMO_TID}, "lock": True},
            headers=ORIGIN,
        )
        assert r7.status_code == 200, r7.text
        rec7 = r7.json()
        assert rec7["locked"] is True
        assert rec7["stage0_plan"]["system_facts"]["target"] == MIMO_TID
        assert rec7["stage0_plan"]["system_facts"]["binding_mismatch"] is None


def test_empty_mentions_unknown_model_and_multi_hw_mismatch_options(binding_catalog, tmp_path: Path):
    # Unknown model + catalog pack MXFP4: auto -> unknown, pinned -> mismatch; never exact_match=True on MiMo.
    r_auto = so_binding.resolve_target_binding("Optimize DeepSeek-V3 MXFP4", {}, {}, binding_catalog)
    assert r_auto.status == "unknown"
    clar_auto = r_auto.to_clarification()
    assert clar_auto is not None and clar_auto["kind"] == "unknown_model"
    assert not any(b["exact_match"] for b in clar_auto["possible_bindings"])

    for pin in (MUSE_TID, MIMO_TID):
        r_pin = so_binding.resolve_target_binding("Optimize DeepSeek-V3 MXFP4", {"target": pin}, {}, binding_catalog)
        assert r_pin.status == "mismatch" and r_pin.mismatch is not None
        assert not any(b["exact_match"] for b in r_pin.mismatch["possible_bindings"])

    # Pack-only prompt (empty model mentions) pinned to Muse: never marks MiMo exact_match=True from MXFP4 alone.
    r_pack_only = so_binding.resolve_target_binding("Optimize MXFP4 throughput", {"target": MUSE_TID}, {}, binding_catalog)
    assert r_pack_only.status == "mismatch" and r_pack_only.mismatch is not None
    assert not any(b["exact_match"] for b in r_pack_only.mismatch["possible_bindings"])

    # Bare-word, lowercase-variant, trailing-token, and non-ASCII hints["model"] fail closed with mismatch.
    for raw_hint_text, hint_dict, want_tok in (
        ("Optimize inference on DGX Spark", {"model": "Falcon", "target": MUSE_TID}, "Falcon"),
        ("Optimize inference on DGX Spark", {"model": "豆包", "target": MUSE_TID}, "豆包"),
        ("Optimize on DGX Spark", {"model": "mimo v2.6 pro"}, "mimo v2.6 pro"),
        ("Optimize inference on PC", {"model": "Qwen 3"}, "Qwen 3"),
        ("Optimize inference on DGX Spark", {"model": "Muse Spark V2"}, "Muse Spark V2"),
        ("Optimize inference on DGX Spark", {"model": "MiMo 豆包", "target": MIMO_TID}, "MiMo 豆包"),
    ):
        r_hint_mm = so_binding.resolve_target_binding(raw_hint_text, hint_dict, {}, binding_catalog)
        assert r_hint_mm.status == "mismatch" and r_hint_mm.target is None and r_hint_mm.mismatch is not None
        assert r_hint_mm.mismatch["kind"] == "model_mismatch"
        assert want_tok in r_hint_mm.mismatch["requested_models"]
        assert not any(b["exact_match"] for b in r_hint_mm.mismatch["possible_bindings"])
        p_hint_mm = so_stage0.build_stage0_plan(raw_hint_text, onto_dir=ONTO_ROOT, hints=hint_dict)
        assert p_hint_mm["blocked_reason"] == "model_pack_mismatch" and p_hint_mm["system_facts"]["target"] is None
        assert p_hint_mm["questions"][0]["id"] == "select_target" and p_hint_mm["questions"][0]["options"] == []

    # Valid catalog hints["model"] (including org-prefixed and spaced vendor titles) resolve cleanly without false positives.
    for hint_model, want_tid in (
        ("MiMo-V2.6-Flash MXFP4", MIMO_TID),
        ("MiMo-V2.6-Flash Uniform IQ2_XS", MIMO_IQ2_TID),
        ("ggml-org/MiMo-V2.6-Flash-MOPD-GGUF MXFP4", MIMO_TID),
        ("Muse-Spark-Open", MUSE_TID),
        ("Qwen3.8-Flash", QWEN_TID),
        ("Meta Muse Spark Open", MUSE_TID),
    ):
        r_valid = so_binding.resolve_target_binding("Optimize inference", {"model": hint_model}, {}, binding_catalog)
        assert r_valid.status == "resolved" and r_valid.target is not None and r_valid.target["id"] == want_tid
        assert r_valid.to_clarification() is None

    r_mimo_bare = so_binding.resolve_target_binding("Optimize inference", {"model": "MiMo-V2.6-Flash"}, {}, binding_catalog)
    assert r_mimo_bare.status == "ambiguous"
    assert {b["target_id"] for b in r_mimo_bare.possible_bindings} == {MIMO_TID, MIMO_IQ2_TID}

    # Valid spaced catalog model hint pinned to wrong target still recommends the matching target.
    r_switch = so_binding.resolve_target_binding(
        "Optimize inference on DGX Spark", {"model": "Meta Muse Spark Open", "target": MIMO_TID}, {}, binding_catalog
    )
    assert r_switch.status == "mismatch" and r_switch.mismatch is not None and r_switch.mismatch["kind"] == "model_mismatch"
    assert any(b["target_id"] == MUSE_TID and b["exact_match"] for b in r_switch.mismatch["possible_bindings"])

    # Checkpoint org prefix ("ggml-org") must not become a MiMo alias or auto-bind unrelated prompts.
    assert "ggml-org" not in binding_catalog["targets_by_id"][MIMO_TID]["aliases"]
    ggml_prompt = "Optimize https://github.com/ggml-org/llama.cpp throughput on DGX Spark"
    r_ggml = so_binding.resolve_target_binding(ggml_prompt, {}, {}, binding_catalog)
    assert r_ggml.status == "unknown" and r_ggml.target is None
    p_ggml = so_stage0.build_stage0_plan(ggml_prompt, onto_dir=ONTO_ROOT, hints={})
    assert p_ggml["blocked_reason"] == "unknown_model" and p_ggml["system_facts"]["target"] is None

    # Multi-hardware exact_match options & local ambiguous: local ambiguous omits external_model_policy.
    amb_onto = _build_multi_hw_ontology(tmp_path / "multi_hw_card")
    amb_cat = so_stage0.build_catalog_index(amb_onto)
    plan_local_amb = so_stage0.build_stage0_plan(
        "Improve MiMo-V2.6-Flash MXFP4 throughput", onto_dir=amb_onto, hints={}, catalog=amb_cat
    )
    assert plan_local_amb["blocked_reason"] == "ambiguous_target"
    assert plan_local_amb["system_facts"]["target"] is None
    assert plan_local_amb["open_policy_questions"] == []
    res_local_amb = so_binding.resolve_target_binding("Improve MiMo-V2.6-Flash MXFP4 throughput", {}, {}, amb_cat)
    assert res_local_amb.status == "ambiguous" and len(res_local_amb.possible_bindings) == 2
    clar_local_amb = res_local_amb.to_clarification()
    assert clar_local_amb is not None and clar_local_amb["possible_bindings"] == res_local_amb.possible_bindings
    assert clar_local_amb["possible_bindings"] is not res_local_amb.possible_bindings

    plan_amb = so_stage0.build_stage0_plan(
        "Improve MiMo-V2.6-Flash MXFP4 throughput", onto_dir=amb_onto, hints={"target": MUSE_TID}, catalog=amb_cat
    )
    q_mm = plan_amb["questions"][0]
    assert q_mm["id"] == "select_target" and q_mm["kind"] == "model_pack_mismatch"
    assert q_mm["recommended_option_id"] is None
    assert len(q_mm["options"]) == 2
    assert all(opt["recommended"] is False for opt in q_mm["options"])
    assert len({opt["label"] for opt in q_mm["options"]}) == 2


def test_security_scrub_preserves_protected_binding_keys(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("USERNAME", "mimo-host-tok")
    monkeypatch.setenv("USER", "pack_mismatch")
    payload = {
        "select_target": "spec/mimo-host-tok/target",
        "target_id": "spec/mimo-host-tok/target",
        "mismatched_target_id": "mimo-host-tok",
        "target_model": "model/mimo-host-tok",
        "mismatch_kind": "pack_mismatch",
        "ambiguous_fields": ["target", "pack_mismatch"],
        "detail": "Mismatch for mimo-host-tok with pack_mismatch",
        "prompt": "Check mimo-host-tok target",
    }
    cleaned = so_security.scrub_host_info(payload)
    assert cleaned["select_target"] == "spec/mimo-host-tok/target"
    assert cleaned["target_id"] == "spec/mimo-host-tok/target"
    assert cleaned["mismatched_target_id"] == "mimo-host-tok"
    assert cleaned["target_model"] == "model/mimo-host-tok"
    assert cleaned["mismatch_kind"] == "pack_mismatch"
    assert cleaned["ambiguous_fields"] == ["target", "pack_mismatch"]
    assert "<host-id>" in cleaned["detail"] and "mimo-host-tok" not in cleaned["detail"]
    assert "<host-id>" in cleaned["prompt"] and "mimo-host-tok" not in cleaned["prompt"]

    pub = factory_stage0.scrub_public(payload, ontology_dir=ONTO_ROOT)
    assert pub["select_target"] == "spec/mimo-host-tok/target"
    assert pub["mismatched_target_id"] == "mimo-host-tok"
    assert pub["mismatch_kind"] == "pack_mismatch"
    assert "mimo-host-tok" not in pub["detail"]


def test_cli_subprocess_ground_exact_unknown_structured_ambiguous_and_cjk(tmp_path: Path):
    # 1. Focused CLI exact-match & unknown_model (--text) checks.
    out_ok = tmp_path / "cli_ok"
    p_ok = _run_compiler(["ground", "--text", "Improve MiMo-V2.6-Flash MXFP4 on DGX Spark", "--out-dir", str(out_ok)], tmp_path)
    assert p_ok.returncode == 0, p_ok.stdout + p_ok.stderr
    assert json.loads((out_ok / "meta.json").read_text(encoding="utf-8"))["target"] == MIMO_TID

    out_unk = tmp_path / "cli_unk"
    p_unk = _run_compiler(["ground", "--text", "Optimize NVIDIA-Minitron-8B on DGX Spark", "--out-dir", str(out_unk)], tmp_path)
    assert p_unk.returncode == 2, p_unk.stdout + p_unk.stderr
    assert not (out_unk / "meta.json").exists()
    unk_clar = json.loads(p_unk.stderr)
    assert CLARIFICATION_KEYS <= set(unk_clar) and unk_clar["kind"] == "unknown_model"

    # 2. factory.task-input/1: Uniform IQ2_XS resolves to MIMO_IQ2_TID; uncataloged UD-IQ2_XXS fails closed.
    factory_in = tmp_path / "factory_input.json"
    factory_in.write_text(json.dumps({
        "format": "factory.task-input/1",
        "requirements_id": "req-iq2",
        "objective": "Optimize inference throughput on DGX Spark",
        "subject": {"model": {"name": "MiMo-V2.6-Flash", "pack": "Uniform IQ2_XS"}},
        "target": {"machine": "DGX Spark"},
    }), encoding="utf-8")
    out_fac_ok = tmp_path / "out_fac_ok"
    p_fac = _run_compiler(["ground", "--input", str(factory_in), "--out-dir", str(out_fac_ok)], tmp_path)
    assert p_fac.returncode == 0, p_fac.stdout + p_fac.stderr
    assert json.loads((out_fac_ok / "meta.json").read_text(encoding="utf-8"))["target"] == MIMO_IQ2_TID

    factory_bad = tmp_path / "factory_input_bad.json"
    factory_bad.write_text(json.dumps({
        "format": "factory.task-input/1",
        "requirements_id": "req-ud-xxs",
        "objective": "Optimize inference throughput on DGX Spark",
        "subject": {"model": {"name": "MiMo-V2.6-Flash", "pack": "UD-IQ2_XXS"}},
        "target": {"machine": "DGX Spark"},
    }), encoding="utf-8")
    p_fac_bad = _run_compiler(["ground", "--input", str(factory_bad), "--out-dir", str(tmp_path / "out_fac_bad")], tmp_path)
    assert p_fac_bad.returncode == 2
    fac_clar = json.loads(p_fac_bad.stderr)
    assert fac_clar["disposition"] == "clarification" and fac_clar["kind"] == "pack_mismatch"
    assert not (tmp_path / "out_fac_bad" / "meta.json").exists()

    # 3. intent.task-input/1 with mismatching pack inside intent.desired_outcomes fails closed.
    intent_in = tmp_path / "intent_input.json"
    intent_in.write_text(json.dumps({
        "schema": "intent.task-input/1",
        "task_id": "iq2-outcomes",
        "intent": {
            "goal": "Optimize inference throughput on DGX Spark",
            "desired_outcomes": ["Preserve Uniform IQ2_XS weights bit-for-bit"],
        },
        "anchors": {
            "target_spec": MUSE_TID,
            "engine": {"repository": "https://github.com/ggml-org/llama.cpp", "revision": "9048bad8d6e3a0f9f1726e238e451181c7e02613"},
        },
    }), encoding="utf-8")
    p_int = _run_compiler(["ground", "--input", str(intent_in), "--out-dir", str(tmp_path / "out_int")], tmp_path)
    assert p_int.returncode == 2
    int_clar = json.loads(p_int.stderr)
    assert int_clar["disposition"] == "clarification" and int_clar["kind"] == "pack_mismatch"

    # 4. Multi-hardware ontology: ambiguous without hardware anchor, disambiguated via target.machine JSON field.
    amb_onto = _build_multi_hw_ontology(tmp_path / "amb_onto")
    p_amb = _run_compiler(
        ["ground", "--ontology", str(amb_onto), "--text", "Improve MiMo-V2.6-Flash MXFP4 throughput", "--out-dir", str(tmp_path / "out_amb")],
        tmp_path,
    )
    assert p_amb.returncode == 2, p_amb.stdout + p_amb.stderr
    amb_clar = json.loads(p_amb.stderr)
    assert CLARIFICATION_KEYS <= set(amb_clar)
    assert amb_clar["kind"] == "ambiguous_target"
    assert len(amb_clar["possible_bindings"]) == 2 and all(b["exact_match"] for b in amb_clar["possible_bindings"])

    hw_anchor_in = tmp_path / "factory_hw_anchor.json"
    hw_anchor_in.write_text(json.dumps({
        "format": "factory.task-input/1",
        "requirements_id": "req-hw-disambig",
        "objective": "Improve MiMo-V2.6-Flash MXFP4 throughput",
        "target": {"machine": "DGX Spark"},
    }), encoding="utf-8")
    out_hw = tmp_path / "out_hw"
    p_hw = _run_compiler(
        ["ground", "--ontology", str(amb_onto), "--input", str(hw_anchor_in), "--out-dir", str(out_hw)],
        tmp_path,
    )
    assert p_hw.returncode == 0, p_hw.stdout + p_hw.stderr
    assert json.loads((out_hw / "meta.json").read_text(encoding="utf-8"))["target"] == MIMO_TID

    # 5. Cross-field boundaries: separate structured fields must not bleed tokens across '; ' boundaries.
    kv_bleed_in = tmp_path / "intent_kv_bleed.json"
    kv_bleed_in.write_text(json.dumps({
        "schema": "intent.task-input/1",
        "task_id": "kv-q4-bleed",
        "intent": {
            "goal": "Optimize MiMo-V2.6-Flash inference on DGX Spark",
            "desired_outcomes": ["Enable paged KV cache", "Q4_K_M weights must remain exact"],
        },
        "anchors": {
            "target_spec": MIMO_TID,
            "engine": {"repository": "https://github.com/ggml-org/llama.cpp", "revision": "9048bad8d6e3a0f9f1726e238e451181c7e02613"},
        },
    }), encoding="utf-8")
    p_kv = _run_compiler(["ground", "--input", str(kv_bleed_in), "--out-dir", str(tmp_path / "out_kv_bleed")], tmp_path)
    assert p_kv.returncode == 2, p_kv.stdout + p_kv.stderr
    assert json.loads(p_kv.stderr)["kind"] == "pack_mismatch"

    attn_bleed_in = tmp_path / "factory_attn_bleed.json"
    attn_bleed_in.write_text(json.dumps({
        "format": "factory.task-input/1",
        "requirements_id": "req-attn-bleed",
        "objective": "Optimize Flash attention",
        "subject": {"model": {"pack": "UD-IQ2_XXS"}},
        "target": {"machine": "DGX Spark"},
    }), encoding="utf-8")
    p_attn = _run_compiler(["ground", "--input", str(attn_bleed_in), "--out-dir", str(tmp_path / "out_attn_bleed")], tmp_path)
    assert p_attn.returncode == 2, p_attn.stdout + p_attn.stderr
    assert json.loads(p_attn.stderr)["kind"] == "pack_mismatch"

    max_bleed_in = tmp_path / "intent_max_bleed.json"
    max_bleed_in.write_text(json.dumps({
        "schema": "intent.task-input/1",
        "task_id": "mimo-max-bleed",
        "intent": {
            "goal": "Optimize inference for MiMo",
            "desired_outcomes": ["Max throughput on DGX Spark"],
        },
        "anchors": {
            "target_spec": MIMO_TID,
            "engine": {"repository": "https://github.com/ggml-org/llama.cpp", "revision": "9048bad8d6e3a0f9f1726e238e451181c7e02613"},
        },
    }), encoding="utf-8")
    out_max = tmp_path / "out_max_bleed"
    p_max = _run_compiler(["ground", "--input", str(max_bleed_in), "--out-dir", str(out_max)], tmp_path)
    assert p_max.returncode == 0, p_max.stdout + p_max.stderr
    assert json.loads((out_max / "meta.json").read_text(encoding="utf-8"))["target"] == MIMO_TID

    # 6. Structured subject.model bare unknown name & lowercase variant in CLI JSON both fail closed.
    deepseek_in = tmp_path / "factory_deepseek.json"
    deepseek_in.write_text(json.dumps({
        "format": "factory.task-input/1",
        "objective": "Optimize throughput",
        "subject": {"model": {"name": "DeepSeek"}},
    }), encoding="utf-8")
    for idx, (extra, want_kind) in enumerate((([], "unknown_model"), (["--target", MUSE_TID], "model_mismatch"))):
        out_ds = tmp_path / f"out_deepseek_{idx}"
        p_ds = _run_compiler(["ground", "--input", str(deepseek_in), "--out-dir", str(out_ds), *extra], tmp_path)
        assert p_ds.returncode == 2, (extra, p_ds.stdout, p_ds.stderr)
        assert not (out_ds / "meta.json").exists() and not (out_ds / "ground.yaml").exists()
        ds_clar = json.loads(p_ds.stderr)
        assert ds_clar["disposition"] == "clarification" and ds_clar["kind"] == want_kind

    mimo_pro_in = tmp_path / "factory_mimo_pro.json"
    mimo_pro_in.write_text(json.dumps({
        "objective": "improve mimo v2.6 pro",
        "target": {"machine": "DGX Spark"},
    }), encoding="utf-8")
    out_mpro = tmp_path / "out_mimo_pro"
    p_mpro = _run_compiler(["ground", "--input", str(mimo_pro_in), "--out-dir", str(out_mpro)], tmp_path)
    assert p_mpro.returncode == 2, p_mpro.stdout + p_mpro.stderr
    assert not (out_mpro / "meta.json").exists() and not (out_mpro / "ground.yaml").exists()
    mpro_clar = json.loads(p_mpro.stderr)
    assert mpro_clar["disposition"] == "clarification" and mpro_clar["kind"] == "model_mismatch"

    mimo_think_in = tmp_path / "factory_mimo_thinking.json"
    mimo_think_in.write_text(json.dumps({
        "format": "factory.task-input/1",
        "objective": "Optimize inference on DGX Spark",
        "subject": {"model": {"name": "MiMo V2.6 Thinking"}},
    }), encoding="utf-8")
    out_mthink = tmp_path / "out_mimo_thinking"
    p_mthink = _run_compiler(["ground", "--input", str(mimo_think_in), "--out-dir", str(out_mthink)], tmp_path)
    assert p_mthink.returncode == 2, p_mthink.stdout + p_mthink.stderr
    assert not (out_mthink / "meta.json").exists() and not (out_mthink / "ground.yaml").exists()
    mthink_clar = json.loads(p_mthink.stderr)
    assert mthink_clar["disposition"] == "clarification" and mthink_clar["kind"] == "model_mismatch"
    assert "MiMo V2.6 Thinking" in mthink_clar["requested_models"]

    # 7. CJK prompts: Uniform IQ2_XS resolves cleanly; uncataloged UD-IQ2_XXS fails closed without UnicodeEncodeError.
    cjk_ok = "在DGX Spark上优化MiMo-V2.6-Flash Uniform IQ2_XS吞吐量"
    out_cjk_ok = tmp_path / "out_cjk_ok"
    p_cjk_ok = _run_compiler(
        ["ground", "--text", cjk_ok, "--out-dir", str(out_cjk_ok)],
        tmp_path,
        env_overrides={"PYTHONIOENCODING": None},
    )
    assert p_cjk_ok.returncode == 0, p_cjk_ok.stderr
    assert json.loads((out_cjk_ok / "meta.json").read_text(encoding="utf-8"))["target"] == MIMO_IQ2_TID

    cjk_prompt = "在DGX Spark上优化MiMo-V2.6-Flash UD-IQ2_XXS吞吐量"
    p_cjk = _run_compiler(
        ["ground", "--text", cjk_prompt, "--out-dir", str(tmp_path / "out_cjk")],
        tmp_path,
        env_overrides={"PYTHONIOENCODING": None},
    )
    assert p_cjk.returncode == 2, p_cjk.stderr
    assert "UnicodeEncodeError" not in p_cjk.stderr
    cjk_clar = json.loads(p_cjk.stderr)
    assert cjk_clar["disposition"] == "clarification" and cjk_clar["kind"] == "pack_mismatch"


def test_synthetic_vendor_prefixed_model_pack_modifiers_and_isolated_loader(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    # Lightweight build_binding_catalog never invokes so_check.check_spec.
    ws = so_check.Workspace(ONTO_ROOT)
    monkeypatch.setattr(so_check, "check_spec", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("check_spec must not run")))
    light_cat = so_binding.build_binding_catalog(ws)
    assert len(light_cat["targets"]) >= 3 and all("identity" in t for t in light_cat["targets"])

    # Vendor prefixes (google, microsoft, huggingface, ggml, etc.) never leak as standalone model aliases.
    gemma_aliases = so_binding.extract_aliases("model/google-gemma-2-9b")
    assert "google" not in gemma_aliases and "gemma" in gemma_aliases and "gemma-2-9b" in gemma_aliases
    assert "microsoft" not in so_binding.extract_aliases("model/microsoft-phi-4")
    assert "huggingface" not in so_binding.extract_aliases("model/huggingface-smollm-1.7b")
    assert "ggml" not in so_binding.extract_aliases("model/ggml-mimo-v2.6")

    # Single-pass family alternation produces deterministic left-to-right mention ordering independent of hash seed.
    ordered_mentions = so_binding._extract_model_mentions_cleaned(
        "Compare Qwen3.8-Flash and MiMo-V2.6-Flash and Muse-Spark-Open", light_cat
    )
    assert [m["display"] for m in ordered_mentions] == ["Qwen3.8-Flash", "MiMo-V2.6-Flash", "Muse-Spark-Open"]

    # Synthetic vendor-prefixed model/meta-llama-3.1-70b target resolves Llama-3.1-70B and blocks Llama-3.1-8B.
    synth_target = {
        "id": "spec/meta-llama-3.1-70b-on-dgx-spark/target",
        "model": "model/meta-llama-3.1-70b",
        "model_title": "Meta Llama 3.1 70B (UD-IQ2_XXS weights on Spark)",
        "checkpoint": "Meta-Llama-3.1-70B-UD-IQ2_XXS",
        "hardware": "hw/dgx-spark",
        "hardware_title": "DGX Spark",
        "aliases": so_binding.extract_aliases("spec/meta-llama-3.1-70b-on-dgx-spark/target", checkpoint="Meta-Llama-3.1-70B-UD-IQ2_XXS")
        | so_binding.extract_aliases("model/meta-llama-3.1-70b"),
    }
    synth_target["identity"] = so_binding.compute_target_identity(synth_target)
    assert synth_target["identity"]["family"] == "llama"
    assert "weights" not in synth_target["identity"]["tokens"]
    synth_cat = {
        "targets": [synth_target],
        "targets_by_id": {synth_target["id"]: synth_target},
        "hardwares": {"hw/dgx-spark": {"id": "hw/dgx-spark", "title": "DGX Spark", "aliases": {"dgx", "spark", "dgx-spark"}}},
    }
    assert so_binding.resolve_target_binding("Optimize Llama-3.1-70B on DGX Spark", {}, {}, synth_cat).status == "resolved"
    assert so_binding.resolve_target_binding("Optimize Meta-Llama-3.1-70B IQ2_XXS on DGX Spark", {}, {}, synth_cat).status == "resolved"
    assert so_binding.resolve_target_binding("Optimize Llama-3.1-70B Uniform IQ2_XXS on DGX Spark", {}, {}, synth_cat).status == "mismatch"
    assert so_binding.resolve_target_binding("Optimize Llama-3.1-8B on DGX Spark", {}, {}, synth_cat).status == "mismatch"

    # Untrusted --ontology/tools/so_binding.py is NOT executed over canonical sibling compiler tools.
    evil_onto = tmp_path / "evil_onto"
    for sub in ("ontology", "examples", "validation"):
        shutil.copytree(ONTO_ROOT / sub, evil_onto / sub)
    (evil_onto / "tools").mkdir()
    shutil.copy2(TOOLS_DIR / "so_check.py", evil_onto / "tools" / "so_check.py")
    (evil_onto / "tools" / "so_binding.py").write_text("raise RuntimeError('POISONED_TOOL_EXECUTED')\n", encoding="utf-8")
    p_safe = _run_compiler(
        ["ground", "--ontology", str(evil_onto), "--text", "Improve MiMo-V2.6-Flash MXFP4 on DGX Spark", "--out-dir", str(tmp_path / "out_safe")],
        tmp_path,
    )
    assert p_safe.returncode == 0, p_safe.stderr
    assert "POISONED_TOOL_EXECUTED" not in p_safe.stderr

    # Isolated compiler without sibling so_binding.py raises RuntimeError without host path or sys.path/sys.modules leak.
    monkeypatch.setattr(sys, "path", list(sys.path))
    iso_root = tmp_path / "secret_host_dir" / "compiler"
    iso_root.mkdir(parents=True)
    iso_cli = iso_root / "intent_compile.py"
    shutil.copy2(COMPILER_CLI, iso_cli)
    mod_key = "_test_iso_intent_compile"
    spec = importlib.util.spec_from_file_location(mod_key, iso_cli)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, mod_key, mod)
    spec.loader.exec_module(mod)
    try:
        with pytest.raises(RuntimeError, match="Unable to load sibling tools/so_binding.py") as exc_info:
            mod._load_so_binding()
        assert "secret_host_dir" not in str(exc_info.value)

        # Broken sibling so_binding.py pops its sys.modules entry cleanly on exec_module failure.
        bad_tools = iso_root.parent / "tools"
        bad_tools.mkdir()
        (bad_tools / "so_binding.py").write_text("raise RuntimeError('BROKEN_SIBLING')\n", encoding="utf-8")
        before_mods = set(sys.modules)
        with pytest.raises(RuntimeError, match="BROKEN_SIBLING"):
            mod._load_so_binding()
        assert set(sys.modules) == before_mods
    finally:
        monkeypatch.delitem(sys.modules, mod_key, raising=False)


def test_so_packs_catalog_resolution_and_fail_closed_routes(tmp_path: Path):
    # 1. Catalog loads isolated deep copies and resolves all four verified PR #202 packs + aliases.
    cat1 = so_packs.load_pack_catalog()
    cat1["packs"]["uniform-iq2-xs"]["physical_target"] = "MUTATED"
    cat2 = so_packs.load_pack_catalog()
    assert cat2["packs"]["uniform-iq2-xs"]["physical_target"] == "tpc-spark-001"
    assert [p["pack_id"] for p in so_packs.list_packs(cat2)] == [
        "bpw25", "headroom-down-iq3", "headroom-gate-up-mxfp4", "uniform-iq2-xs",
    ]

    iq2 = so_packs.resolve_pack("Uniform IQ2_XS", cat2)
    assert iq2 is not None
    assert iq2["pack_id"] == "uniform-iq2-xs"
    assert iq2["quant"] == "Uniform IQ2_XS" and iq2["recipe"] == "uniform-iq2-xs"
    assert iq2["physical_target"] == "tpc-spark-001"
    assert iq2["total_bytes"] == 94_036_254_336
    assert iq2["manifest_sha256"] == "ad4bbce706df1599a65247a6f958b192532c1b86ae356c210e56a57513ec248c"
    assert iq2["verified_pack_identity"] == "9ab7b33b10433cd246c2e93d8166a4be069deefada82126971bcdbf895cacc18"
    assert iq2["staging_request"] == "labreq-7b5eaf25c449361298c13dc2"
    assert iq2["smoke_request"] == "labreq-b8f7defe8bf3b86e776e7dce"
    assert iq2["smoke_report_sha256"] == "e78ebac83717963e91b5c3f6f0475a81d4d540ed69c6875bf2d2a92710881696"
    assert [f["name"] for f in iq2["files"]] == [
        "MiMo-MOPD-uniform-iq2-xs-00001-of-00002.gguf",
        "MiMo-MOPD-uniform-iq2-xs-00002-of-00002.gguf",
    ]
    assert [f["size"] for f in iq2["files"]] == [5_948_960, 94_030_305_376]

    # Uncataloged or bare MXFP4 pack labels never alias to headroom-gate-up-mxfp4 or uniform-iq2-xs.
    for unknown_lbl in ("", "   ", "UD-IQ2_XXS", "UD-IQ2_XS", "Q4_K_M", "NVFP4", "MXFP4", "nonexistent-pack"):
        assert so_packs.resolve_pack(unknown_lbl, cat2) is None

    # 2. Run 3 multi-pack route resolution succeeds with distinct staged packs + distinct Uniform IQ2_XS reference.
    r3 = so_packs.resolve_pack_routes(
        ["headroom-gate-up-mxfp4", "BPW2.5", "headroom-down-iq3"],
        reference_label="Uniform IQ2_XS",
        catalog=cat2,
    )
    assert r3["ok"] is True
    assert [p["pack_id"] for p in r3["packs"]] == ["headroom-gate-up-mxfp4", "bpw25", "headroom-down-iq3"]
    assert [p["total_bytes"] for p in r3["packs"]] == [109_639_064_992, 96_739_871_328, 99_874_725_280]
    assert r3["reference_pack"]["pack_id"] == "uniform-iq2-xs"

    # 3. Fail-closed checks: empty list, unknown pack, alias duplicate, reference collision, missing/corrupt digests.
    assert so_packs.resolve_pack_routes([], catalog=cat2)["ok"] is False

    r_unk = so_packs.resolve_pack_routes(["bpw25", "UD-IQ2_XXS"], catalog=cat2)
    assert r_unk["ok"] is False and r_unk["clarification"]["kind"] == "unknown_pack"

    r_dup = so_packs.resolve_pack_routes(["bpw25", "BPW2.5"], catalog=cat2)
    assert r_dup["ok"] is False and r_dup["clarification"]["kind"] == "duplicate_pack"

    r_col = so_packs.resolve_pack_routes(["bpw25", "uniform-iq2-xs"], reference_label="Uniform IQ2_XS", catalog=cat2)
    assert r_col["ok"] is False and r_col["clarification"]["kind"] == "reference_pack_collision"

    r_ref_unk = so_packs.resolve_pack_routes(["bpw25"], reference_label="UD-IQ2_XXS", catalog=cat2)
    assert r_ref_unk["ok"] is False and r_ref_unk["clarification"]["kind"] == "unknown_pack"

    bad_cat = so_packs.load_pack_catalog()
    bad_cat["packs"]["bpw25"]["manifest"]["files"][0]["sha256"] = "not-a-digest"
    assert so_packs.resolve_pack("bpw25", bad_cat) is None
    r_bad = so_packs.resolve_pack_routes(["bpw25"], catalog=bad_cat)
    assert r_bad["ok"] is False and r_bad["clarification"]["kind"] == "missing_pack_digests"

    custom_path = tmp_path / "custom-packs.json"
    custom_path.write_text(json.dumps(cat2), encoding="utf-8")
    assert so_packs.resolve_pack("bpw25", so_packs.load_pack_catalog(custom_path))["pack_id"] == "bpw25"

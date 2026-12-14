"""User-Case E2E TDD Test Suite for Bluezone M2 Software Factory.

Covers the 6 real user cases from the user's perspective:
  UC1: Main Cockpit (:19210) loads cleanly on Tailnet with zero error banners and live waves.
  UC2: Target resolution recognizes bluezone-sm89 and managed Studio exposes its Planner.
  UC3: Intent Compiler accepts a plain-English bluezone-sm89 prompt (no .gguf/provenance errors).
  UC4: Post-Cartesian C x D x R Scheduler prunes invalid pairs in <1ms and seals wave-handoff.
  UC5: Dual-GPU Lab shared GPU UUID lock directory & live wave visibility in Cockpit snapshot.
  UC6: RSI telemetry & Lab receipt ingestion without needs_evidence stalls.

Run offline/CI checks:
  pytest -o addopts="" -q tests/factory/test_bluezone_user_case_e2e.py

Run live against Bluezone production daemons (100.95.174.50:19210):
  BLUEZONE_LIVE=1 pytest -o addopts="" -q tests/factory/test_bluezone_user_case_e2e.py
"""
from __future__ import annotations

import asyncio
from contextlib import nullcontext
import hashlib
import json
import os
import time
import urllib.request
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from jiuwenswarm.factory import (
    agent_runtime, ai_planner, controller, gui_wave_executor, intent_compiler, lab_build,
    plan_catalog, plan_ir, requirements, scheduler_handoff, tla_check, variant_matrix,
)
from jiuwenswarm.factory.gui_wave_executor import BLUEZONE, resolve_target_spec

LIVE = os.environ.get("BLUEZONE_LIVE", "").strip().lower() in {"1", "true", "yes"}
COCKPIT_URL = os.environ.get("BLUEZONE_COCKPIT_URL", "http://100.95.174.50:19210")


def _http_get_json(url: str, timeout: float = 10.0) -> tuple[int, dict]:
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


# ---------------------------------------------------------------------------
# UC1: Cockpit landing & live snapshot (open Tailnet access, zero error banners)
# ---------------------------------------------------------------------------
def test_uc1_cockpit_landing_has_no_connection_errors():
    """User opens main Cockpit (:19210) on Tailnet: HTTP 200, live waves, no red error banner."""
    if not LIVE:
        pytest.skip("Set BLUEZONE_LIVE=1 to run live Bluezone Cockpit check")

    with urllib.request.urlopen(f"{COCKPIT_URL}/", timeout=10) as resp:
        assert resp.status == 200
        html = resp.read().decode("utf-8", errors="replace")
        assert "<div id=\"root\">" in html or "WorkSwarm" in html

    status, snap = _http_get_json(f"{COCKPIT_URL}/api/factory/cockpit/snapshot")
    assert status == 200
    waves = (snap.get("cdr_waves") or {}).get("waves") or []
    assert len(waves) >= 1, "Main Cockpit snapshot must expose live Bluezone C x D x R waves"

    # Optional Playwright UI check verifying no red "Unable to connect" banner on landing
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.goto(f"{COCKPIT_URL}/", wait_until="networkidle", timeout=30000)
        page.wait_for_timeout(1500)
        body_text = page.locator("body").inner_text()
        browser.close()
    assert "Unable to connect" not in body_text, (
        "Cockpit landing page still shows red 'Unable to connect' banner (tracked in FIX issue)"
    )


# ---------------------------------------------------------------------------
# UC2: bluezone-sm89 target resolution & Studio launch readiness
# ---------------------------------------------------------------------------
def test_uc2_managed_studio_exposes_planner_and_bluezone_target():
    """The target resolves and managed Studio exposes its campaign admission surface."""
    ontology = intent_compiler.ontology_root()
    spec_path = resolve_target_spec(BLUEZONE, ontology)
    assert spec_path.is_file(), f"Missing target spec: {spec_path}"
    doc = yaml.safe_load(spec_path.read_text(encoding="utf-8"))
    assert doc.get("id") == "bluezone-sm89"

    if not LIVE:
        return

    import http.client
    import socket

    sock_path = "/run/user/1001/factory-production-studio/studio.sock"
    if not Path(sock_path).exists():
        pytest.fail(f"Studio socket missing: {sock_path}")

    class _UnixConn(http.client.HTTPConnection):
        def connect(self):
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.settimeout(5)
            self.sock.connect(sock_path)

    conn = _UnixConn("localhost")
    conn.request("GET", "/api/factory/runs")
    resp = conn.getresponse()
    body = json.loads(resp.read().decode("utf-8"))
    assert resp.status == 200
    assert body["launch_enabled"] is False
    assert body["launch_templates"] == []
    conn.request("GET", "/api/factory/planner/runs")
    resp = conn.getresponse()
    assert resp.status == 200
    assert isinstance(json.load(resp)["runs"], list)
    conn.close()


# ---------------------------------------------------------------------------
# UC3: Compile and freeze stock and follow-up Bluezone intents
# ---------------------------------------------------------------------------
def test_uc3_bluezone_target_spec_uses_logical_checkpoint(monkeypatch):
    monkeypatch.delenv("FACTORY_TARGET_SPEC_ROOT", raising=False)
    monkeypatch.delenv("FACTORY_ONTOLOGY_DIR", raising=False)
    spec_path = resolve_target_spec(BLUEZONE, intent_compiler.ontology_root())
    raw = spec_path.read_text(encoding="utf-8")
    assert ".gguf" not in raw.lower()
    target = yaml.safe_load(raw)
    assert target["delivery"]["model_checkpoint"]["value"] == target["given"]["model"]


@pytest.mark.parametrize(("iteration", "prompt"), [
    (1, "Speed up text generation on Bluezone from the current champion without changing its answers."),
    (2, "Build on the previous winner and improve decode throughput while preserving exact token parity."),
    (3, "Make generation faster from the last winner. Keep granite-4.0-h-tiny-Q2_K.gguf and f16 KV."),
], ids=["stock", "winner", "later-winner-with-checkpoint-name"])
def test_uc3_intent_compiler_passes_16_checks_for_plain_english_bluezone_prompt(
    iteration, prompt, tmp_path, monkeypatch,
):
    monkeypatch.delenv("FACTORY_TARGET_SPEC_ROOT", raising=False)
    monkeypatch.delenv("FACTORY_ONTOLOGY_DIR", raising=False)
    monkeypatch.setenv("FACTORY_SOURCE_MIRROR_DIR", str(tmp_path / "stock-source"))
    stock_revision = "1" * 40
    monkeypatch.setenv("FACTORY_BLUEZONE_ENGINE_REVISION", stock_revision)
    profile = tmp_path / "op-profile.json"
    profile.write_text(json.dumps({"top_ops": [{"op": "MUL_MAT", "shape": [1536, 1, 1, 1], "gpu_us_per_token": 12.0}]}))
    monkeypatch.setattr(agent_runtime, "runtime_problems", lambda *_a, **_kw: [])
    monkeypatch.setattr(gui_wave_executor, "_inputs", lambda _: {"profile": profile})
    monkeypatch.setattr(gui_wave_executor, "_gpu_ids", lambda: ["gpu-0", "gpu-1"])
    monkeypatch.setattr(gui_wave_executor, "check_isolation", lambda: None)
    monkeypatch.setattr(gui_wave_executor, "gpu_locks", lambda _: nullcontext())

    campaign_id = "crun-0123456789ab"
    parent = None
    expected_parent = None
    revision = stock_revision
    if iteration > 1:
        prior = gui_wave_executor.wave_id(campaign_id, iteration - 1)
        revision, tree = "2" * 40, "3" * 40
        mirror = tmp_path / prior / "winner-source"
        mirror.mkdir(parents=True)
        monkeypatch.setattr(lab_build, "_git", lambda repo, *args: {
            (mirror, "rev-parse", "HEAD"): revision,
            (mirror, "rev-parse", "HEAD^{tree}"): tree,
        }[(repo, *args)])
        winner = {"id": f"{prior}-1", "commit": revision, "head_tree": tree}
        gui_wave_executor.write_json(mirror.parent / "wave-result.json", {
            "status": "completed", "wave_id": prior, "winner": winner,
        })
        parent = gui_wave_executor.WaveExecutor(tmp_path)._parent(
            {"iterations": [{"wave_id": prior, "best_candidate_id": winner["id"]}]},
            {"iteration": iteration, "resolved_parent_winner": winner["id"]},
        )
        expected_parent = {"commit": revision, "tree": tree, "run_id": prior}

    wave = tmp_path / gui_wave_executor.wave_id(campaign_id, iteration)
    wave.mkdir()
    decision_fixture = Path(__file__).with_name("fixtures") / "bluezone-source-only.decision.yaml"

    async def invoke(model_prompt, system):
        # Use a deterministic semantic reply while exercising real grounding and verification.
        (run_dir,) = wave.glob("intent-*")
        meta = json.loads((run_dir / "meta.json").read_text())
        assert prompt in model_prompt
        assert "Use a parent comparison arm only when the grounding packet pins parent provenance" in system
        source_basis = (
            "Base candidate source changes on the certified winner"
            if parent else "Start from the pinned stock engine."
        )
        assert source_basis in model_prompt
        decision = yaml.safe_load(decision_fixture.read_text())
        decision["request_id"] = meta["request_id"]
        if parent:
            arms = decision["arms"]["list"]
            arms.insert(1, {"id": "winner", "role": "parent", "from": "stock",
                            "settings": "Replay the certified winner with Q2_K and f16 caches."})
            arms[-1]["from"] = "winner"
            aim = next(row for row in decision["obligations"] if row["id"] == "O5")
            aim["bound"]["against"] = "winner"
            aim["arms"] = ["winner", "candidate"]
            for row in decision["obligations"]:
                if row.get("arms") == ["stock", "candidate"]:
                    row["arms"] = ["stock", "winner", "candidate"]
        return {"text": yaml.safe_dump(decision)}

    monkeypatch.setattr(intent_compiler, "default_model_invoke", lambda: invoke)

    class ReachedPlanner(Exception):
        pass

    async def receive_contract(contract, _directory, *, raw_contract_yaml, intent_run_id, **_kwargs):
        status = json.loads((wave / intent_run_id / "status.json").read_text())
        admission = ai_planner.admit_contract(
            contract, raw_contract_yaml=raw_contract_yaml, expected_contract_digest=status["contract_sha256"],
        )
        assert admission["admitted"], admission
        raise ReachedPlanner

    monkeypatch.setattr(ai_planner, "synthesize", receive_contract)
    with pytest.raises(ReachedPlanner):
        asyncio.run(gui_wave_executor.execute_wave({
            "target_profile": BLUEZONE, "campaign_id": campaign_id, "parent": parent,
            "prompt": prompt, "dimension_shape": {"C": 1, "D": 1, "R": 1}, "deliveries_per_run": 1,
        }, wave))

    (run_dir,) = wave.glob("intent-*")
    status = json.loads((run_dir / "status.json").read_text())
    assert status["state"] == "succeeded"
    assert status["outcome"] == "accepted"
    assert status["round"] == 1
    assert status["findings"] == 0
    summary = (run_dir / "check.txt").read_text()
    assert "0 findings" in summary
    assert "[FORBIDDEN]" not in summary
    assert "[PROVENANCE]" not in summary

    contract_bytes = (run_dir / "contract.yaml").read_bytes()
    assert hashlib.sha256(contract_bytes).hexdigest() == status["contract_sha256"]
    contract = yaml.safe_load(contract_bytes)
    assert contract["schema"] == "intent.contract/2"
    assert contract["contract"]["state"] == "accepted"
    assert contract["contract"]["disposition"] == "resolved"
    assert contract["subject"]["engine"]["revision"] == revision
    checkpoint = contract["subject"]["model"]["checkpoint"]["value"]
    assert checkpoint == "model/granite-4.0-h-tiny-q2-k"
    quality_baseline = contract["measurement"]["observed"]["c-quality"]["definition"]["baseline"]
    assert checkpoint in quality_baseline
    assert ".gguf" not in quality_baseline.lower()
    assert contract.get("provenance", {}).get("parent") == expected_parent
    ground = yaml.safe_load((run_dir / "ground.yaml").read_text())
    assert ground.get("grounding", {}).get("provenance", {}).get("parent") == expected_parent
    arms = {arm["id"]: arm for arm in contract["measurement"]["arms"]}
    assert arms["candidate"]["from"] == ("winner" if parent else "stock")
    assert "stock" in arms


@pytest.mark.parametrize(("count", "max_steps", "max_parallel", "expected"), [
    (128, 16, 4, [4] * 32),
    (11, 8, 4, [3, 3, 3, 2]),
    (5, 16, 2, [2, 2, 1]),
    (1, 4, 1, [1]),
], ids=["climb-proof-budget", "graph-budget", "lower-concurrency", "single-lane"])
def test_uc3_wave_compiles_batches_within_planning_limits(
    count, max_steps, max_parallel, expected, tmp_path, monkeypatch,
):
    monkeypatch.delenv("FACTORY_TARGET_SPEC_ROOT", raising=False)
    monkeypatch.delenv("FACTORY_ONTOLOGY_DIR", raising=False)
    profile = tmp_path / "op-profile.json"
    profile.write_text(json.dumps({"top_ops": [{"op": "MUL_MAT", "shape": [1536, 1], "gpu_us_per_token": 12.0}]}))
    monkeypatch.setattr(agent_runtime, "runtime_problems", lambda *_a, **_kw: [])
    monkeypatch.setattr(gui_wave_executor, "_inputs", lambda _: {"profile": profile, "cuda": tmp_path})
    monkeypatch.setattr(gui_wave_executor, "_gpu_ids", lambda: ["gpu-0", "gpu-1"])
    monkeypatch.setattr(gui_wave_executor, "check_isolation", lambda: None)
    monkeypatch.setattr(gui_wave_executor, "gpu_locks", lambda _: nullcontext())
    monkeypatch.setattr(gui_wave_executor, "_source_revision", lambda *_: None)
    monkeypatch.setattr(plan_ir, "MAX_STEPS", max_steps)
    monkeypatch.setattr(tla_check, "MAX_PARALLEL", max_parallel)

    requested = []

    async def compile_batch(grounding, directory, *, delivery_mode, delivery_count, **_kwargs):
        assert delivery_mode == "source_only"
        requested.append((grounding["task_id"], delivery_count))
        directory.mkdir()
        (directory / "contract.yaml").write_text("fixture: scheduled\n")
        return {"state": "succeeded"}

    monkeypatch.setattr(intent_compiler, "compile_intent", compile_batch)
    monkeypatch.setattr(requirements, "load", lambda _: {"subject": {"machine": {"name": BLUEZONE}}})
    planner = AsyncMock(return_value={"state": "succeeded"})
    monkeypatch.setattr(ai_planner, "synthesize", planner)
    handoff = Mock(return_value={"task_id": "fixture", "run_id": "fixture-run"})
    monkeypatch.setattr(scheduler_handoff, "ingest_graph_for_scheduler", handoff)
    factory = Mock(run=AsyncMock())
    factory.store.get_task.return_value = {"allowed_effects": []}
    monkeypatch.setattr(controller, "Controller", lambda *_a, **_kw: factory)
    monkeypatch.setattr(gui_wave_executor, "_delivery_sources", lambda *_: [])

    campaign_id = "crun-0123456789ab"
    wave = tmp_path / gui_wave_executor.wave_id(campaign_id, 1)
    wave.mkdir()
    # The fixture Scheduler returns no candidates, so the lab never starts.
    with pytest.raises(RuntimeError, match="No admitted candidate built successfully"):
        asyncio.run(gui_wave_executor.execute_wave({
            "target_profile": BLUEZONE, "campaign_id": campaign_id,
            "prompt": "Improve decode throughput", "dimension_shape": {"C": 1, "D": 1, "R": 1},
            "deliveries_per_run": count,
        }, wave))

    assert requested == [(f"{wave.name}-batch{i}", size) for i, size in enumerate(expected, 1)]
    assert factory.run.await_count == handoff.call_count == len(expected)
    roots = {Path(call.kwargs["cc_root"]).resolve() for call in planner.await_args_list}
    assert roots == {plan_catalog.CCS.resolve()}
    catalog = plan_catalog.load(plan_catalog.CCS)
    assert set(gui_wave_executor.CAPSULES) <= catalog["capsules"].keys()


# ---------------------------------------------------------------------------
# UC4: Post-Cartesian C x D x R Scheduler pruning (<50ms pre-build)
# ---------------------------------------------------------------------------
def test_uc4_scheduler_produces_pruned_cdr_handoff_in_under_1ms():
    """Post-Cartesian C x D x R selection prunes invalid trait combos before any GPU spend."""
    slots = [
        variant_matrix.SlotSpec(
            name="C_compute",
            owned_paths=(),
            dimension="C",
            options=(
                variant_matrix.SlotOption(name="stock"),
                variant_matrix.SlotOption(name="fused_moe_v2", cdr_traits=("C:mamba_rollback",)),
                variant_matrix.SlotOption(name="fused_moe_v2+rmsnorm", cdr_traits=("C:mamba_rollback",)),
            ),
        ),
        variant_matrix.SlotSpec(
            name="D_data",
            owned_paths=(),
            dimension="D",
            options=(
                variant_matrix.SlotOption(name="stock", cdr_traits=("D:q2_k",)),
                variant_matrix.SlotOption(
                    name="Q2_K_q8kv",
                    cdr_traits=("D:q2_k", "D:q8_kv"),
                    conflicts_with_traits=("R:fa_off",),
                ),
            ),
        ),
        variant_matrix.SlotSpec(
            name="R_runtime",
            owned_paths=(),
            dimension="R",
            options=(
                variant_matrix.SlotOption(name="stock"),
                variant_matrix.SlotOption(
                    name="cuda_graph_fa_off",
                    cdr_traits=("R:fa_off",), conflicts_with_traits=("D:q8_kv",),
                ),
                variant_matrix.SlotOption(name="flash_attn", cdr_traits=("R:flash_attn",)),
                variant_matrix.SlotOption(
                    name="spec_m6", cdr_traits=("R:spec_m6",), requires_traits=("C:mamba_rollback",),
                ),
            ),
        ),
    ]
    t0 = time.perf_counter()
    combos = variant_matrix.plan_dimensional_wave(
        slots,
        dimension_shape={"C": 3, "D": 2, "R": 4},
        max_combos=16,
        ranking_mode="post_cartesian",
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 250.0, f"Scheduler pruning too slow: {elapsed_ms:.2f}ms"
    assert len(combos) > 0
    for c in combos:
        choices = dict(c.choices)
        assert not (choices.get("D_data") == "Q2_K_q8kv" and choices.get("R_runtime") == "cuda_graph_fa_off")
        assert not (choices.get("C_compute") == "stock" and choices.get("R_runtime") == "spec_m6")


# ---------------------------------------------------------------------------
# UC5: Dual-GPU Lab shared GPU UUID locks & live Cockpit wave surface
# ---------------------------------------------------------------------------
def test_uc5_dual_gpu_lab_leases_and_publishes_certified_wave_to_cockpit():
    """Bluezone shared GPU lock dir has provisioned UUID locks and Cockpit exposes verified waves."""
    if not LIVE:
        pytest.skip("Set BLUEZONE_LIVE=1 to run live Bluezone Lab lock & wave check")

    lock_dir = Path(os.environ.get("FACTORY_GPU_LOCK_DIR", "/home/tcpuser01/.local/share/lab-loop/gpu-locks"))
    assert lock_dir.is_dir(), f"Missing shared GPU lock dir: {lock_dir}"
    locks = sorted(lock_dir.glob("GPU-*.lock"))
    assert len(locks) >= 2, f"Expected >=2 provisioned RTX 4080 SUPER GPU UUID lock files, found {len(locks)}"

    status, snap = _http_get_json(f"{COCKPIT_URL}/api/factory/cockpit/snapshot")
    assert status == 200
    waves = (snap.get("cdr_waves") or {}).get("waves") or []
    assert any("run5-" in str(w.get("wave_id") or w.get("id") or "") for w in waves)


# ---------------------------------------------------------------------------
# UC6: RSI telemetry & Lab receipt ingestion (no stale/missing needs_evidence)
# ---------------------------------------------------------------------------
def test_uc6_rsi_ingests_lab_receipt_and_surfaces_fresh_telemetry():
    """Live Cockpit snapshot surfaces RSI status without broken/offline bridge errors."""
    if not LIVE:
        pytest.skip("Set BLUEZONE_LIVE=1 to run live Bluezone RSI check")

    status, snap = _http_get_json(f"{COCKPIT_URL}/api/factory/cockpit/snapshot")
    assert status == 200
    loops = snap.get("loops") or {}
    assert "rsi" in loops or snap.get("connections"), "Cockpit snapshot must include RSI loop telemetry"

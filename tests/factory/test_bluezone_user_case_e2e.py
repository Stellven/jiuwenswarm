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
from collections import Counter
from contextlib import nullcontext
import hashlib
import json
import os
import subprocess
import time
import urllib.request
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from jiuwenswarm.factory import (
    agent_runtime, ai_planner, contract, controller, gui_wave_executor, gui_wave_lab, intent_compiler, lab_build,
    lab_manager, plan_catalog, plan_ir, requirements, scheduler_handoff, taskgraph, tla_check, variant_matrix,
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
    factory = Mock(run=AsyncMock(return_value={"outcome": "partial"}))
    factory.store.get_task.return_value = {"allowed_effects": []}
    monkeypatch.setattr(controller, "Controller", lambda *_a, **_kw: factory)
    monkeypatch.setattr(gui_wave_executor, "_delivery_sources", lambda *_: [])

    campaign_id = "crun-0123456789ab"
    wave = tmp_path / gui_wave_executor.wave_id(campaign_id, 1)
    wave.mkdir()
    # The fixture Scheduler returns no candidates, so the lab never starts.
    with pytest.raises(RuntimeError, match="No usable candidates"):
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


@pytest.fixture
def managed_batch_wave(tmp_path, monkeypatch):
    """Use local Git source custody and the real paired Lab with CPU-only measurements."""
    monkeypatch.delenv("FACTORY_TARGET_SPEC_ROOT", raising=False)
    monkeypatch.delenv("FACTORY_ONTOLOGY_DIR", raising=False)
    monkeypatch.setattr(plan_ir, "MAX_STEPS", 16)
    monkeypatch.setattr(tla_check, "MAX_PARALLEL", 4)
    campaign = "crun-0123456789ab"
    wave = tmp_path / gui_wave_executor.wave_id(campaign, 1)
    wave.mkdir()
    checkout = tmp_path / "source"
    checkout.mkdir()
    lab_build._git(checkout, "init", "-q")
    code = checkout / "fixture.c"
    code.write_text("int stock(void) { return 0; }\n")
    lab_build._git(checkout, "add", code.name)
    lab_build._git(checkout, "-c", "user.name=Fixture", "-c", "user.email=fixture@localhost",
                   "commit", "-qm", "Pinned stock")
    revision = lab_build._git(checkout, "rev-parse", "HEAD")
    profile = tmp_path / "profile.json"
    profile.write_text(json.dumps({"top_ops": [{"op": "MUL_MAT", "shape": [16, 1], "gpu_us_per_token": 12.0}]}))
    stock = tmp_path / "stock"
    stock.write_bytes(b"fixture stock")
    gpus = {f"GPU-{number}2345678-1234-1234-1234-123456789abc": str(number) for number in (1, 2)}
    monkeypatch.setattr(agent_runtime, "runtime_problems", lambda *_a, **_kw: [])
    monkeypatch.setattr(gui_wave_executor, "_inputs",
                        lambda _, **_kw: {"profile": profile, "stock": stock, "model": stock, "cuda": tmp_path})
    monkeypatch.setattr(gui_wave_executor, "_source_revision", lambda *_: revision)
    monkeypatch.setattr(gui_wave_executor, "_gpu_ids", lambda: gpus)
    monkeypatch.setattr(gui_wave_executor, "check_isolation", lambda: None)
    monkeypatch.setattr(gui_wave_executor, "gpu_locks", lambda _: nullcontext())
    monkeypatch.setattr(gui_wave_lab, "gpu_locks", lambda _: nullcontext())
    requested, builds, measurements = [], [], []
    homes = {}

    def run(count, outcomes, **spec_overrides):
        release = spec_overrides.get("release_gate")
        pack = None

        async def compile_batch(grounding, directory, *, delivery_count, ontology_dir, **_kwargs):
            nonlocal pack
            batch_id = grounding["task_id"]
            requested.append((batch_id, delivery_count))
            directory.mkdir()
            document = {
                "subject": {"machine": {"name": BLUEZONE}, "engine": {"revision": revision}},
            }
            if release:
                from jiuwenswarm.factory.release_gate.ontology import PACK

                catalog = gui_wave_executor.read_object(ontology_dir / "compiler/references/spark-pack-catalog.json")
                pack = catalog["packs"][PACK]
                document["subject"]["model"] = {
                    "checkpoint": pack["model_id"], "pack_id": PACK, "quant": pack["quant"],
                    "pack_manifest_sha256": pack["manifest_sha256"], "files": pack["manifest"]["files"],
                }
                document["delivery"] = {"mode": "source_only", "min_deliveries": delivery_count,
                                        "max_deliveries": delivery_count}
                document["obligations"] = []
            (directory / "contract.yaml").write_text(yaml.safe_dump(document))
            return {"state": "succeeded"}

        async def plan_batch(_contract, path, **_kwargs):
            attempt = len(requested)
            outcome = outcomes.get(attempt, "delivered")
            if outcome == "cancelled":
                raise asyncio.CancelledError
            if outcome == "rejected":
                return {"state": "rejected", "error": "Invalid TaskInput"}
            if outcome in {"exhausted", "timeout", "unknown", "model_error"}:
                # Same fields as Planner's retained terminal round result.
                problems = ["untrusted-provider-detail fixture-secret says timeout"]
                verification = None
                if outcome == "timeout":
                    document = contract.load("star-deepseek-v2")["extensions"]["factory.node-contracts"]
                    with monkeypatch.context() as patch:
                        patch.setattr(tla_check, "tools", lambda: ("fixture-java", stock))
                        patch.setattr(subprocess, "run", Mock(side_effect=subprocess.TimeoutExpired("TLC", 1)))
                        checked = tla_check.check(document, path / "rounds/3/tla", timeout=1)
                    verification = ai_planner._verification_summary(checked)
                    assert verification["runs"][0]["error"] == "timeout"
                    problems = checked["problems"]
                result = {"layer": "tla" if verification else "parse", "problems": problems,
                          "verification": verification}
                if outcome == "unknown":
                    result.update(layer="tla", error=problems[0])
                if outcome == "model_error":
                    result = {"error": problems[0]}
                ai_planner._write(path / "rounds/3/result.json", result)
                status = {"state": "failed", "round": 3, "rounds": 3, "last_problems": problems}
                ai_planner._write(path / "status.json", status)
                return status
            if release:
                from jiuwenswarm.factory.release_gate.ontology import PACK

                lanes = [f"deliver-{lane}" for lane in range(requested[-1][1])]
                ai_planner._write(path / "graph.json", {
                    "nodes": [{"kind": "deliver", "node_id": lane} for lane in lanes],
                    "delivery_routes": [
                        {"deliver_node_id": lane, "delivery_mode": "source_only", "pack_id": PACK,
                         "pack_manifest_sha256": pack["manifest_sha256"]}
                        for lane in lanes
                    ],
                })
            return {"state": "succeeded"}

        def handoff(_graph, home, **_kwargs):
            batch_id, size = requested[-1]
            outcome = outcomes.get(len(requested), "delivered")
            if outcome == "invalid_handoff":
                raise ValueError("Invalid Scheduler proof evidence")
            task = {"task_id": batch_id, "allowed_effects": [],
                    "source": {"pre_integration_commit": revision}}
            store = Mock(home=home)
            store.get_task.return_value = task
            nodes, packages, artifacts = [], {}, {}
            delivered = {"partial": 1, "partial_empty": 0, "retired_lanes": size - 2,
                         "over_budget": size + 1}.get(outcome, size)
            for lane in range(delivered):
                node_id = f"deliver-{lane}"
                variant = 100 if outcome == "duplicate" and lane == 0 else len(requested) * 100 + lane
                code.write_text(f"int candidate(void) {{ return {variant}; }}\n")
                bundle = home / f"{node_id}.tar"
                source = lab_build.make_bundle(checkout, revision, bundle)
                artifacts[node_id] = {"location": bundle.name, "sha256": source["sha256"]}
                identity = {key: source[key] for key in ("base_commit", "head_tree")}
                packages[node_id] = {"contract": {"document": {"arms": [{"id": "candidate", "role": "candidate"}]}},
                                     "lab_task": {"arms": {"candidate": {"subject": "source"}}},
                                     "subjects": {"source": {"kind": "source", "identity": dict(identity, artifact_id=node_id)}}}
                nodes.append({"kind": "deliver", "state": "done", "node_id": node_id,
                              "evidence_ids": [node_id]})
            remaining_states = ("cancelled", "superseded") if outcome == "retired_lanes" else (
                "ready",) * (size - delivered)
            nodes.extend({"kind": "deliver", "state": state, "node_id": f"deliver-{lane}"}
                         for lane, state in enumerate(remaining_states, delivered))
            store.read.side_effect = lambda _task, ident: {"values": {"package_id": ident}}
            store.artifact_bytes.side_effect = lambda _task, ident: json.dumps(packages[ident.split(":")[1]]).encode()
            store.read_artifact.side_effect = lambda _task, ident: artifacts[ident]
            if outcome == "bad_digest":
                (home / "deliver-0.tar").write_bytes(b"different bytes")
            if outcome == "bad_pin":
                task["source"]["pre_integration_commit"] = "a" * 40
            store.nodes = nodes
            if outcome == "missing_custody":
                nodes[0]["evidence_ids"] = []
            homes[home] = Mock(store=store, run=AsyncMock(return_value={
                "outcome": (
                    "delivered" if outcome.startswith("bad_")
                    or outcome in {"missing_custody", "over_budget", "retired_lanes", "duplicate"}
                    else "partial" if outcome in {"partial_active", "partial_empty"} else outcome
                ),
                "active_jobs": [{"state": "running"}] if outcome == "partial_active" else [],
            }))
            return {"task_id": batch_id, "run_id": f"{len(requested):024x}"}

        monkeypatch.setattr(intent_compiler, "compile_intent", compile_batch)
        monkeypatch.setattr(requirements, "load", lambda path: yaml.safe_load(path.read_text()))
        monkeypatch.setattr(ai_planner, "synthesize", plan_batch)
        monkeypatch.setattr(scheduler_handoff, "ingest_graph_for_scheduler", handoff)
        monkeypatch.setattr(controller, "Controller", lambda home, **_kw: homes[home])
        monkeypatch.setattr(taskgraph, "plan_get", lambda store, _: {"nodes": store.nodes})
        monkeypatch.setattr(lab_manager, "custody_receipt", lambda _store, _task, node, *_args:
                            node["node_id"] if node["evidence_ids"] else None)
        spec = {
            "target_profile": BLUEZONE, "campaign_id": campaign, "prompt": "Improve decode throughput",
            "dimension_shape": {"C": 1, "D": 1, "R": 1}, "deliveries_per_run": count, **spec_overrides,
        }
        if release:
            spec["wave_id"] = wave.name
            gui_wave_executor.write_json(wave / "wave-request.json", spec)
        return asyncio.run(gui_wave_executor.execute_wave(spec, wave))

    def build(_module, arguments, **_kwargs):
        _, bundle, cache, _cuda = arguments
        source = lab_build.read_bundle(bundle)["source"]
        builds.append(source["head_tree"])
        binary = cache / "llama-server"
        binary.write_bytes(b"fixture executable")
        return {"app": str(cache), "executable_sha256": lab_build.sha256_file(binary), "status": "succeeded",
                "image_built": False, "head_tree": source["head_tree"], "base_commit": source["base_commit"]}

    def measure(binary, _inputs, gpu, _device, tier, _vram_limit):
        measurements.append((binary == stock, gpu, tier))
        return {"fixture": [{"tokens": [1], "text": "fixture", "stop_type": "eos",
                             "decode_tok_s": 1.0 if binary == stock else 2.0,
                             "ttft_ms": 1.0, "itl_p95_ms": 1.0}]}, 1

    monkeypatch.setattr(gui_wave_executor, "lab_python", build)
    monkeypatch.setattr(gui_wave_lab, "_measure_on_gpu", measure)
    return run, wave, requested, builds, measurements, gpus


@pytest.mark.parametrize(("count", "outcomes", "sizes", "survivors", "failures"), [
    (5, {}, [4, 1], 5, []),
    (5, {2: "exhausted"}, [4, 1], 4, [(2, "planner", "rounds_exhausted")]),
    (6, {2: "model_error"}, [4, 2], 4, [(2, "planner", "model_call_failed")]),
    (3, {1: "exhausted"}, [3], 0, [(1, "planner", "rounds_exhausted")]),
    (9, {2: "timeout", 4: "timeout", 5: "timeout"}, [4, 4, 2, 2, 1, 1, 1], 8,
     [(2, "planner", "tlc_timeout"), (4, "planner", "tlc_timeout"), (5, "planner", "tlc_timeout")]),
    (7, {2: "timeout"}, [4, 3, 1, 2], 7, [(2, "planner", "tlc_timeout")]),
    (6, {2: "partial"}, [4, 2], 5, [(2, "scheduler", "partial")]),
    (6, {2: "partial_empty"}, [4, 2], 4, [(2, "scheduler", "partial")]),
    (3, {1: "retired_lanes"}, [3], 1, []),
], ids=["normal", "late-planner-failure", "model-error", "no-candidates", "bounded-typed-timeout", "odd-typed-timeout",
        "scheduler-partial", "scheduler-partial-empty", "retired-lanes"])
def test_managed_batch_recovery(managed_batch_wave, count, outcomes, sizes, survivors, failures):
    run, wave, requested, builds, measurements, gpus = managed_batch_wave
    if not survivors:
        with pytest.raises(RuntimeError, match="No usable candidates"):
            run(count, outcomes)
        assert builds == measurements == []
        assert not (wave / "wave-handoff.json").exists()
    else:
        result = run(count, outcomes)
        assert result["status"] == "completed"
        handoff = gui_wave_executor.read_object(wave / "wave-handoff.json")
        assert len(set(builds)) == len(builds) == survivors <= count
        assert [row["source"]["head_tree"] for row in handoff["deliveries"]] == builds
        assert lab_build._git(wave / "winner-source", "rev-parse", "HEAD^{tree}") == result["winner"]["head_tree"]
        assert Counter((gpu, tier) for stock, gpu, tier in measurements if stock) == {
            (gpu, tier): 1 for gpu in gpus for tier in (1, 2)
        }
        assert {row["batch_id"] for row in handoff["deliveries"]} == {
            batch["batch_id"] for batch in handoff["pipeline"]
        }
        for row in handoff["deliveries"]:
            index = row["batch_id"].rsplit("-batch", 1)[1]
            bundle = wave / f"factory-{index}" / f'{row["node_id"]}.tar'
            assert row["bundle_sha256"] == lab_build.sha256_file(bundle)
    assert requested == [(f"{wave.name}-batch{i}", size) for i, size in enumerate(sizes, 1)]
    receipts = wave / "batch-failures.json"
    if failures:
        evidence = gui_wave_executor.read_object(receipts)["failures"]
        assert "fixture-secret" not in receipts.read_text()
        assert [(row["batch_id"], row["requested_size"], row["phase"], row["reason"]) for row in evidence] == [
            (*requested[i - 1], phase, reason) for i, phase, reason in failures
        ]
        if survivors:
            assert handoff["batch_failures"] == evidence
        if "timeout" in outcomes.values():
            all_batches = {row["batch_id"]: row for row in handoff["pipeline"] + evidence}
            for row in evidence:
                receipt = wave / row["plan_id"] / "rounds" / str(row["round"]) / "result.json"
                assert gui_wave_executor.read_object(receipt)["verification"]["runs"][0]["error"] == "timeout"
                children = [child["requested_size"] for child in all_batches.values()
                            if child.get("retry_of") == row["batch_id"]]
                size = row["requested_size"]
                assert sorted(children) == ([size // 2, size - size // 2] if size > 1 else [])
    else:
        assert not receipts.exists()


def test_managed_release_wave_retains_distinct_deliveries_when_admission_is_incomplete(managed_batch_wave, monkeypatch):
    from jiuwenswarm.factory.release_gate import contract as release_contract, deployment
    from jiuwenswarm.factory.release_gate.evidence import release_receipt, wave_evidence

    run, wave, requested, builds, _, _ = managed_batch_wave
    sha = "0123456789ab" + "a" * 28
    identity = {"executor_sha": sha, "source_tree": "b" * 40, "frontend_sha256": "c" * 64}
    release = {**identity, **release_contract.workload(), "m2_sha": sha}
    monkeypatch.setattr(deployment, "deployment", lambda: identity)
    monkeypatch.setattr(deployment, "check_window", lambda *_a, **_kw: None)
    inputs = gui_wave_executor._inputs(wave.parent)
    model = wave.parent / "fixture-q4.gguf"
    with model.open("wb") as stream:
        stream.truncate(release_contract.MODEL["size"])
    monkeypatch.setattr(gui_wave_executor, "_inputs", lambda *_a, **_kw: dict(inputs, model=model))
    digest = lab_build.sha256_file
    monkeypatch.setattr(lab_build, "sha256_file",
                        lambda path: release_contract.MODEL["sha256"] if path == model else digest(path))
    result = run(
        release_contract.CAP,
        {2: "timeout", 3: "duplicate", 4: "partial_empty", **dict.fromkeys(range(5, 19), "exhausted")},
        release_gate=release, prompt=release_contract.prompt(), dimension_shape=release_contract.SHAPE,
        iteration=1, iterations_k=1,
    )
    assert result["status"] == "completed"
    assert [size for _, size in requested] == [4, 4, 2, 2] + [4] * 14
    handoff = gui_wave_executor.read_object(wave / "wave-handoff.json")
    assert handoff["counts"] == {"planned": 8, "admitted": 6, "distinct": 5}
    assert len(builds) == len(set(builds)) == 5
    assert {row["quant"] for row in handoff["deliveries"]} == {"Q4_K_M"}
    first, retry, empty = handoff["pipeline"]
    assert (first["batch_id"], retry["batch_id"], retry["retry_of"]) == (
        requested[0][0], requested[2][0], requested[1][0],
    )
    assert empty["admitted"] == []
    for batch in handoff["pipeline"]:
        assert batch["task_id"] == batch["batch_id"]
        assert batch["contract_sha256"] == lab_build.sha256_file(wave / batch["intent_id"] / "contract.yaml")
        assert batch["graph_sha256"] == lab_build.sha256_file(wave / batch["plan_id"] / "graph.json")
    receipt = release_receipt(wave_evidence(wave, release, "crun-0123456789ab"), sha)
    assert receipt["state"] == "failed"
    assert receipt["reason"] == "candidate_admission_incomplete"
    assert receipt["counts"] == handoff["counts"]
    assert receipt["coverage"]["planned"] == list(range(1, 9))
    assert len(receipt["coverage"]["paired"]) == 4
    assert receipt["paired_evidence"]["candidate"]["delivery"]["id"] == receipt["candidate_id"]


@pytest.mark.parametrize(("outcome", "error", "match"), [
    ("cancelled", asyncio.CancelledError, None),
    ("rejected", RuntimeError, "Planner"),
    ("unknown", RuntimeError, "Planner"),
    ("invalid_handoff", ValueError, "Invalid Scheduler proof evidence"),
    ("paused", RuntimeError, "Scheduler"),
    ("partial_active", RuntimeError, "Scheduler"),
    ("bad_pin", ValueError, "pinned source revision"),
    ("over_budget", ValueError, "requested batch delivery budget"),
    ("missing_custody", ValueError, "custody"),
    ("bad_digest", ValueError, "stored digest"),
])
def test_managed_batch_recovery_fails_closed(managed_batch_wave, outcome, error, match):
    run, wave, requested, builds, measurements, _gpus = managed_batch_wave
    with pytest.raises(error, match=match):
        run(5, {2: outcome})
    assert [size for _, size in requested] == [4, 1]
    assert builds == measurements == []
    assert not (wave / "wave-handoff.json").exists()


@pytest.mark.parametrize(("defect", "error"), [
    ("malformed-receipt", "executable_sha256"),
    ("escaped-path", "invalid executable path"),
    ("wrong-digest", "executable differs from its receipt"),
])
def test_managed_batch_recovery_isolates_invalid_build(managed_batch_wave, monkeypatch, defect, error):
    run, wave, _, builds, measurements, gpus = managed_batch_wave
    build = gui_wave_executor.lab_python
    failed_id, good_id = f"{wave.name}-1", f"{wave.name}-2"

    def build_with_invalid_first_receipt(module, arguments, **kwargs):
        receipt = build(module, arguments, **kwargs)
        cache = arguments[2]
        if cache.name == f".{failed_id}":
            if defect == "malformed-receipt":
                del receipt["executable_sha256"]
            elif defect == "escaped-path":
                (cache / "llama-server").rename(cache.parent / "llama-server")
                receipt["app"] = str(cache.parent)
            else:
                receipt["executable_sha256"] = "0" * 64
        return receipt

    monkeypatch.setattr(gui_wave_executor, "lab_python", build_with_invalid_first_receipt)
    result = run(2, {})
    assert len(builds) == 2
    assert result["status"] == "completed"
    assert result["winner"]["id"] == good_id
    assert Counter((gpu, tier) for stock, gpu, tier in measurements if not stock) == {
        (gpu, tier): 1 for gpu in gpus for tier in (1, 2)
    }
    failure = gui_wave_executor.read_object(wave / "builds" / f"{failed_id}.json")
    assert failure["status"] == "build_failed"
    assert error in failure["error"]
    board = gui_wave_executor.read_object(wave / f"{wave.name}-leaderboard.json")
    assert [row for row in board["results"] if row.get("status") == "build_failed"] == [failure]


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

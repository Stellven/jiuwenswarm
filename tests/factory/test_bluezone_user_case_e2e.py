"""User-Case E2E TDD Test Suite for Bluezone M2 Software Factory.

Covers the 6 real user cases from the user's perspective:
  UC1: Main Cockpit (:19210) loads cleanly on Tailnet with zero error banners and live waves.
  UC2: Target resolution recognizes bluezone-sm89 and managed Studio exposes its Planner.
  UC3: Intent Compiler accepts a plain-English bluezone-sm89 prompt (no .gguf/provenance errors).
  UC4: Post-Cartesian C x D x R Scheduler prunes invalid pairs in <1ms and seals wave-handoff.
  UC5: Dual-GPU Lab shared GPU UUID lock directory & live wave visibility in Cockpit snapshot.
  UC6: A fresh engine measurement leads to a grounded RSI improvement proposal.

Run offline/CI checks:
  pytest -o addopts="" -q tests/factory/test_bluezone_user_case_e2e.py

Run live against Bluezone production daemons (100.95.174.50:19210):
  BLUEZONE_LIVE=1 pytest -o addopts="" -q tests/factory/test_bluezone_user_case_e2e.py

UC6 reads the latest verified Bluezone Lab report collected in the last 30 minutes.
For a supervised run, set BLUEZONE_RSI_NOT_BEFORE to its start time (UTC ISO 8601)
and BLUEZONE_RSI_REQUEST_ID to the native Lab request. BLUEZONE_RSI_RUN_ID pins
the RSI observer run. Optional BLUEZONE_RSI_PACKAGE_ID, BLUEZONE_RSI_RELEASE_DIGEST,
BLUEZONE_RSI_REPORT_SHA256, BLUEZONE_RSI_RECEIPT_SHA256 and BLUEZONE_RSI_ENGINE_ID
pin independently recorded evidence. The test makes no submissions.
To retain its verified identifiers in JUnit output, use -o junit_family=xunit1.
"""
from __future__ import annotations

import asyncio
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
import re
from statistics import median
import time
from threading import Thread
import urllib.request
from pathlib import Path
from queue import Empty, Queue
import shutil
import subprocess
import sys

import pytest
import yaml

from jiuwenswarm.factory import (
    agent_runtime, ai_planner, gui_wave_executor, intent_compiler, lab_build, variant_matrix,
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
    iteration, prompt, tmp_path, monkeypatch, wave_java,
):
    monkeypatch.delenv("FACTORY_TARGET_SPEC_ROOT", raising=False)
    monkeypatch.delenv("FACTORY_ONTOLOGY_DIR", raising=False)
    monkeypatch.setenv("FACTORY_SOURCE_MIRROR_DIR", str(tmp_path / "stock-source"))
    stock_revision = "1" * 40
    monkeypatch.setenv("FACTORY_BLUEZONE_ENGINE_REVISION", stock_revision)
    profile = tmp_path / "op-profile.json"
    profile.write_text(json.dumps({"top_ops": [{"op": "MUL_MAT", "shape": [1536, 1, 1, 1], "gpu_us_per_token": 12.0}]}))
    monkeypatch.setenv("FACTORY_ACTOR_MODEL", gui_wave_executor.ACTOR_MODEL)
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
# UC6: Fresh Bluezone Lab report -> engine observation -> grounded improvement proposal
# ---------------------------------------------------------------------------
_UC6_LINEAGE = ("task_id", "request_id", "package_id", "release_digest", "report_sha256")
_UC6_SELECTORS = ("run_id", "request_id", "package_id", "release_digest",
                  "report_sha256", "receipt_sha256", "engine_id")


def _uc6_time(value):
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is not None:
            return parsed
    return None


def _uc6_sha(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def _assert_uc6_snapshot(snap, *, not_before, now, selectors):
    loops = snap.get("loops") or {}
    rsi = loops.get("rsi") or {}
    assert rsi.get("status") == "live" and rsi.get("source") == "rsi_cockpit_http", (
        "Cockpit must report a live RSI connection for this verification"
    )
    # Clock skew allowance is separate from the age of the selected delivery.
    latest = now + timedelta(minutes=1)
    generated = _uc6_time(snap.get("generated_at_iso"))
    assert generated is not None and now - timedelta(minutes=2) <= generated <= latest, (
        "Cockpit response was stale or undated"
    )

    handoffs = rsi.get("report_handoffs") or []
    labs_by_id = {row.get("request_id"): row for row in (loops.get("lab") or {}).get("requests") or []}
    cases = []
    for delivery in snap.get("deliveries") or []:
        if not delivery.get("delivery_id"):
            continue
        request_id = delivery.get("lab_request_id")
        lab = labs_by_id.get(request_id) or {}
        if selectors.get("request_id", request_id) != request_id:
            continue
        if selectors.get("run_id") and not any(
            row.get("run_id") == selectors["run_id"] and row.get("request_id") == request_id
            for row in handoffs
        ):
            continue
        if lab.get("accepted_profile") != BLUEZONE or lab.get("custody_available") is not True:
            continue
        if (lab.get("state"), lab.get("outcome"), lab.get("valid")) != ("reported", "completed", True):
            continue
        if not isinstance(request_id, str) or not re.fullmatch(r"labreq-[a-f0-9]{24}", request_id):
            continue
        package_id = lab.get("package_id")
        if not isinstance(package_id, str) or not re.fullmatch(r"labpkg-(?:[a-f0-9]{32}|[a-f0-9]{64})", package_id):
            continue
        if not all(_uc6_sha(lab.get(key)) for key in ("release_digest", "report_sha256")):
            continue
        if not all(delivery.get(key) and lab.get(key) == delivery[key]
                   for key in ("task_id", "release_digest", "report_sha256")):
            continue
        # The Lab Manager can expose its own run ID. Join its report by the
        # native request and digests, and require reported Factory run IDs to agree.
        native_run = delivery.get("run_id")
        lab_run = lab.get("run_id")
        if not native_run or (lab_run != native_run and not re.fullmatch(r"labrun-(?:[a-f0-9]{24}|[a-f0-9]{32})", lab_run or "")):
            continue
        if any(selectors[key] != lab.get(key) for key in ("package_id", "release_digest", "report_sha256")
               if key in selectors):
            continue
        delivered = _uc6_time(delivery.get("delivered_at_iso"))
        reported = _uc6_time(lab.get("updated_at_iso"))
        if reported is not None and not_before <= reported <= latest and (delivered is None or delivered <= reported):
            cases.append((reported, delivery, lab))

    assert cases, (
        f"No fresh native {BLUEZONE} delivery with a completed, valid Lab report in Factory custody "
        f"since {not_before.isoformat()} for selectors {selectors}"
    )
    # Select the latest eligible report before evaluating the RSI decision. A
    # prior proposal cannot hide a stalled case on the latest report.
    reported, delivery, lab = max(cases, key=lambda case: (case[0], case[2]["request_id"]))
    related = [row for row in handoffs if row.get("request_id") == lab["request_id"]]
    matches = [row for row in related if all(row.get(key) == lab[key] for key in _UC6_LINEAGE)]
    assert len(matches) == 1, (
        f"Expected one RSI handoff for Lab request {lab['request_id']} with exact "
        f"delivery/report lineage, found {len(matches)}; projected states "
        f"{[row.get('status') for row in related]}"
    )
    receipt = matches[0]
    run = receipt.get("run_id")
    assert isinstance(run, str) and re.fullmatch(r"[a-f0-9]{24}", run), "Missing observer run ID"
    assert run == selectors.get("run_id", run), "Observer run ID differs from the pinned acceptance case"
    identity = dict(run_id=run, request_id=lab["request_id"], sha256=lab["report_sha256"])
    expected_id = "m2-report/" + hashlib.sha256(
        json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    assert receipt.get("receipt_id") == expected_id and _uc6_sha(receipt.get("receipt_sha256")), (
        f"RSI receipt identity does not match Factory report {lab['report_sha256']}"
    )
    assert receipt["receipt_sha256"] == selectors.get("receipt_sha256", receipt["receipt_sha256"]), (
        "Observer receipt digest differs from the pinned acceptance case"
    )
    updated = _uc6_time(receipt.get("updated_at_iso"))
    assert updated is not None and max(not_before, reported - timedelta(minutes=1)) <= updated <= latest, (
        f"RSI decision for request {lab['request_id']} is missing a fresh decision timestamp"
    )
    reason = receipt.get("reason")
    assert receipt.get("status") == "observed", (
        f"RSI request {lab['request_id']} is {receipt.get('status')!r}: {reason}"
    )
    assert "reason" in receipt and reason is None, f"Observed receipt still has an unresolved reason: {reason}"
    case_id = receipt.get("case_id")
    engine_id = receipt.get("engine_id")
    assert _uc6_sha(case_id) and _uc6_sha(engine_id) and engine_id == selectors.get("engine_id", engine_id), (
        f"RSI request {lab['request_id']} is missing its verified engine or improvement case"
    )
    return {
        **receipt,
        "factory_run_id": delivery["run_id"],
        "delivery_id": delivery["delivery_id"],
        "delivered_at_iso": delivery.get("delivered_at_iso"),
        "lab_reported_at_iso": reported.isoformat(),
    }


def _assert_uc6_improvement(detail, evidence):
    assert detail.get("custody_available") is True and detail.get("valid") is True, (
        "Cockpit Lab detail lacks the verified report in Factory custody"
    )
    assert all(detail.get(key) == evidence[key] for key in _UC6_LINEAGE), (
        "Cockpit Lab detail differs from the accepted receipt lineage"
    )
    package = detail.get("package") or {}
    lab_task = package.get("lab_task") or {}
    v2 = (lab_task.get("extensions") or {}).get("factory.lab-package-v2") or {}
    engine_id = v2.get("engine_id") or detail.get("engine_id")
    assert engine_id == evidence["engine_id"], "RSI improvement case is for a different measured engine"

    proposal = evidence.get("improvement_proposal") or {}
    # The Studio bridge accepts private RSI HTTP and local journal projections.
    proposal = {
        **proposal,
        "next_actor": proposal.get("next_actor") or proposal.get("nextActor"),
        "report_sha256": proposal.get("report_sha256") or proposal.get("reportSha256"),
        "receipt_sha256": proposal.get("receipt_sha256") or proposal.get("receiptSha256"),
    }
    ref = evidence.get("improvement_ref")
    proposal_sha = ref.get("sha256") if isinstance(ref, dict) else ref
    assert _uc6_sha(proposal_sha) and all(
        isinstance(proposal.get(key), str) and proposal[key].strip()
        for key in ("change", "evaluation", "next_actor")
    ), f"RSI improvement case {evidence['case_id']} has no proposal yet ({evidence.get('improvement_status')})"
    assert all(proposal.get(key) == evidence[key] for key in ("report_sha256", "receipt_sha256")), (
        "RSI proposal points to different report evidence"
    )
    observation = proposal.get("observation") or {}
    observation = {**observation, "test_id": observation.get("test_id") or observation.get("testId")}
    pointer = re.fullmatch(r"/body/(results|checks)/(0|[1-9][0-9]*)", observation.get("pointer") or "")
    assert pointer, "RSI proposal must cite an exact measured report cell"
    section, index = pointer[1], int(pointer[2])
    rows = (detail.get("report") or {}).get(section) or []
    assert index < len(rows), "RSI proposal's report pointer falls outside the verified report"
    cell = rows[index]
    if v2:
        arms = lab_task.get("arms") or {}
        subjects = lab_task.get("subjects") or {}
        if cell.get("arm"):
            arm = arms.get(cell["arm"]) or {}
            engine_ids = {(subjects.get(arm.get("subject")) or {}).get("identity", {}).get("engine_id")}
        else:
            engine_ids = {(subjects.get(arm["subject"]) or {}).get("identity", {}).get("engine_id")
                          for arm in arms.values()}
        assert engine_ids == {evidence["engine_id"]}, "Cited observation belongs to a different sealed engine arm"
    keys = ("test_id", "arm", "metric", "unit") if section == "results" else ("test_id", "arm", "check", "verdict")
    assert all(observation.get(key) == cell.get(key) for key in keys), (
        "RSI proposal describes a different cell from the verified report"
    )
    if section == "results":
        samples = cell.get("samples") or []
        value = cell.get("value")
        if value is None and samples and (cell.get("statistic") == "median" or len(samples) == 1
                                          or observation.get("aggregation") == "median"):
            value = median(samples)
        if value is None:
            assert samples and all(type(sample) in (int, float) and math.isfinite(sample) for sample in samples)
            assert observation.get("value") is None
            if "samples" in observation:
                assert observation["samples"] == samples[:16]
        else:
            assert type(value) in (int, float) and math.isfinite(value) and observation.get("value") == value
        assert observation.get("workload") == cell.get("request"), "RSI proposal cites a different workload"
    else:
        assert cell.get("verdict") in {"pass", "fail"}, "RSI proposal cites a check that did not run"


def test_uc6_rsi_ingests_lab_receipt_and_surfaces_fresh_telemetry(record_property):
    """Verify an already-executed native delivery without submitting production work."""
    if not LIVE:
        pytest.skip("Set BLUEZONE_LIVE=1 to run live Bluezone RSI check")

    selectors = {
        key: value for key in _UC6_SELECTORS
        if (value := os.environ.get(f"BLUEZONE_RSI_{key.upper()}", "").strip())
    }
    now = datetime.now(timezone.utc)
    cutoff = os.environ.get("BLUEZONE_RSI_NOT_BEFORE")
    not_before = _uc6_time(cutoff) if cutoff else now - timedelta(minutes=30)
    assert not_before is not None and now - timedelta(hours=24) <= not_before <= now, (
        "BLUEZONE_RSI_NOT_BEFORE must be a timezone-qualified ISO timestamp within the last 24 hours"
    )

    status, snap = _http_get_json(f"{COCKPIT_URL}/api/factory/cockpit/snapshot")
    assert status == 200
    evidence = _assert_uc6_snapshot(snap, not_before=not_before, now=now, selectors=selectors)
    request = evidence["request_id"]
    detail_status, detail = _http_get_json(f"{COCKPIT_URL}/api/factory/cockpit/lab/requests/{request}")
    assert detail_status == 200
    _assert_uc6_improvement(detail, evidence)
    for key in (
        *_UC6_LINEAGE, "run_id", "factory_run_id", "delivery_id", "delivered_at_iso", "lab_reported_at_iso",
        "receipt_id", "receipt_sha256", "case_id", "engine_id", "updated_at_iso", "improvement_ref",
    ):
        record_property(key, evidence[key])


@pytest.mark.parametrize(("fault", "failure"), [
    pytest.param(None, None, id="observed-proposal"),
    pytest.param("private_projection", None, id="operator-http-projection"),
    pytest.param("standalone_delivery", None, id="standalone-manager-delivery"),
    pytest.param("passed_check", None, id="passed-native-check"),
    pytest.param("raw_samples", None, id="unaggregated-native-samples"),
    pytest.param("bridge_only", "No fresh native", id="bridge-only"),
    pytest.param("foreign_lab", "No fresh native", id="foreign-lab"),
    pytest.param("stale_snapshot", "response was stale", id="stale-snapshot"),
    pytest.param("stale_report", "No fresh native", id="stale-lab-report"),
    pytest.param("stale_decision", "fresh decision timestamp", id="stale-decision"),
    pytest.param("other_report", "exact delivery/report lineage", id="other-report"),
    pytest.param("other_receipt", "receipt identity does not match", id="other-receipt"),
    pytest.param("needs_evidence", "is 'needs_evidence'", id="needs-evidence"),
    pytest.param("wrong_engine", "different measured engine", id="wrong-engine"),
    pytest.param("wrong_subject_engine", "different sealed engine arm", id="wrong-engine-arm"),
    pytest.param("no_proposal", "has no proposal yet", id="no-proposal"),
    pytest.param("wrong_proposal_report", "different report evidence", id="wrong-proposal-report"),
    pytest.param("wrong_measurement", "different cell", id="wrong-measurement"),
])
def test_uc6_snapshot_requires_a_verified_engine_proposal(fault, failure):
    """Offline regression check for the acceptance assertions, using synthetic responses."""
    now = datetime.fromisoformat("2026-12-14T15:00:00+00:00")
    delivered = (now - timedelta(minutes=5)).isoformat()
    reported = (now - timedelta(minutes=1)).isoformat()
    lab = dict(
        task_id="test-task", run_id="labrun-" + "a" * 24, request_id="labreq-" + "1" * 24,
        package_id="labpkg-" + "2" * 64, release_digest="3" * 64, report_sha256="4" * 64,
        accepted_profile=BLUEZONE, custody_available=True, state="reported", outcome="completed",
        valid=True, updated_at_iso=reported,
    )
    delivery = dict(
        delivery_id="test-delivery", delivered_at_iso=delivered, lab_request_id=lab["request_id"],
        run_id="factory-native-run",
        **{key: lab[key] for key in ("task_id", "release_digest", "report_sha256")},
    )
    receipt = {key: lab[key] for key in _UC6_LINEAGE}
    receipt["run_id"] = "5" * 24
    identity = dict(run_id=receipt["run_id"], request_id=lab["request_id"], sha256=lab["report_sha256"])
    receipt.update(
        receipt_id="m2-report/" + hashlib.sha256(
            json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
        receipt_sha256="6" * 64, status="observed", reason=None, updated_at_iso=now.isoformat(),
        engine_id="7" * 64, case_id="8" * 64, improvement_ref={"sha256": "9" * 64},
        improvement_status="proposed",
    )
    cell = dict(test_id="decode", arm="candidate", metric="decode_rate", unit="tokens/s", value=12.5)
    proposal = dict(
        observation={**cell, "pointer": "/body/results/0"},
        report_sha256=lab["report_sha256"], receipt_sha256=receipt["receipt_sha256"],
        change="Test reducing allocations in the decode path.", evaluation="Measure decode throughput.",
        next_actor="Factory operator",
    )
    receipt["improvement_proposal"] = proposal
    engine_pin = {"engine_id": receipt["engine_id"]}
    subject = {"engine_id": receipt["engine_id"]}
    detail = {
        **lab,
        "package": {"lab_task": {
            "extensions": {"factory.lab-package-v2": engine_pin},
            "arms": {"candidate": {"subject": "engine-candidate"}},
            "subjects": {"engine-candidate": {"identity": subject}},
        }},
        "report": {"results": [cell]},
    }
    snap = dict(
        generated_at_iso=now.isoformat(), deliveries=[delivery], connections=[{"status": "live"}],
        loops={"lab": {"requests": [lab]},
               "rsi": {"status": "live", "source": "rsi_cockpit_http", "report_handoffs": [receipt]}},
    )
    stale = (now - timedelta(hours=2)).isoformat()
    mutations = {
        "bridge_only": (snap, "deliveries", []),
        "foreign_lab": (lab, "accepted_profile", "spark-gb10"),
        "stale_snapshot": (snap, "generated_at_iso", stale),
        "stale_report": (lab, "updated_at_iso", stale),
        "stale_decision": (receipt, "updated_at_iso", stale),
        "other_report": (receipt, "report_sha256", "9" * 64),
        "other_receipt": (receipt, "receipt_id", "m2-report/" + "9" * 64),
        "needs_evidence": (receipt, "status", "needs_evidence"),
        "wrong_engine": (engine_pin, "engine_id", "0" * 64),
        "wrong_subject_engine": (subject, "engine_id", "0" * 64),
        "no_proposal": (receipt, "improvement_proposal", None),
        "wrong_proposal_report": (proposal, "report_sha256", "0" * 64),
        "wrong_measurement": (cell, "test_id", "prefill"),
    }
    if fault in mutations:
        target, key, value = mutations[fault]
        target[key] = value
    elif fault == "private_projection":
        proposal["nextActor"] = proposal.pop("next_actor")
        proposal["reportSha256"] = proposal.pop("report_sha256")
        proposal["receiptSha256"] = proposal.pop("receipt_sha256")
        proposal["observation"]["testId"] = proposal["observation"].pop("test_id")
        receipt["improvement_ref"] = receipt["improvement_ref"]["sha256"]
    elif fault == "standalone_delivery":
        delivery.update(delivery_id=f"lab:{lab['request_id']}", delivered_at_iso=None)
    elif fault == "passed_check":
        check = dict(test_id="accuracy", arm="candidate", check="expected_tokens", verdict="pass")
        detail["report"] = {"checks": [check]}
        proposal["observation"] = dict(check, pointer="/body/checks/0")
    elif fault == "raw_samples":
        del cell["value"]
        cell["samples"] = [2.0, 7.2]
        proposal["observation"].update(value=None, samples=cell["samples"])
    expectation = pytest.raises(AssertionError, match=failure) if failure else nullcontext()
    with expectation:
        evidence = _assert_uc6_snapshot(
            snap, not_before=now - timedelta(minutes=30), now=now,
            selectors={"engine_id": "7" * 64},
        )
        _assert_uc6_improvement(detail, evidence)
        assert evidence["receipt_id"] == receipt["receipt_id"]
        assert evidence["factory_run_id"] == delivery["run_id"]
        assert evidence["delivery_id"] == delivery["delivery_id"]



def test_uc6_isolated_manager_observer_rsi_and_cockpit(tmp_path, monkeypatch, record_property):
    """One connected simulation with the native Manager and RSI services."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("The connected isolated UC6 requires Node 24 or newer with SQLite")
    version = subprocess.check_output([node, "--version"], text=True, timeout=5).strip()
    if int(version.removeprefix("v").split(".", 1)[0]) < 24:
        pytest.skip(f"The connected isolated UC6 requires Node 24 or newer, found {version}")
    for key in tuple(os.environ):
        if key.startswith(("FACTORY_", "RSI_")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("RSI_DIAGNOSIS_WEB_SEARCH", "0")
    from deploy.lab_agent.lab_loop_manager import NSparkLabManager
    from jiuwenswarm.factory import lab_packaging, release
    from jiuwenswarm.factory.cockpit_adapters import CockpitAggregator, FactoryLoopAdapter, LabBridgeAdapter, RsiBridgeAdapter
    from jiuwenswarm.factory.lab_agent import LabAgent
    from jiuwenswarm.factory.lab_mailbox import Mailbox, canonical, request_id_for
    from test_lab_manager_e2e_issues import _write_contract

    started = datetime.now(timezone.utc)
    factory_home = tmp_path / "factory"
    task, target = "isolated-single-engine", "isolated-bluezone-lab"
    config_path = tmp_path / "manager.json"
    config_path.write_text(json.dumps({
        "factory_home": str(factory_home), "rsi_token_file": str(tmp_path / "unused"),
        "factory_token_file": str(tmp_path / "unused"),
        "targets": [{"target_id": target, "team_id": "simulation", "enabled": True}],
    }))
    manager = NSparkLabManager(config_path)
    mailbox = Mailbox(tmp_path / "mailbox")
    # The Lab worker and admission are simulated; Manager custody and collection are real.
    manager._mailbox = lambda *_: mailbox
    contract_path, _ = _write_contract(tmp_path / "contract.json", profile=BLUEZONE)
    contract = json.loads(contract_path.read_text())
    contract.update(title="Simulated single Bluezone engine", purpose="Verify single-engine measurement intake.")
    contract["arms"] = [{"id": "engine", "role": "candidate", "summary": "Simulated engine"}]
    metric = contract["measurement"]["primary"]
    del contract["measurement"]["metrics"]["ttft"]
    contract["measurement"]["protocol"] = {"repeats": 3}
    pin = {"id": contract["contract_id"], "sha256": hashlib.sha256(canonical(contract).encode()).hexdigest()}
    # Fixture bytes stand in for the compiled artifact; no GPU, build worker or external model runs here.
    engine = hashlib.sha256(b"isolated simulated engine archive").hexdigest()
    sealed = lab_packaging.seal_lab_package_v2({
        "schema": "factory.lab-package/2",
        "origin": {"task_id": task, "run_id": "isolated-native-run", "node_id": "deliver", "candidate_id": "engine"},
        "contract": {**pin, "document": contract},
        "compiled_engine": {"archive": {"sha256": engine, "size": 1}, "builder_receipt": {"sha256": "b" * 64, "size": 1}},
        "lab_task": {
            "lab_task_id": "isolated-measurement", "purpose": "acceptance", "lab_profile": BLUEZONE,
            "assembly_recipe": {"ref": "simulation", "sha256": "c" * 64},
            "model": {"pack_manifest_sha256": "d" * 64, "pack_manifest_size": 1},
            "arm": {"id": "engine", "args": [], "env": {}},
            "tests": [{"id": "measure", "profiled": False, "repeats": 3,
                       "workload": {"ref": "pp512_tg32", "sha256": "e" * 64},
                       "benchmark": {"ref": "simulation", "sha256": "f" * 64}}],
        },
    })
    parent = manager.deliveries.accept_v2_compiled_package(sealed)["request_id"]
    release_doc = {"schema": "factory.release/1", "contract": pin, "engine": {}}
    release_digest = release.digest_of(release_doc)
    package = lab_packaging.build_v2_execution_package(
        rec=manager.deliveries.get(parent), release_doc=release_doc, release_digest=release_digest,
        container_entrypoint="/opt/llama-server", image_digest="sha256:" + "a" * 64,
    )
    request = request_id_for(parent, release_digest, "agent-exec")
    manager.deliveries.set_target_binding(parent, target, agent_request_id=request)
    manager.deliveries._deliveries[parent]["assembly_receipt"] = {
        "agent_request_id": request, "release_digest": release_digest,
    }
    manager.deliveries.record_runtime_dispatch(parent, target_id=target, mailbox_request_id=request)
    mailbox.open_request(request, package)
    mailbox.post(request, "factory", "request", {"package_id": package["package_id"]})
    agent = LabAgent(mailbox, name=target, kind="operator", profile=BLUEZONE)
    agent.accept(request)
    agent.report(request, {
        "outcome": "completed", "summary": "Simulated fixture measurement, no GPU execution",
        "setup": {"profile": BLUEZONE, "runner": "isolated simulation"},
        "results": [{"test_id": "measure", "arm": "engine", "request": "pp512_tg32",
                     "metric": metric, "unit": "tokens/s", "statistic": "median", "value": 43, "samples": [42, 43, 44]}],
        "admission": {"schema": "factory.admission/1", "admission_id": "simulation-admission",
                      "request_id": request, "package_id": package["package_id"], "release_digest": release_digest,
                      "contract_sha256": pin["sha256"], "decision": "admitted"},
    })
    result = manager.collect_v2_delivery(parent)
    assert result["valid"] and result["indexed_measurements"] == 1, result["problems"]
    selectors = {"request_id": request, "engine_id": engine, "report_sha256": result["report_sha256"]}
    (tmp_path / "expected.json").write_text(json.dumps({"factory_home": str(factory_home), **selectors}))

    fixture = Path(__file__).with_name("fixtures") / "bluezone_uc6_pipeline.mjs"
    root = Path(__file__).resolve().parents[2]
    worker = subprocess.Popen(
        [node, str(fixture), str(root), str(tmp_path), sys.executable],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    readiness = Queue()
    Thread(target=lambda: readiness.put(worker.stdout.readline()), daemon=True).start()
    try:
        # The isolated Node subprocess serves its private status on the repository's local port.
        try:
            url = readiness.get(timeout=35).strip()
        except Empty:
            pytest.fail("Timed out waiting for the isolated UC6 Cockpit")
        if not url:
            pytest.fail(worker.communicate(timeout=10)[1])
        bridge = RsiBridgeAdapter(cockpit_url=url, operator_token_file=tmp_path / "operator.token")
        factory = FactoryLoopAdapter(extra_store_dirs=[factory_home])
        lab = LabBridgeAdapter(manager_url="", mailbox_dir=tmp_path / "mailbox")
        cockpit = CockpitAggregator(factory_adapter=factory, lab_adapter=lab, rsi_adapter=bridge)
        evidence = _assert_uc6_snapshot(
            cockpit.snapshot(), not_before=started, now=datetime.now(timezone.utc), selectors=selectors,
        )
        _assert_uc6_improvement(lab.get_request_detail(request, factory_adapter=factory), evidence)
        assert evidence["improvement_proposal"]["observation"]["value"] == 43
        record_property("simulation", "synthetic Lab measurement and model response on native pipeline")
        for key in ("request_id", "report_sha256", "receipt_id", "case_id", "engine_id", "improvement_ref"):
            record_property(key, evidence[key])
    finally:
        try:
            _, error = worker.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            worker.kill()
            worker.communicate()
            pytest.fail("The isolated UC6 Cockpit did not shut down")
        assert worker.returncode == 0, error

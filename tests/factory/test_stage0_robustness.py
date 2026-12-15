"""Wave 1b falsifiable regression tests for Stage-0 advisor copy and Stage-0/1 backend robustness."""
from __future__ import annotations

import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
ONTO_ROOT = REPO_ROOT / "system-ontology"
TOOLS_DIR = ONTO_ROOT / "tools"

if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from jiuwenswarm.factory import intent_compiler, stage0 as s0_mod
from jiuwenswarm.gateway.channel_manager.web import factory_intent_http as http_mod
from jiuwenswarm.gateway.channel_manager.web.factory_intent_http import (
    FactoryIntentService,
    attach_intent_routes,
)
import so_advisor  # type: ignore[import-not-found]
import so_catalog  # type: ignore[import-not-found]
import so_stage0  # type: ignore[import-not-found]


@pytest.fixture(scope="module", autouse=True)
def _reset_catalog_cache_after_module():
    yield
    with so_catalog._CATALOG_CACHE_LOCK:
        so_catalog._CATALOG_CACHE.clear()

ORIGIN = {"Origin": "http://testserver"}
PREFIX = "/api/factory/intent"
MIMO_EN = "Improve MiMo-V2.6-Flash-MOPD MXFP4 inference on one DGX Spark"
MIMO_ZH = "我想在 DGX Spark 上跑 MiMo-V2.6-Flash-MOPD MXFP4 推理。"
SMOKE_TEXT = (
    "Build a reproducible linux/arm64 llama.cpp engine candidate from the pinned source for the "
    "MiMo-V2.6-Flash-MOPD MXFP4 baseline on DGX Spark. Ship the identified engine and receipts. "
    "Use one bounded build with existing defaults and one version probe on the delivered image. "
    "No source edits, 1 GiB cgroup peak memory probe."
)

BANNED_VAGUE_PHRASES = (
    "moderate gain",
    "higher upside",
    "safe headroom",
    "light compression",
    "general default",
    "long doc",
    "steady latency",
    "low-risk",
    "中等收益",
    "较高潜能",
    "稳健提升",
)


def _client(root: Path) -> tuple[TestClient, FactoryIntentService]:
    app = FastAPI()
    svc = FactoryIntentService(root, ontology_dir=ONTO_ROOT)
    attach_intent_routes(app, svc)
    return TestClient(app), svc


def _collect_strings(obj: Any) -> list[str]:
    out: list[str] = []
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, dict):
        for v in obj.values():
            out.extend(_collect_strings(v))
    elif isinstance(obj, list):
        for v in obj:
            out.extend(_collect_strings(v))
    return out


# 1. Memory-spill MiMo session emits grounded 4th card `characterize-baseline` and locks to valid v0.6.1 overlay
def test_mimo_memory_spill_characterize_escape_hatch_locks_overlay(tmp_path: Path):
    plan = so_stage0.build_stage0_plan(MIMO_EN, onto_dir=ONTO_ROOT, slug="mimo-char-escape")
    sf = plan["system_facts"]
    assert sf["misfits"], "expected memory spill misfit on MiMo/DGX Spark"
    options = plan["advisor_options"]
    assert len(options) == 4
    fourth = options[3]
    assert fourth["id"] == "characterize-baseline"
    assert fourth["mode"] == "characterize"
    assert fourth["freedom"] == "no_source_edits"
    assert fourth["safety_bar"] == "L1_sane_logits"
    assert fourth["recommended"] is False
    assert fourth["patch"]["mode"] == "characterize"
    assert fourth["patch"]["freedom"] == "no_source_edits"
    assert fourth["patch"]["safety_bar"] == "L1_sane_logits"
    assert "report-only" in fourth["summary"].lower()

    ok, errs = so_advisor.validate_advisor_options(
        options, sf["probed_facts"], pool_capacity_bytes=sf["pool_capacity_bytes"]
    )
    assert ok, errs

    # Chinese variant also emits 4 grounded cards.
    zh_plan = so_stage0.build_stage0_plan(MIMO_ZH, onto_dir=ONTO_ROOT, slug="mimo-char-zh")
    assert len(zh_plan["advisor_options"]) == 4
    assert zh_plan["advisor_options"][3]["id"] == "characterize-baseline"
    ok_zh, errs_zh = so_advisor.validate_advisor_options(
        zh_plan["advisor_options"],
        zh_plan["system_facts"]["probed_facts"],
        pool_capacity_bytes=zh_plan["system_facts"]["pool_capacity_bytes"],
    )
    assert ok_zh, errs_zh

    # Selecting characterize-baseline as preferred_mode promotes it to recommended (index 0).
    pref_opts = so_advisor.generate_deterministic_options(
        probed_facts=sf["probed_facts"],
        misfits=sf["misfits"],
        preferred_mode="characterize",
        default_pool=sf["default_pool"],
    )
    assert len(pref_opts) == 4
    assert pref_opts[0]["id"] == "characterize-baseline" and pref_opts[0]["recommended"] is True

    # Selecting characterize-baseline and answering remaining blocking questions produces a valid locked v0.6.1 overlay.
    answers: dict[str, Any] = {"advisor_strategy": "characterize-baseline"}
    step = so_stage0.build_stage0_plan(MIMO_EN, onto_dir=ONTO_ROOT, slug="mimo-char-escape", answers=answers)
    for q in step["questions"]:
        if q.get("blocking") and q.get("recommended_option_id") is not None:
            answers[q["id"]] = q["recommended_option_id"]
    ready = so_stage0.build_stage0_plan(MIMO_EN, onto_dir=ONTO_ROOT, slug="mimo-char-escape", answers=answers)
    assert ready["state"] == "READY_TO_LOCK", ready["questions"]
    assert ready["intent_choices"]["mode"] == "characterize"
    assert ready["intent_choices"]["freedom"] == "no_source_edits"
    assert ready["intent_choices"]["safety_bar"] == "L1_sane_logits"

    locked = so_stage0.lock_and_materialize(ready, tmp_path / "locked_char", onto_dir=ONTO_ROOT)
    assert locked["overlay_check"]["ok"] is True, locked["overlay_check"]
    assert locked["plan"]["state"] == "HANDOFF_TO_STAGE1_COMPILER"


# 2. Zero unanchored vague adjectives across so_advisor.py / so_stage0.py rendered output + exact headroom format
def test_zero_vague_adjectives_and_exact_headroom_format():
    # Static source scan on so_advisor.py and so_stage0.py
    for src_name in ("so_advisor.py", "so_stage0.py"):
        src = (TOOLS_DIR / src_name).read_text(encoding="utf-8").lower()
        for phrase in BANNED_VAGUE_PHRASES:
            assert phrase not in src, f"banned vague phrase {phrase!r} found in {src_name}"

    # Rendered spill plans (EN & ZH)
    for text in (MIMO_EN, MIMO_ZH):
        plan = so_stage0.build_stage0_plan(text, onto_dir=ONTO_ROOT)
        rendered = "\n".join(_collect_strings({
            "advisor_options": plan["advisor_options"],
            "questions": plan["questions"],
            "folded_defaults": plan["folded_defaults"],
        })).lower()
        for phrase in BANNED_VAGUE_PHRASES:
            assert phrase not in rendered, f"banned vague phrase {phrase!r} in rendered plan for {text!r}"

    # Rendered non-spill options (EN & ZH)
    fit_facts = [
        {"id": "F1", "label": "model_weight_gib", "value": 40.0, "unit": "GiB", "provenance_class": "catalog_resolved", "source_ref": "m"},
        {"id": "F2", "label": "pool_allocatable_gib", "value": 118.51, "unit": "GiB", "provenance_class": "catalog_resolved", "source_ref": "e"},
    ]
    for raw_t in ("Optimize on Spark", "在 Spark 上优化"):
        opts = so_advisor.generate_deterministic_options(probed_facts=fit_facts, misfits=[], raw_text=raw_t)
        ok, errs = so_advisor.validate_advisor_options(opts, fit_facts)
        assert ok, errs
        blob = "\n".join(_collect_strings(opts)).lower()
        for phrase in BANNED_VAGUE_PHRASES:
            assert phrase not in blob, f"banned vague phrase {phrase!r} in non-spill options"

    # Infeasible memory budget question reports exact headroom arithmetic: "leaves X.XX GiB of Y.YY GiB for OS"
    over_plan = so_stage0.build_stage0_plan(
        MIMO_EN, onto_dir=ONTO_ROOT, answers={"memory_limit": "500 GiB"}
    )
    mem_q = next(q for q in over_plan["questions"] if q["id"] == "memory_limit")
    rec_opt = next(o for o in mem_q["options"] if o["recommended"])
    m = re.fullmatch(
        r"(\d+) GiB \(leaves (\d+\.\d{2}) GiB of (\d+\.\d{2}) GiB for OS\)",
        rec_opt["label"],
    )
    assert m is not None, f"unexpected headroom label: {rec_opt['label']!r}"
    rec_gib, leave_gib, total_gib = int(m.group(1)), float(m.group(2)), float(m.group(3))
    assert leave_gib >= 0.0
    assert abs((rec_gib + leave_gib) - total_gib) < 1e-6
    assert total_gib == round(over_plan["system_facts"]["pool_capacity_bytes"] / so_stage0.GIB, 2)

    # Synthetic tiny pool (< 1 GiB) clamps headroom to 0.00 GiB (never negative).
    tiny_target = {
        "default_pool": "mem0",
        "pool_capacity_bytes": int(0.5 * so_stage0.GIB),
        "doc": {"contract": {"requirements": []}},
    }
    collected: list[dict[str, Any]] = []
    qctx = so_stage0._QuestionContext(
        zh=False, answers={}, host_paths=[],
        resolution=so_stage0.so_binding.TargetResolution(status="resolved", target=tiny_target),
        catalog={}, bare_items=[], conflicts=[], advisor_options=[],
        need_advisor_confirmation=False, eff_streaming=True, eff_mem="2 GiB", eff_ctx=None,
        eff_mode="improve", eff_safety="L2_greedy_exact", has_explicit_mem=True, harness_has_quality=True,
    )
    so_stage0._collect_target_questions(qctx, lambda q, _r: collected.append(q))
    tiny_opt = collected[0]["options"][0]["label"]
    assert tiny_opt == "1 GiB (leaves 0.00 GiB of 0.50 GiB for OS)"


# 3. Non-dict / corrupt JSON in run files returns HTTP 200 (never 500) + intent_compiler JSON/YAML parse guards
@pytest.mark.parametrize("raw_payload", ["[]", '"str"', "123", "true", "null", "{broken"])
def test_non_dict_and_corrupt_json_returns_200_from_run_detail(tmp_path: Path, raw_payload: str):
    root = tmp_path / "runs_root"
    run_id = "intent-20261208T120000Z-abc123"
    run_dir = root / run_id
    (run_dir / "rounds" / "1").mkdir(parents=True)
    (run_dir / "stage0").mkdir(parents=True)
    for rel in (
        "status.json",
        "rounds/1/result.json",
        "intent-record.json",
        "request.json",
        "stage0/summary.json",
    ):
        (run_dir / rel).write_text(raw_payload, encoding="utf-8")

    client, _ = _client(root)
    with client:
        resp = client.get(f"{PREFIX}/runs/{run_id}")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["id"] == run_id
        assert body["status"] == {}
        assert body["record"] is None
        assert body["request"] is None
        assert body["stage0"] is None
        assert body["rounds"] == [{
            "round": 1, "finished": False, "tool_calls": [], "layer": None, "passed": None, "errors": None,
        }]
        # Listing also stays healthy.
        list_resp = client.get(f"{PREFIX}/runs")
        assert list_resp.status_code == 200


def test_invalid_utf8_and_non_dict_resource_notes_return_200(tmp_path: Path):
    root = tmp_path / "utf8_root"
    run_id = "intent-20261208T120001Z-def456"
    run_dir = root / run_id
    run_dir.mkdir(parents=True)
    (run_dir / "status.json").write_bytes(b"\xff\xfe\x00invalid")
    (run_dir / "intent-record.json").write_text('{"resource_notes": null}', encoding="utf-8")

    client, _ = _client(root)
    with client:
        resp = client.get(f"{PREFIX}/runs/{run_id}")
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == {}


def test_intent_compiler_malformed_meta_and_ground_fail_cleanly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # materialize_preset with corrupt meta.json returns failed status dict instead of JSONDecodeError
    fake_onto = tmp_path / "onto"
    preset_dir = fake_onto / "compiler" / "examples" / "demo-preset"
    preset_dir.mkdir(parents=True)
    (preset_dir / "decision.yaml").write_text("decision: {}\n", encoding="utf-8")
    (preset_dir / "meta.json").write_text("[1, 2, 3]", encoding="utf-8")
    out = intent_compiler.materialize_preset("demo-preset", tmp_path / "p_run", ontology_dir=fake_onto)
    assert out["state"] == "failed"
    assert "meta.json" in out["error"]

    # compile_intent with malformed meta.json fails cleanly in grounding phase
    monkeypatch.setattr(intent_compiler, "doctor", lambda **_kw: {"ready": True, "output": "ok"})
    monkeypatch.setattr(intent_compiler, "validate_repositories", lambda *a, **kw: None)
    run_dir = tmp_path / "c_run_meta"
    def fake_ground_bad_meta(args, *, onto, timeout):
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "ground.yaml").write_text("request: {}\n", encoding="utf-8")
        (run_dir / "meta.json").write_text("{not-json", encoding="utf-8")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(intent_compiler, "_run_cli", fake_ground_bad_meta)
    res_meta = asyncio.run(intent_compiler.compile_intent("hello", run_dir, ontology_dir=ONTO_ROOT))
    assert res_meta["state"] == "failed"
    assert "meta.json" in res_meta["error"]

    # compile_intent with non-mapping ground.yaml fails cleanly in grounding phase
    run_dir_g = tmp_path / "c_run_ground"
    def fake_ground_list(args, *, onto, timeout):
        run_dir_g.mkdir(parents=True, exist_ok=True)
        (run_dir_g / "ground.yaml").write_text("- item1\n- item2\n", encoding="utf-8")
        (run_dir_g / "meta.json").write_text('{"request_id": "r1"}', encoding="utf-8")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(intent_compiler, "_run_cli", fake_ground_list)
    res_g = asyncio.run(intent_compiler.compile_intent("hello", run_dir_g, ontology_dir=ONTO_ROOT))
    assert res_g["state"] == "failed"
    assert "ground.yaml" in res_g["error"]


# 4. intent_compiler._write emits LF (no CRLF) and deletes .tmp on write or os.replace failure
def test_atomic_write_lf_and_temp_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    txt_path = tmp_path / "sample.txt"
    intent_compiler._write(txt_path, "line1\nline2\n")
    raw_txt = txt_path.read_bytes()
    assert raw_txt == b"line1\nline2\n"
    assert b"\r\n" not in raw_txt

    json_path = tmp_path / "sample.json"
    intent_compiler._write(json_path, {"a": 1, "b": ["x", "y"]})
    raw_json = json_path.read_bytes()
    assert b"\r\n" not in raw_json
    assert raw_json.endswith(b"\n")

    # Failure during os.replace (both PermissionError and generic OSError) cleans up .tmp file
    monkeypatch.setattr(intent_compiler, "_REPLACE_ATTEMPTS", 2)
    for exc_cls in (PermissionError, OSError):
        def boom_replace(src, dst, _cls=exc_cls):
            raise _cls("simulated replace failure")

        monkeypatch.setattr(os, "replace", boom_replace)
        with pytest.raises(exc_cls):
            intent_compiler._write(tmp_path / "fail_replace.json", {"k": "v"})
        assert list(tmp_path.glob("*.tmp")) == []

    # Failure during fh.write cleans up .tmp file
    orig_open = Path.open
    class _BrokenWriter:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def write(self, _data):
            raise OSError("disk full")

    def fake_open(self, *args, **kwargs):
        if self.suffix == ".tmp":
            self.touch()
            return _BrokenWriter()
        return orig_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fake_open)
    with pytest.raises(OSError, match="disk full"):
        intent_compiler._write(tmp_path / "fail_write.txt", "abc\n")
    assert list(tmp_path.glob("*.tmp")) == []


# 5. Stage0SessionStore idle _session_locks count returns to 0 after sequential, nested, and concurrent calls
def test_stage0_session_locks_pruned_when_idle(tmp_path: Path):
    store = s0_mod.Stage0SessionStore(tmp_path / "locks_root", ontology_dir=ONTO_ROOT)
    assert len(store._session_locks) == 0

    # Sequential
    for i in range(10):
        sid = f"stage0-20261208T12000{i}Z-abcdef"
        with store._lock_for(sid):
            assert sid in store._session_locks
        assert sid not in store._session_locks
    assert len(store._session_locks) == 0

    # Nested re-entrant on same thread
    sid_r = "stage0-20261208T120000Z-111111"
    with store._lock_for(sid_r):
        assert store._session_locks[sid_r][1] == 1
        with store._lock_for(sid_r):
            assert store._session_locks[sid_r][1] == 2
        assert sid_r in store._session_locks
        assert store._session_locks[sid_r][1] == 1
    assert len(store._session_locks) == 0

    # Exception inside lock still prunes
    with pytest.raises(RuntimeError, match="boom"):
        with store._lock_for(sid_r):
            raise RuntimeError("boom")
    assert len(store._session_locks) == 0

    # Concurrent multi-threaded contention on same & distinct sessions
    active_in_critical = 0
    max_in_critical = 0
    counter_guard = threading.Lock()
    barrier = threading.Barrier(8)

    def worker(idx: int) -> None:
        nonlocal active_in_critical, max_in_critical
        sid = sid_r if idx < 5 else f"stage0-20261208T120000Z-22222{idx}"
        barrier.wait(timeout=5)
        for _ in range(15):
            with store._lock_for(sid):
                if sid == sid_r:
                    with counter_guard:
                        active_in_critical += 1
                        max_in_critical = max(max_in_critical, active_in_critical)
                    time.sleep(0.001)
                    with counter_guard:
                        active_in_critical -= 1

    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(worker, i) for i in range(8)]
        for f in futs:
            f.result(timeout=10)
    assert max_in_critical == 1, "RLock failed to serialize concurrent threads on same session"
    assert len(store._session_locks) == 0


# 6. POST /api/factory/intent/runs offloads staging via asyncio.to_thread, returns 409 concurrently, cleans up on error/cancel
def test_post_runs_offloads_staging_and_cleans_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "start_root"
    root.mkdir()
    svc = FactoryIntentService(root, ontology_dir=ONTO_ROOT)

    staging_threads: list[int] = []
    started = threading.Event()
    release = threading.Event()
    done = threading.Event()
    orig_write_uploads = http_mod._write_uploads

    def tracked_write_uploads(directory: Path, uploads: list[Any]):
        staging_threads.append(threading.get_ident())
        started.set()
        release.wait(timeout=5)
        try:
            return orig_write_uploads(directory, uploads)
        finally:
            done.set()

    monkeypatch.setattr(http_mod, "_write_uploads", tracked_write_uploads)

    # 6a. Concurrent request gets HTTP 409 while first request is staging on a worker thread; cancel cleans up dir & slot.
    payload = {
        "text": "Run inference benchmark",
        "docs": [{"filename": "note.txt", "content_base64": base64.b64encode(b"hello world").decode("ascii")}],
    }

    async def scenario_concurrent_and_cancel():
        loop_tid = threading.get_ident()
        t1 = asyncio.create_task(svc.start_async(payload))
        wait_deadline = time.monotonic() + 5.0
        while not started.is_set():
            assert time.monotonic() < wait_deadline, "timed out waiting for staging to start"
            await asyncio.sleep(0.005)
        assert staging_threads[0] != loop_tid, "staging must run off the event loop via asyncio.to_thread"
        assert len(svc.active) == 1
        with pytest.raises(HTTPException) as exc_info:
            await svc.start_async({"text": "second concurrent request"})
        assert exc_info.value.status_code == 409

        t1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t1
        release.set()

    asyncio.run(scenario_concurrent_and_cancel())
    assert done.wait(timeout=5)
    # Give worker thread a moment to run its post-cancel rmtree if it finished right after release.
    deadline = time.monotonic() + 2.0
    while list(root.glob("intent-*")) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert svc.active == {}
    assert list(root.glob("intent-*")) == []

    # 6b. Error during staging releases self.active and removes failed run dir.
    def fail_write_uploads(_directory: Path, _uploads: list[Any]):
        raise RuntimeError("disk I/O boom")

    monkeypatch.setattr(http_mod, "_write_uploads", fail_write_uploads)
    client = TestClient(FastAPI())
    attach_intent_routes(client.app, svc)  # type: ignore[arg-type]
    with client:
        r_err = client.post(f"{PREFIX}/runs", json={"text": "fail me"}, headers=ORIGIN)
        assert r_err.status_code == 500
    assert svc.active == {}
    assert list(root.glob("intent-*")) == []

    # 6c. Verify POST /runs HTTP route offloads _prepare_start off the event-loop thread and returns 202.
    monkeypatch.setattr(http_mod, "_write_uploads", orig_write_uploads)
    route_app = FastAPI()
    loop_threads: list[int] = []
    route_threads: list[int] = []

    @route_app.middleware("http")
    async def capture_loop_thread(request, call_next):
        loop_threads.append(threading.get_ident())
        return await call_next(request)

    attach_intent_routes(route_app, svc)
    orig_prep = svc._prepare_start

    def spy_prep(*args, **kwargs):
        route_threads.append(threading.get_ident())
        return orig_prep(*args, **kwargs)

    launched_ids: list[str] = []
    def stub_launch(intent_id, directory, prep):
        launched_ids.append(intent_id)
        svc.active.pop(intent_id, None)
        return {"id": intent_id}

    monkeypatch.setattr(svc, "_prepare_start", spy_prep)
    monkeypatch.setattr(svc, "_launch_start", stub_launch)
    with TestClient(route_app) as route_client:
        r_ok = route_client.post(f"{PREFIX}/runs", json={"text": "ok run"}, headers=ORIGIN)
        assert r_ok.status_code == 202, r_ok.text
        assert r_ok.json()["id"] == launched_ids[0]
    assert len(route_threads) == 1 and len(loop_threads) == 1
    assert route_threads[0] != loop_threads[0]
    assert svc.active == {}


# 7. stage0_compile cancellation before task launch never leaves dangling compiled_intent_id
def test_stage0_compile_cancel_before_launch_leaves_no_dangling_compiled_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "s0_cancel"
    root.mkdir()
    svc = FactoryIntentService(root, ontology_dir=ONTO_ROOT)
    rec = svc.stage0_store.create_plan({"text": SMOKE_TEXT, "slug": "s0-cancel-test"})
    svc.stage0_store.confirm(rec["id"], {"lock": True})
    sid = rec["id"]

    # 7a. Cancel right AFTER _prepare completes and returns, BEFORE _launch_compile runs.
    orig_to_thread = asyncio.to_thread

    async def cancel_after_prepare(func, /, *args, **kwargs):
        await orig_to_thread(func, *args, **kwargs)
        # Simulate task cancellation winning on the event loop tick right after _prepare finished.
        raise asyncio.CancelledError()

    monkeypatch.setattr(http_mod.asyncio, "to_thread", cancel_after_prepare)

    async def run_post_prepare_cancel():
        with pytest.raises(asyncio.CancelledError):
            await svc.stage0_compile(sid, {})

    asyncio.run(run_post_prepare_cancel())
    assert svc.active == {}
    assert svc.stage0_store.get(sid)["compiled_intent_id"] is None
    assert list(root.glob("intent-*")) == []

    # 7b. Exception in _launch_compile also leaves compiled_intent_id None and removes run dir.
    monkeypatch.setattr(http_mod.asyncio, "to_thread", orig_to_thread)
    monkeypatch.setattr(svc, "_launch_compile", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("launch failed")))
    with pytest.raises(RuntimeError, match="launch failed"):
        asyncio.run(svc.stage0_compile(sid, {}))
    assert svc.active == {}
    assert svc.stage0_store.get(sid)["compiled_intent_id"] is None
    assert list(root.glob("intent-*")) == []

    # 7c. Successful launch records compiled_intent_id before returning 202 payload.
    def fake_launch(intent_id, *args, **kwargs):
        svc.active.pop(intent_id, None)

    monkeypatch.setattr(svc, "_launch_compile", fake_launch)
    resp = asyncio.run(svc.stage0_compile(sid, {}))
    assert svc.stage0_store.get(sid)["compiled_intent_id"] == resp["id"]
    assert svc.active == {}


# 8. mark_compiled() PermissionError never starts compile_intent, frees self.active (no 409), deletes dir, keeps compiled_intent_id None
def test_stage0_compile_mark_compiled_failure_never_starts_compile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "s0_mark_fail"
    root.mkdir()
    svc = FactoryIntentService(root, ontology_dir=ONTO_ROOT)
    rec = svc.stage0_store.create_plan({"text": SMOKE_TEXT, "slug": "s0-mark-fail"})
    svc.stage0_store.confirm(rec["id"], {"lock": True})
    sid = rec["id"]

    compile_entered: list[str] = []
    compile_done = asyncio.Event()

    async def tracked_compile(_src, directory, **_kw):
        compile_entered.append(Path(directory).name)
        compile_done.set()
        return {"state": "succeeded"}

    monkeypatch.setattr(intent_compiler, "compile_intent", tracked_compile)

    orig_mark = svc.stage0_store.mark_compiled
    fail_once = {"flag": True}

    def flaky_mark(session_id: str, intent_id: str) -> None:
        if fail_once["flag"]:
            fail_once["flag"] = False
            raise PermissionError("simulated session.json lock failure")
        orig_mark(session_id, intent_id)

    monkeypatch.setattr(svc.stage0_store, "mark_compiled", flaky_mark)

    async def scenario():
        with pytest.raises(HTTPException) as exc_info:
            await svc.stage0_compile(sid, {})
        assert exc_info.value.status_code == 500
        assert compile_entered == [], "compile_intent must never start when mark_compiled fails"
        assert svc.active == {}, "self.active must be cleared so subsequent requests do not receive HTTP 409"
        assert list(root.glob("intent-*")) == [], "orphaned run dir must be removed on mark_compiled failure"
        assert svc.stage0_store.get(sid)["compiled_intent_id"] is None

        # Subsequent compile succeeds (not blocked by bogus HTTP 409) and launches compile_intent.
        ok_resp = await svc.stage0_compile(sid, {})
        await asyncio.wait_for(compile_done.wait(), timeout=5.0)
        task = svc.active.get(ok_resp["id"])
        if task is not None:
            await asyncio.wait_for(task, timeout=5.0)
        assert compile_entered == [ok_resp["id"]]
        assert svc.stage0_store.get(sid)["compiled_intent_id"] == ok_resp["id"]
        assert svc.active == {}

    asyncio.run(scenario())


# 9. so_stage0 omits duplicate "1 GiB" memory_limit option when cap_gib <= 2.0
@pytest.mark.parametrize("cap_gib,expected_ids", [(0.5, ["1 GiB"]), (2.0, ["1 GiB"]), (10.0, ["9 GiB", "1 GiB"])])
def test_so_stage0_omits_duplicate_1gib_option_for_small_pools(cap_gib: float, expected_ids: list[str]):
    target = {
        "default_pool": "mem0",
        "pool_capacity_bytes": int(cap_gib * so_stage0.GIB),
        "doc": {"contract": {"requirements": []}},
    }
    collected: list[dict[str, Any]] = []
    qctx = so_stage0._QuestionContext(
        zh=False, answers={}, host_paths=[],
        resolution=so_stage0.so_binding.TargetResolution(status="resolved", target=target),
        catalog={}, bare_items=[], conflicts=[], advisor_options=[],
        need_advisor_confirmation=False, eff_streaming=True, eff_mem="16 GiB", eff_ctx=None,
        eff_mode="improve", eff_safety="L2_greedy_exact", has_explicit_mem=True, harness_has_quality=True,
    )
    so_stage0._collect_target_questions(qctx, lambda q, _r: collected.append(q))
    mem_q = next(q for q in collected if q["id"] == "memory_limit")
    ids = [opt["id"] for opt in mem_q["options"]]
    assert ids == expected_ids
    assert len(ids) == len(set(ids))


# 10. intent_compiler.compile_intent fails cleanly on malformed or non-mapping verified contract.yaml
@pytest.mark.parametrize("bad_contract,needle", [("{broken: [yaml", "unreadable"), ("- list\n- not-map\n", "YAML mapping")])
def test_intent_compiler_malformed_contract_yaml_fails_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_contract: str, needle: str,
):
    monkeypatch.setattr(intent_compiler, "doctor", lambda **_kw: {"ready": True, "output": "ok"})
    monkeypatch.setattr(intent_compiler, "validate_repositories", lambda *a, **kw: None)
    monkeypatch.setattr(intent_compiler, "inspect_node_types", lambda *a, **kw: "")
    run_dir = tmp_path / "c_run_bad_contract"

    def fake_cli(args, *, onto, timeout):
        run_dir.mkdir(parents=True, exist_ok=True)
        cmd = args[0]
        if cmd == "ground":
            (run_dir / "ground.yaml").write_text("request:\n  description: hello\nnode_types_menu: []\n", encoding="utf-8")
            (run_dir / "meta.json").write_text('{"request_id": "req-1"}', encoding="utf-8")
        elif cmd == "verify":
            (run_dir / "contract.yaml").write_text(bad_contract, encoding="utf-8")
            (run_dir / "check.txt").write_text("0 findings\n", encoding="utf-8")
        return subprocess.CompletedProcess(args, 0, stdout="ok", stderr="")

    async def fake_invoke(_prompt: str, _system: str) -> dict[str, str]:
        return {"text": "```yaml\nschema: intent.decision/1\nrequest_id: req-1\n```"}

    monkeypatch.setattr(intent_compiler, "_run_cli", fake_cli)
    res = asyncio.run(intent_compiler.compile_intent("hello", run_dir, ontology_dir=ONTO_ROOT, invoke=fake_invoke, rounds=1))
    assert res["state"] == "failed"
    assert "contract.yaml" in res["error"]
    assert needle in res["error"]


def _make_locked_stage0_service(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str = "s0_mark_cancel",
) -> tuple[Path, FactoryIntentService, str, list[str]]:
    root = tmp_path / name
    root.mkdir()
    svc = FactoryIntentService(root, ontology_dir=ONTO_ROOT)
    rec = svc.stage0_store.create_plan({"text": SMOKE_TEXT, "slug": name.replace("_", "-")})
    svc.stage0_store.confirm(rec["id"], {"lock": True})
    compile_entered: list[str] = []

    async def tracked_compile(_src, directory, **_kw):
        compile_entered.append(Path(directory).name)
        return {"state": "succeeded"}

    monkeypatch.setattr(intent_compiler, "compile_intent", tracked_compile)
    return root, svc, rec["id"], compile_entered


# 11. Cancellation BEFORE worker enters mark_compiled skips session.json write completely
def test_stage0_compile_cancel_before_mark_compiled_skips_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    root, svc, sid, compile_entered = _make_locked_stage0_service(tmp_path, monkeypatch, "s0_cancel_pre")
    orig_mark = svc.stage0_store.mark_compiled
    orig_to_thread = asyncio.to_thread
    worker_ready = threading.Event()
    release_worker = threading.Event()
    worker_done = threading.Event()
    mark_calls: list[str] = []
    call_idx = 0

    def spy_mark(session_id: str, intent_id: str) -> str | None:
        mark_calls.append(intent_id)
        return orig_mark(session_id, intent_id)

    async def gate_before_commit(func, /, *args, **kwargs):
        nonlocal call_idx
        call_idx += 1
        if call_idx == 2:
            def gated():
                worker_ready.set()
                release_worker.wait(timeout=5.0)
                try:
                    return func(*args, **kwargs)
                finally:
                    worker_done.set()

            return await orig_to_thread(gated)
        return await orig_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(svc.stage0_store, "mark_compiled", spy_mark)
    monkeypatch.setattr(http_mod.asyncio, "to_thread", gate_before_commit)

    async def scenario():
        task = asyncio.create_task(svc.stage0_compile(sid, {}))
        assert await orig_to_thread(worker_ready.wait, 5.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert svc.active == {}
        assert list(root.glob("intent-*")) == []
        release_worker.set()

    asyncio.run(scenario())
    assert worker_done.wait(timeout=5.0)
    assert mark_calls == [], "cancelled worker must skip mark_compiled completely"
    assert compile_entered == []
    assert svc.active == {}
    assert list(root.glob("intent-*")) == []
    assert svc.stage0_store.get(sid)["compiled_intent_id"] is None


# 12. Cancellation WHILE mark_compiled holds mark_lock waits for commit and rolls back dangling compiled_intent_id
def test_stage0_compile_cancel_during_mark_compiled_rolls_back_dangling_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    root, svc, sid, compile_entered = _make_locked_stage0_service(tmp_path, monkeypatch, "s0_cancel_mid")
    orig_mark = svc.stage0_store.mark_compiled
    orig_unmark = svc.stage0_store.unmark_compiled
    orig_to_thread = asyncio.to_thread
    in_mark = threading.Event()
    release_mark = threading.Event()
    written_ids: list[str] = []
    unmark_obs: list[tuple[int, bool]] = []
    call_idx = 0

    def slow_mark(session_id: str, intent_id: str) -> str | None:
        prev = orig_mark(session_id, intent_id)
        written_ids.append(intent_id)
        in_mark.set()
        release_mark.wait(timeout=5.0)
        return prev

    def spy_unmark(session_id: str, intent_id: str, *, restore_intent_id: str | None = None) -> bool:
        unmark_obs.append((threading.get_ident(), intent_id in svc.active))
        return orig_unmark(session_id, intent_id, restore_intent_id=restore_intent_id)

    async def release_on_cancel(func, /, *args, **kwargs):
        nonlocal call_idx
        call_idx += 1
        if call_idx == 2:
            try:
                return await orig_to_thread(func, *args, **kwargs)
            except asyncio.CancelledError:
                release_mark.set()
                raise
        return await orig_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(svc.stage0_store, "mark_compiled", slow_mark)
    monkeypatch.setattr(svc.stage0_store, "unmark_compiled", spy_unmark)
    monkeypatch.setattr(http_mod.asyncio, "to_thread", release_on_cancel)

    loop_tid: list[int] = []

    async def scenario():
        loop_tid.append(threading.get_ident())
        task = asyncio.create_task(svc.stage0_compile(sid, {}))
        assert await orig_to_thread(in_mark.wait, 5.0)
        assert len(written_ids) == 1 and written_ids[0].startswith("intent-")
        assert svc.stage0_store.get(sid)["compiled_intent_id"] == written_ids[0]
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert len(unmark_obs) == 1
    assert unmark_obs[0][0] != loop_tid[0], "rollback must run off the event loop"
    assert unmark_obs[0][1] is True, "self.active must stay reserved until rollback finishes"
    assert compile_entered == []
    assert svc.active == {}
    assert list(root.glob("intent-*")) == []
    assert svc.stage0_store.get(sid)["compiled_intent_id"] is None


# 13. Cancellation right AFTER mark_compiled commits rolls back to None and later restores prior valid compiled_intent_id
def test_stage0_compile_cancel_post_commit_restores_prior_compiled_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    root, svc, sid, compile_entered = _make_locked_stage0_service(tmp_path, monkeypatch, "s0_cancel_post")
    orig_to_thread = asyncio.to_thread
    saw_committed: list[str | None] = []
    state = {"call_idx": 0}

    async def cancel_after_commit(func, /, *args, **kwargs):
        state["call_idx"] += 1
        res = await orig_to_thread(func, *args, **kwargs)
        if state["call_idx"] == 2:
            saw_committed.append(svc.stage0_store.get(sid)["compiled_intent_id"])
            raise asyncio.CancelledError()
        return res

    async def scenario():
        monkeypatch.setattr(http_mod.asyncio, "to_thread", cancel_after_commit)
        with pytest.raises(asyncio.CancelledError):
            await svc.stage0_compile(sid, {})
        assert len(saw_committed) == 1 and saw_committed[0] is not None
        assert compile_entered == []
        assert svc.active == {}
        assert list(root.glob("intent-*")) == []
        assert svc.stage0_store.get(sid)["compiled_intent_id"] is None

        # Session stays cleanly compilable after cancellation rollback.
        monkeypatch.setattr(http_mod.asyncio, "to_thread", orig_to_thread)
        ok_resp = await svc.stage0_compile(sid, {})
        active_task = svc.active.get(ok_resp["id"])
        if active_task is not None:
            await asyncio.wait_for(active_task, timeout=5.0)
        assert compile_entered == [ok_resp["id"]]
        assert (root / ok_resp["id"]).is_dir()
        assert svc.stage0_store.get(sid)["compiled_intent_id"] == ok_resp["id"]
        assert svc.active == {}

        # Cancelled subsequent re-compile restores the prior valid compiled_intent_id.
        state["call_idx"] = 0
        monkeypatch.setattr(http_mod.asyncio, "to_thread", cancel_after_commit)
        with pytest.raises(asyncio.CancelledError):
            await svc.stage0_compile(sid, {})
        assert len(saw_committed) == 2 and saw_committed[1] != ok_resp["id"]
        assert svc.stage0_store.get(sid)["compiled_intent_id"] == ok_resp["id"]
        assert [p.name for p in root.glob("intent-*")] == [ok_resp["id"]]
        assert compile_entered == [ok_resp["id"]]
        assert svc.active == {}

    asyncio.run(scenario())

    # unmark_compiled returns False cleanly when session.json is missing while session dir still exists.
    (svc.stage0_store.base_dir / sid / "session.json").unlink()
    assert svc.stage0_store.unmark_compiled(sid, "intent-20261208T120000Z-aaaaaa") is False

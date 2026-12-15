"""End-to-end verification & seeded negative controls for Granite-4.0-H-Tiny on Bluezone (bluezone-sm89)."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import jsonschema
import pytest
import yaml

from jiuwenswarm.factory import ai_planner, intent_compiler, plan_compile, plan_ir, requirements as req
from jiuwenswarm.factory.cockpit_adapters import ContinuousRunController
from jiuwenswarm.gateway.channel_manager.web.factory_intent_http import (
    FactoryIntentService,
    attach_intent_routes,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
ONTO_ROOT = REPO_ROOT / "system-ontology"
TOOLS_DIR = ONTO_ROOT / "tools"
COMPILER_DIR = ONTO_ROOT / "compiler"
COMPILER_CLI = COMPILER_DIR / "intent_compile.py"
SCRIPTS_DIR = COMPILER_DIR / "scripts"
CHECK_CORE = SCRIPTS_DIR / "check_core.py"
PRELOAD = COMPILER_DIR / "examples" / "muse-nvfp4-preload"

for _p in (TOOLS_DIR, SCRIPTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import assemble_core as asm  # noqa: E402
import sheet_core as sheet  # noqa: E402
import so_binding  # noqa: E402
import so_catalog  # noqa: E402
import so_check  # noqa: E402
import so_security  # noqa: E402
import so_stage0  # noqa: E402

GRANITE_PROMPT = (
    "Optimize our llama.cpp inference engine for Granite-4.0-H-Tiny on Bluezone "
    "(bluezone-sm89, 2\u00d7 RTX 4080 SUPER) to maximize decode throughput while minimizing "
    "peak VRAM and preserving greedy output parity on lossless f16 KV cache "
    "(and output quality on quantized KV cache). Keep every optimization off by default "
    "behind opt-in switches, run up to 64 deliveries across Compute, Data, and Runtime "
    "combinations, and start from baseline llama.cpp."
)
GRANITE_TARGET = "spec/granite-4.0-h-tiny-on-bluezone-sm89/target"
MUSE_TARGET = "spec/muse-spark-open-on-dgx-spark/target"
STOCK_REV = "9048bad8d6e3a0f9f1726e238e451181c7e02613"
ORIGIN = {"Origin": "http://testserver"}
PREFIX = "/api/factory/intent"

_CLI_ENV = {
    **os.environ,
    "PYTHONDONTWRITEBYTECODE": "1",
    "PYTHONIOENCODING": "utf-8",
    "PYTHONUTF8": "1",
}


def _run_py(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", *args],
        cwd=str(cwd or REPO_ROOT),
        env=_CLI_ENV,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )


def _load_yaml(path: Path) -> Any:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _write_yaml(path: Path, data: Any) -> None:
    path.write_text(req.dump_yaml(data), encoding="utf-8", newline="\n")


def _client(tmp_path: Path, invoke=None) -> TestClient:
    app = FastAPI()
    attach_intent_routes(
        app,
        FactoryIntentService(tmp_path, ontology_dir=ONTO_ROOT, invoke=invoke),
    )
    return TestClient(app)


@pytest.fixture(autouse=True)
def isolated_studio_discovery(monkeypatch):
    from jiuwenswarm.gateway.channel_manager.web import production_studio

    monkeypatch.setattr(production_studio, 'settings', lambda: None)


def _granite_spec_info() -> tuple[dict[str, Any], str, str, list[str], bool]:
    ws = so_check.Workspace(ONTO_ROOT)
    spec = ws.objects[GRANITE_TARGET]
    reqs = spec["contract"]["requirements"]
    decode_rid = next(r["id"] for r in reqs if r.get("quantity") == "decode_rate")
    peak_rid = next(r["id"] for r in reqs if r.get("quantity") == "peak_memory")
    other_rids = [r["id"] for r in reqs if r["id"] not in {decode_rid, peak_rid}]
    allowed = spec["contract"].get("allowed_transformations")
    allowed_unset = (
        allowed == "UNSET"
        or (isinstance(allowed, dict) and allowed.get("value") == "UNSET")
        or allowed is None
    )
    return spec, decode_rid, peak_rid, other_rids, allowed_unset


def _build_granite_improve_decision(
    request_id: str,
    *,
    decode_rid: str,
    peak_rid: str,
    other_rids: list[str],
    allowed_unset: bool,
    dual_kv: bool = True,
    include_opt_off: bool = True,
    relied_on_parts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    def _output_verdict(rule_text: str, instrument: str) -> dict[str, Any]:
        if allowed_unset:
            return {
                "withheld": "U-allowed",
                "until_then": "report",
                "rule_once_decided": rule_text,
                "instrument": instrument,
            }
        return {"rule": rule_text, "instrument": instrument}

    obligations: list[dict[str, Any]] = [
        {
            "id": "O1",
            "form": "provide",
            "statement": "Declare which llama.cpp engine node types were changed for the Granite-4.0-H-Tiny CDR optimizations.",
            "from": {"origin": "kind", "item": "DECLARE"},
            "deliverable": {"kind": "description"},
            "judged_by": "inspection",
            "verdict": {
                "rule": "Change description passes ontology validation and lists every touched engine node type.",
                "instrument": "ontology validator",
            },
        },
        {
            "id": "O2",
            "form": "provide",
            "statement": "Provide source patch against baseline llama.cpp with every optimization kept off by default behind opt-in switches.",
            "from": {"origin": "kind", "item": "IMPLEMENT"},
            "deliverable": {"kind": "source_change"},
            "arms": ["candidate"],
            "judged_by": "inspection",
            "verdict": {
                "rule": "Patch applies cleanly to baseline llama.cpp and preserves default-off opt-in gating.",
                "instrument": "git apply and diff inspector",
            },
            "depends_on": ["O1"],
        },
        {
            "id": "O3",
            "form": "provide",
            "statement": f"Collect comparable per-arm evidence on bluezone-sm89 covering {decode_rid} and {peak_rid}.",
            "from": {"origin": "kind", "item": "EVIDENCE"},
            "deliverable": {"kind": "evidence", "per_arm": True, "verifies": [decode_rid, peak_rid]},
            "arms": ["stock", "candidate"],
            "judged_by": "inspection",
            "verdict": {
                "rule": "Per-arm evidence files pass ontology validation and record resolved settings and measured outcomes.",
                "instrument": "ontology validator and bluezone benchmark harness",
            },
            "depends_on": ["O2"],
        },
        {
            "id": "O4",
            "form": "bound",
            "statement": f"Opt-in candidate achieves strictly higher {decode_rid} than baseline stock arm on bluezone-sm89.",
            "from": {"origin": "target_requirement", "requirement": decode_rid, "as": "aim"},
            "observe": f"{decode_rid} across stock and candidate arms",
            "bound": {
                "relation": "above_ref",
                "basis": "relative_to_ref",
                "quantity": "decode_rate",
                "against": "stock",
            },
            "arms": ["candidate", "stock"],
            "judged_by": "measurement",
            "verdict": {
                "rule": "Candidate decode throughput exceeds stock beyond repeatability spread.",
                "instrument": "bluezone decode benchmark harness",
            },
            "depends_on": ["O3", "N-baseline"],
        },
        {
            "id": "O5",
            "form": "bound",
            "statement": f"Opt-in candidate achieves strictly lower {peak_rid} than baseline stock arm on bluezone-sm89.",
            "from": {"origin": "target_requirement", "requirement": peak_rid, "as": "aim"},
            "observe": f"{peak_rid} via nvidia_smi_sampled_process_vram across stock and candidate arms",
            "bound": {
                "relation": "below_ref",
                "basis": "relative_to_ref",
                "quantity": "peak_memory",
                "against": "stock",
            },
            "arms": ["candidate", "stock"],
            "judged_by": "measurement",
            "verdict": {
                "rule": "Candidate peak VRAM stays strictly below stock beyond repeatability spread.",
                "instrument": "nvidia_smi_sampled_process_vram sampler",
            },
            "depends_on": ["O3", "N-baseline"],
        },
        {
            "id": "O6",
            "form": "bound",
            "statement": "Enabling opt-in switches activates the Compute, Data, and Runtime optimizations relative to stock.",
            "from": {
                "origin": "kind",
                "item": "OPT-ON",
                "quote": "Keep every optimization off by default behind opt-in switches",
            },
            "observe": "activation telemetry and throughput delta when opt-in switches are enabled",
            "bound": {"relation": "holds", "basis": "absolute"},
            "arms": ["candidate", "stock"],
            "judged_by": "comparison",
            "verdict": {
                "rule": "Opt-in switches activate the requested optimization path and report active telemetry.",
                "instrument": "bluezone activation comparator",
            },
            "depends_on": ["O3", "N-baseline"],
        },
    ]
    if include_opt_off:
        obligations.append(
            {
                "id": "O7",
                "form": "invariant",
                "statement": "With all opt-in switches left at default off, candidate matches baseline stock greedy output.",
                "from": {"origin": "kind", "item": "OPT-OFF"},
                "observe": "default-off greedy output tokens against baseline stock",
                "arms": ["candidate", "stock"],
                "judged_by": "comparison",
                "verdict": {
                    "rule": "Default-off candidate matches baseline stock greedy tokens bit-for-bit.",
                    "instrument": "deterministic token comparator",
                },
                "depends_on": ["O3", "N-baseline"],
            }
        )

    obligations.append(
        {
            "id": "O8",
            "form": "invariant",
            "statement": "Lossless f16 KV cache arms preserve greedy output parity bit-for-bit against baseline stock.",
            "from": {"origin": "output_level"},
            "observe": "lossless f16 KV cache greedy token stream across stock and candidate arms",
            "arms": ["stock", "candidate"],
            "level": "bit_exact",
            "judged_by": "comparison",
            "verdict": _output_verdict(
                "Lossless f16 KV cache greedy token stream matches baseline stock bit-for-bit.",
                "f16 KV greedy parity comparator",
            ),
            "depends_on": ["O3", "N-baseline"],
        }
    )
    if dual_kv:
        obligations.append(
            {
                "id": "O9",
                "form": "invariant",
                "statement": "Quantized KV cache arms preserve output quality without regressing below the target floor.",
                "from": {"origin": "output_level"},
                "observe": "quantized KV cache output quality evaluation across stock and candidate arms",
                "arms": ["stock", "candidate"],
                "level": "approximate",
                "judged_by": "comparison",
                "verdict": _output_verdict(
                    "Quantized KV cache outputs meet the target output quality non-regression floor.",
                    "quantized KV quality evaluator",
                ),
                "depends_on": ["O3", "N-baseline"],
            }
        )

    return {
        "schema": "intent.decision/1",
        "request_id": request_id,
        "written_by": {"agent": "granite-bluezone-test-suite", "instructions": "SKILL.md"},
        "objective": {
            "kind": "improve",
            "in_target_terms": {
                "requirements": [decode_rid, peak_rid],
                "optional": True,
            },
            "features": [
                {
                    "name": "granite_cdr_opt_pack",
                    "default_on": False,
                    "opt_in": "--granite-cdr-opt",
                }
            ],
            "because": ["M1"],
        },
        "scope": {"parts": list(relied_on_parts or [])},
        "arms": {
            "list": [
                {
                    "id": "stock",
                    "role": "stock",
                    "is": "Baseline llama.cpp at pinned revision 9048bad8 on bluezone-sm89.",
                    "settings": "Unmodified baseline llama.cpp on 2x RTX 4080 SUPER with greedy sampling.",
                },
                {
                    "id": "candidate",
                    "role": "candidate",
                    "from": "stock",
                    "is": "Candidate llama.cpp variant with default-off opt-in CDR optimizations.",
                    "settings": "Opt-in CDR variant enabled across f16 KV and quantized KV regimes with greedy sampling.",
                },
            ],
            "held_equal": [
                "Identical bluezone-sm89 (2x RTX 4080 SUPER) CUDA 13.2 runtime, Granite-4.0-H-Tiny checkpoint, and prompts.",
            ],
        },
        "not_observed": [
            {"requirement": rid, "because": "Tracked separately outside the primary decode/VRAM dual-aim pair."}
            for rid in other_rids
        ],
        "obligations": obligations,
    }


def test_ontology_validate_and_granite_bluezone_target_spec():
    v_proc = _run_py(str(TOOLS_DIR / "so_check.py"), "--root", str(ONTO_ROOT), "validate")
    assert v_proc.returncode == 0, v_proc.stdout + v_proc.stderr

    c_proc = _run_py(str(TOOLS_DIR / "so_check.py"), "--root", str(ONTO_ROOT), "check", GRANITE_TARGET)
    assert c_proc.returncode == 0, c_proc.stdout + c_proc.stderr

    diag = so_stage0.check_spec_json(ONTO_ROOT, GRANITE_TARGET)
    assert diag["exit_code"] == 0, diag
    assert diag["blocking_issues"] == [], diag["blocking_issues"]

    ws = so_check.Workspace(ONTO_ROOT)
    assert "hw/bluezone-sm89" in ws.objects
    assert "env/bluezone-sm89-cuda132" in ws.objects
    assert "model/granite-4.0-h-tiny" in ws.objects
    assert "model/granite-4.0-h-tiny-q2-k" in ws.objects
    assert "bluezone-sm89" in ws.objects
    assert GRANITE_TARGET in ws.objects

    spec = ws.objects[GRANITE_TARGET]
    assert spec["given"] == {
        "model": "model/granite-4.0-h-tiny",
        "hardware": "hw/bluezone-sm89",
        "environment": "env/bluezone-sm89-cuda132",
    }
    quantities = {r.get("quantity") for r in spec["contract"]["requirements"]}
    assert {"decode_rate", "peak_memory"} <= quantities

    spec_blob = json.dumps(spec, ensure_ascii=False).lower()
    assert "f16" in spec_blob and "quantized" in spec_blob

    # Profile support and planner compatibility
    assert "bluezone-sm89" in so_catalog.PLANNER_SUPPORTED_PROFILES
    so_catalog.clear_catalog_cache()
    plan = so_stage0.build_stage0_plan(GRANITE_PROMPT, onto_dir=ONTO_ROOT)
    assert plan["system_facts"]["target"] == GRANITE_TARGET
    assert plan["system_facts"]["planner_seam"]["planner_compatible"] is True

    # Zero local OS paths across all Bluezone/Granite ontology YAML files
    new_yamls = [
        ONTO_ROOT / "examples" / "given" / "bluezone-sm89.yaml",
        ONTO_ROOT / "examples" / "given" / "model-granite-4.0-h-tiny.yaml",
        ONTO_ROOT / "examples" / "specs" / "granite-4.0-h-tiny-on-bluezone-sm89.target.yaml",
    ]
    for path in new_yamls:
        assert path.is_file(), f"missing ontology file {path}"
        text = path.read_text(encoding="utf-8")
        assert so_security.find_host_paths(text) == [], f"host path found in {path}"


def test_so_binding_granite_bluezone_and_fail_closed_negative_controls(tmp_path: Path):
    ws = so_check.Workspace(ONTO_ROOT)
    catalog = so_binding.build_binding_catalog(ws)

    # Positive: full prompt, concise Granite+Bluezone, and Q4_K_M resolve to quant-agnostic Granite target;
    # Q2_K resolves to the Q2_K-pinned bluezone-sm89 target.
    for prompt, expected_tid in (
        (GRANITE_PROMPT, GRANITE_TARGET),
        ("Optimize Granite-4.0-H-Tiny on Bluezone (bluezone-sm89, 2x RTX 4080 SUPER)", GRANITE_TARGET),
        ("Optimize llama.cpp for Granite-4.0-H-Tiny Q4_K_M with F16 KV on Bluezone", GRANITE_TARGET),
        ("Optimize llama.cpp for Granite-4.0-H-Tiny Q2_K with F16 KV on Bluezone", "bluezone-sm89"),
    ):
        res = so_binding.resolve_target_binding(prompt, {}, {}, catalog, default_target_id=MUSE_TARGET)
        assert res.status == "resolved", (prompt, res)
        assert res.target is not None and res.target["id"] == expected_tid
        assert res.to_clarification() is None

    # Seeded negative controls: unknown model without \d+[bm] AND hardware mismatches must NOT fall back to default_ok
    for label, prompt in (
        ("unknown-tiny-model-no-hw", "Optimize FakeModel-9.0-Tiny inference throughput"),
        ("unknown-tiny-model-bluezone", "Optimize FakeModel-9.0-Tiny on Bluezone (2x RTX 4080 SUPER)"),
        ("muse-on-bluezone", "Optimize Muse-Spark-Open on Bluezone (bluezone-sm89, 2x RTX 4080 SUPER)"),
        ("granite-on-spark", "Optimize Granite-4.0-H-Tiny on DGX Spark"),
        ("mimo-on-bluezone", "Optimize MiMo-V2.6-Flash-MOPD MXFP4 on Bluezone"),
        ("unmatched-hw-only", "Optimize llama.cpp decode throughput on RTX 4080 SUPER"),
    ):
        res = so_binding.resolve_target_binding(prompt, {}, {}, catalog, default_target_id=MUSE_TARGET)
        assert res.status != "default_ok", (label, res)
        assert res.target is None, (label, res)
        clar = res.to_clarification()
        assert clar is not None and clar["disposition"] == "clarification", (label, clar)

    # CLI ground also fails closed with exit 2 and writes no files on mismatched hardware
    bad_dir = tmp_path / "hw_mismatch_cli"
    proc = _run_py(
        str(COMPILER_CLI),
        "ground",
        "--text",
        "Optimize Granite-4.0-H-Tiny on DGX Spark",
        "--out-dir",
        str(bad_dir),
    )
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert json.loads(proc.stderr)["disposition"] == "clarification"
    assert not (bad_dir / "ground.yaml").exists()
    assert not (bad_dir / "meta.json").exists()


def test_delivery_bounds_1_to_4096_across_cli_schema_http_and_planner(tmp_path: Path):
    # 1. Compiler CLI ground: 1..64 with dimension_shape, 1..4096, delivery-count=4096
    w64 = tmp_path / "cli_64"
    p64 = _run_py(
        str(COMPILER_CLI),
        "ground",
        "--text",
        GRANITE_PROMPT,
        "--min-deliveries",
        "1",
        "--max-deliveries",
        "64",
        "--dimension-shape",
        "4x4x4",
        "--delivery-mode",
        "source_only",
        "--out-dir",
        str(w64),
    )
    assert p64.returncode == 0, p64.stdout + p64.stderr
    g64 = _load_yaml(w64 / "ground.yaml")["grounding"]
    assert g64["delivery"]["min_deliveries"] == 1
    assert g64["delivery"]["max_deliveries"] == 64
    ec64 = g64.get("execution_constraints") or {}
    assert ec64.get("dimension_shape") in ("4x4x4", {"C": 4, "D": 4, "R": 4}), ec64

    w4096 = tmp_path / "cli_4096"
    p4096 = _run_py(
        str(COMPILER_CLI),
        "ground",
        "--text",
        GRANITE_PROMPT,
        "--min-deliveries",
        "1",
        "--max-deliveries",
        "4096",
        "--out-dir",
        str(w4096),
    )
    assert p4096.returncode == 0, p4096.stdout + p4096.stderr
    assert _load_yaml(w4096 / "ground.yaml")["grounding"]["delivery"]["max_deliveries"] == 4096

    w_cnt = tmp_path / "cli_cnt_4096"
    p_cnt = _run_py(
        str(COMPILER_CLI),
        "ground",
        "--text",
        GRANITE_PROMPT,
        "--delivery-count",
        "4096",
        "--out-dir",
        str(w_cnt),
    )
    assert p_cnt.returncode == 0, p_cnt.stdout + p_cnt.stderr

    # CLI negative controls: 0, 4097, min > max leave no partial output dir and no Traceback
    for label, flags in (
        ("max-4097", ["--max-deliveries", "4097"]),
        ("min-0", ["--min-deliveries", "0", "--max-deliveries", "64"]),
        ("cnt-0", ["--delivery-count", "0"]),
        ("cnt-4097", ["--delivery-count", "4097"]),
        ("min-gt-max", ["--min-deliveries", "10", "--max-deliveries", "5"]),
    ):
        bad_out = tmp_path / f"cli_bad_{label}"
        proc = _run_py(str(COMPILER_CLI), "ground", "--text", GRANITE_PROMPT, *flags, "--out-dir", str(bad_out))
        assert proc.returncode != 0, (label, proc.stdout, proc.stderr)
        assert "Traceback" not in proc.stderr, (label, proc.stderr)
        assert not (bad_out / "ground.yaml").exists()

    # 2. intent_compiler.compile_options()
    ok_opts = intent_compiler.compile_options(
        {"min_deliveries": 1, "max_deliveries": 64, "dimension_shape": "4x4x4"},
        ontology_dir=ONTO_ROOT,
    )
    assert ok_opts["min_deliveries"] == 1 and ok_opts["max_deliveries"] == 64
    assert intent_compiler.compile_options({"max_deliveries": 4096}, ontology_dir=ONTO_ROOT)["max_deliveries"] == 4096
    assert intent_compiler.compile_options({"delivery_count": 4096}, ontology_dir=ONTO_ROOT)["delivery_count"] == 4096
    for bad_opts in (
        {"min_deliveries": 0},
        {"max_deliveries": 4097},
        {"delivery_count": 4097},
        {"min_deliveries": 65, "max_deliveries": 64},
        {"min_deliveries": True},
        {"max_deliveries": False},
        {"max_deliveries": 64.0},
        {"min_deliveries": 1.5},
        {"dimension_shape": "/etc/passwd"},
        {"parent_winner": {"path": "/etc/passwd"}},
    ):
        with pytest.raises(ValueError):
            intent_compiler.compile_options(bad_opts, ontology_dir=ONTO_ROOT)

    # 3. HTTP POST /api/factory/intent/runs
    async def stop_after_ground(prompt: str, system: str):
        raise RuntimeError("fixture stopped after grounding")

    http_root = tmp_path / "http_runs"
    http_root.mkdir()
    with _client(http_root, invoke=stop_after_ground) as client:
        before = set(http_root.iterdir())
        for bad_body in (
            {"text": GRANITE_PROMPT, "max_deliveries": 4097},
            {"text": GRANITE_PROMPT, "min_deliveries": 0, "max_deliveries": 64},
            {"text": GRANITE_PROMPT, "min_deliveries": 65, "max_deliveries": 64},
            {"text": GRANITE_PROMPT, "max_deliveries": True},
            {"text": GRANITE_PROMPT, "max_deliveries": 64.0},
            {"text": GRANITE_PROMPT, "delivery_count": 4097},
        ):
            r_bad = client.post(f"{PREFIX}/runs", json=bad_body, headers=ORIGIN)
            assert r_bad.status_code == 400, (bad_body, r_bad.status_code, r_bad.text)
            assert set(http_root.iterdir()) == before

        r_ok = client.post(
            f"{PREFIX}/runs",
            json={
                "text": GRANITE_PROMPT,
                "min_deliveries": 1,
                "max_deliveries": 64,
                "dimension_shape": "4x4x4",
                "delivery_mode": "source_only",
            },
            headers=ORIGIN,
        )
        assert r_ok.status_code == 202, r_ok.text
        rid = r_ok.json()["id"]
        detail: dict[str, Any] = {}
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            detail = client.get(f"{PREFIX}/runs/{rid}").json()
            if detail["status"]["state"] not in {"pending", "running"}:
                break
            time.sleep(0.1)
        assert detail.get("ground_yaml"), detail.get("status")
        g_http = yaml.safe_load(detail["ground_yaml"])["grounding"]
        assert g_http["delivery"]["min_deliveries"] == 1
        assert g_http["delivery"]["max_deliveries"] == 64

        r_4096 = client.post(
            f"{PREFIX}/runs",
            json={"text": GRANITE_PROMPT, "min_deliveries": 1, "max_deliveries": 4096},
            headers=ORIGIN,
        )
        assert r_4096.status_code == 202, r_4096.text
        rid_4096 = r_4096.json()["id"]
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if client.get(f"{PREFIX}/runs/{rid_4096}").json()["status"]["state"] not in {"pending", "running"}:
                break
            time.sleep(0.1)

    # 4. requirements.delivery_problems()
    assert req.delivery_problems({"delivery": {"min_deliveries": 1, "max_deliveries": 64}}) == []
    assert req.delivery_problems({"delivery": {"min_deliveries": 1, "max_deliveries": 4096}}) == []
    assert req.delivery_problems({"delivery": {"min_deliveries": 4096, "max_deliveries": 4096}}) == []
    for bad_deliv in (
        {"min_deliveries": 0},
        {"max_deliveries": 4097},
        {"min_deliveries": 4097},
        {"min_deliveries": 10, "max_deliveries": 5},
        {"min_deliveries": True},
        {"max_deliveries": 64.0},
    ):
        assert req.delivery_problems({"delivery": bad_deliv}), f"expected rejection for {bad_deliv}"

    # 5. plan_compile.expand_multi_deliver_ir() rejects counts exceeding plan_ir.MAX_STEPS
    sample_ir = {
        "format": plan_ir.FORMAT,
        "steps": [
            {"id": "inspect_engine", "kind": "inspect", "objective": "Inspect baseline.", "depends_on": []},
            {"id": "integrate_opt", "kind": "integrate", "objective": "Apply opt.", "depends_on": ["inspect_engine"]},
            {"id": "deliver_opt", "kind": "deliver", "objective": "Deliver.", "depends_on": ["integrate_opt"]},
        ],
    }
    small = plan_compile.expand_multi_deliver_ir(sample_ir, delivery_count=4)
    assert len([s for s in small["steps"] if s["kind"] == "deliver"]) == 4
    assert len(small["steps"]) <= plan_ir.MAX_STEPS
    for too_many in (64, 4096):
        with pytest.raises(ValueError):
            plan_compile.expand_multi_deliver_ir(sample_ir, delivery_count=too_many)

    # 6. Cockpit ContinuousRunController deliveries_per_run 1..4096
    ctrl = ContinuousRunController(iteration_runner=lambda _c, _i, _s: {"status": "completed"})
    for valid_n in (64, 4096):
        c_ok = ctrl.start_campaign({
            "prompt": GRANITE_PROMPT,
            "target_profile": "bluezone-sm89",
            "iterations_k": 1,
            "deliveries_per_run": valid_n,
        })
        ctrl.wait_for_campaign(c_ok["campaign_id"], timeout=5.0)
        assert c_ok["deliveries_per_run"] == valid_n
    for bad_n in (0, 4097):
        with pytest.raises(ValueError):
            ctrl.start_campaign({
                "prompt": GRANITE_PROMPT,
                "target_profile": "bluezone-sm89",
                "iterations_k": 1,
                "deliveries_per_run": bad_n,
            })


def test_granite_bluezone_opt_in_dual_aim_dual_kv_contract_e2e(tmp_path: Path):
    _, decode_rid, peak_rid, other_rids, allowed_unset = _granite_spec_info()
    work = tmp_path / "granite_e2e"
    req_file = tmp_path / "granite_req.json"
    req_file.write_text(
        json.dumps(
            {
                "origin": "test-granite-bluezone",
                "description": GRANITE_PROMPT,
                "target": {"model": "Granite-4.0-H-Tiny", "hardware": "Bluezone (bluezone-sm89, 2x RTX 4080 SUPER)"},
                "source": {"repository": "https://github.com/ggml-org/llama.cpp", "revision": STOCK_REV},
                "features": [
                    {"name": "granite_cdr_opt_pack", "default_on": False, "opt_in": "--granite-cdr-opt"},
                ],
            }
        ),
        encoding="utf-8",
    )

    grd = _run_py(
        str(COMPILER_CLI),
        "ground",
        "--input",
        str(req_file),
        "--id",
        "granite-bluezone-cdr",
        "--delivery-mode",
        "source_only",
        "--min-deliveries",
        "1",
        "--max-deliveries",
        "64",
        "--dimension-shape",
        "4x4x4",
        "--out-dir",
        str(work),
    )
    assert grd.returncode == 0, grd.stdout + grd.stderr
    meta = json.loads((work / "meta.json").read_text(encoding="utf-8"))
    assert meta["target"] == GRANITE_TARGET

    dec = _build_granite_improve_decision(
        "granite-bluezone-cdr",
        decode_rid=decode_rid,
        peak_rid=peak_rid,
        other_rids=other_rids,
        allowed_unset=allowed_unset,
        dual_kv=True,
        include_opt_off=True,
    )
    _write_yaml(work / "decision.yaml", dec)
    ver = _run_py(str(COMPILER_CLI), "verify", "--work-dir", str(work))
    assert ver.returncode == 0, ver.stdout + ver.stderr
    assert "0 findings" in ver.stdout and "CONTRACT READY" in ver.stdout

    contract = _load_yaml(work / "contract.yaml")
    assert contract["contract"]["state"] == "accepted"
    assert contract["delivery"]["min_deliveries"] == 1
    assert contract["delivery"]["max_deliveries"] == 64

    # Platform projection: sm_89 and gpu_count: 2
    plat = contract["subject"]["machine"]["platform"]
    assert plat.get("gpu_count") == 2, plat
    assert str(plat.get("sm") or "").lstrip("sm_") == "89", plat

    # Opt-in feature preserved and rendered as opt_in= (NOT opt_out=)
    feats = contract["objective"]["features"]
    assert feats[0]["default_on"] is False
    assert feats[0]["opt_in"] == "--granite-cdr-opt"
    sheet_txt = (work / "sheet.txt").read_text(encoding="utf-8")
    assert "opt_in=--granite-cdr-opt" in sheet_txt
    assert "opt_out=--granite-cdr-opt" not in sheet_txt

    # Planner requirements & admission
    assert req.problems(contract) == []
    assert req.grounding_problems(contract) == []
    tinfo = req.target_info(contract)
    assert tinfo["profile"] == "bluezone-sm89"
    assert tinfo["sm"] in ("89", "sm_89")
    assert tinfo.get("gpu_count") == 2, tinfo
    assert tinfo["memory_gb"] == pytest.approx(16376.0 / 1024.0, abs=0.1), tinfo
    cinfo = req.constraints_info(contract)
    assert cinfo.get("dimension_shape") in ("4x4x4", {"C": 4, "D": 4, "R": 4}), cinfo
    admitted = ai_planner.admit_contract(contract)
    assert admitted["admitted"] is True, admitted

    # Dual-regime correctness preservation: do NOT falsely flatten quantized-KV arms to plain bit_exact_tokens
    built_dual = copy.deepcopy(contract)
    built_dual["delivery"]["mode"] = "built"
    fc_dual = req.contract_of(built_dual)
    assert fc_dual["target"]["profile"] == "bluezone-sm89"
    assert fc_dual["correctness"]["equivalence"] == "approximate", fc_dual["correctness"]
    dual_ext = (fc_dual.get("extensions") or {}).get("factory.correctness-regimes") or {}
    assert dual_ext.get("mixed_regimes") is True, fc_dual.get("extensions")
    assert dual_ext.get("strictest_equivalence") == "bit_exact_tokens", dual_ext
    assert len(dual_ext.get("equivalence_by_obligation") or {}) >= 2, dual_ext
    assert set((dual_ext.get("equivalence_by_obligation") or {}).values()) == {"bit_exact_tokens", "approximate"}

    # Backward compatibility: single-regime bit_exact contract still yields equivalence == 'bit_exact_tokens'
    single_contract = copy.deepcopy(built_dual)
    single_contract["obligations"] = [
        o for o in single_contract["obligations"]
        if not (o["from"].get("origin") == "output_level" and o.get("level") == "approximate")
    ]
    fc_single = req.contract_of(single_contract)
    assert fc_single["correctness"]["equivalence"] == "bit_exact_tokens"
    assert "factory.correctness-regimes" not in (fc_single.get("extensions") or {})
    assert not ((fc_single.get("extensions") or {}).get("factory.intent-seam") or {}).get("correctness_regimes", {}).get("mixed_regimes")

    # Seeded negative control 1: removing ALL output_level obligations fails check_core [LEVEL]
    no_lvl = copy.deepcopy(contract)
    no_lvl["obligations"] = [o for o in no_lvl["obligations"] if o["from"].get("origin") != "output_level"]
    no_lvl_p = work / "no_lvl.yaml"
    _write_yaml(no_lvl_p, no_lvl)
    r_nl = _run_py(str(CHECK_CORE), "--request", str(work / "request.json"), "--contract", str(no_lvl_p), "--ontology", str(ONTO_ROOT), "--quiet")
    assert r_nl.returncode != 0 and "[LEVEL]" in r_nl.stdout, r_nl.stdout

    # Seeded negative control 2: mutating max_deliveries=4097 fails check_core, req.problems, and admit_contract
    over_max = copy.deepcopy(contract)
    over_max["delivery"]["max_deliveries"] = 4097
    over_p = work / "over_4097.yaml"
    _write_yaml(over_p, over_max)
    r_ov = _run_py(str(CHECK_CORE), "--request", str(work / "request.json"), "--contract", str(over_p), "--ontology", str(ONTO_ROOT), "--quiet")
    assert r_ov.returncode != 0, r_ov.stdout
    assert req.problems(over_max) != []
    assert ai_planner.admit_contract(over_max)["admitted"] is False

    # Seeded negative control 3: locking memory-planning as relied_on under open means with peak_memory aim fails [SCOPE_HONESTY]
    bad_scope_dec = _build_granite_improve_decision(
        "granite-bluezone-cdr",
        decode_rid=decode_rid,
        peak_rid=peak_rid,
        other_rids=other_rids,
        allowed_unset=allowed_unset,
        relied_on_parts=[{"node_type": "memory-planning", "role": "relied_on", "why": "Test seeded violation."}],
    )
    bad_scope_dir = tmp_path / "bad_scope"
    bad_scope_dir.mkdir()
    _write_yaml(bad_scope_dir / "decision.yaml", bad_scope_dec)
    ok_bs, bs_msg = asm.assemble_contract(ONTO_ROOT, GRANITE_TARGET, work / "request.json", bad_scope_dir / "decision.yaml", bad_scope_dir / "contract.yaml")
    assert ok_bs, bs_msg
    r_bs = _run_py(str(CHECK_CORE), "--request", str(work / "request.json"), "--contract", str(bad_scope_dir / "contract.yaml"), "--ontology", str(ONTO_ROOT), "--quiet")
    assert r_bs.returncode != 0 and "[SCOPE_HONESTY]" in r_bs.stdout, r_bs.stdout

    # Seeded negative control 4: omitting OPT-OFF when optional=True on kind=improve fails [KIND]
    no_opt_off_dec = _build_granite_improve_decision(
        "granite-bluezone-cdr",
        decode_rid=decode_rid,
        peak_rid=peak_rid,
        other_rids=other_rids,
        allowed_unset=allowed_unset,
        include_opt_off=False,
    )
    no_opt_dir = tmp_path / "no_opt_off"
    no_opt_dir.mkdir()
    _write_yaml(no_opt_dir / "decision.yaml", no_opt_off_dec)
    ok_no, no_msg = asm.assemble_contract(ONTO_ROOT, GRANITE_TARGET, work / "request.json", no_opt_dir / "decision.yaml", no_opt_dir / "contract.yaml")
    assert ok_no, no_msg
    r_no = _run_py(str(CHECK_CORE), "--request", str(work / "request.json"), "--contract", str(no_opt_dir / "contract.yaml"), "--ontology", str(ONTO_ROOT), "--quiet")
    assert r_no.returncode != 0 and "[KIND]" in r_no.stdout and "OPT-OFF" in r_no.stdout, r_no.stdout


def test_stage0_bluezone_target_lock_and_no_spark_cgroup_prose(tmp_path: Path):
    opts = {"min_deliveries": 1, "max_deliveries": 64, "dimension_shape": "4x4x4"}
    plan = so_stage0.build_stage0_plan(GRANITE_PROMPT, onto_dir=ONTO_ROOT, compile_options=opts)
    assert plan["system_facts"]["target"] == GRANITE_TARGET
    assert plan["system_facts"]["planner_seam"]["planner_compatible"] is True

    if plan["questions"]:
        ans = {q["id"]: q["recommended_option_id"] for q in plan["questions"] if q.get("recommended_option_id") is not None}
        plan = so_stage0.build_stage0_plan(GRANITE_PROMPT, onto_dir=ONTO_ROOT, answers=ans, compile_options=opts)

    assert plan["state"] == "READY_TO_LOCK", plan
    mat = so_stage0.lock_and_materialize(plan, tmp_path / "bluezone_lock", onto_dir=ONTO_ROOT)
    assert mat["overlay_check"]["ok"] is True, mat["overlay_check"]

    task_schema = json.loads((COMPILER_DIR / "references" / "task-input.schema.json").read_text(encoding="utf-8"))
    task_doc = mat["task_input"]
    jsonschema.Draft202012Validator(task_schema).validate(task_doc)

    # Delivery options passed through to locked task.json
    c_opts = task_doc.get("compile_options") or {}
    assert c_opts.get("min_deliveries") == 1 or (task_doc.get("delivery") or {}).get("min_deliveries") == 1
    assert c_opts.get("max_deliveries") == 64 or (task_doc.get("delivery") or {}).get("max_deliveries") == 64
    assert (
        c_opts.get("dimension_shape") in ("4x4x4", {"C": 4, "D": 4, "R": 4})
        or (task_doc.get("execution_constraints") or {}).get("dimension_shape") in ("4x4x4", {"C": 4, "D": 4, "R": 4})
    )

    # No Spark-only cgroup / "leaves X GiB for OS" prose for discrete multi-GPU native CUDA hardware
    blob = json.dumps({"plan": plan, "task": task_doc}, ensure_ascii=False).lower()
    assert "cgroup" not in blob, "unexpected Spark cgroup prose on native CUDA Bluezone target"
    assert "leaves " not in blob or "for os" not in blob, "unexpected Spark OS-reserve prose on discrete GPU target"


def test_muse_nvfp4_preload_byte_identical_preservation(tmp_path: Path):
    out_c = tmp_path / "contract.yaml"
    ok, msg = asm.assemble_contract(
        ONTO_ROOT,
        MUSE_TARGET,
        PRELOAD / "request.json",
        PRELOAD / "decision.yaml",
        out_c,
    )
    assert ok, msg
    out_s, _ = sheet.render_sheet(out_c, tmp_path / "sheet.txt")
    for artifact in (out_c, out_s):
        expected = (PRELOAD / artifact.name).read_bytes().replace(b"\r\n", b"\n")
        assert artifact.read_bytes() == expected, f"{artifact.name} drifted from committed muse-nvfp4-preload golden bytes"


def test_deterministic_obligation_assembly_and_negative_controls(tmp_path: Path):
    # 1. Stripped muse-nvfp4-preload decision (no bound.basis, no N-baseline, no N-inst-*)
    #    must assemble cleanly with 0 findings and re-populate all mechanical fields.
    muse_work = tmp_path / "muse_stripped"
    muse_work.mkdir()
    (muse_work / "request.json").write_text((PRELOAD / "request.json").read_text(encoding="utf-8"), encoding="utf-8")
    muse_dec = copy.deepcopy(_load_yaml(PRELOAD / "decision.yaml"))
    stripped_basis = 0
    stripped_base = 0
    stripped_inst = 0
    for ob in muse_dec["obligations"]:
        if isinstance(ob.get("bound"), dict) and "basis" in ob["bound"]:
            del ob["bound"]["basis"]
            stripped_basis += 1
        if "depends_on" in ob:
            kept = []
            for dep in ob["depends_on"]:
                if dep == "N-baseline":
                    stripped_base += 1
                elif dep.startswith("N-inst-"):
                    stripped_inst += 1
                else:
                    kept.append(dep)
            if kept:
                ob["depends_on"] = kept
            else:
                del ob["depends_on"]
    assert stripped_basis >= 6 and stripped_base >= 7 and stripped_inst >= 4, (
        stripped_basis,
        stripped_base,
        stripped_inst,
    )
    _write_yaml(muse_work / "decision.yaml", muse_dec)
    muse_ver = _run_py(
        str(COMPILER_CLI),
        "verify",
        "--work-dir",
        str(muse_work),
        "--ontology",
        str(ONTO_ROOT),
        "--target",
        MUSE_TARGET,
    )
    assert muse_ver.returncode == 0, muse_ver.stdout + muse_ver.stderr
    assert "0 findings" in muse_ver.stdout and "CONTRACT READY" in muse_ver.stdout

    muse_con = _load_yaml(muse_work / "contract.yaml")
    open_need_ids = {n["id"] for n in muse_con["open"]["needs"]}
    assert {"N-baseline", "N-inst-c-peak"} <= open_need_ids, open_need_ids
    for ob in muse_con["obligations"]:
        deps = ob.get("depends_on") or []
        assert len(deps) == len(set(deps)), f"duplicate depends_on in {ob['id']}: {deps}"
        if ob["form"] == "bound":
            rel = ob["bound"]["relation"]
            expected_basis = "absolute" if rel in ("at_most", "at_least", "holds") else "relative_to_ref"
            assert ob["bound"]["basis"] == expected_basis, (ob["id"], ob["bound"])
    assert any("N-inst-c-peak" in (o.get("depends_on") or []) for o in muse_con["obligations"])
    assert any("N-baseline" in (o.get("depends_on") or []) for o in muse_con["obligations"])

    # Seeded negative controls on tampered contract.yaml (check_core must NOT be weakened!)
    # (a) Missing N-inst-c-peak -> [INSTRUMENT]
    t_inst = copy.deepcopy(muse_con)
    inst_target = next(o for o in t_inst["obligations"] if "N-inst-c-peak" in (o.get("depends_on") or []))
    inst_target["depends_on"] = [d for d in inst_target["depends_on"] if d != "N-inst-c-peak"]
    p_inst = muse_work / "tamper_no_inst.yaml"
    _write_yaml(p_inst, t_inst)
    r_inst = _run_py(str(CHECK_CORE), "--request", str(muse_work / "request.json"), "--contract", str(p_inst), "--ontology", str(ONTO_ROOT), "--quiet")
    assert r_inst.returncode != 0 and "[INSTRUMENT]" in r_inst.stdout, r_inst.stdout

    # (b) Missing N-baseline -> [COMPARABLE]
    t_base = copy.deepcopy(muse_con)
    base_target = next(o for o in t_base["obligations"] if "N-baseline" in (o.get("depends_on") or []))
    base_target["depends_on"] = [d for d in base_target["depends_on"] if d != "N-baseline"]
    p_base = muse_work / "tamper_no_baseline.yaml"
    _write_yaml(p_base, t_base)
    r_base = _run_py(str(CHECK_CORE), "--request", str(muse_work / "request.json"), "--contract", str(p_base), "--ontology", str(ONTO_ROOT), "--quiet")
    assert r_base.returncode != 0 and "[COMPARABLE]" in r_base.stdout, r_base.stdout

    # (c) Missing bound.basis in contract.yaml -> [SHAPE] (basis remains required in contract.schema.json)
    t_basis = copy.deepcopy(muse_con)
    bound_ob = next(o for o in t_basis["obligations"] if o["form"] == "bound")
    del bound_ob["bound"]["basis"]
    p_basis = muse_work / "tamper_no_basis.yaml"
    _write_yaml(p_basis, t_basis)
    r_basis = _run_py(str(CHECK_CORE), "--request", str(muse_work / "request.json"), "--contract", str(p_basis), "--ontology", str(ONTO_ROOT), "--quiet")
    assert r_basis.returncode != 0 and "[SHAPE]" in r_basis.stdout, r_basis.stdout

    # 2. Minimal Granite+Bluezone semantic decision omitting ALL bound.basis and ALL N-baseline
    _, decode_rid, peak_rid, other_rids, allowed_unset = _granite_spec_info()
    g_work = tmp_path / "granite_minimal_semantic"
    grd = _run_py(
        str(COMPILER_CLI),
        "ground",
        "--text",
        GRANITE_PROMPT,
        "--id",
        "granite-semantic-auto",
        "--delivery-mode",
        "source_only",
        "--min-deliveries",
        "1",
        "--max-deliveries",
        "64",
        "--dimension-shape",
        "4x4x4",
        "--out-dir",
        str(g_work),
    )
    assert grd.returncode == 0, grd.stdout + grd.stderr

    g_dec = _build_granite_improve_decision(
        "granite-semantic-auto",
        decode_rid=decode_rid,
        peak_rid=peak_rid,
        other_rids=other_rids,
        allowed_unset=allowed_unset,
        dual_kv=True,
        include_opt_off=True,
    )
    for ob in g_dec["obligations"]:
        if isinstance(ob.get("bound"), dict):
            ob["bound"].pop("basis", None)
        if "depends_on" in ob:
            deps = [d for d in ob["depends_on"] if d != "N-baseline"]
            if deps:
                ob["depends_on"] = deps
            else:
                del ob["depends_on"]
    _write_yaml(g_work / "decision.yaml", g_dec)
    g_ver = _run_py(str(COMPILER_CLI), "verify", "--work-dir", str(g_work))
    assert g_ver.returncode == 0, g_ver.stdout + g_ver.stderr
    assert "0 findings" in g_ver.stdout and "CONTRACT READY" in g_ver.stdout

    g_con = _load_yaml(g_work / "contract.yaml")
    obs_by_id = {o["id"]: o for o in g_con["obligations"]}
    assert obs_by_id["O4"]["bound"]["basis"] == "relative_to_ref"
    assert obs_by_id["O5"]["bound"]["basis"] == "relative_to_ref"
    assert obs_by_id["O6"]["bound"]["basis"] == "absolute"
    for oid in ("O4", "O5", "O6", "O7", "O8", "O9"):
        deps = obs_by_id[oid].get("depends_on") or []
        assert "N-baseline" in deps, (oid, deps)
        assert len(deps) == len(set(deps)), (oid, deps)
    assert any(n["id"] == "N-baseline" for n in g_con["open"]["needs"])
    assert ai_planner.admit_contract(g_con)["admitted"] is True

    # (d) Seeded negative control: explicit conflicting bound.basis in decision.yaml is PRESERVED and fails [DIRECTION]
    bad_basis_dec = copy.deepcopy(g_dec)
    o4 = next(o for o in bad_basis_dec["obligations"] if o["id"] == "O4")
    o4["bound"]["basis"] = "absolute"  # conflicts with relation: above_ref
    bad_dir = tmp_path / "granite_bad_basis"
    bad_dir.mkdir()
    _write_yaml(bad_dir / "decision.yaml", bad_basis_dec)
    ok_bb, bb_msg = asm.assemble_contract(ONTO_ROOT, GRANITE_TARGET, g_work / "request.json", bad_dir / "decision.yaml", bad_dir / "contract.yaml")
    assert ok_bb, bb_msg
    bb_con = _load_yaml(bad_dir / "contract.yaml")
    assert next(o for o in bb_con["obligations"] if o["id"] == "O4")["bound"]["basis"] == "absolute"
    r_bb = _run_py(str(CHECK_CORE), "--request", str(g_work / "request.json"), "--contract", str(bad_dir / "contract.yaml"), "--ontology", str(ONTO_ROOT), "--quiet")
    assert r_bb.returncode != 0 and "[DIRECTION]" in r_bb.stdout, r_bb.stdout

    # 3. With shared_stock_policy + stock_report_ref supplied, N-baseline is NOT spuriously required or attached as unmet
    pol_work = tmp_path / "granite_stock_policy"
    p_grd = _run_py(
        str(COMPILER_CLI),
        "ground",
        "--text",
        GRANITE_PROMPT,
        "--id",
        "granite-stock-pol",
        "--delivery-mode",
        "source_only",
        "--min-deliveries",
        "1",
        "--max-deliveries",
        "64",
        "--dimension-shape",
        "4x4x4",
        "--stock-report-ref",
        json.dumps({"report_id": "labreq-bluezone-stock-001", "digest": "1" * 64}),
        "--shared-stock-policy",
        "reuse_compatible_or_measure_once",
        "--out-dir",
        str(pol_work),
    )
    assert p_grd.returncode == 0, p_grd.stdout + p_grd.stderr
    pol_dec = copy.deepcopy(g_dec)
    pol_dec["request_id"] = "granite-stock-pol"
    _write_yaml(pol_work / "decision.yaml", pol_dec)
    pol_ver = _run_py(str(COMPILER_CLI), "verify", "--work-dir", str(pol_work))
    assert pol_ver.returncode == 0, pol_ver.stdout + pol_ver.stderr
    pol_con = _load_yaml(pol_work / "contract.yaml")
    assert not any("N-baseline" in (o.get("depends_on") or []) for o in pol_con["obligations"])
    assert ai_planner.admit_contract(pol_con)["admitted"] is True


def test_bluezone_source_only_fixture_prose_aims_at_and_unit_scaling(tmp_path: Path):
    """Ensure M2's bluezone-sm89 target + prose aims_at alongside requirements passes check_core and MiB->GB scaling."""
    import asyncio

    fixture = REPO_ROOT / "tests" / "factory" / "fixtures" / "bluezone-source-only.decision.yaml"
    assert fixture.is_file(), f"missing M2 fixture {fixture}"
    run_dir = tmp_path / "bz-compat"

    async def invoke(_prompt: str, _sys: str) -> dict[str, str]:
        meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
        dec = _load_yaml(fixture)
        dec["request_id"] = meta["request_id"]
        # Confirm fixture combines requirements list with prose aims_at (regression guard)
        assert dec["objective"]["in_target_terms"].get("requirements") == ["c-decode"]
        assert " " in str(dec["objective"]["in_target_terms"].get("aims_at") or "")
        return {"text": req.dump_yaml(dec)}

    grounding = {
        "schema": "intent.task-input/1",
        "task_id": "bz-e2e-compat",
        "intent": {"goal": "Optimize Granite 4.0 H Tiny on bluezone-sm89. Keep Q2_K and f16 KV.", "kind_hint": "improve"},
        "anchors": {
            "target_spec": "bluezone-sm89",
            "engine": {"repository": "https://github.com/ggml-org/llama.cpp.git", "revision": STOCK_REV},
        },
    }
    status = asyncio.run(
        intent_compiler.compile_intent(
            grounding,
            run_dir,
            target="bluezone-sm89",
            ontology_dir=ONTO_ROOT,
            delivery_mode="source_only",
            delivery_count=1,
            invoke=invoke,
        )
    )
    assert status["state"] == "succeeded", status
    raw = (run_dir / "contract.yaml").read_text(encoding="utf-8")
    doc = yaml.safe_load(raw)
    adm = ai_planner.admit_contract(doc, raw_contract_yaml=raw, expected_contract_digest=status["contract_sha256"])
    assert adm["admitted"] is True, adm
    plat = doc["subject"]["machine"]["platform"]
    assert plat["cuda"] == "13.2"
    assert plat["sm"] == "sm_89"
    assert plat["gpu_count"] == 2
    tinfo = req.target_info(doc)
    assert tinfo["profile"] == "bluezone-sm89"
    assert tinfo["sm"] == "89"
    assert 15.0 < tinfo["memory_gb"] < 16.5, tinfo

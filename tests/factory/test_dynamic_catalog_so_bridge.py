"""Seeded negative-control & end-to-end tests for the dynamic model_catalog -> so_catalog/so_binding bridge (#454)."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import struct
import sys
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
ONTO_ROOT = REPO_ROOT / "system-ontology"
TOOLS_DIR = ONTO_ROOT / "tools"

if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import so_binding  # type: ignore[import-not-found]
import so_catalog  # type: ignore[import-not-found]
import so_check  # type: ignore[import-not-found]
import so_security  # type: ignore[import-not-found]
import so_stage0  # type: ignore[import-not-found]

from jiuwenswarm.factory import intent_compiler, model_catalog, requirements as req


def _write_synthetic_gguf(
    path: Path,
    *,
    arch: str = "qwen3",
    name: str = "Qwen3-14B-Custom",
    file_type: int = 15,
    ggml_type: int = 12,
    expert_count: int = 0,
    tensors: list[str] | None = None,
) -> Path:
    tensor_names = tensors or [
        "token_embd.weight",
        "blk.0.attn_q.weight",
        "blk.0.ffn_gate.weight",
        "blk.0.ffn_up.weight",
        "blk.0.ffn_down.weight",
    ]

    def _pack_str(val: str) -> bytes:
        b = val.encode("utf-8")
        return struct.pack("<Q", len(b)) + b

    kvs: list[tuple[str, int, bytes]] = [
        ("general.architecture", 8, _pack_str(arch)),
        ("general.name", 8, _pack_str(name)),
        ("general.file_type", 4, struct.pack("<I", file_type)),
    ]
    if expert_count > 0:
        kvs.append((f"{arch}.expert_count", 4, struct.pack("<I", expert_count)))

    buf = bytearray()
    buf += b"GGUF"
    buf += struct.pack("<IQQ", 3, len(tensor_names), len(kvs))
    for k, vtype, raw_v in kvs:
        buf += _pack_str(k)
        buf += struct.pack("<I", vtype)
        buf += raw_v
    for tname in tensor_names:
        buf += _pack_str(tname)
        buf += struct.pack("<I", 2)
        buf += struct.pack("<QQ", 128, 128)
        buf += struct.pack("<IQ", ggml_type, 0)
    buf += b"\x00" * 4096
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(buf))
    return path


def _write_temp_registry(
    reg_path: Path,
    entries: list[dict[str, Any]],
) -> Path:
    reg_path.parent.mkdir(parents=True, exist_ok=True)
    reg_path.write_text(
        json.dumps(
            {
                "schema": model_catalog.MODEL_REGISTRY_SCHEMA,
                "updated_at_iso": "2026-12-17T00:00:00Z",
                "entries": entries,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return reg_path


def _assert_zero_host_paths(payload: Any, forbidden_substrings: tuple[str, ...], *, label: str) -> None:
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    hits = so_security.find_host_paths(text)
    assert not hits, f"Host paths leaked in {label}: {hits}"
    low = text.lower()
    for sub in forbidden_substrings:
        if sub:
            assert sub.lower() not in low, f"Forbidden host path substring {sub!r} leaked in {label}"


def _build_custom_model_decision(ground_doc: dict[str, Any], model_label: str) -> dict[str, Any]:
    req_id = str((ground_doc.get("request") or {}).get("id") or "custom-dynamic-run")
    target_reqs = ((ground_doc.get("target") or {}).get("requirements") or [])
    decode_rid = next(
        (str(r["id"]) for r in target_reqs if isinstance(r, dict) and r.get("quantity") == "decode_rate"),
        "c-decode",
    )
    mem_rid = next(
        (str(r["id"]) for r in target_reqs if isinstance(r, dict) and r.get("quantity") == "memory_budget"),
        "c-mem",
    )
    other_rids = [
        str(r["id"])
        for r in target_reqs
        if isinstance(r, dict) and r.get("id") and str(r["id"]) not in {decode_rid, mem_rid}
    ]
    return {
        "schema": "intent.decision/1",
        "request_id": req_id,
        "written_by": {"agent": "dynamic-catalog-bridge-test", "instructions": "SKILL.md"},
        "objective": {
            "kind": "improve",
            "in_target_terms": {"requirements": [decode_rid], "optional": True},
        },
        "scope": {"parts": []},
        "arms": {
            "list": [
                {
                    "id": "stock",
                    "role": "stock",
                    "is": "Baseline llama.cpp at pinned revision 9048bad8 on bluezone-sm89.",
                    "settings": "Unmodified baseline llama.cpp on bluezone-sm89 with greedy sampling.",
                },
                {
                    "id": "candidate",
                    "role": "candidate",
                    "from": "stock",
                    "is": f"Optimized llama.cpp candidate for {model_label} decode throughput.",
                    "settings": "Candidate llama.cpp runtime configuration with greedy sampling.",
                },
            ],
            "held_equal": [
                f"Identical bluezone-sm89 runtime, {model_label} Q4_K_M checkpoint, and prompt set.",
            ],
        },
        "not_observed": [
            {"requirement": rid, "because": "Not required for the focused decode-throughput aim in this test."}
            for rid in other_rids
        ],
        "obligations": [
            {
                "id": "O1",
                "form": "provide",
                "statement": f"Declare changed llama.cpp engine node types for {model_label}.",
                "from": {"origin": "kind", "item": "DECLARE"},
                "deliverable": {"kind": "description"},
                "judged_by": "inspection",
                "verdict": {
                    "rule": "Change description passes ontology validation.",
                    "instrument": "ontology validator",
                },
            },
            {
                "id": "O2",
                "form": "provide",
                "statement": f"Provide candidate llama.cpp source patch for {model_label}.",
                "from": {"origin": "kind", "item": "IMPLEMENT"},
                "deliverable": {"kind": "source_change"},
                "arms": ["candidate"],
                "judged_by": "inspection",
                "verdict": {
                    "rule": "Patch applies cleanly against pinned baseline llama.cpp.",
                    "instrument": "git apply and diff inspector",
                },
                "depends_on": ["O1"],
            },
            {
                "id": "O3",
                "form": "provide",
                "statement": f"Build the candidate llama.cpp engine binary for {model_label} on bluezone-sm89.",
                "from": {"origin": "kind", "item": "BUILD"},
                "deliverable": {"kind": "build"},
                "arms": ["candidate"],
                "judged_by": "inspection",
                "verdict": {
                    "rule": "Candidate build completes cleanly on bluezone-sm89.",
                    "instrument": "build exit status and artifact check",
                },
                "depends_on": ["O2"],
            },
            {
                "id": "O4",
                "form": "provide",
                "statement": f"Collect comparable per-arm evidence on bluezone-sm89 covering {decode_rid} and {mem_rid}.",
                "from": {"origin": "kind", "item": "EVIDENCE"},
                "deliverable": {"kind": "evidence", "per_arm": True, "verifies": [decode_rid, mem_rid]},
                "arms": ["stock", "candidate"],
                "judged_by": "inspection",
                "verdict": {
                    "rule": "Per-arm evidence files pass ontology validation.",
                    "instrument": "ontology validator and benchmark harness",
                },
                "depends_on": ["O3"],
            },
            {
                "id": "O5",
                "form": "bound",
                "statement": f"Candidate achieves strictly higher {decode_rid} than baseline stock on bluezone-sm89.",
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
                "depends_on": ["O4", "N-baseline"],
            },
            {
                "id": "O6",
                "form": "bound",
                "statement": f"Candidate stays within {mem_rid} per-GPU VRAM ceiling.",
                "from": {"origin": "target_requirement", "requirement": mem_rid, "as": "guard"},
                "observe": f"{mem_rid} sampled process VRAM",
                "bound": {
                    "relation": "at_most",
                    "basis": "absolute",
                    "quantity": "memory_budget",
                },
                "arms": ["candidate"],
                "judged_by": "measurement",
                "verdict": {
                    "rule": "Observed per-GPU VRAM does not exceed the target memory budget.",
                    "instrument": "nvidia_smi_sampled_process_vram sampler",
                },
                "depends_on": ["O4"],
            },
            {
                "id": "O7",
                "form": "invariant",
                "statement": "With optimization switches left off by default, candidate matches baseline stock greedy output.",
                "from": {"origin": "kind", "item": "OPT-OFF"},
                "observe": "default-off greedy output tokens against baseline stock",
                "arms": ["candidate", "stock"],
                "judged_by": "comparison",
                "verdict": {
                    "rule": "Default-off candidate matches baseline stock greedy tokens bit-for-bit.",
                    "instrument": "deterministic token comparator",
                },
                "depends_on": ["O4", "N-baseline"],
            },
            {
                "id": "O8",
                "form": "bound",
                "statement": "Enabling opt-in switches activates the decode optimization relative to baseline stock.",
                "from": {
                    "origin": "kind",
                    "item": "OPT-ON",
                    "quote": str((ground_doc.get("request") or {}).get("description") or ""),
                },
                "observe": "activation telemetry when opt-in switches are enabled",
                "bound": {"relation": "holds", "basis": "absolute"},
                "arms": ["candidate", "stock"],
                "judged_by": "comparison",
                "verdict": {
                    "rule": "Opt-in switches report active optimization path telemetry.",
                    "instrument": "activation telemetry comparator",
                },
                "depends_on": ["O4", "N-baseline"],
            },
            {
                "id": "O9",
                "form": "invariant",
                "statement": "Candidate preserves greedy output parity against baseline stock.",
                "from": {"origin": "output_level"},
                "observe": "greedy token stream across stock and candidate arms",
                "arms": ["stock", "candidate"],
                "level": "bit_exact",
                "judged_by": "comparison",
                "verdict": {
                    "rule": "Candidate greedy token output matches baseline stock bit-for-bit.",
                    "instrument": "deterministic token comparator",
                },
                "depends_on": ["O4", "N-baseline"],
            },
        ],
        "extra_needs": [
            {
                "id": "N-baseline",
                "need": "evidence",
                "says": f"Baseline llama.cpp 9048bad8 stock decode measurement for {model_label} on bluezone-sm89.",
                "met": False,
                "settled_by": "Running stock baseline measurement arm on bluezone-sm89.",
            }
        ],
    }


def test_dynamic_registry_gguf_binds_in_so_catalog_and_so_binding(tmp_path: Path) -> None:
    gguf_path = _write_synthetic_gguf(
        tmp_path / "host-secret-models" / "qwen3-14b-custom-Q4_K_M.gguf",
        arch="qwen3",
        name="Qwen3-14B-Custom",
    )
    gguf_info = model_catalog.inspect_gguf_metadata(gguf_path)
    reg_path = _write_temp_registry(
        tmp_path / "registry.json",
        [
            {
                "model_id": "model/qwen3-14b-custom",
                "pack_id": "qwen3-14b-custom-q4_k_m",
                "label": "Qwen3-14B-Custom",
                "architecture": "dense",
                "quant": "Q4_K_M",
                "vram_gb": 9.8,
                "size_gb": 8.75,
                "size_bytes": 9_395_240_960,
                "local_path": str(gguf_path),
                "compatible_targets": ["bluezone-sm89"],
                "source": "registered_gguf",
                "verification_status": "local_gguf_verified",
                "gguf_inspection": gguf_info,
            }
        ],
    )

    prompt = "Optimize qwen3-14b-custom Q4_K_M decode throughput on bluezone-sm89"

    # Negative control: static catalog without dynamic_models MUST still fail closed on uncataloged model.
    static_cat = so_catalog.build_catalog_index(ONTO_ROOT)
    static_res = so_binding.resolve_target_binding(prompt, {}, {}, static_cat)
    assert static_res.target is None
    assert static_res.status in ("unknown", "mismatch")

    # Dynamic bridge: sanitize from real registry.json and merge into so_catalog.
    dyn_models = intent_compiler.logical_dynamic_models(registry_path=reg_path, search_dirs=[])
    assert any(m["model_id"] == "model/qwen3-14b-custom" for m in dyn_models)

    forbidden = (str(tmp_path), str(gguf_path), gguf_path.name, "host-secret-models", "/tmp/models/")
    _assert_zero_host_paths(dyn_models, forbidden, label="logical_dynamic_models")

    dyn_cat = so_catalog.build_catalog_index(ONTO_ROOT, dynamic_models=dyn_models)
    res = so_binding.resolve_target_binding(prompt, {}, {}, dyn_cat)
    assert res.status == "resolved", res
    assert res.target is not None
    assert res.target["model"] == "model/qwen3-14b-custom"
    assert res.target["hardware"] == "hw/bluezone-sm89"
    assert res.target["id"] != "bluezone-sm89"
    assert res.target["diag"]["ok"] is True
    assert res.target["diag"]["blocking_issues"] == []
    assert "granite" not in json.dumps(res.target["doc"]).lower()

    _assert_zero_host_paths(res.target["doc"], forbidden, label="dynamic target doc")
    _assert_zero_host_paths(
        so_catalog.list_public_targets(ONTO_ROOT, catalog=dyn_cat),
        forbidden,
        label="list_public_targets",
    )

    # Fail-closed checks stay intact: unregistered model and mismatched quant must not fall back to Granite.
    unk_bz = so_binding.resolve_target_binding(
        "Optimize ghost-model-99b Q4_K_M decode throughput on Bluezone", {}, {}, dyn_cat
    )
    assert unk_bz.status == "unknown" and unk_bz.target is None
    unk_res = so_binding.resolve_target_binding(
        "Optimize ghost-model-99b Q4_K_M decode throughput on bluezone-sm89", {}, {}, dyn_cat
    )
    assert unk_res.status in ("unknown", "mismatch") and unk_res.target is None

    bad_quant_res = so_binding.resolve_target_binding(
        "Optimize qwen3-14b-custom Q2_K decode throughput on bluezone-sm89", {}, {}, dyn_cat
    )
    assert bad_quant_res.status == "mismatch" and bad_quant_res.target is None
    assert bad_quant_res.mismatch is not None and bad_quant_res.mismatch["kind"] == "pack_mismatch"


def test_stage0_plan_and_lock_materialize_dynamic_gguf_zero_host_paths(tmp_path: Path) -> None:
    posix_secret = "/tmp/models/llama3-8b-custom-Q4_K_M.gguf"
    reg_path = _write_temp_registry(
        tmp_path / "registry.json",
        [
            {
                "model_id": "model/llama3-8b-custom",
                "pack_id": "llama3-8b-custom-q4-k-m",
                "label": "Llama3-8B-Custom",
                "architecture": "dense",
                "quant": "Q4_K_M",
                "vram_gb": 5.6,
                "size_gb": 5.0,
                "size_bytes": 5_368_709_120,
                "local_path": posix_secret,
                "compatible_targets": ["bluezone-sm89"],
                "source": "registered_gguf",
                "verification_status": "local_gguf_verified",
                "gguf_inspection": {
                    "path": posix_secret,
                    "gguf_architecture": "llama",
                    "architecture": "dense",
                    "is_moe": False,
                    "is_hybrid": False,
                    "size_bytes": 5_368_709_120,
                },
            }
        ],
    )
    dyn_models = intent_compiler.logical_dynamic_models(registry_path=reg_path, search_dirs=[])
    prompt = "Optimize llama3-8b-custom Q4_K_M decode throughput on bluezone-sm89"

    plan = so_stage0.build_stage0_plan(
        prompt,
        onto_dir=ONTO_ROOT,
        dynamic_models=dyn_models,
        answers={
            "mode": "improve",
            "freedom": "runtime_strategy_only",
            "safety_bar": "L2_greedy_exact",
        },
    )
    assert plan["state"] == "READY_TO_LOCK", (plan["blocked_reason"], plan["questions"])
    assert plan["blocked_reason"] is None
    assert plan["system_facts"]["model"] == "model/llama3-8b-custom"
    assert plan["system_facts"]["hardware"] == "hw/bluezone-sm89"
    assert plan["system_facts"]["target"] != "bluezone-sm89"
    assert "granite" not in json.dumps(plan).lower()

    out_dir = tmp_path / "stage0_locked"
    mat = so_stage0.lock_and_materialize(
        plan,
        out_dir,
        onto_dir=ONTO_ROOT,
        dynamic_models=dyn_models,
    )
    assert mat["overlay_check"]["ok"] is True, mat["overlay_check"]
    assert mat["overlay_check"]["blocking_issues"] == []
    assert mat["overlay_check"]["schema_errors"] == []

    forbidden = (posix_secret, "/tmp/models", str(tmp_path), "llama3-8b-custom-Q4_K_M.gguf")
    for rel in ("stage0_plan.json", "target.yaml", "task.json", "digests.json"):
        raw_txt = (out_dir / rel).read_text(encoding="utf-8")
        _assert_zero_host_paths(raw_txt, forbidden, label=f"stage0/{rel}")
        assert "granite" not in raw_txt.lower(), f"Granite leak in stage0/{rel}"

    ov_dir = Path(mat["overlay_dir"])
    for dyn_yaml in sorted((ov_dir / "examples" / "given").glob("dynamic-*.yaml")):
        raw_txt = dyn_yaml.read_text(encoding="utf-8")
        _assert_zero_host_paths(raw_txt, forbidden, label=f"overlay/{dyn_yaml.name}")
        assert "granite" not in raw_txt.lower()


def test_intent_compiler_e2e_plain_english_dynamic_gguf_to_verified_contract(tmp_path: Path) -> None:
    gguf_path = _write_synthetic_gguf(
        tmp_path / "private-vault" / "qwen3-14b-custom-Q4_K_M.gguf",
        arch="qwen3",
        name="Qwen3-14B-Custom",
    )
    gguf_info = model_catalog.inspect_gguf_metadata(gguf_path)
    reg_path = _write_temp_registry(
        tmp_path / "registry.json",
        [
            {
                "model_id": "model/qwen3-14b-custom",
                "pack_id": "qwen3-14b-custom-q4_k_m",
                "label": "Qwen3-14B-Custom",
                "architecture": "dense",
                "quant": "Q4_K_M",
                "vram_gb": 9.8,
                "size_gb": 8.75,
                "size_bytes": 9_395_240_960,
                "local_path": str(gguf_path),
                "compatible_targets": ["bluezone-sm89"],
                "source": "registered_gguf",
                "verification_status": "local_gguf_verified",
                "gguf_inspection": gguf_info,
            }
        ],
    )
    run_dir = tmp_path / "intent-run"
    prompt = "Optimize qwen3-14b-custom Q4_K_M decode throughput on bluezone-sm89"

    async def fake_invoke(_user_prompt: str, _system_prompt: str) -> dict[str, Any]:
        ground_doc = yaml.safe_load((run_dir / "ground.yaml").read_text(encoding="utf-8"))
        dec = _build_custom_model_decision(ground_doc, "Qwen3-14B-Custom")
        return {"text": "```yaml\n" + yaml.safe_dump(dec, sort_keys=False, allow_unicode=True) + "```"}

    status = asyncio.run(
        intent_compiler.compile_intent(
            prompt,
            run_dir,
            ontology_dir=ONTO_ROOT,
            model_registry_path=reg_path,
            model_search_dirs=[],
            invoke=fake_invoke,
        )
    )
    assert status["state"] == "succeeded", status
    assert status["findings"] == 0, status
    assert status["planner_compatible"] is True, status

    contract_raw = (run_dir / "contract.yaml").read_text(encoding="utf-8")
    contract_doc = yaml.safe_load(contract_raw)
    assert contract_doc["subject"]["model"]["description"] == "model/qwen3-14b-custom"
    assert contract_doc["subject"]["machine"]["hardware"] == "hw/bluezone-sm89"
    assert contract_doc["basis"]["target"]["spec"] != "bluezone-sm89"
    assert req.problems(contract_doc) == []
    assert req.grounding_problems(contract_doc) == []

    factory_contract = req.contract_of(contract_doc)

    forbidden = (str(tmp_path), str(gguf_path), "private-vault", gguf_path.name)
    for fname in ("request.json", "ground.yaml", "decision.yaml", "contract.yaml", "sheet.txt", "status.json", "intent-record.json"):
        text = (run_dir / fname).read_text(encoding="utf-8")
        _assert_zero_host_paths(text, forbidden, label=fname)
        assert "granite" not in text.lower(), f"Granite fallback contamination in {fname}"

    _assert_zero_host_paths(factory_contract, forbidden, label="factory.contract/2")
    assert "granite" not in json.dumps(factory_contract).lower()


def test_dynamic_multi_hw_multi_quant_and_static_catalog_unpolluted(tmp_path: Path) -> None:
    reg_path = _write_temp_registry(
        tmp_path / "registry.json",
        [
            {
                "model_id": "model/qwen3-14b-custom",
                "pack_id": "qwen3-14b-custom-q4-k-m",
                "label": "Qwen3-14B-Custom",
                "architecture": "dense",
                "quant": "Q4_K_M",
                "size_bytes": 9_000_000_000,
                "local_path": "/tmp/models/qwen3-14b-custom-Q4_K_M.gguf",
                "compatible_targets": ["bluezone-sm89", "spark-gb10"],
                "source": "registered_gguf",
            },
            {
                "model_id": "model/qwen3-14b-custom",
                "pack_id": "qwen3-14b-custom-q8-0",
                "label": "Qwen3-14B-Custom",
                "architecture": "dense",
                "quant": "Q8_0",
                "size_bytes": 15_000_000_000,
                "local_path": "/tmp/models/qwen3-14b-custom-Q8_0.gguf",
                "compatible_targets": ["bluezone-sm89"],
                "source": "registered_gguf",
            },
        ],
    )
    dyn_models = intent_compiler.logical_dynamic_models(registry_path=reg_path, search_dirs=[])
    cat = so_catalog.build_catalog_index(ONTO_ROOT, dynamic_models=dyn_models)

    r_bz_q4 = so_binding.resolve_target_binding(
        "Optimize qwen3-14b-custom Q4_K_M on bluezone-sm89", {}, {}, cat
    )
    assert r_bz_q4.status == "resolved" and r_bz_q4.target is not None
    assert r_bz_q4.target["hardware"] == "hw/bluezone-sm89"
    assert "q4-k-m" in so_binding.compute_target_identity(r_bz_q4.target)["pack_norms"]

    r_bz_q8 = so_binding.resolve_target_binding(
        "Optimize qwen3-14b-custom Q8_0 on bluezone-sm89", {}, {}, cat
    )
    assert r_bz_q8.status == "resolved" and r_bz_q8.target is not None
    assert r_bz_q8.target["hardware"] == "hw/bluezone-sm89"
    assert "q8-0" in so_binding.compute_target_identity(r_bz_q8.target)["pack_norms"]
    assert r_bz_q8.target["id"] != r_bz_q4.target["id"]

    r_spark_q4 = so_binding.resolve_target_binding(
        "Optimize qwen3-14b-custom Q4_K_M on DGX Spark", {}, {}, cat
    )
    assert r_spark_q4.status == "resolved" and r_spark_q4.target is not None
    assert r_spark_q4.target["hardware"] == "hw/dgx-spark"

    # Existing static targets remain completely unaffected and unambiguous.
    for prompt, expected_tid in (
        ("Optimize Granite-4.0-H-Tiny Q4_K_M on Bluezone", "spec/granite-4.0-h-tiny-on-bluezone-sm89/target"),
        ("Optimize Granite-4.0-H-Tiny Q2_K on Bluezone", "bluezone-sm89"),
        ("Optimize LFM2.5-24B-A2B on Bluezone", "spec/lfm2.5-24b-a2b-on-bluezone-sm89/target"),
        ("Optimize MiMo-V2.6-Flash MXFP4 on DGX Spark", "spec/mimo-mxfp4-on-dgx-spark/target"),
        ("Optimize Muse-Spark-Open on DGX Spark", "spec/muse-spark-open-on-dgx-spark/target"),
    ):
        res = so_binding.resolve_target_binding(prompt, {}, {}, cat)
        assert res.status == "resolved" and res.target is not None and res.target["id"] == expected_tid, (prompt, res)


def test_host_path_injection_defense_in_depth() -> None:
    hostile = [
        {
            "model_id": "model/mistral-custom-7b",
            "label": r"C:\Users\alice\secret\mistral-custom-7b-Q4_K_M.gguf",
            "local_path": "/var/private/alice/mistral-custom-7b-Q4_K_M.gguf",
            "filename": "mistral-custom-7b-Q4_K_M.gguf",
            "quant": "Q4_K_M",
            "compatible_targets": ["bluezone-sm89", "/home/alice/bad-target"],
            "source": "registered_gguf",
            "gguf_inspection": {
                "path": r"D:\secret\models\mistral-custom-7b-Q4_K_M.gguf",
                "gguf_architecture": "llama",
            },
        }
    ]
    sanitized = so_binding.sanitize_dynamic_model_entries(hostile)
    forbidden = ("C:\\Users", "/var/private", "D:\\secret", "/home/alice", "alice", ".gguf")
    _assert_zero_host_paths(sanitized, forbidden, label="sanitize_dynamic_model_entries")

    cat = so_catalog.build_catalog_index(ONTO_ROOT, dynamic_models=hostile)
    res = so_binding.resolve_target_binding("Optimize mistral-custom-7b Q4_K_M on bluezone-sm89", {}, {}, cat)
    assert res.status == "resolved" and res.target is not None
    _assert_zero_host_paths(res.target["doc"], forbidden, label="hostile target doc")


def test_local_gguf_discovery_without_registry_binds_cleanly(tmp_path: Path) -> None:
    models_dir = tmp_path / "discovered-models"
    gguf_path = _write_synthetic_gguf(
        models_dir / "phi4-mini-custom-Q4_K_M.gguf",
        arch="phi3",
        name="Phi4-Mini-Custom",
    )
    overlay_dir = tmp_path / "ephemeral-overlay"
    prep = intent_compiler.prepare_dynamic_ontology(
        "Optimize phi4-mini-custom Q4_K_M decode throughput on bluezone-sm89",
        ontology_dir=ONTO_ROOT,
        overlay_dir=overlay_dir,
        registry_path=tmp_path / "nonexistent-registry.json",
        search_dirs=[models_dir],
    )
    assert prep["used_dynamic"] is True
    assert prep["resolved_model"] == "model/phi4-mini-custom"
    assert prep["target"] != "bluezone-sm89"

    diag = so_catalog.check_spec_json(overlay_dir, prep["target"])
    assert diag["ok"] is True, diag
    assert diag["blocking_issues"] == []

    forbidden = (str(tmp_path), str(gguf_path), "discovered-models", gguf_path.name)
    for yf in sorted((overlay_dir / "examples" / "given").glob("dynamic-*.yaml")):
        _assert_zero_host_paths(yf.read_text(encoding="utf-8"), forbidden, label=yf.name)
    tpath = overlay_dir / "examples" / "specs" / f"{so_catalog.slugify(prep['target'].removeprefix('spec/').removesuffix('/target'))}.target.yaml"
    _assert_zero_host_paths(tpath.read_text(encoding="utf-8"), forbidden, label=tpath.name)


def test_env_registry_path_plain_english_compile_intent_works_out_of_the_box(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pure behavioral negative control using existing compile_intent signature + FACTORY_MODEL_REGISTRY_PATH."""
    gguf_path = _write_synthetic_gguf(
        tmp_path / "vault-env" / "qwen3-14b-custom-Q4_K_M.gguf",
        arch="qwen3",
        name="Qwen3-14B-Custom",
    )
    gguf_info = model_catalog.inspect_gguf_metadata(gguf_path)
    reg_path = _write_temp_registry(
        tmp_path / "registry.json",
        [
            {
                "model_id": "model/qwen3-14b-custom",
                "pack_id": "qwen3-14b-custom-q4_k_m",
                "label": "Qwen3-14B-Custom",
                "architecture": "dense",
                "quant": "Q4_K_M",
                "vram_gb": 9.8,
                "size_gb": 8.75,
                "size_bytes": 9_395_240_960,
                "local_path": str(gguf_path),
                "compatible_targets": ["bluezone-sm89"],
                "source": "registered_gguf",
                "verification_status": "local_gguf_verified",
                "gguf_inspection": gguf_info,
            }
        ],
    )
    monkeypatch.setenv("FACTORY_MODEL_REGISTRY_PATH", str(reg_path))
    monkeypatch.delenv("FACTORY_MODELS_DIR", raising=False)

    run_dir = tmp_path / "env-intent-run"
    prompt = "Optimize qwen3-14b-custom Q4_K_M decode throughput on bluezone-sm89"

    async def fake_invoke(_user_prompt: str, _system_prompt: str) -> dict[str, Any]:
        ground_doc = yaml.safe_load((run_dir / "ground.yaml").read_text(encoding="utf-8"))
        dec = _build_custom_model_decision(ground_doc, "Qwen3-14B-Custom")
        return {"text": "```yaml\n" + yaml.safe_dump(dec, sort_keys=False, allow_unicode=True) + "```"}

    status = asyncio.run(
        intent_compiler.compile_intent(
            prompt,
            run_dir,
            ontology_dir=ONTO_ROOT,
            invoke=fake_invoke,
        )
    )
    assert status["state"] == "succeeded", status
    assert status["findings"] == 0, status
    assert status["planner_compatible"] is True, status

    contract_doc = yaml.safe_load((run_dir / "contract.yaml").read_text(encoding="utf-8"))
    assert contract_doc["subject"]["model"]["description"] == "model/qwen3-14b-custom"
    assert contract_doc["subject"]["machine"]["hardware"] == "hw/bluezone-sm89"
    forbidden = (str(tmp_path), str(gguf_path), "vault-env", gguf_path.name)
    for fname in ("request.json", "ground.yaml", "contract.yaml"):
        txt = (run_dir / fname).read_text(encoding="utf-8")
        _assert_zero_host_paths(txt, forbidden, label=f"env/{fname}")
        assert "granite" not in txt.lower()


def test_dynamic_moe_misfit_spaced_aliases_and_system_ontology_decoupling(tmp_path: Path) -> None:
    import ast
    import importlib.util

    # 1. Verify system-ontology stays strictly decoupled from jiuwenswarm and so_binding stays stdlib-only.
    for tool_name in ("so_binding.py", "so_catalog.py", "so_lower.py", "so_stage0.py"):
        src = (TOOLS_DIR / tool_name).read_text(encoding="utf-8")
        tree = ast.parse(src, filename=tool_name)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("jiuwenswarm"), (tool_name, alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("jiuwenswarm"), (tool_name, node.module)

    # Verify so_binding loads standalone without tools/ on sys.path (matching intent_compile._load_so_binding).
    spec = importlib.util.spec_from_file_location("_standalone_so_binding_check", TOOLS_DIR / "so_binding.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.modules.pop(spec.name, None)

    # 2. MoE/Hybrid-MoE registered GGUF > 16 GiB reports real VRAM misfit on bluezone-sm89 and passes so_check.
    entries = [
        {
            "model_id": "model/open-orca-13b",
            "pack_id": "open-orca-13b-q4-k-m",
            "label": "Open Orca 13B",
            "architecture": "hybrid-moe",
            "quant": "Q4_K_M",
            "size_bytes": 19_000_000_000,
            "local_path": "/home/bob/models/open-orca-13b-Q4_K_M.gguf",
            "compatible_targets": ["bluezone-sm89"],
            "source": "registered_gguf",
            "gguf_inspection": {
                "path": "/home/bob/models/open-orca-13b-Q4_K_M.gguf",
                "gguf_architecture": "mixtral",
                "expert_count": 16,
                "is_moe": True,
                "is_hybrid": True,
            },
        }
    ]
    cat = so_catalog.build_catalog_index(ONTO_ROOT, dynamic_models=entries)
    res_spaced = so_binding.resolve_target_binding("Optimize Open Orca 13B Q4_K_M on Bluezone", {}, {}, cat)
    assert res_spaced.status == "resolved" and res_spaced.target is not None
    assert res_spaced.target["model"] == "model/open-orca-13b"
    assert res_spaced.target["diag"]["ok"] is True
    assert res_spaced.target["spills_to_storage"] is True
    assert res_spaced.target["misfits"], "Expected >16 GiB dynamic model to detect gpu_vram misfit"
    _assert_zero_host_paths(res_spaced.target["doc"], ("/home/bob", "open-orca-13b-Q4_K_M.gguf"), label="moe target doc")

    # 3. Direct build_binding_catalog(ws, dynamic_models=...) also binds cleanly without mutating caller ws.
    ws = so_check.Workspace(ONTO_ROOT)
    orig_count = len(ws.objects)
    bcat = so_binding.build_binding_catalog(ws, dynamic_models=entries)
    assert len(ws.objects) == orig_count
    bres = so_binding.resolve_target_binding("Optimize open-orca-13b Q4_K_M on bluezone-sm89", {}, {}, bcat)
    assert bres.status == "resolved" and bres.target is not None
    assert bres.target["model"] == "model/open-orca-13b"

"""Local regressions for LiquidAI binding and optional multi-platform pack discovery."""
from __future__ import annotations

import copy
import itertools
import json
import os
from pathlib import Path
import re
import sys
import time

import pytest

from jiuwenswarm.factory import requirements as req

ROOT = Path(__file__).resolve().parents[2] / "system-ontology"
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

import so_binding  # noqa: E402
import so_catalog  # noqa: E402
import so_check  # noqa: E402
import so_packs  # noqa: E402
import so_stage0  # noqa: E402

LFM = "spec/lfm2.5-24b-a2b-on-bluezone-sm89/target"
SPARK = "spark-gb10"
BLUEZONE = "bluezone-sm89"


@pytest.fixture(scope="module")
def workspace():
    return so_check.Workspace(ROOT)


@pytest.fixture(scope="module")
def catalog(workspace):
    return so_catalog.build_catalog_index(ROOT, ws=workspace)


def test_lfm_bluezone_spec(workspace):
    spec = workspace.objects[LFM]
    assert so_check.check_spec(workspace, spec)[0] == []
    assert spec["given"] == {
        "model": "model/lfm2.5-24b-a2b",
        "hardware": "hw/bluezone-sm89",
        "environment": "env/bluezone-sm89-cuda132",
    }
    model = workspace.objects[spec["given"]["model"]]
    ops = {op["id"]: op for op in model["operations"]}
    router = ops["expert_router"]
    assert router["kind"] == "selection"
    assert router["selects"]["operation"] == "expert_ffn"
    assert (router["selects"]["pick"], router["selects"]["out_of"]) == (4, 64)
    assert "moe_weights" in ops["expert_ffn"]["reads"]
    statements = {s["property"]: s["value"] for s in model["statements"]}
    assert (statements["params_total"], statements["params_active_per_token"]) == (24e9, 2e9)
    assert statements["checkpoint_digest_status"] == "unverified_pending_staged_pack_manifest"
    assert not re.search(r"[0-9a-f]{64}", json.dumps([model, spec]), re.I)


def test_lfm_aliases_and_existing_models(catalog):
    for vendor, family, sep, active_sep in itertools.product(
        ("", "LiquidAI ", "LiquidAI/"), ("LFM2.5", "LFM 2.5"), ("-", " ", "/"), ("-", " ", "/")
    ):
        name = f"{vendor}{family}{sep}24B{active_sep}A2B"
        result = so_binding.resolve_target_binding(f"Optimize {name} on Bluezone", {}, {}, catalog)
        assert result.status == "resolved" and result.target["id"] == LFM, name
        assert req._detect_model_families(name) == {"lfm"}
    for name, target in (
        ("Granite-4.0-H-Tiny Q4_K_M on Bluezone", "spec/granite-4.0-h-tiny-on-bluezone-sm89/target"),
        ("Granite-4.0-H-Tiny Q2_K on Bluezone", BLUEZONE),
        ("MiMo-V2.6-Flash Uniform IQ2_XS on DGX Spark", "spec/mimo-uniform-iq2-xs-on-dgx-spark/target"),
        ("MiMo-V2.6-Flash MXFP4 on DGX Spark", "spec/mimo-mxfp4-on-dgx-spark/target"),
        ("Muse Spark Open NVFP4 on DGX Spark", "spec/muse-spark-open-on-dgx-spark/target"),
    ):
        result = so_binding.resolve_target_binding("Optimize " + name, {}, {}, catalog)
        assert result.status == "resolved" and result.target["id"] == target, name


def test_stage0_lfm_and_existing_spark_route(catalog, monkeypatch):
    def unexpected_v2_load():
        pytest.fail("The legacy workflow must be independent of the optional v2 catalog")

    monkeypatch.setattr(so_packs, "load_multiplatform_pack_catalog", unexpected_v2_load)
    opts = {"packs": ["bpw25", "headroom-down-iq3"], "reference_pack": "uniform-iq2-xs",
            "physical_target": "waterloo-spark-001"}
    for prompt, options, expected in (
        ("Optimize LFM2.5-24B-A2B on Bluezone", {}, "model/lfm2.5-24b-a2b"),
        ("Compare MiMo-V2.6-Flash BPW2.5 and headroom-down-iq3 against Uniform IQ2_XS on DGX Spark",
         opts, "model/mimo-v2.6-flash-mopd-uniform-iq2-xs"),
    ):
        plan = so_stage0.build_stage0_plan(
            prompt, onto_dir=ROOT, catalog=catalog, compile_options=options,
            answers={"mode": "improve", "freedom": "runtime_strategy_only", "safety_bar": "L2_greedy_exact"},
        )
        assert plan["system_facts"]["model"] == expected
        if options:
            assert plan["state"] == "READY_TO_LOCK"
            task = so_stage0.build_task_input(plan, plan["system_facts"]["target"], ROOT)
            assert task["compile_options"] == options


@pytest.mark.parametrize("fragment,count", [
    ("lfm2.5 ", 40_000),
    ("Optimize LFM2.5-24B-A2B on Bluezone (bluezone-sm89) ", 5_500),
    ("Optimize LFM2.5-24B-A2B on Bluezone RTX 4080 SUPER DGX Spark H100 ", 4_300),
])
def test_large_binding_input(catalog, fragment, count):
    text = fragment * count
    start = time.perf_counter()
    result = so_binding.resolve_target_binding(text, {}, {}, catalog)
    elapsed = time.perf_counter() - start
    assert elapsed < 0.5, (len(text), elapsed)
    assert (result.target is None) == (result.to_clarification() is not None)


def test_weight_formats_and_runtime_precision_are_independent():
    for noun, verb, dtype in itertools.product(
        ("KV cache", "K/V cache", "KV-cache", "norms"), ("uses", "must be", "should remain", "shall use"),
        ("f16", "fp16", "bf16"),
    ):
        phrase = f"{noun} {verb} {dtype}"
        assert req._detect_quants(phrase) == set()
        assert req._detect_quants(f"Q4_K_M weights; {phrase}") == {"q4_k_m"}
    for mod in ("embedding", "token embedding", "attention output projection", "MoE"):
        prompt = f"Optimize Granite-4.0-H-Tiny with bf16 norms plus Q4_K_M {mod} weights and f16 KV cache"
        doc = {
            "schema": "intent.contract/2",
            "objective": {"kind": "improve", "request": prompt},
            "subject": {"model": {"name": "IBM Granite-4.0-H-Tiny", "quant": "Q2_K"}},
        }
        assert req._detect_quants(prompt) == {"q4_k_m"}
        assert any(p["code"] == "quantization_binding_conflict" for p in req.grounding_problems(doc))
        doc["subject"]["model"]["quant"] = "Q4_K_M"
        assert not any(p["code"] == "quantization_binding_conflict" for p in req.grounding_problems(doc))


def test_spark_v1_optional_fields_and_identity():
    catalog = so_packs.load_pack_catalog()
    assert catalog["schema"] == "spark.pack-catalog/1"
    for pid, original in catalog["packs"].items():
        for field, value in itertools.product(
            ("label", "id", "staging_request", "smoke_request"), (None, "", "   ", 88, "normal-id")
        ):
            entry = {**original, field: value}
            variant = {**catalog, "packs": {pid: entry}}
            result = so_packs.resolve_pack_routes([pid], catalog=variant)
            assert result["ok"], (pid, field, value)
            assert result["packs"][0]["verified_pack_identity"] == original["verified_pack_identity"]


def test_multiplatform_discovery_and_routes():
    multi = so_packs.load_multiplatform_pack_catalog()
    assert multi["schema"] == "intent.pack-catalog/2"
    assert so_packs.list_targets(multi) == [BLUEZONE, SPARK]
    spark = so_packs.list_packs()
    assert len(spark) == 4
    for alias in (SPARK, "tpc-spark-001", "DGX Spark", "hw/dgx-spark"):
        listed = so_packs.list_packs_for_target(alias, multi)
        for new, old in zip(listed, spark, strict=True):
            assert new["verified"] and new["verification_status"] == "verified"
            assert {key: new[key] for key in old} == old
    logical = so_packs.list_packs_for_target(BLUEZONE)
    ids = [pack["pack_id"] for pack in logical]
    assert ids == ["granite-q2-k", "granite-q4-k-m", "lfm2.5-24b-a2b"]
    assert not re.search(r"[0-9a-f]{64}", json.dumps(multi["targets"][BLUEZONE]), re.I)
    assert so_packs.list_packs_for_target(BLUEZONE, include_unverified=False) == []
    assert so_packs.resolve_pack("bpw25", target_profile=BLUEZONE) is None
    for profile, section in multi["targets"].items():
        for pid, entry in section["packs"].items():
            for alias in entry["aliases"]:
                pack = so_packs.resolve_pack(alias, multi, target_profile=profile, require_verified=False)
                assert pack["pack_id"] == pid and pack["verified"] == (profile == SPARK)
                route = so_packs.resolve_pack_routes([alias], catalog=multi, target_profile=profile)
                assert route["ok"] == (profile == SPARK)
                if profile == BLUEZONE:
                    assert route["clarification"]["kind"] == "unverified_pack"
                    assert pack["files"] == [] and pack["manifest_sha256"] is None
    options = dict(catalog=multi, target_profile=BLUEZONE, require_verified=False)
    assert so_packs.resolve_pack_routes(ids[:2], reference_label=ids[2], **options)["ok"]
    assert not so_packs.resolve_pack_routes(ids[:2], reference_label=ids[1], **options)["ok"]


def test_unrelated_v2_section_cannot_block_spark(tmp_path):
    clean = so_packs.load_multiplatform_pack_catalog()
    path = tmp_path / "multi.json"
    for field, value in (("aliases", [SPARK]), ("hardware_id", "hw/dgx-spark"),
                         ("physical_target", "tpc-spark-001"), ("packs", None), ("target_profile", SPARK)):
        changed = copy.deepcopy(clean)
        changed["targets"][BLUEZONE][field] = value
        path.write_text(json.dumps(changed), encoding="utf-8")
        loaded = so_packs.load_multiplatform_pack_catalog(path)
        assert so_packs.list_packs_for_target(SPARK, loaded) == so_packs.list_packs_for_target(SPARK, clean)
        assert so_packs.resolve_pack("bpw25", loaded, target_profile="tpc-spark-001")["verified"]
    clean["targets"][BLUEZONE]["packs"]["granite-q4-k-m"]["aliases"].append("Uniform IQ2_XS")
    assert so_packs.resolve_pack("Uniform IQ2_XS", clean)["pack_id"] == "uniform-iq2-xs"


@pytest.mark.parametrize("multi", [True, False])
def test_catalog_cache_and_existing_digest_checks(tmp_path, multi):
    loader = so_packs.load_multiplatform_pack_catalog if multi else so_packs.load_pack_catalog
    path = tmp_path / "packs.json"
    original = loader()
    content = json.dumps(original)
    path.write_text(content, encoding="utf-8")
    stamp = path.stat()
    loader(path).clear()
    assert loader(path) == original
    entries = original["targets"][SPARK]["packs"] if multi else original["packs"]
    for pid, entry in entries.items():
        for digest in (entry["verified_pack_identity"], entry["manifest"]["files"][0]["sha256"]):
            changed = content.replace(digest, "0" * len(digest))
            path.write_text(changed, encoding="utf-8")
            os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            assert path.stat().st_size == stamp.st_size
            assert so_packs.resolve_pack(pid, loader(path), require_verified=False) is None
            path.write_text(content, encoding="utf-8")
            assert so_packs.resolve_pack(pid, loader(path)) is not None

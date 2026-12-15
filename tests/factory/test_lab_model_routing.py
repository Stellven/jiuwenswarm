"""Mixed inventories on enrolled Lab workers, exercised without GPUs."""

import hashlib
import json

import pytest

from deploy.lab_agent.lab_loop_manager import (
    NSparkLabManager,
    TargetConfigError,
    _normalize_target_capabilities,
)
from jiuwenswarm.factory.lab_packaging import StageError, build_model_pack_descriptor


GRANITE = "a" * 64
MIMO = "b" * 64
LFM = "c" * 64


@pytest.fixture
def manager(tmp_path, monkeypatch):
    targets = []
    for worker, profile, model, digest in (
        ("first", "spark-gb10", "granite", GRANITE),
        ("second", "spark-gb10", "mimo", MIMO),
        ("x86", "rtx4090-x86", "lfm2.5-24b-a2b", LFM),
    ):
        targets.append({
            "target_id": worker, "team_id": "lab", "profile": profile, "enabled": True,
            "capabilities": {"models": {model: {"ready": True, "pack_manifest_sha256": digest}}},
        })
    config = tmp_path / "targets.json"
    config.write_text(json.dumps({
        "factory_home": str(tmp_path / "factory"), "factory_token_file": "-", "rsi_token_file": "-",
        "targets": targets,
    }))
    mgr = NSparkLabManager(config)

    def probe(tid):
        cfg = mgr.targets_cfg[tid]
        target, caps, readiness = _normalize_target_capabilities(cfg, cfg.get("live"))
        return {"health": {"reachable": True}, "target": target, "capabilities": caps, "readiness": readiness}

    monkeypatch.setattr(mgr, "probe_target", probe)
    try:
        yield mgr
    finally:
        mgr.close()


def _handoff(model, digest, **kwargs):
    return {
        "task_id": "campaign", "run_id": "run", "candidate_id": model,
        "delivery_key": model, "target_profile": "spark-gb10", "auto_prepare": True,
        "source": {"base_commit": "1" * 40, "head_tree": "2" * 40, "recipe": "llama-server-cuda-sm121"},
        "model": {"id": model, "pack_manifest_sha256": digest}, **kwargs,
    }


def _compile(rec, recipe):
    return {
        "recipe": recipe["name"], "recipe_sha256": recipe["sha256"], "executable_sha256": "e" * 64,
        "compile_log_sha256": "f" * 64, "warm": True, "seconds": 0.1,
    }


def test_source_delivery_picks_exact_pack_and_keeps_its_owner(manager):
    for model, sha, worker, other in (("mimo", MIMO, "second", "first"), ("granite", GRANITE, "first", "second")):
        payload = _handoff(model, sha)
        first = manager.submit_source_delivery(payload, compiler_fn=_compile)
        assert first["delivery"]["target_id"] == first["target_id"] == worker
        assert first["model_readiness"]["matched_model_id"] == model
        assert first["model_readiness"]["pack_manifest_sha256"] == sha
        retry = manager.submit_source_delivery(dict(payload, target_id=other), compiler_fn=_compile)
        assert retry["target_id"] == worker and retry["request_id"] == first["request_id"]


def test_staged_model_id_and_pin_must_agree_on_the_same_worker(manager):
    with pytest.raises(TargetConfigError) as exc:
        manager.submit_source_delivery(_handoff("granite", MIMO), compiler_fn=_compile)
    assert exc.value.code == "model_not_staged"


def test_matching_lfm_receipt_can_route_to_the_other_profile(manager):
    payload = _handoff("lfm2.5-24b-a2b", LFM, target_profile="rtx4090-x86")
    payload["source"]["recipe"] = "llama-server-cpu"
    result = manager.submit_source_delivery(payload, compiler_fn=_compile)
    assert result["target_id"] == "x86"
    assert result["model_readiness"]["pack_manifest_sha256"] == LFM


@pytest.mark.parametrize("inventory, code", [
    (None, "model_not_staged"),
    ({"lfm2.5-24b-a2b": {"pack_manifest_sha256": GRANITE, "aliases": [LFM]}}, "model_not_staged"),
    ({LFM: {"sha256": LFM}}, "model_not_staged"),
    ({"lfm": {"pack_manifest_sha256": LFM, "readable": False}}, "model_not_ready"),
    ({"lfm": {"pack_manifest_sha256": LFM, "ready": "false"}}, "model_not_ready"),
])
def test_missing_or_unreadable_lfm_cannot_use_another_pack_or_profile(manager, inventory, code):
    manager.targets_cfg["second"]["enabled"] = False
    manager.targets_cfg["first"]["capabilities"] = {} if inventory is None else {"models": inventory}
    with pytest.raises(TargetConfigError) as exc:
        manager.submit_source_delivery(_handoff("lfm2.5-24b-a2b", LFM), compiler_fn=_compile)
    assert (exc.value.http_status, exc.value.code) == (412, code)
    assert exc.value.details["rejections"]["first"]["details"]["requested_model"] == LFM
    delivery, = manager.deliveries.list_deliveries()
    assert delivery["stages"]["compilation"]["status"] == "pending"
    assert delivery["stages"]["model_readiness"]["status"] == "blocked"
    assert delivery["stages"]["model_readiness"]["error_code"] == code
    assert delivery["target_id"] is None


@pytest.mark.parametrize("worker, code", [
    ("missing", "unknown_target"), ("x86", "target_profile_mismatch"), ("first", "model_not_staged"),
    ("second", "target_profile_mismatch"),
])
def test_explicit_source_target_cannot_bypass_eligibility(manager, worker, code):
    manager.targets_cfg["second"]["live"] = {"target": {"profile": "rtx4090-x86"}}
    with pytest.raises(TargetConfigError) as exc:
        manager.submit_source_delivery(_handoff("mimo", MIMO, target_id=worker), compiler_fn=_compile)
    assert (exc.value.http_status, exc.value.code) == (412, code)
    # A rejected request must not reserve a worker under the delivery key.
    del manager.targets_cfg["second"]["live"]
    result = manager.submit_source_delivery(_handoff("mimo", MIMO, target_id="second"), compiler_fn=_compile)
    assert result["reused"] and result["target_id"] == "second"


@pytest.mark.parametrize("route", [{}, {"target_id": "second"}, {"target_affinity": "second"}])
def test_team_boundary_applies_to_all_routes(manager, route):
    manager.registry.allow_spillover = False
    with pytest.raises(TargetConfigError) as exc:
        manager.submit_source_delivery(_handoff("mimo", MIMO, team_id="other", **route), compiler_fn=_compile)
    assert exc.value.code == "target_team_mismatch"


def test_subject_pack_must_match_compiled_task_even_for_json_contract(manager):
    model = {"pack_manifest_sha256": GRANITE, "pack_manifest_size": 37}
    contract = {"subject": {"model": {"manifest_sha256": MIMO}}}
    package = {
        "schema": "factory.lab-package/2", "contract": {"document": json.dumps(contract)},
        "lab_task": {"lab_profile": "spark-gb10", "model": model},
    }
    with pytest.raises(TargetConfigError) as exc:
        manager._select_target_for_package(package)
    assert exc.value.code == "model_pack_mismatch"


def test_compiled_pack_preference_respects_affinity_leases_and_live_inventory(manager):
    task = {"lab_profile": "spark-gb10", "model": {"pack_manifest_sha256": MIMO, "pack_manifest_size": 37}}
    package = {"schema": "factory.lab-package/2", "lab_task": task}
    select = manager._select_target_for_package
    assert select(package) == "second"
    task["extensions"] = {"target_affinity": "first"}
    assert select(package) == "first"
    del task["extensions"]
    manager.registry.enqueue(dict(team_id="lab", idem_key="lease", proposal_id="run", purpose="fast_screening",
                                  target_affinity="second"))
    lease = manager.registry.dispatch_next()
    assert lease.target_id == "second"
    assert select(package) == "first"
    assert manager.registry.snapshot("second")["run_id"] == lease.run_id
    manager.registry.release_unstarted("second", lease.run_id)
    # A stale static cache claim cannot outrank the live inventory. Both peers
    # can receive the sealed weights, so normal round robin applies.
    entry = {"pack_manifest_sha256": MIMO, "pack_manifest_size": 38}
    manager.targets_cfg["second"]["live"] = {"capabilities": {"models": {"mimo": entry}}}
    assert {select(package), select(package)} == {"first", "second"}


def test_manifest_and_local_weights_must_agree_with_the_pinned_identity(tmp_path):
    shard = tmp_path / "model.gguf"
    shard.write_bytes(b"granite")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"format": "factory.pack-manifest/1", "files": [{
        "name": shard.name, "bytes": shard.stat().st_size, "sha256": hashlib.sha256(shard.read_bytes()).hexdigest(),
    }]}))
    pin = hashlib.sha256(manifest.read_bytes()).hexdigest()
    packed = build_model_pack_descriptor(model_id="granite", pack_manifest_path=manifest, pack_manifest_sha256=pin)
    assert packed["pack_manifest_sha256"] == pin and packed["total_bytes"] == len(b"granite")
    with pytest.raises(StageError) as exc:
        build_model_pack_descriptor(model_id="mimo", pack_files=[shard], pack_manifest_sha256=MIMO)
    assert exc.value.code == "model_pack_mismatch"
    with pytest.raises(StageError) as exc:
        build_model_pack_descriptor(model_id="mimo", pack_manifest_path=manifest, pack_manifest_sha256=MIMO)
    assert exc.value.code == "model_pack_mismatch"
    shard.write_bytes(b"changed")
    with pytest.raises(StageError) as exc:
        build_model_pack_descriptor(model_id="granite", pack_manifest_path=manifest, pack_manifest_sha256=pin)
    assert exc.value.code == "model_pack_mismatch"

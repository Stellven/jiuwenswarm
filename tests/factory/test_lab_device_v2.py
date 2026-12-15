"""Queue assembled v2 deliveries without binding unprepared packages to a GPU."""
import hashlib
import json

import pytest

from jiuwenswarm.factory import lab_packaging, release
from jiuwenswarm.factory.lab_mailbox import Mailbox
from test_lab_manager_e2e_issues import (
    _fixture_arm64_elf, _fixture_oci_layer, _write_contract, llm, offline_oci_export,  # noqa: F401
)


@pytest.fixture
def manager(tmp_path, monkeypatch):
    workers = {name: Mailbox(tmp_path / name) for name in ("spark-a", "spark-b")}
    config = tmp_path / "manager.json"
    config.write_text(json.dumps(dict(
        factory_home=str(tmp_path / "factory"), factory_token_file="unused", rsi_token_file="unused",
        device_queue=dict(enabled=True),
        targets=[dict(target_id=name, team_id="lab", profile="spark-gb10", enabled=True,
                      mailbox_url=f"http://{name}.invalid") for name in workers],
    )))
    manager = llm.NSparkLabManager(config)
    devices = {name: dict(gpu_uuid=f"GPU-12345678-1111-2222-3333-{n:012x}", free_vram_bytes=64 << 30,
                          busy=True, lease_owner=None) for n, name in enumerate(workers)}

    def probe(target_id):
        return dict(target_id=target_id, profile="spark-gb10", enabled=True,
                    health=dict(reachable=True, body=dict(device=dict(devices[target_id], observed_at=llm.utc_now()))),
                    capabilities=dict(disk_free_bytes=64 << 30), readiness=dict(ready=True, advertised=True))

    monkeypatch.setattr(manager, "probe_target", probe)
    monkeypatch.setattr(manager, "_mailbox", lambda target_id, role: workers[target_id])
    try:
        yield manager, workers, devices
    finally:
        manager.close()


@pytest.fixture
def compiled(tmp_path):
    files = {}

    def put(name, content):
        path = tmp_path / name
        path.write_bytes(content)
        sha = hashlib.sha256(content).hexdigest()
        files[sha] = path
        return dict(sha256=sha, size=len(content))

    executable = _fixture_arm64_elf(b"test-server")
    manifest = dict(schema="factory.compiled-engine/1", executable="llama-server",
                    files={"llama-server": hashlib.sha256(executable).hexdigest()})
    archive = put("engine.tar", _fixture_oci_layer({"manifest.json": json.dumps(manifest).encode(),
                                                    "bin/llama-server": executable}))
    receipt = put("receipt.json", json.dumps({"schema": "factory.builder-receipt/1", "target_platform": "linux/arm64",
                                               "archive_sha256": archive["sha256"]}).encode())
    shard = put("model.gguf", b"fixture model")
    pack = put("pack.json", json.dumps({
        "format": "factory.pack-manifest/1",
        "files": [dict(name="model.gguf", sha256=shard["sha256"], bytes=shard["size"], role="shard")],
    }).encode())
    contract, digest = _write_contract(tmp_path / "contract.json")
    recipe = lab_packaging.assembly_recipe_definition("llama-spark-runtime")
    package = dict(
        schema="factory.lab-package/2",
        origin=dict(run_id="run", task_id="compiled", node_id="deliver", candidate_id="alpha"),
        contract=dict(id="mimo-iq2-xs-v1", sha256=digest, document=contract.read_text()),
        compiled_engine=dict(archive=archive, builder_receipt=receipt),
        lab_task=dict(lab_task_id="v2", purpose="acceptance", lab_profile="spark-gb10",
                      assembly_recipe=dict(ref="llama-spark-runtime", sha256=recipe["sha256"]),
                      model=dict(pack_manifest_sha256=pack["sha256"], pack_manifest_size=pack["size"]),
                      arm=dict(id="candidate", args=["--ctx-size", "2048"], env={}),
                      tests=[dict(id="measure", profiled=False, repeats=1,
                                  workload=dict(ref="pp512_tg32", sha256="d" * 64),
                                  benchmark=dict(ref="llama-bench", sha256="e" * 64))],
                      extensions={}),
    )
    return package, files


def test_v2_queue_stages_before_binding_and_publishes_once(manager, compiled, offline_oci_export):
    lab, workers, devices = manager
    worker = workers["spark-a"]
    unsigned, files = compiled
    package = lab_packaging.seal_lab_package_v2(unsigned)
    accepted = lab.submit_v2_package(dict(package=package))
    rid = accepted["request_id"]
    dispatcher = lab.dispatcher
    assert accepted["target_id"] is None and dispatcher.inbox.package(rid) == package
    # Receipt of the manifest authorizes the model member.
    for sha, path in sorted(files.items(), key=lambda item: item[1].suffix == ".gguf"):
        dispatcher.inbox.blob_upload(rid, dict(sha256=sha, size=path.stat().st_size), path)
    prepared = lab.assemble_v2_delivery(rid)
    agent = prepared["agent_request_id"]
    assert prepared["target_id"] is None and prepared["model_readiness"]["ready"]
    assert dispatcher.metadata(agent)["kind"] == "execution"
    assert not dispatcher.queue.pending() and not worker.requests()
    assert not lab.dispatch_v2_delivery(rid)["published"]
    dispatcher.tick()
    assert lab.collect_v2_delivery(rid)["state"] == "queued"
    assert not worker.requests() and lab.deliveries.get(rid)["target_id"] is None
    devices["spark-a"]["busy"] = False
    dispatcher.tick()
    assert lab.collect_v2_delivery(rid)["state"] == "requested"
    assert lab.dispatch_v2_delivery(rid)["published"]
    assert lab.deliveries.get(rid)["target_id"] == "spark-a"
    with pytest.raises(lab_packaging.DeliveryConflictError):
        lab.deliveries.record_runtime_dispatch(rid, target_id="spark-b", mailbox_request_id=agent)
    assert len(worker.delivery_queue()) == 1
    assert worker.latest(agent, "request")["body"]["v2_request_id"] == rid
    assert not worker.blobs_missing(agent, release.blobs(worker.package(agent)["release"]["document"]))

    # The previous worker must close its unclaimed request before the next one can publish.
    devices["spark-a"]["busy"] = True
    devices["spark-b"]["busy"] = False
    dispatcher.tick()
    assert worker.latest(agent, "cancel")
    assert lab.collect_v2_delivery(rid)["state"] == "queued"
    assert not lab.dispatch_v2_delivery(rid)["published"]
    retry_at = dispatcher.queue.get(agent)["next_attempt_at"]
    dispatcher.queue.clock = lambda: retry_at
    dispatcher.tick()
    assert lab.collect_v2_delivery(rid)["target_id"] == "spark-b"
    assert workers["spark-b"].latest(agent, "request")["body"]["v2_request_id"] == rid
    assert lab.req_custody[agent]["target_id"] == "spark-b"
    delivery = lab.deliveries.get(rid)
    assert delivery["target_id"] == delivery["stages"]["runtime_evaluation"]["details"]["target_id"] == "spark-b"
    assert delivery["stages"]["runtime_evaluation"]["details"]["mailbox_request_id"] == agent


def test_auto_prepare_stages_local_files_and_preserves_requested_target(manager, compiled, offline_oci_export):
    lab, workers, devices = manager
    unsigned, files = compiled
    package = lab_packaging.seal_lab_package_v2(unsigned)
    with pytest.raises(ValueError, match="No configured device"):
        lab.submit_v2_package(dict(package=package, target_id="missing"))
    assert not lab.deliveries.list_deliveries()
    local = {path.name: str(path) for path in files.values()}
    args = dict(package=package, target_id="spark-b", auto_prepare=True, publish=True,
                archive_path=local["engine.tar"], builder_receipt_path=local["receipt.json"],
                pack_manifest_path=local["pack.json"], local_shard_paths={sha: str(p) for sha, p in files.items()})
    prepared = lab.submit_v2_package(args)
    assert not prepared["dispatch"]["published"]
    assert lab.submit_v2_package(args)["reused"]
    assert len(lab.dispatcher.queue.pending()) == 1
    devices["spark-a"]["busy"] = False
    lab.dispatcher.tick()
    assert not workers["spark-a"].requests()
    devices["spark-b"]["busy"] = False
    lab.dispatcher.tick()
    assert lab.collect_v2_delivery(prepared["request_id"])["target_id"] == "spark-b"


def test_v2_preserves_pins_and_keeps_screenings_on_fixed_worker(manager, compiled):
    lab, workers, _ = manager
    unsigned, _ = compiled
    extensions = unsigned["lab_task"]["extensions"]
    extensions["target_affinity"] = "spark-a"
    package = lab_packaging.seal_lab_package_v2(unsigned)
    with pytest.raises(llm.TargetConfigError, match="Conflicting"):
        lab.submit_v2_package(dict(package=package, target_id="other"))
    assert not lab.deliveries.list_deliveries()
    staged = lab.submit_v2_package(dict(package=package))
    rid = staged["request_id"]
    assert lab.dispatcher.metadata(rid)["requirements"]["target_affinity"] == "spark-a"
    with pytest.raises(lab_packaging.DeliveryConflictError):
        lab.assemble_v2_delivery(rid, dict(target_id="spark-b"))
    extensions[lab_packaging.WAVE_COMPARISON_EXTENSION] = True
    with pytest.raises(ValueError, match="screening extensions"):
        lab.submit_v2_package(dict(package=lab_packaging.seal_lab_package_v2(unsigned)))
    extensions[lab_packaging.WAVE_COMPARISON_EXTENSION] = dict(screening_stage="stage2a")
    package = lab_packaging.seal_lab_package_v2(unsigned)
    accepted = lab.submit_v2_package(dict(package=package))
    assert accepted["target_id"] == "spark-a"
    assert workers["spark-a"].package(accepted["request_id"]) == package
    assert lab.dispatcher.metadata(accepted["request_id"]) is None

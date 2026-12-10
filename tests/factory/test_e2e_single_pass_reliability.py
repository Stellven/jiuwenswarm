"""Offline Factory journeys with real Git custody and simulated engine responses."""

from dataclasses import replace
import hashlib
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
from types import SimpleNamespace

import pytest
import yaml

from deploy.lab_agent import activation_parity_prefix as paired
from deploy.lab_agent import spark_command_adapter as spark
from jiuwenswarm.ccv2.ccv2 import CCError, Host
from jiuwenswarm.factory import (
    ai_planner,
    contract_v2,
    lab_build,
    node_contract,
    node_finalize,
    node_worker,
    plan_catalog,
    plan_checks,
    plan_compile,
    plan_ir,
    plan_select,
    release,
    requirements,
    scheduler,
    scheduler_direct,
    taskgraph,
    variant_matrix,
)
from jiuwenswarm.factory.controller import Controller
from jiuwenswarm.factory.lab_agent import CommandAdapter, LabAgent
from jiuwenswarm.factory.lab_mailbox import Mailbox, canonical
from jiuwenswarm.factory.lab_manager import LabManager
from tests.unit_tests.lab_agent import test_activation_parity_prefix_141 as mock_engine

from test_lab_release import oci_layout


ROOT = Path(__file__).resolve().parents[2]
CCS = ROOT / "jiuwenswarm/factory/ccs"
WORKBENCH = "factory.source_workbench"
KERNEL = "backend.build_quantized_matmul_kernel"
SOURCE = "ggml/src/ggml-cuda/mmvq.cu"
STOCK_TILE = "return 16;"
GATED_TILE = 'return std::strcmp(gate ? gate : "", "1") == 0 ? 32 : 16;'
ORIGINAL = (
    '#include <cstdlib>\n#include <cstring>\n'
    'int tile_width() {\n'
    f'    const char * gate = std::getenv("{mock_engine.GATE}");\n'
    f"    {STOCK_TILE}\n"
    '}\n'
)
OPTIMIZED = ORIGINAL.replace(STOCK_TILE, GATED_TILE)
PEAK_BYTES = 8 << 30
GRANTS = ["workspace.read", "workspace.write", "process.exec"]


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], stderr=subprocess.PIPE)


def oid(repo, expression):
    return git(repo, "rev-parse", expression).decode().strip()


@pytest.fixture(autouse=True)
def offline(tmp_path, monkeypatch):
    # Permit only connections to listeners opened by this test on loopback.
    listeners = set()
    bind, connect, connect_ex = socket.socket.bind, socket.socket.connect, socket.socket.connect_ex
    getaddrinfo = socket.getaddrinfo

    def local_bind(sock, address):
        assert sock.family == socket.AF_INET and address == ("127.0.0.1", 0), address
        bind(sock, address)
        bound = sock.getsockname()
        assert bound[1] not in {5175, 19220}
        listeners.add(bound)

    def local_address(address):
        assert address in listeners, f"Unexpected network connection to {address!r}"

    def local_connect(sock, address):
        local_address(address)
        return connect(sock, address)

    def local_connect_ex(sock, address):
        local_address(address)
        return connect_ex(sock, address)

    def local_resolution(host, port, *args, **kwargs):
        local_address((host, port))
        return getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "bind", local_bind)
    monkeypatch.setattr(socket.socket, "connect", local_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", local_connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", local_resolution)
    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "empty-gitconfig"))
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    for kind in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{kind}_NAME", "Offline Factory")
        monkeypatch.setenv(f"GIT_{kind}_EMAIL", "offline@example.invalid")
        monkeypatch.setenv(f"GIT_{kind}_DATE", "2026-12-09T12:00:00Z")
    for variable in ("FACTORY_NODE_ID", "FACTORY_WORKSPACE", "FACTORY_ACTOR_DISPATCH_DIGEST"):
        monkeypatch.delenv(variable, raising=False)


@pytest.fixture
def checkout(tmp_path):
    repo = tmp_path / "factory/agent-workspace/llama.cpp"
    (repo / SOURCE).parent.mkdir(parents=True)
    (repo / SOURCE).write_text(ORIGINAL)
    (repo / "CMakeLists.txt").write_text("project(llama.cpp LANGUAGES CXX)\n")
    (repo / "src").mkdir()
    (repo / "src/llama-context.cpp").write_text("int context_limit() { return 2048; }\n")
    (repo / "src/llama-model.cpp").write_text("int model_slots() { return 1; }\n")
    git(repo, "init", "-q")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "Pin the stock source")
    return repo, oid(repo, "HEAD")


def mimo_intent(repo, base, model):
    return requirements.parse_text(requirements.dump_yaml({
        "schema": "intent.contract/2",
        "contract": {"id": "offline-mimo-gb10", "version": 1, "state": "draft"},
        "objective": {
            "kind": "improve",
            "request": "Improve MiMo-V2.6-Flash-MOPD MXFP4 decode on one GB10 with a gated quantized matmul tile.",
            "in_target_terms": {
                "changes": [{"part": "layer-compute", "form_added": "quantized matmul kernel"}],
            },
        },
        "subject": {
            "engine": {"name": "llama.cpp", "repository": repo.as_uri(), "revision": base},
            "model": {"name": "MiMo-V2.6-Flash-MOPD MXFP4", "files": [model]},
            "machine": {
                "name": "NVIDIA DGX Spark", "hardware": "hw/dgx-spark",
                "platform": {
                    "arch": "arm64", "gpu": "NVIDIA GB10 (Blackwell)", "cuda": "13.0", "sm": "121",
                    "allocatable_pools": [{"pool": "mem0", "kind": "unified_ram", "value": 128, "unit": "GB"}],
                },
            },
        },
        "scope": {"means": "named", "parts": [
            {"node_type": "layer-compute", "role": "changed", "why": "Use a gated quantized matmul kernel."},
        ]},
        "obligations": [
            {"id": "integrate_kernel", "form": "provide", "statement": "Apply the gated source change.",
             "deliverable": {"kind": "source_change"}},
            {"id": "build_candidate", "form": "provide", "statement": "Build the changed engine for GB10.",
             "deliverable": {"kind": "build"}},
            {"id": "candidate_activation", "form": "invariant", "statement": "The changed path executes during smoke."},
            {"id": "candidate_opt_out", "form": "invariant", "statement": "Disabling the gate restores the stock path."},
            {"id": "greedy_token_parity", "form": "invariant", "level": "bit_exact",
             "statement": "Matched greedy requests return the stock token IDs."},
            {"id": "exact_prefix_reuse", "form": "invariant",
             "statement": "The extended request reuses the exact cached prefix."},
        ],
        "measurement": {
            "workload": {
                "definition": "Compare stock and candidate with identical greedy prompts, followed by an exact-prefix extension.",
            },
            "arms": [{"id": "stock", "is": "stock baseline"}, {"id": "variant", "is": "changed candidate"}],
            "observed": {
                name: {"quantity": name, "kind": "report", "polarity": "lower_is_better", "unit": spec[0]}
                for name, spec in paired.METRICS.items()
            },
        },
        "execution_constraints": {"allowed_effects": GRANTS, "budget": {"max_turns": 40, "wall_clock_s": 600}},
    }))


@pytest.fixture
def factory(tmp_path, checkout, monkeypatch):
    repo, base = checkout
    weights = tmp_path / "mimo-mxfp4.gguf"
    weights.write_bytes(b"GGUF offline fixture")
    pack, _ = release.pack_section([weights], parts=False)
    intent = mimo_intent(repo, base, pack["members"][0])
    # Adapt the production capsule declaration to the toy source while retaining revision checks.
    fixture_ccs = tmp_path / "planner-capsules"
    kernel = shutil.copytree(CCS / "quantized_matmul_kernel", fixture_ccs / "quantized_matmul_kernel")
    descriptor, = kernel.glob("components/*/component.yaml")
    component = yaml.safe_load(descriptor.read_text())
    component["base"] = {"repo": repo.as_uri(), "commit": base, "pre_integration_commit": base}
    component["change"]["touches"] = [SOURCE]
    descriptor.write_text(yaml.safe_dump(component))
    catalog = plan_catalog.load(fixture_ccs)
    selection = plan_select.context(intent, catalog=catalog)
    # The checked-in IR stands in for the Planner model's response.
    ir = {
        "format": "factory.plan-ir/1",
        "selected_capsules": [{"capsule": KERNEL, "why": "Exercise the gated MXFP4 tile."}],
        "steps": [
            {"id": "integrate", "kind": "integrate", "objective": "Integrate the gated kernel for MiMo.",
             "depends_on": [], "capsules": [KERNEL, WORKBENCH]},
            {"id": "build", "kind": "build", "objective": "Build the candidate OCI image for GB10.",
             "depends_on": ["integrate"], "capsules": ["factory.builder", "factory.lab_manager"]},
            {"id": "deliver", "kind": "deliver", "objective": "Deliver the candidate and report on warmed decode.",
             "depends_on": ["build"], "capsules": ["factory.lab_manager"]},
        ],
    }
    assert not plan_ir.problems(ir, selection, catalog)
    nodes, plan, _ = plan_compile.compile_plan(ir, selection, intent, catalog)
    contract = requirements.contract_of(intent)
    # Pin the executable Lab protocol on the contract derived from the intent.
    contract["extensions"][node_contract.EXTENSION] = nodes
    contract["extensions"][paired.EXTENSION] = {
        "env_gate": mock_engine.GATE, "marker": mock_engine.MARKER,
        "baseline_image_id": mock_engine.STOCK_IMAGE, "pack_sha256": release.pack_identity(pack)["sha256"],
        "promote_warmed_on_smoke_pass": True,
    }
    contract["workload"] = {
        "tool": "llama-server", "argv": [],
        "requests": [
            {"id": name, "params": {"prompt": prompt, "temperature": 0, "seed": 1234, "n_predict": 2}}
            for name, prompt in (("fresh", mock_engine.FRESH), ("extended", mock_engine.EXTENDED))
        ],
    }
    contract["measurement"]["protocol"] = {"repeats": 1, "order": "sequential"}
    contract_v2.validate(contract)
    hard, _ = plan_checks.run(nodes, plan, intent, catalog)
    assert hard == [], hard

    home = tmp_path / "factory"
    contract_path, plan_path, task_path = (home / name for name in ("contract.json", "plan.json", "task.json"))
    task = ai_planner._task_bundle(intent, {"node_contracts": nodes}, contract_path, plan_path)
    task["constraints"]["local_commits"] = True
    contract_bytes = canonical(contract).encode()
    task["constraints"]["contract_sha256"] = sha256(contract_bytes)
    contract_path.write_bytes(contract_bytes)
    plan_path.write_text(canonical(plan))
    task_path.write_text(canonical(task))
    controller = Controller(home, grants=GRANTS)
    try:
        task_id = controller.init_task(task_path)
        store = controller.store
        store.advance_decision(task_id, 0, {"hypothesis": "Widen the MXFP4 tile without changing greedy output."})
        assert taskgraph.plan_get(store, task_id)["nodes"][-1]["kind"] == "deliver"
        assert store.get_task(task_id)["source"]["pre_integration_commit"] == base
        monkeypatch.setenv("FACTORY_HOME", str(home))
        monkeypatch.setenv("FACTORY_TASK_ID", task_id)
        monkeypatch.setenv("FACTORY_PYTHON", sys.executable)
        monkeypatch.setenv("PYTHONPATH", str(ROOT))
        mailbox = Mailbox(tmp_path / "mailbox")
        yield store, task_id, contract, weights, LabManager(store, mailbox, route="mailbox")
    finally:
        controller.store.close()


def apply_and_verify(store, task_id, contract, repo, base, monkeypatch):
    graph_node, = [n for n in taskgraph.plan_get(store, task_id)["nodes"] if n["node_id"] == "integrate"]
    preliminary = scheduler.preliminary_for(store.get_task(task_id), graph_node, node_contract.from_contract(contract))
    final = node_finalize.draft_final(preliminary)
    output, = [row["name"] for row in final["outputs"] if row["kind"] == "diff"]
    if not any(entry.get("cc") == WORKBENCH for entry in final["ccs"]):
        final["ccs"].append({"cc": WORKBENCH, "outputs": [output], "checker": {"tools": [
            {"tool": WORKBENCH + ".verify_change", "outputs": [output], "stage": "native CC execution"},
        ]}})
    admitted = scheduler.finalize(store, task_id, "integrate", final, "Bind the bounded workbench and checker.")
    assert admitted["admitted"], admitted
    ready, = scheduler.next_work(store, task_id)["runnable"]
    binding = scheduler.bind_dispatch(store, task_id, ready)
    actor = node_worker.actor_catalog([CCS], store.home / "ccstore", GRANTS, repo, store.home, task_id, "integrate")
    pinned = actor.release_for(WORKBENCH)
    assert actor.dispatch_digest == binding["digest"]
    assert pinned == binding["releases"][WORKBENCH]["release"]
    with pytest.raises(CCError, match="verify_change") as rejected:
        actor.host.call(pinned, "verify_change", {})
    assert rejected.value.code == "UNKNOWN_CAPABILITY"

    def workbench(capability, **inputs):
        result = actor.host.call(pinned, capability, inputs)
        assert result["state"] == "succeeded", result
        return result["outputs"]["result"]

    with monkeypatch.context() as worker_env:
        worker_env.setenv("FACTORY_NODE_ID", ready["node_id"])
        worker_env.setenv("FACTORY_WORKSPACE", str(repo))
        worker_env.setenv("FACTORY_ACTOR_DISPATCH_DIGEST", binding["digest"])
        before = workbench("read", path=SOURCE)
        changed = workbench("edit", path=SOURCE, replacements=[{"old": STOCK_TILE, "new": GATED_TILE}],
                            expected_sha256=before["sha256"], result_sha256=sha256(OPTIMIZED.encode()))
        assert changed["sha256"] == sha256(OPTIMIZED.encode())
        commit = workbench("localcommit", paths=[SOURCE], message="Widen fixture tile", expected_head=base)

    checker = Host(store.home / "ccstore", python=sys.executable, session_grants=GRANTS)
    signoff = checker.call(pinned, "verify_change", {"checkout": str(repo)})
    assert signoff["state"] == "succeeded" and signoff["outputs"]["done"], signoff
    assert [row["status"] for row in signoff["outputs"]["checks"]] == ["pass"]
    receipt = signoff["outputs"]["receipt"]
    assert receipt["base_commit"] == base
    assert receipt["head"] == commit["commit"] == oid(repo, "HEAD")
    assert receipt["head_tree"] == commit["tree"] == oid(repo, "HEAD^{tree}")
    assert receipt["paths"] == [SOURCE]
    assert receipt["diff_sha256"] == sha256(git(repo, "diff", "--binary", "--full-index", "--no-renames", base, "HEAD"))
    assert git(repo, "status", "--porcelain") == b""
    return receipt


def run_single_pass(factory, checkout, tmp_path, monkeypatch, *, mode):
    store, task_id, contract, weights, manager = factory
    repo, base = checkout
    signoff = apply_and_verify(store, task_id, contract, repo, base, monkeypatch)
    source = manager.source_bundle(task_id, repo, base, receipt=signoff, worktree=False, include_base=True)
    source_bytes = store.artifact_bytes(task_id, source["artifact_id"])
    assert source["sha256"] == sha256(source_bytes)
    source_file = store.home / store.read_artifact(task_id, source["artifact_id"])["location"]
    custody = lab_build.read_bundle(source_file)["source"]
    assert custody["head_tree"] == signoff["head_tree"]
    assert custody["patch"]["sha256"] == signoff["diff_sha256"]
    # A synthetic OCI payload represents the build boundary and names the exact source tree.
    executable = b"\x7fELF offline build for " + signoff["head_tree"].encode()
    layout = oci_layout(tmp_path / "oci", executable=executable)
    arm = {"argv": ["-m", "{pack}/" + weights.name, "-np", "1", "-c", "2048"],
           "mounts": [{"role": "pack", "target": "/pack", "readonly": True}]}
    sealed = manager.release(
        task_id, source_artifact=source["artifact_id"], pack_files=[weights], shard_parts=False,
        engine={"oci_layout": str(layout), "profile": "spark-gb10",
                "executable": {"path": "/opt/llamacpp/llama-server", "sha256": sha256(executable)}},
        launch={"stock": arm, "variant": dict(arm, env={mock_engine.GATE: "1"})},
    )
    engine = sealed["document"]["engine"]
    candidate_image = engine["config"]["digest"]
    subjects = {
        "baseline": {"kind": "stock", "identity": {"id": mock_engine.STOCK_IMAGE}},
        "candidate": {"kind": "container_image", "identity": {"id": candidate_image}},
    }
    lab_task = {
        "schema": "factory.lab-task/1", "lab_task_id": "mimo-paired", "purpose": contract["purpose"],
        "contract": {"id": contract["contract_id"]}, "subjects": subjects,
        "arms": {"stock": {"subject": "baseline"}, "variant": {"subject": "candidate"}},
        "tests": [
            *({"id": check, "check": check, "arms": ["variant"]} for check in sorted(paired.CHECKS)),
            {"id": "latency", "measure": ["client_ttft_ms"], "arms": ["stock", "variant"]},
            {"id": "decode", "measure": ["warm_decode_tok_s"], "arms": ["stock", "variant"], "requests": ["extended"]},
            {"id": "exact", "measure": ["bit_exact_parity"], "arms": ["variant"]},
        ],
        "deliverables": {"raw_samples": True, "sections": ["setup", "results", "deviations"],
                         "files": [{"name": paired.ARTIFACT, "media_type": "application/json"}]},
    }
    composed = manager.compose(task_id, lab_task, release=sealed["release_digest"])
    sent = manager.send(task_id, composed["package_id"], "offline-paired")
    request_id = sent["request_id"]
    mailbox = manager.mailbox
    package = mailbox.package(request_id)
    assert package["package_id"] == composed["package_id"]
    assert package["contract"]["sha256"] == sha256(canonical(contract).encode())
    assert package["release"]["digest"] == release.digest_of(package["release"]["document"])
    assert package["release"]["document"]["source"]["head_tree"] == signoff["head_tree"]

    # Keep the same socket from port selection through the fake Docker run.
    pending = {}

    def reserve_port():
        server = ThreadingHTTPServer(("127.0.0.1", 0), None)
        pending[server.server_port] = server
        return server.server_port

    def start_mock_http(address, handler):
        assert address[0] == "127.0.0.1"
        server = pending.pop(address[1])
        server.RequestHandlerClass = handler
        return server

    monkeypatch.setattr(spark, "free_port", reserve_port)
    monkeypatch.setattr(mock_engine, "ThreadingHTTPServer", start_mock_http)
    docker = mock_engine.MockDocker(mode)
    monkeypatch.setattr(mock_engine, "CANDIDATE_IMAGE", candidate_image)
    docker_cli = SimpleNamespace(run=docker.run, SubprocessError=subprocess.SubprocessError)
    monkeypatch.setattr(spark, "subprocess", docker_cli)
    monkeypatch.setattr(paired, "subprocess", docker_cli)
    monkeypatch.setattr(spark, "_read_container_cgroup_peak_memory",
                        lambda _container: (PEAK_BYTES, "container_cgroup_memory_peak"))

    def invoke_in_process(argv, _timeout, env):
        assert argv[0] == "spark_command_adapter"
        with monkeypatch.context() as command_env:
            command_env.setattr(sys, "argv", argv)
            for key, value in env.items():
                if key.startswith("FACTORY_LAB_"):
                    command_env.setenv(key, value)
            return subprocess.CompletedProcess(argv, spark.main(), "", "")

    agent = LabAgent(mailbox, name="offline-command", kind="command", profile="spark-gb10",
                     cache=tmp_path / "cache", state=tmp_path / "lab-state")
    runner = CommandAdapter("spark_command_adapter {package} {output} {payloads}", tmp_path / "command", timeout_s=10)
    monkeypatch.setattr(runner, "_run", invoke_in_process)
    try:
        runner.step(agent, request_id, package, mailbox.thread(request_id))
        assert mailbox.thread(request_id)["state"] == "accepted"
        runner.step(agent, request_id, package, mailbox.thread(request_id))
        result = manager.report(task_id, request_id)
        assert result["state"] == "reported" and result["valid"], result
    finally:
        docker.close()
        for server in pending.values():
            server.server_close()

    sealed_report = json.loads(store.artifact_bytes(task_id, result["report_artifact_id"]))
    assert result["report_sha256"] == sha256(canonical(sealed_report["body"]).encode())
    report = result["report"]
    assert report["contract_sha256"] == package["contract"]["sha256"]
    assert report["package_id"] == package["package_id"]
    assert report["admitted_image"]["config_digest"] == candidate_image
    assert agent.admission(request_id)["source"]["head_tree"] == signoff["head_tree"]
    assert report["release_digest"] == sealed["release_digest"]
    assert report["admitted_pack_sha256"] == contract["extensions"][paired.EXTENSION]["pack_sha256"]
    for ref in report["files"]:
        content = store.artifact_bytes(task_id, ref["artifact_id"])
        assert (sha256(content), len(content)) == (ref["sha256"], ref["size"])
    attachment, = [ref for ref in report["files"] if ref["name"] == paired.ARTIFACT]
    evidence = json.loads(store.artifact_bytes(task_id, attachment["artifact_id"]))
    assert (evidence["request_id"], evidence["release_digest"]) == (request_id, sealed["release_digest"])
    assert evidence["engine_manifest_digest"] == engine["manifest"]["digest"]
    assert evidence["admission_id"] == report["admission_id"]
    return report, evidence, docker


def test_single_pass_e2e_contract_to_sealed_report(factory, checkout, tmp_path, monkeypatch):
    report, evidence, docker = run_single_pass(factory, checkout, tmp_path, monkeypatch, mode="pass")
    assert (report["outcome"], report["verdict"]) == ("completed", "pass")
    assert evidence["smoke"]["status"] == "passed"
    assert {row["check"]: row["verdict"] for row in report["checks"]} == {
        check: "pass" for check in paired.CHECKS
    }
    assert evidence["parity_by_request"] == {"fresh": True, "extended": True}
    assert docker.reaped == ["baseline", "candidate", "opt_out", "candidate"]
    assert ["--warmup" in launch for launch in docker.launches] == [False, False, False, True]

    warmed = evidence["warmed_benchmark"]
    assert warmed["status"] == "completed"
    assert warmed["peak_memory_bytes"] == PEAK_BYTES
    assert warmed["context"] == paired.WARMED_CONTEXT
    assert warmed["startup_warmup"] is True
    assert warmed["n_predict"] == dict.fromkeys(("fresh", "extended"), paired.WARMED_MIN_PREDICT)
    assert len(warmed["samples"]) == paired.WARMED_REPEATS
    for sample in warmed["samples"]:
        fresh, extended = (sample["requests"][name] for name in ("fresh", "extended"))
        for row in (fresh, extended):
            assert row["wire_request"]["cache_prompt"] is True
            assert row["wire_request"]["n_predict"] == paired.WARMED_MIN_PREDICT
        assert fresh["cached_prompt_tokens"] == 0
        assert extended["cached_prompt_tokens"] == len(fresh["input_ids"])
    for group in ("fresh", "reused_prefix"):
        assert set(warmed[group]) == {"ttft_ms", "decode_tok_s", "prefill_tok_s"}
        for metric in warmed[group].values():
            assert metric["sample_count"] == paired.WARMED_REPEATS
            assert metric["median"] > 0
    assert sum(path == "/slots/0?action=erase" for _, path, _ in docker.requests) == paired.WARMED_REPEATS


def test_single_pass_e2e_smoke_failure_blocks_warmed_promotion(factory, checkout, tmp_path, monkeypatch):
    report, evidence, docker = run_single_pass(factory, checkout, tmp_path, monkeypatch, mode="token_mismatch")
    assert (report["outcome"], report["verdict"]) == ("failed", "fail")
    assert evidence["smoke"]["status"] == "failed"
    assert evidence["checks"]["candidate_activation"]["verdict"] == "pass"
    assert evidence["parity_by_request"] == {"fresh": True, "extended": False}
    parity, = [row for row in report["checks"] if row["check"] == "greedy_token_parity"]
    assert parity["verdict"] == "fail" and "greedy_token_mismatch" in parity["detail"]
    assert evidence["warmed_benchmark"] == {"status": "not_run"}
    assert docker.reaped == ["baseline", "candidate", "opt_out"]
    assert len(docker.launches) == 3 and all("--warmup" not in launch for launch in docker.launches)
    assert all(path != "/slots/0?action=erase" for _, path, _ in docker.requests)
    assert "llama-server-warmed.log" not in {ref["name"] for ref in report["files"]}


def test_single_pass_e2e_combinatorial_matrix_batch_to_mock_lab(factory, checkout, tmp_path, monkeypatch):
    store, task_id, _, _, manager = factory
    repo, base = checkout

    def no_turn(*_args, **_kwargs):
        pytest.fail("Host-direct matrix work invoked the Scheduler agent")

    for entry in ("turn", "run_subprocess", "async_subprocess"):
        monkeypatch.setattr(f"jiuwenswarm.factory.scheduler_agent.{entry}", no_turn)
    monkeypatch.setattr(scheduler, "issue_turn", no_turn)

    # Seal independent Actor options on the same base, then plan from prior main effects.
    edits = {
        "compute_intra": (SOURCE, OPTIMIZED),
        "residency_data": ("src/llama-context.cpp", "int context_limit() { return 4096; }\n"),
        "compute_inter": ("src/llama-model.cpp", "int model_slots() { return 2; }\n"),
    }
    declared_slots = {slot.name: slot for slot in variant_matrix.DEFAULT_MIMO_SLOTS}
    slots = []
    for name, (path, updated) in edits.items():
        git(repo, "checkout", "-q", "--detach", base)
        (repo / path).write_text(updated)
        git(repo, "add", "--", path)
        git(repo, "commit", "-qm", f"Apply {name} option")
        patch = git(repo, "format-patch", "--stdout", "-1")
        option = variant_matrix.SlotOption("optimized", patch, patch_sha256=sha256(patch))
        slot = declared_slots[name]
        slots.append(replace(slot, options=(*slot.options, option)))
    git(repo, "checkout", "-q", "--detach", base)

    main_effects = {
        (name, "optimized"): dict(decode_gain_pct=gain, parity_passed=True, ttft_passed=True, memory_passed=True)
        for name, gain in zip(edits, (10, 6, 3), strict=True)
    }
    batch = scheduler_direct.plan_matrix_batch(
        slots, tactics_store=store, measured_main_effects=main_effects, max_combos=4,
    )
    assert len(batch) == 4
    assert [sum(choice != "stock" for choice in combo.choices.values()) for combo in batch] == [3, 2, 2, 2]
    mailbox = manager.mailbox
    lab = LabAgent(mailbox, name="offline-custody", profile="spark-gb10", cache=tmp_path / "matrix-cache")

    def submit(composed, *, idem_key):
        worktree = composed.worktree_dir
        assert idem_key == composed.variant_id
        assert composed.base_commit == base
        assert composed.commit == oid(worktree, "HEAD")
        assert composed.tree == oid(worktree, "HEAD^{tree}")
        assert git(worktree, "status", "--porcelain", "--untracked-files=all") == b""
        for name, (path, updated) in edits.items():
            expected = updated.encode() if composed.choices[name] == "optimized" else git(repo, "show", f"{base}:{path}")
            assert (worktree / path).read_bytes() == expected

        bundle = manager.source_bundle(task_id, worktree, base, worktree=False, include_base=True,
                                       expected_head_tree=composed.tree)
        draft = manager.draft_task(task_id, {"variant": "candidate"}, {"candidate": bundle["subject"]},
                                   lab_task_id=idem_key)
        assert draft["problems"] == [], draft["problems"]
        sealed = manager.compose(task_id, draft["lab_task"])
        sent = manager.send(task_id, sealed["package_id"], idem_key)
        request_id = sent["request_id"]
        package = mailbox.package(request_id)
        assert package["package_id"] == sealed["package_id"]
        assert package["subjects"]["candidate"]["identity"]["head_tree"] == composed.tree
        assert mailbox.thread(request_id)["state"] == "requested"
        lab.accept(request_id, "Inspect the sealed source bundle")
        fetched = lab.fetch(request_id)["candidate"]
        payload = Path(fetched["path"])
        assert (fetched["sha256"], sha256(payload.read_bytes())) == (bundle["sha256"], bundle["sha256"])

        # Reconstruct the exact tree on the Lab side from only the shipped base and diff.
        unpacked = tmp_path / "received" / idem_key
        unpacked.mkdir(parents=True)
        spec = lab_build._unpack(payload, unpacked)["source"]
        assert spec["base_commit"] == base and spec["head_tree"] == composed.tree
        assert spec["repository"] is None
        seconds = {}
        mirror = lab_build._mirror(tmp_path / "mirror-cache", spec, unpacked, seconds)
        received = unpacked / "source"
        lab_build._checkout(mirror, spec, unpacked, received, seconds)
        assert oid(received, "HEAD") == base
        assert git(received, "write-tree").decode().strip() == composed.tree
        return request_id

    results = scheduler_direct.compose_matrix(repo, base, batch, tmp_path / "variants", enqueue=submit)
    assert len(results) == len(batch)
    assert all(row["composition"].ok and row["queued"] for row in results), results
    assert len({row["composition"].tree for row in results}) == len(batch)
    assert len({row["queued"] for row in results}) == len(batch)
    assert scheduler.turn_outcomes(store, task_id) == []
    assert oid(repo, "HEAD") == base and git(repo, "status", "--porcelain") == b""

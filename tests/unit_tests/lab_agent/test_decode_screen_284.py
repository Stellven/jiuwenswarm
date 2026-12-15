"""Exercise the opt-in decode screen through the mailbox with local llama-server streams."""
from copy import deepcopy
import hashlib
from http.server import ThreadingHTTPServer
import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from deploy.lab_agent import activation_parity_prefix as paired, spark_command_adapter as adapter
from deploy.lab_agent.control_roundtrip import frozen_probe
from jiuwenswarm.factory import release
from jiuwenswarm.factory.lab_agent import CommandAdapter, LabAgent
from jiuwenswarm.factory.lab_control.history import SQLiteHistoryStore, digest
from jiuwenswarm.factory.lab_control.interfaces import ControlError
from jiuwenswarm.factory.lab_control.planning import PlanBuilder
from jiuwenswarm.factory.lab_control.service import LabControl
from jiuwenswarm.factory.lab_control.targets import Target, TargetRegistry
from jiuwenswarm.factory.lab_control.verification import evidence_plan_digest
from jiuwenswarm.factory.lab_mailbox import Mailbox
from jiuwenswarm.factory.lab_manager import LabManager, task_problems
from jiuwenswarm.factory.lab_observed_report import validate_observed_report
from jiuwenswarm.factory.store import Store
from tests.unit_tests.lab_agent import test_activation_parity_prefix_141 as engine
from tests.unit_tests.lab_agent.test_activation_parity_prefix_141 import campaign  # noqa: F401


def _screen_server(docker, address, handler):
    """Keep the paired mock's HTTP hooks, extending its two-token stream to a full window."""
    class Handler(handler):
        def do_POST(self):
            candidate = docker.role == "candidate"
            if self.path != "/completion" or (candidate and docker.mode == "missing_hook"):
                return super().do_POST()
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if ((candidate and docker.mode != "absent_marker")
                    or (docker.role == "opt_out" and docker.mode == "opt_out_leaks")):
                docker.logs += engine.MARKER + "\n"
            prompt = payload["prompt"]
            extended = prompt == engine.EXTENDED_IDS
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            count = payload["n_predict"] - int(candidate and docker.mode == "short_stream")
            tokens = list(range(count))
            if candidate and extended and docker.mode == "token_mismatch":
                tokens[-1] = 42
            if docker.mode == "single_chunk":
                self.emit(tokens=tokens, stop=False)
            else:
                for token in tokens:
                    self.emit(content="x", tokens=[token], stop=False)
            self.emit(stop=True, id_slot=0, tokens_evaluated=len(prompt), tokens_predicted=count,
                      timings={"cache_n": len(engine.FRESH_IDS) if extended else 0})

        def emit(self, **event):
            self.wfile.write(b"data: " + json.dumps(event).encode() + b"\n\n")

    return ThreadingHTTPServer(address, Handler)


@pytest.fixture
def screen(campaign, tmp_path):
    template, _, _ = campaign
    weights = tmp_path / "model.gguf"
    pack, _ = release.pack_section([weights], parts=False)
    contract = template["contract"]["document"]
    contract["extensions"][paired.EXTENSION].update(
        gate_policy="bit_exact", pack_sha256=release.pack_identity(pack)["sha256"])
    contract["extensions"]["factory.lab-control"] = {
        "decode_screen": {"version": "llama-greedy-v1", "time_budget_s": 90}, "thresholds": {}}
    contract["correctness"]["reference"] = {"arm": "stock"}
    for request in contract["workload"]["requests"]:
        request["params"]["n_predict"] = 16
    path = tmp_path / "screen.json"
    path.write_text(json.dumps(contract))
    with Store(tmp_path / "factory") as store:
        store.create_task(dict(task_id="screen", objective=contract["purpose"], contract_id=str(path)))
        mailbox = Mailbox(tmp_path / "mailbox")
        manager = LabManager(store, mailbox=mailbox, route="mailbox")
        options = dict(
            pack_files=[str(weights)],
            engine=dict(manifest_digest=engine.MANIFEST, config_digest=engine.CANDIDATE_IMAGE),
            launch=template["release"]["document"]["launch"]["arms"])
        subjects = template["subjects"]
        del subjects["candidate"]["build_attempt_id"]
        ref = dict(id=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        yield SimpleNamespace(manager=manager, contract=contract, ref=ref, subjects=subjects, options=options)


def _run_agent(mailbox, request_id, tmp_path, monkeypatch, mode):
    package = mailbox.package(request_id)
    docker = engine.MockDocker(mode)
    monkeypatch.setattr(engine, "ThreadingHTTPServer", lambda *args: _screen_server(docker, *args))
    monkeypatch.setattr(release, "_docker_image", lambda ref: {"Id": ref} if ref == engine.CANDIDATE_IMAGE else None)
    cli = SimpleNamespace(run=docker.run, SubprocessError=subprocess.SubprocessError)
    monkeypatch.setattr(adapter, "subprocess", cli)
    monkeypatch.setattr(paired, "subprocess", cli)

    def run_adapter(argv, timeout, env):
        assert timeout == 90
        if mode == "timeout":
            raise subprocess.TimeoutExpired(argv, timeout)
        with monkeypatch.context() as context:
            context.setattr(sys, "argv", argv)
            for name, value in env.items():
                if name.startswith("FACTORY_LAB_"):
                    context.setenv(name, value)
            return subprocess.CompletedProcess(argv, adapter.main(), "", "")

    agent = LabAgent(mailbox, name="screen", kind="command", profile="spark-gb10",
                     cache=tmp_path / "cache", state=tmp_path / "state")
    runner = CommandAdapter("spark_command_adapter {package} {output} {payloads}", tmp_path / "command", timeout_s=600)
    monkeypatch.setattr(runner, "_run", run_adapter)
    try:
        runner.step(agent, request_id, package, mailbox.thread(request_id))
        runner.step(agent, request_id, package, mailbox.thread(request_id))
    finally:
        docker.close()
    if mode != "timeout":
        assert docker.reaped == ["baseline", "candidate", "opt_out"]
    return package


@pytest.fixture
def screen_request():
    return dict(proposal_id="p1", team_id="team-a", target_affinity="spark-team-a", purpose="fast_screening",
                hypothesis_id="h1", changed_components=["decode"], requested_tests=["greedy_token_parity"],
                requested_telemetry=[], baseline_ref=None, t3_policy="degrade_to_unavailable",
                time_budget_s=90, idem_key="screen-1")


def test_decode_screen_cannot_promote(screen, screen_request, tmp_path, monkeypatch):
    source = tmp_path / "engine"
    history = SQLiteHistoryStore(tmp_path / "history.sqlite")
    contract = screen.contract
    control = LabControl({"spark-team-a": screen.manager}, TargetRegistry([Target("spark-team-a", "team-a")]),
                         PlanBuilder.for_decode_screen(contract), history, shared_roots=[source])
    ready = control.code_ready(dict(
        task_id="screen", node_id="deliver", team_id="team-a", idem_key="screen-commit",
        source_ref=dict(checkout=str(source), commit=frozen_probe(source), recipe="llama-cpu-smoke"),
        contract_ref=screen.ref), release_options=screen.options)
    assert ready["ack"], ready
    lineage = dict(test_graph_rev="graph-1", knowledge_rev="knowledge-1",
                   model=dict(checkpoint_revision="fixture", effective_compute_dtype="fixture",
                              chat_template_sha256=hashlib.sha256(b"").hexdigest(),
                              pack_members_sha256=contract["extensions"][paired.EXTENSION]["pack_sha256"]),
                   runtime=dict(target_profile=contract["target"]["profile"],
                                cache_state="cold", driver_cuda_os="fixture"),
                   workload=dict(digest=digest(contract["workload"])), tool_versions={"llama-server": "fixture"})
    queued = control.submit(ready["code_id"], screen_request, lineage=lineage,
                            arm_subjects=dict(stock="baseline", variant="candidate"),
                            subjects={"baseline": screen.subjects["baseline"]})
    assert queued["ack"], queued
    sent = control.dispatch_next()
    assert sent["ack"] and sent["run_id"] == queued["run_id"], sent
    package = _run_agent(screen.manager.mailbox, sent["request_id"], tmp_path, monkeypatch, "pass")
    assert {test["check"] for test in package["lab_task"]["tests"]} == paired.CHECKS
    result = control.collect(sent["run_id"])
    assert result["ack"], result
    feedback = result["feedback"]
    assert feedback["report_validity"] == "valid" and feedback["acceptance_verdict"] == "screening_pass", feedback
    assert not history.get_measurements(sent["version_id"])
    denied = control.candidate_lifecycle(dict(version_id=sent["version_id"], action="promote",
                                              reason="premature", idem_key="promote-1"))
    assert denied["error_code"] == "PROMOTION_REQUIRES_ACCEPTANCE", denied
    assert not history.is_pinned_baseline(sent["version_id"])


@pytest.fixture
def draft(screen):
    result = screen.manager.draft_task("screen", dict(stock="baseline", variant="candidate"), screen.subjects,
                                       purpose="fast_screening")
    assert not result["problems"]
    return result["lab_task"]


@pytest.fixture
def submitted(screen, draft):
    manager = screen.manager
    sealed = manager.release("screen", shard_parts=False, **screen.options)
    composed = manager.compose("screen", draft, release=sealed["release_digest"])
    return manager.send("screen", composed["package_id"], "screen-1")["request_id"]


@pytest.mark.parametrize("mode", [
    "pass", "single_chunk", "absent_marker", "opt_out_leaks", "token_mismatch", "missing_hook", "short_stream", "timeout",
])
def test_sealed_decode_screen(screen, submitted, tmp_path, monkeypatch, mode):
    manager, request_id = screen.manager, submitted
    package = _run_agent(manager.mailbox, request_id, tmp_path, monkeypatch, mode)
    result = manager.report("screen", request_id)
    if mode == "timeout":
        assert result["state"] == "failed" and result["report"] is None
        assert "90" in result["note"]
        return
    assert result["state"] == "reported", result
    report = result["report"]
    if mode in {"missing_hook", "short_stream"}:
        assert result["valid"] and report["verdict"] == "fail", result["problems"]
        assert "incomplete_decode_screen" in report["summary"]
        return
    assert result["valid"], result["problems"]
    files = {ref["name"]: ref for ref in report["files"]}
    evidence = json.loads(manager.store.artifact_bytes("screen", files[paired.ARTIFACT]["artifact_id"]))
    plan = package["lab_task"]["extensions"]["factory.lab-control"]
    assert evidence["request_id"] == request_id and evidence["package_id"] == package["package_id"]
    assert evidence["plan_sha256"] == plan["plan_sha256"]
    assert 0 < evidence["elapsed_ns"] <= 90_000_000_000
    images = {"baseline": engine.STOCK_IMAGE, "candidate": engine.CANDIDATE_IMAGE, "opt_out": engine.CANDIDATE_IMAGE}
    for role, image in images.items():
        arm = evidence["arms"][role]
        assert arm["image_id"] == image
        assert arm["log_sha256"] == files[arm["log"]]["sha256"]
        assert set(arm["requests"]) == {"uncached", "extended"}
        assert all(len(row["output_ids"]) == 16 for row in arm["requests"].values())
    if mode in {"pass", "single_chunk"}:
        assert report["verdict"] == "screening_pass"
        markdown = manager.store.artifact_bytes("screen", files["report.md"]["artifact_id"]).decode()
        assert "screening_pass" in markdown and "Promotion requires independent acceptance" in report["summary"]
        assert {row["check"] for row in report["checks"]} == paired.CHECKS
        assert all(row["verdict"] == "pass" for row in report["checks"])
    else:
        assert report["verdict"] == "fail"
        check = {"absent_marker": "candidate_activation", "opt_out_leaks": "candidate_opt_out",
                 "token_mismatch": "greedy_token_parity"}[mode]
        assert evidence["checks"][check]["verdict"] == "fail"


@pytest.mark.parametrize(("change", "code"), [
    (dict(time_budget_s=89), "TIME_BUDGET_EXCEEDED"),
    (dict(requested_tests=["unregistered_probe"]), "UNKNOWN_TEST"),
    (dict(purpose="acceptance_validation"), "THRESHOLDS_NOT_FROZEN"),
    (dict(baseline_ref="cached"), "INVALID_PLAN"),
])
def test_caller_cannot_change_screen_policy(screen, screen_request, change, code):
    builder = PlanBuilder.for_decode_screen(screen.contract)
    with pytest.raises(ControlError) as exc:
        builder.build(screen.manager, "screen", dict(screen_request, **change),
                      dict(stock="baseline", variant="candidate"), screen.subjects, contract_ref=screen.ref)
    assert exc.value.code == code


def test_rehashed_plan_cannot_skip_gates_or_change_identity(screen, draft):
    def problems(task):
        plan = task["extensions"]["factory.lab-control"]
        plan["plan_sha256"] = evidence_plan_digest(plan)
        return task_problems(task, screen.contract, screen.ref["sha256"])

    assert not problems(draft)
    for field in ("candidate_image_id", "baseline_image_id", "workload_sha256", "fixture_sha256", "numerical_check"):
        changed = deepcopy(draft)
        changed["extensions"]["factory.lab-control"]["decode_screen"][field] = "different"
        assert problems(changed), field
    draft["tests"].pop()
    assert problems(draft)


@pytest.mark.parametrize(("change", "reason"), [
    ("budget", "time budget"), ("window", "16–32"), ("stock", "stock subject"),
    ("target", "spark-gb10"), ("quality", "bit_exact"), ("warm", "warmed promotion"),
    ("missing", "missing activation"), ("extra", "unsupported mandatory check"),
])
def test_unsupported_contract_cannot_authorize_a_screen(screen, draft, change, reason):
    contract = screen.contract
    checks = contract["correctness"]["checks"]
    if change == "budget":
        contract["limits"] = {"wall_clock_s": 45}
    elif change == "window":
        contract["workload"]["requests"][1]["params"]["n_predict"] = 128
    elif change == "stock":
        draft["subjects"]["baseline"]["identity"]["id"] = engine.CANDIDATE_IMAGE
    elif change == "target":
        contract["target"]["profile"] = "bluezone-sm89"
    elif change == "quality":
        contract["extensions"][paired.EXTENSION]["gate_policy"] = "quality_non_inferiority"
    elif change == "warm":
        contract["extensions"][paired.EXTENSION][paired.PROMOTE_WARMED] = True
    elif change == "missing":
        checks[:] = [check for check in checks if check["id"] != "candidate_activation"]
    else:
        checks.append(dict(id="mandatory", does="Additional check", applies_to=["variant"]))
    assert reason in str(task_problems(draft, contract, screen.ref["sha256"]))


def test_disabled_candidate_is_rejected_before_dispatch(screen, draft):
    screen.options["launch"]["variant"]["env"][engine.GATE] = "0"
    sealed = screen.manager.release("screen", shard_parts=False, **screen.options)
    with pytest.raises(ValueError, match="enable the gate"):
        screen.manager.compose("screen", draft, release=sealed["release_digest"])


def test_replay_rejects_tampered_or_incomplete_evidence(screen, submitted, tmp_path, monkeypatch):
    manager = screen.manager
    package = _run_agent(manager.mailbox, submitted, tmp_path, monkeypatch, "pass")
    receipt = manager.report("screen", submitted)
    assert receipt["valid"] and receipt["report"]["verdict"] == "screening_pass"
    body = json.loads(manager.store.artifact_bytes("screen", submitted + ":report.json"))["body"]
    files = {ref["name"]: manager.store.artifact_bytes("screen", ref["artifact_id"])
             for ref in receipt["report"]["files"]}
    proof = json.loads(files[paired.ARTIFACT])

    def replay(report, evidence, attachments):
        payload = dict(attachments)
        payload[paired.ARTIFACT] = json.dumps(evidence).encode()
        return validate_observed_report(report, package, lambda name, limit: payload[name])

    assert replay(body, proof, files) == []
    assert replay(dict(body, checks=body["checks"][1:]), proof, files)
    assert replay(body, proof, {name: data for name, data in files.items() if name != "llama-server-opt_out.log"})
    for field, value in (("plan_sha256", "a" * 64), ("elapsed_ns", True), ("elapsed_ns", 1), ("elapsed_ns", 90_000_000_001),
                         ("contract_sha256", "b" * 64), ("request_id", "other")):
        assert replay(body, dict(proof, **{field: value}), files), field
    for change in ("partial", "launch", "log", "wire", "tokens", "gate", "prompt", "argv", "counter", "clock"):
        altered = deepcopy(proof)
        candidate = altered["arms"]["candidate"]
        request = candidate["requests"]["extended"]
        if change == "partial":
            del altered["arms"]["opt_out"]
        elif change == "launch":
            candidate["launch"]["image_id"] = engine.STOCK_IMAGE
        elif change == "argv":
            candidate["launch"]["effective_argv"][1] = "/pack/wrong.gguf"
        elif change == "counter":
            candidate.update(activity_counter=None, activity_witnesses=["unregistered"])
        elif change == "clock":
            request["events"][-1]["elapsed_ns"] = 0
        elif change == "log":
            request["request_logs"] = ["invented line " + engine.MARKER]
        elif change == "wire":
            request["events"].clear()
        elif change == "tokens":
            request["output_ids"][-1] += 1
        elif change == "gate":
            candidate["env_override"][engine.GATE] = "0"
        else:
            request["tokenize"]["wire_request"]["content"] = "different prompt"
        assert replay(body, altered, files), change


def test_lab_client_screen_receipt(screen, tmp_path, monkeypatch):
    """The existing format-2 client can request the gate and verify the sealed product."""
    from jiuwenswarm.factory.api import dispatch
    from jiuwenswarm.factory.ccs.lab_manager.check import check

    manager = screen.manager
    monkeypatch.delenv("FACTORY_LAB_MANAGER_URL", raising=False)
    monkeypatch.setenv("FACTORY_LAB_MAILBOX", str(manager.mailbox.root))
    monkeypatch.setenv("FACTORY_LAB_ROUTE", "mailbox")
    monkeypatch.setenv("FACTORY_HOME", str(manager.store.home))
    monkeypatch.setenv("FACTORY_TASK_ID", "screen")
    scope = manager.store.scoped("screen")

    def call(operation, **inputs):
        return dispatch(scope, "screen", "lab_manager." + operation, {"inputs": inputs})

    sealed = manager.release("screen", shard_parts=False, **screen.options)
    draft = call("draft_task", purpose="fast_screening", subjects=screen.subjects,
                 arm_subjects=dict(stock="baseline", variant="candidate"))
    assert not draft["problems"]
    package = call("compose", lab_task=draft["lab_task"], release=sealed["release_digest"])
    request_id = call("send", package_id=package["package_id"], idem_key="client-1")["request_id"]
    _run_agent(manager.mailbox, request_id, tmp_path, monkeypatch, "pass")
    result = call("report", request_id=request_id)
    assert result["valid"] and result["report"]["verdict"] == "screening_pass"
    assert check(dict(operation="report", source=dict(request_id=request_id), product=dict(result=result)))["done"]

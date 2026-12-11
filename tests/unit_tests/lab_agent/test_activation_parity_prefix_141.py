"""Issue 141 through the Spark command adapter with a mock Docker CLI and real HTTP streams."""

import base64
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from deploy.lab_agent import activation_parity_prefix as paired
from deploy.lab_agent import spark_command_adapter as adapter
from jiuwenswarm.factory import release
from jiuwenswarm.factory.contract_v2 import schema_errors
from jiuwenswarm.factory.lab_agent import LabAgent
from jiuwenswarm.factory.lab_mailbox import Mailbox
from jiuwenswarm.factory.lab_manager import LabManager, report_problems, return_problems, task_problems, verdict_of
from jiuwenswarm.factory.lab_packaging import StageError, build_v2_execution_package
from jiuwenswarm.factory.lab_screening import gate_policy
from jiuwenswarm.factory.store import Store
from jiuwenswarm.factory.variant_matrix import SlotOption, SlotSpec, VariantCombo, export_screening_handoff

STOCK_IMAGE = "sha256:" + "1" * 64
CANDIDATE_IMAGE = "sha256:" + "2" * 64
MANIFEST = "sha256:" + "3" * 64
GATE = "LLAMA_QMM_SWITCH"
MARKER = "quantized_matmul_kernel: stats dispatches=2"
FRESH = "The capital of France is"
EXTENDED = FRESH + " usually described as"
FRESH_IDS = [1, 4, 8, 11]
EXTENDED_IDS = FRESH_IDS + [12, 13]
REQUEST = "labreq-" + "1" * 24
PACKAGE = "labpkg-" + "2" * 32


class MockDocker:
    def __init__(self, mode):
        self.mode = mode
        self.requests = []
        self.launches = []
        self.servers = []
        self.reaped = []
        self.active = False

    def run(self, argv, **options):
        assert argv[0] == "docker"
        command = argv[1]
        if argv[1:3] == ["image", "inspect"]:
            image = argv[3]
            assert image in (STOCK_IMAGE, CANDIDATE_IMAGE)
            observed = STOCK_IMAGE if self.mode == "image_mismatch" and image == CANDIDATE_IMAGE else image
            return subprocess.CompletedProcess(argv, 0, observed + "\n", "")
        if command == "run":
            port = int(argv[argv.index("--port") + 1])
            image = next(arg for arg in argv if arg in (STOCK_IMAGE, CANDIDATE_IMAGE))
            enabled = f"{GATE}=1" in argv
            self.role = "baseline" if image == STOCK_IMAGE else "candidate" if enabled else "opt_out"
            self.launches.append(argv[:])
            self.active = True
            self.logs = ""
            self.serving = None
            if self.role == "candidate" and self.mode == "missing_flag":
                self.logs = "error: unknown argument: --candidate-kernel\n"
            else:
                if self.role == "candidate" and self.mode == "startup_marker_only":
                    self.logs = MARKER + "\n"
                if self.role == "candidate" and self.mode == "counter_unchanged":
                    self.logs = "quantized_matmul_kernel: stats dispatches=2\n"
                self.start_server(port)
            return subprocess.CompletedProcess(argv, 0, f"{self.role}-container\n", "")
        if command == "logs":
            return subprocess.CompletedProcess(argv, 0, "", self.logs)
        if command == "stop":
            if self.role == "candidate" and self.mode.startswith("counter_"):
                count = 0 if self.mode == "counter_zero" else 2
                self.logs += f"quantized_matmul_kernel: stats dispatches={count}\n"
            return subprocess.CompletedProcess(argv, 0, "", "")
        if command == "rm":
            if self.active:
                self.reaped.append(self.role)
            if self.active and self.serving is not None:
                server, thread = self.serving
                server.shutdown()
                server.server_close()
                thread.join()
            self.active = False
            return subprocess.CompletedProcess(argv, 0, "", "")
        if command == "inspect":
            if not self.active:
                return subprocess.CompletedProcess(argv, 1, "", "No such container")
            assert argv[2] == "-f"
            state = "true 0" if self.serving is not None else "false 1"
            return subprocess.CompletedProcess(argv, 0, state, "")
        raise AssertionError(argv)

    def start_server(self, port):
        docker = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def respond(self, status, content):
                body = json.dumps(content).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                assert self.path == "/health"
                self.respond(200, {"status": "ok"})

            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                docker.requests.append((docker.role, self.path, payload))
                treatment = docker.role == "candidate"
                if self.path == "/tokenize":
                    fresh = payload["content"] == FRESH
                    ids = FRESH_IDS if fresh else EXTENDED_IDS
                    if docker.mode == "tokenization_mismatch" and treatment:
                        ids = [99, *ids[1:]]
                    if docker.mode == "broken_token_prefix" and (not fresh):
                        ids = [99, *ids[1:]]
                    self.respond(200, {"tokens": ids})
                    return
                if self.path == "/slots/0?action=erase":
                    erased = len(docker.slot_prompt)
                    docker.slot_prompt = []
                    self.respond(200, {"id_slot": 0, "n_erased": erased})
                    return
                assert self.path == "/completion"
                if docker.mode == "missing_hook" and treatment:
                    self.respond(404, {"error": "native completion unavailable"})
                    return
                prompt = payload["prompt"]
                fresh = len(prompt) == len(FRESH_IDS)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()

                def emit(**chunk):
                    self.wfile.write(b"data: " + json.dumps(chunk).encode() + b"\n\n")
                    self.wfile.flush()

                if (treatment and docker.mode not in {"absent_marker", "startup_marker_only"}
                        and not docker.mode.startswith("counter_")
                        or docker.role == "opt_out" and docker.mode == "opt_out_leaks"):
                    docker.logs += MARKER + "\n"
                emit(content="", tokens=[], stop=False)
                # Empty stream events precede real output. Decode is independently timed.
                time.sleep(0.003)
                count = 1 if docker.mode == "degenerate" else 2
                for index in range(count):
                    token = (0, 17)[index]
                    if treatment and docker.mode == "token_mismatch" and not fresh and index == 1:
                        token = 42
                    emit(content=(" ", "π")[index], tokens=[token], stop=False)
                    time.sleep(0.003)
                cached = 0 if fresh else len(FRESH_IDS)
                if "--warmup" in docker.launches[-1]:
                    same_prefix = docker.slot_prompt[:len(FRESH_IDS)] == FRESH_IDS
                    cached = min(len(prompt) - 1, len(FRESH_IDS)) if payload["cache_prompt"] and same_prefix else 0
                    docker.slot_prompt = prompt
                if treatment and docker.mode in {"no_reuse", "missing_counter"}:
                    cached = 0
                if treatment and not fresh and docker.mode == "partial_reuse":
                    cached -= 1
                timings = {} if treatment and docker.mode == "missing_counter" else {
                    "cache_n": cached, "prompt_per_second": 1000 if fresh else 1500,
                }
                emit(content="", tokens=[], stop=True, id_slot=0, tokens_evaluated=len(prompt),
                     tokens_predicted=count, timings=timings, tokens_cached=len(prompt) + count)

        server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.slot_prompt = []
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.serving = (server, thread)
        self.servers.append(self.serving)

    def close(self):
        for server, thread in self.servers:
            if thread.is_alive():
                server.shutdown()
                server.server_close()
                thread.join()


@pytest.fixture
def campaign(tmp_path, monkeypatch):
    work = tmp_path / REQUEST
    work.mkdir()
    weights = tmp_path / "model.gguf"
    weights.write_bytes(b"GGUF stub")
    pack = dict(first=weights.name, bytes=weights.stat().st_size, members=[
        dict(name=weights.name, size=weights.stat().st_size, sha256=hashlib.sha256(weights.read_bytes()).hexdigest()),
    ], manifest={"sha256": "c" * 64})
    contract = {
        "schema": "factory.contract/2",
        "contract_id": "fixture-141",
        "version": 1,
        "title": "Paired greedy replay",
        "purpose": "Verify candidate activation and exact greedy and prefix behavior.",
        "scope": {"covers": ["Paired greedy continuation"], "excludes": ["Model accuracy"]},
        "execution": {"by": "lab_agent"},
        "target": {"profile": "spark-gb10"},
        "extensions": {paired.EXTENSION: dict(env_gate=GATE, marker=MARKER, baseline_image_id=STOCK_IMAGE,
                                               pack_sha256=release.pack_identity(pack)["sha256"])},
        "subject": {"engine": {"name": "llama.cpp", "revision": "fixture"},
                    "model": {"name": "fixture-weights", "files": pack["members"]}},
        "workload": {"tool": "llama-server", "argv": [], "requests": [
            dict(id=rid, params=dict(prompt=prompt, temperature=0, seed=17, n_predict=2))
            for rid, prompt in (("uncached", FRESH), ("extended", EXTENDED))
        ]},
        "arms": [dict(id="stock", role="baseline", summary="Pinned stock image"),
                 dict(id="variant", role="candidate", summary="Pinned variant image")],
        "correctness": {"equivalence": "bit_exact_tokens", "checks": [
            dict(id=check, does=check, applies_to=["variant"]) for check in sorted(paired.CHECKS)
        ]},
        "measurement": {"primary": "client_ttft_ms", "protocol": {"repeats": 1, "order": "sequential"},
                        "metrics": {metric: dict(unit=unit, better="none", how=boundary)
                                    for metric, (unit, _, boundary) in paired.METRICS.items()}},
    }
    assert schema_errors(contract, "contract-2.schema.json") == []
    tests = [dict(id=check, check=check, arms=["variant"]) for check in sorted(paired.CHECKS)] + [
        dict(id="latency", measure=["client_ttft_ms"], arms=["stock", "variant"], requests=["uncached", "extended"]),
        dict(id="warm", measure=["warm_decode_tok_s"], arms=["stock", "variant"], requests=["extended"]),
        dict(id="tokens", measure=["bit_exact_parity"], arms=["variant"], requests=["uncached", "extended"]),
    ]
    arm = dict(argv=["-m", "{pack}/model.gguf", "-np", "1", "-c", "2048"],
               mounts=[dict(role="pack", target="/pack", readonly=True)])
    launch = release.launch_section(dict(stock=arm, variant=dict(arm, env={GATE: "1"})))
    engine = dict(manifest=dict(digest=MANIFEST), config=dict(digest=CANDIDATE_IMAGE), build_attempt_id="variant-build")
    document = dict(schema="factory.release/1", launch=launch, pack=pack, engine=engine)
    wrapper = dict(digest=release.digest_of(document), document=document)
    subjects = dict(baseline=dict(kind="stock", identity=dict(id=STOCK_IMAGE)),
                    candidate=dict(kind="container_image", identity=dict(id=CANDIDATE_IMAGE), build_attempt_id="variant-build"))
    lab_task = dict(schema="factory.lab-task/1", lab_task_id="task", purpose=contract["purpose"],
                    contract=dict(id=contract["contract_id"]), subjects=subjects,
                    arms={"stock": {"subject": "baseline"}, "variant": {"subject": "candidate"}}, tests=tests,
                    deliverables=dict(raw_samples=True, files=[dict(name=paired.ARTIFACT, media_type="application/json"),
                                                              dict(name="report.md", media_type="text/markdown")],
                                      sections=["setup", "results", "deviations"]))
    assert task_problems(lab_task, contract, "a" * 64) == []
    package = dict(package_id=PACKAGE, contract=dict(id=contract["contract_id"], sha256="a" * 64, document=contract),
                   lab_task=lab_task, subjects=subjects, release=wrapper)
    admission = dict(schema="factory.admission/1", decision="admitted", request_id=REQUEST, package_id=PACKAGE,
                     contract_sha256="a" * 64, release_digest=wrapper["digest"], launch_digest=launch["digest"],
                     image=dict(manifest_digest=MANIFEST, config_digest=CANDIDATE_IMAGE),
                     pack=dict(release.pack_identity(pack), view=str(tmp_path)))
    (work / "release.json").write_text(json.dumps(wrapper))
    monkeypatch.setenv("FACTORY_LAB_RELEASE", str(work / "release.json"))
    monkeypatch.setenv("FACTORY_LAB_ADMISSION", str(work / "admission.json"))
    monkeypatch.setenv("FACTORY_LAB_PACK_DIR", str(tmp_path))
    monkeypatch.setattr(adapter, "_read_container_cgroup_peak_memory", lambda _cid: (None, "unavailable"))
    return package, admission, work


def run(campaign, monkeypatch, mode="pass"):
    package, admission, work = campaign
    path = work / "package.json"
    path.write_text(json.dumps(package))
    (work / "admission.json").write_text(json.dumps(admission))
    output = work / "out"
    monkeypatch.setattr(sys, "argv", [str(adapter.__file__), str(path), str(output)])
    docker = MockDocker(mode)
    try:
        monkeypatch.setattr(adapter.subprocess, "run", docker.run)
        assert adapter.main() == 0
    finally:
        docker.close()
    files = {path.name: path for path in (output / "files").iterdir()}
    draft = json.loads((output / "report.json").read_text())
    lab = LabAgent(SimpleNamespace(package=lambda _request: package), name="fixture", kind="command")
    lab.admissions[REQUEST] = admission
    report, refs, problems = lab._report_parts(REQUEST, draft, files)
    assert problems == [], problems
    assert return_problems(report, package, REQUEST, refs) == []
    evidence = json.loads(files[paired.ARTIFACT].read_text())
    measurements = json.loads(files["measurement-record.json"].read_text())["measurements"]
    assert "Experiment verdict" in files["report.md"].read_text()
    for row in measurements:
        path, index = row["report_pointer"].rsplit("/", 1)
        assert report[path.removeprefix("/body/")][int(index)]["test_id"] == row["test_id"]
    return report, evidence, docker, files


def test_paired_mock_http_report_pass(campaign, monkeypatch):
    report, evidence, docker, files = run(campaign, monkeypatch)
    assert verdict_of(report) == "pass"
    assert all(check["verdict"] == "pass" for check in report["checks"])
    assert {(arm, rid) for arm in ("variant", "stock") for rid in ("uncached", "extended")} == {
        (row["arm"], row["request"]) for row in report["results"] if row["metric"] == "client_ttft_ms"
    }
    assert [(row["arm"], row["request"]) for row in report["results"] if row["metric"] == "warm_decode_tok_s"] == [
        ("stock", "extended"), ("variant", "extended"),
    ]
    assert all(row["value"] == 1 for row in report["results"] if row["metric"] == "bit_exact_parity")
    assert evidence["request_id"] == REQUEST
    assert evidence["engine_manifest_digest"] == MANIFEST
    assert evidence["exact_prefix_reuse_by_arm"] == dict(baseline=True, candidate=True, opt_out=True)
    assert evidence["parity_by_request"] == {"uncached": True, "extended": True}
    assert docker.reaped == ["baseline", "candidate", "opt_out"]
    for role, image, flag, argv in zip(docker.reaped, [STOCK_IMAGE, CANDIDATE_IMAGE, CANDIDATE_IMAGE],
                                        ["0", "1", "0"], docker.launches, strict=True):
        arm = evidence["arms"][role]
        assert arm["ready"] is True
        assert (arm["image_id"], arm["env_override"]) == (image, {GATE: flag})
        assert image in argv and f"{GATE}={flag}" in argv and argv[argv.index("-m") + 1] == "/pack/model.gguf"
        assert (MARKER in files[arm["log"]].read_text()) is (role == "candidate")
        fresh, extended = (arm["requests"][rid] for rid in ("uncached", "extended"))
        assert (fresh["cached_prompt_tokens"], extended["cached_prompt_tokens"]) == (0, len(FRESH_IDS))
        for row, prompt in ((fresh, FRESH_IDS), (extended, EXTENDED_IDS)):
            assert row["wire_request"] == dict(prompt=prompt, n_predict=2, seed=17, temperature=0, id_slot=0,
                                              cache_prompt=True, stream=True, return_tokens=True)
            assert row["output_ids"] == [0, 17]
            chunks = [event for event in row["events"] if base64.b64decode(event["wire_base64"]).startswith(b"data:")]
            assert row["client_ttft_ms"] == chunks[1]["elapsed_ns"] / 1e6
            assert row["warm_decode_tok_s"] == 1e9 / (chunks[2]["elapsed_ns"] - chunks[1]["elapsed_ns"])


def _seal_stage1_launch(campaign, arms):
    package, admission, work = campaign
    wrapper = package["release"]
    wrapper["document"]["launch"] = release.launch_section(arms)
    wrapper["digest"] = release.digest_of(wrapper["document"])
    admission.update(release_digest=wrapper["digest"], launch_digest=wrapper["document"]["launch"]["digest"])
    (work / "release.json").write_text(json.dumps(wrapper))


def _make_candidate_only(campaign, *, policy):
    package, _, _ = campaign
    contract, task = package["contract"]["document"], package["lab_task"]
    extension = contract["extensions"][paired.EXTENSION]
    extension.pop("baseline_image_id")
    if policy is not None:
        extension["gate_policy"] = policy
    contract["arms"] = [arm for arm in contract["arms"] if arm["role"] == "candidate"]
    task["arms"].pop("stock")
    task["subjects"].pop("baseline")
    for test in task["tests"]:
        if "stock" in test["arms"]:
            test["arms"].remove("stock")
    arms = package["release"]["document"]["launch"]["arms"]
    arms.pop("stock")
    _seal_stage1_launch(campaign, arms)


def _quality_handoff(campaign, *, repeat_choice=False, launch_flags=None):
    package, _, work = campaign
    document = package["contract"]["document"]
    opt = SlotOption("kv_q8", env_flags={GATE: "1"}, launch_flags=launch_flags or {},
                     cdr_traits=("D:D5.kv_q8",))
    slot = SlotSpec("D_kv", (), options=(SlotOption("stock"), opt), dimension="D")
    combo = VariantCombo(((slot, opt),))
    handoff = export_screening_handoff(
        work / "handoff.json", campaign_id="wave-fixture", model_id="fixture-weights",
        model_sha256=package["release"]["document"]["pack"]["members"][0]["sha256"],
        base_commit="b" * 40, slots=[slot], tier1_combos=[combo],
        tier2_combos=[combo] if repeat_choice else [],
    )
    extension = document["extensions"][paired.EXTENSION]
    extension.update(handoff_manifest=handoff, handoff_choices={"D_kv": "kv_q8"})
    document["correctness"]["equivalence"] = "approximate"
    return extension


@pytest.mark.parametrize("source", ["explicit", "handoff", "repeated_handoff"])
def test_quality_policy_retains_screening_despite_greedy_mismatch(campaign, monkeypatch, source):
    package, _, _ = campaign
    contract = package["contract"]["document"]
    if source != "explicit":
        extension = _quality_handoff(campaign, repeat_choice=source == "repeated_handoff")
    else:
        extension = contract["extensions"][paired.EXTENSION]
        extension["gate_policy"] = "quality_non_inferiority"
        contract["correctness"]["equivalence"] = "approximate"
    extension[paired.PROMOTE_WARMED] = True

    report, evidence, docker, _ = run(campaign, monkeypatch, "token_mismatch")

    assert report["outcome"] == "partial" and verdict_of(report) != "pass"
    assert "quality_gate" in report["sections"]
    assert evidence["quality_gate"] == {"status": "pending", "required": "held_out_non_inferiority"}
    assert evidence["checks"]["candidate_activation"]["verdict"] == "pass"
    assert evidence["checks"]["candidate_opt_out"]["verdict"] == "pass"
    assert evidence["checks"]["greedy_token_parity"]["verdict"] == "not_run"
    assert evidence["arms"]["candidate"]["requests"]["extended"]["output_ids"] == [0, 42]
    assert evidence["arms"]["baseline"]["requests"]["extended"]["output_ids"] == [0, 17]
    assert any(row["metric"] == "client_ttft_ms" for row in report["results"])
    assert not any(row["metric"] == "bit_exact_parity" for row in report["results"])
    assert len(docker.launches) == 4, "Three screen launches and one warmed candidate"


@pytest.mark.parametrize(("problem", "reason"), [
    ("policy_disagreement", "differs from the sealed handoff delivery"),
    ("missing_choice", "choices are unavailable"),
    ("ambiguous_choice", "choices are ambiguous"),
    ("digest_changed", "manifest digest mismatch"),
])
def test_manager_refuses_a_handoff_without_one_sealed_policy(campaign, problem, reason):
    extension = _quality_handoff(campaign, repeat_choice=problem == "ambiguous_choice")
    if problem == "policy_disagreement":
        extension["gate_policy"] = "bit_exact"
    elif problem == "missing_choice":
        extension["handoff_choices"] = {"D_kv": "does-not-exist"}
    elif problem == "ambiguous_choice":
        manifest = extension["handoff_manifest"]
        manifest["screening_plan"]["tier2_combinations"][0]["gate_policy"] = "bit_exact"
        unsigned = {key: value for key, value in manifest.items() if key != "manifest_sha256"}
        manifest["manifest_sha256"] = hashlib.sha256(
            json.dumps(unsigned, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
    elif problem == "digest_changed":
        extension["handoff_manifest"]["screening_plan"]["tier1_main_effects"][0]["gate_policy"] = "bit_exact"

    package, _, _ = campaign
    contract = package["contract"]
    problems = task_problems(package["lab_task"], contract["document"], contract["sha256"])
    assert any(reason in problem for problem in problems), problems


def test_handoff_policy_checks_the_sealed_execution_launch(campaign):
    extension = _quality_handoff(campaign, launch_flags={"--cache-type-k": "q8_0", "--no-warmup": None})
    launch = {"env": {GATE: "1"}, "argv": ["--cache-type-k=q8_0", "--no-warmup", "-c", "2048"]}
    assert gate_policy(extension, launch=launch) == "quality_non_inferiority"
    with pytest.raises(ValueError, match="environment differs"):
        gate_policy(extension, launch=dict(launch, env={GATE: "0"}))
    with pytest.raises(ValueError, match="launch setting differs"):
        gate_policy(extension, launch=dict(launch, argv=[*launch["argv"], "--cache-type-k", "f16"]))


@pytest.mark.parametrize(("policy", "mode", "outcome"), [
    ("bit_exact", "pass", "completed"),
    ("bit_exact", "token_mismatch", "failed"),
    ("quality_non_inferiority", "token_mismatch", "partial"),
    (None, "pass", "failed"),
])
def test_candidate_only_gate_does_not_manufacture_stock(campaign, monkeypatch, policy, mode, outcome):
    _make_candidate_only(campaign, policy=policy)
    if policy == "quality_non_inferiority":
        campaign[0]["contract"]["document"]["correctness"]["equivalence"] = "approximate"

    report, evidence, docker, _ = run(campaign, monkeypatch, mode)

    assert report["outcome"] == outcome
    if policy is None:
        assert evidence.get("diagnostic") and not docker.launches
        return
    assert docker.reaped == ["candidate", "opt_out"]
    assert all(STOCK_IMAGE not in launch for launch in docker.launches)
    assert all(row["arm"] == "variant" for row in report["results"])
    assert "baseline" not in evidence["arms"]
    if policy == "bit_exact":
        assert evidence["parity_reference"] == "opt_out"
        assert evidence["parity_by_request"]["extended"] is (mode == "pass")
        assert evidence["checks"]["greedy_token_parity"]["verdict"] == ("pass" if mode == "pass" else "fail")
    else:
        assert evidence["quality_gate"]["status"] == "pending"
        assert verdict_of(report) != "pass"


@pytest.mark.parametrize(("policy", "proof_name", "partial"), [
    ("bit_exact", "greedy_token_parity", True),
    ("quality_non_inferiority", "candidate_opt_out", True),
    ("quality_non_inferiority", "candidate_opt_out", False),
])
def test_candidate_only_proofs_require_complete_observations_and_honest_opt_out(policy, proof_name, partial):
    def arm(enabled):
        return dict(marker_in_full_log=enabled, requests={
            "uncached": dict(complete=True, input_ids=FRESH_IDS, output_ids=[0, 17],
                             cached_prompt_tokens=0, activation_marker=enabled),
            "extended": dict(complete=True, input_ids=EXTENDED_IDS, output_ids=[0, 17],
                             cached_prompt_tokens=len(FRESH_IDS), activation_marker=enabled),
        })

    arms = dict(candidate=arm(True), opt_out=arm(False))
    if partial:
        arms["opt_out"]["requests"]["extended"]["complete"] = False
    else:
        arms["opt_out"]["requests"]["extended"]["activation_marker"] = True
    proofs, _, _ = paired._proofs(arms, [{"id": "uncached"}, {"id": "extended"}], gate_policy=policy, baseline=False)
    assert proofs[proof_name]["verdict"] != "pass"


def _compiled_stage1_package(campaign, target_profile):
    package, _, _ = campaign
    contract = package["contract"]["document"]
    contract["target"]["profile"] = target_profile
    wrapper = package["release"]
    arms = wrapper["document"]["launch"]["arms"]
    launch = arms["variant"]
    if "stock" in arms:
        # Executable assembly materializes the stock opt-out environment.
        arms["stock"]["env"] = {GATE: "0"}
        _seal_stage1_launch(campaign, arms)
    record = dict(
        target_profile=target_profile, contract=package["contract"],
        arm=dict(id="variant", args=launch["argv"], env=launch["env"]),
        tests=[dict(id="screen", repeats=1, workload={"ref": "uncached"})],
        task_id="compiled-task", request_id=REQUEST, package_id=PACKAGE, engine_id="engine-fixture",
    )
    return build_v2_execution_package(
        rec=record, release_doc=wrapper["document"], release_digest=wrapper["digest"],
        container_entrypoint="/opt/llama/bin/llama-server", image_digest=MANIFEST,
    )


@pytest.mark.parametrize(("profile", "policy", "with_stock"), [
    ("bluezone-sm89", "quality_non_inferiority", False),
    ("bluezone-sm89", "quality_non_inferiority", True),
    ("bluezone-sm89", "bit_exact", False),
    ("x86-64-cpu", None, True),
])
def test_compiled_stage1_projection_preserves_declared_arms_and_policy(campaign, profile, policy, with_stock):
    package, _, _ = campaign
    extension = package["contract"]["document"]["extensions"][paired.EXTENSION]
    if not with_stock:
        _make_candidate_only(campaign, policy=policy)
    elif policy is not None:
        extension["gate_policy"] = policy
    if policy == "quality_non_inferiority":
        package["contract"]["document"]["correctness"]["equivalence"] = "approximate"

    projected = _compiled_stage1_package(campaign, profile)

    task = projected["lab_task"]
    arms = {"variant", "stock"} if with_stock else {"variant"}
    assert set(projected["release"]["document"]["launch"]["arms"]) == set(task["arms"]) == arms
    assert projected["contract"]["document"]["extensions"][paired.EXTENSION] == extension
    assert task["constraints"]["lab_profile"] == profile
    assert task["subjects"]["engine-variant"]["identity"]["id"] == MANIFEST
    stock_subjects = [subject for subject in task["subjects"].values() if subject["kind"] == "stock"]
    assert stock_subjects == ([{"kind": "stock", "identity": {"id": STOCK_IMAGE}}] if with_stock else [])
    screen, = [test for test in task["tests"] if test["id"] == "screen"]
    assert set(screen["arms"]) == arms and screen["measure"] == ["client_ttft_ms"]
    parity_metrics = [test for test in task["tests"] if "bit_exact_parity" in test.get("measure", [])]
    if policy == "quality_non_inferiority":
        assert not parity_metrics
    else:
        assert parity_metrics == [dict(id="measure-bit_exact_parity", measure=["bit_exact_parity"],
                                       arms=["variant"], requests=["uncached", "extended"])]


def test_compiled_candidate_only_requires_explicit_gate_policy(campaign):
    _make_candidate_only(campaign, policy=None)
    with pytest.raises(StageError, match="planned stock arm"):
        _compiled_stage1_package(campaign, "bluezone-sm89")


@pytest.mark.parametrize(("claim", "rejection"), [
    ("completed", "cannot complete held-out non-inferiority"),
    ("greedy_check", "does not authorize an exact-token comparison"),
    ("bit_exact_metric", "does not authorize an exact-token comparison"),
])
def test_report_verifier_rejects_unsupported_quality_claims(campaign, monkeypatch, claim, rejection):
    _quality_handoff(campaign)
    report, _, _, _ = run(campaign, monkeypatch, "token_mismatch")
    package, _, _ = campaign
    assert report_problems(report, package) == []

    if claim == "completed":
        report["outcome"] = "completed"
    elif claim == "greedy_check":
        next(row for row in report["checks"] if row["check"] == "greedy_token_parity")["verdict"] = "pass"
    else:
        report["results"].append(dict(test_id="tokens", arm="variant", request="uncached",
                                      metric="bit_exact_parity", unit="ratio", value=1.0, samples=[1.0]))

    assert any(rejection in problem for problem in report_problems(report, package))


@pytest.mark.parametrize(("mode", "check", "code", "outcome"), [
    ("absent_marker", "candidate_activation", "activation_marker_absent", "partial"),
    ("startup_marker_only", "candidate_activation", "activation_marker_absent", "partial"),
    ("token_mismatch", "greedy_token_parity", "greedy_token_mismatch", "failed"),
    ("no_reuse", "exact_prefix_reuse", "prefix_reuse_unobserved", "partial"),
    ("partial_reuse", "exact_prefix_reuse", "prefix_reuse_unobserved", "partial"),
    ("opt_out_leaks", "candidate_opt_out", "opt_out_not_verified", "failed"),
])
def test_distinct_verdicts_preserve_the_underlying_evidence(campaign, monkeypatch, mode, check, code, outcome):
    report, evidence, docker, files = run(campaign, monkeypatch, mode)
    assert report["outcome"] == outcome
    proof, = [row for row in report["checks"] if row["check"] == check]
    assert proof["verdict"] == ("fail" if outcome == "failed" else "not_run")
    assert proof["detail"].startswith(code)
    assert evidence["checks"][check]["code"] == code
    assert docker.reaped == ["baseline", "candidate", "opt_out"]
    candidate = evidence["arms"]["candidate"]["requests"]["extended"]
    assert candidate["events"] and candidate["final"] and candidate["client_ttft_ms"] > 0
    assert candidate["output_ids"] == ([0, 42] if mode == "token_mismatch" else [0, 17])
    assert files[evidence["arms"]["candidate"]["log"]].is_file()
    if mode in {"no_reuse", "partial_reuse"}:
        assert candidate["final"]["tokens_cached"] > len(EXTENDED_IDS)
        assert not any(row["arm"] == "variant" and row["request"] == "extended"
                       and row["metric"] in ("warm_decode_tok_s", "client_ttft_ms") for row in report["results"])


@pytest.mark.parametrize(("mode", "code"), [
    ("missing_hook", "missing_engine_hook"),
    ("missing_counter", "missing_engine_hook"),
    ("missing_flag", "missing_engine_flag"),
])
def test_missing_engine_support_is_attributed_to_variant_owner(campaign, monkeypatch, mode, code):
    report, evidence, _, files = run(campaign, monkeypatch, mode)
    assert code in report["summary"]
    arm = evidence["arms"]["candidate"]
    if mode == "missing_flag":
        error = arm["diagnostic"]
        assert "unknown argument" in files[arm["log"]].read_text()
    else:
        raw = arm["requests"]["extended"]
        error = raw["diagnostic"]
        if mode == "missing_hook":
            assert raw["http_status"] == 404
            assert b"native completion unavailable" in base64.b64decode(raw["error_body_base64"])
        else:
            assert raw["events"] and raw["final"]["timings"] == {}
            assert evidence["checks"]["greedy_token_parity"]["verdict"] == "pass"
    assert (error["recipient"], error["code"]) == ("variant_owner", code)
    assert evidence["arms"]["baseline"]["requests"]["extended"]["output_ids"] == [0, 17]


@pytest.mark.parametrize("problem", ["request_setting", "metric", "pack_pin", "pack_bytes", "manifest", "image_mismatch"])
def test_rejects_incompatible_inputs_before_benchmarking(campaign, monkeypatch, problem):
    package, _, work = campaign
    contract = package["contract"]["document"]
    if problem == "request_setting":
        contract["workload"]["requests"][0]["params"]["temperature"] = 1
    if problem == "metric":
        package["lab_task"]["tests"][-1]["measure"] = ["peak_memory"]
        contract["measurement"]["metrics"]["peak_memory"] = {"unit": "bytes"}
    if problem == "pack_pin":
        contract["extensions"][paired.EXTENSION]["pack_sha256"] = "d" * 64
    if problem == "pack_bytes":
        (work.parent / "model.gguf").write_bytes(b"GGUF fake")
    if problem == "manifest":
        staged = json.loads((work / "release.json").read_text())
        staged["document"]["engine"]["manifest"]["digest"] = "sha256:" + "0" * 64
        (work / "release.json").write_text(json.dumps(staged))
    report, evidence, docker, _ = run(campaign, monkeypatch, problem)
    assert report["outcome"] == "failed"
    assert report["results"] == [] and evidence["arms"] == {} and docker.launches == []
    code = "unsupported_benchmark_request" if problem in {"request_setting", "metric"} else "pack_or_manifest_mismatch"
    assert (evidence["diagnostic"]["recipient"], evidence["diagnostic"]["code"]) == ("lab_manager", code)


def test_token_boundary_must_preserve_the_exact_prefix(campaign, monkeypatch):
    report, evidence, docker, _ = run(campaign, monkeypatch, "broken_token_prefix")
    assert report["outcome"] == "failed"
    assert not any(endpoint == "/completion" for _, endpoint, _ in docker.requests)
    row = evidence["arms"]["candidate"]["requests"]["extended"]
    assert row["diagnostic"]["code"] == "unsupported_benchmark_request"
    assert row["input_ids"][0] == 99


def test_different_input_tokens_suppress_interpretation(campaign, monkeypatch):
    report, evidence, _, _ = run(campaign, monkeypatch, "tokenization_mismatch")
    assert report["outcome"] == "failed"
    assert report["results"] == []
    assert evidence["diagnostic"]["code"] == "pack_or_manifest_mismatch"
    assert evidence["arms"]["candidate"]["requests"]["uncached"]["events"]


def test_one_streamed_token_leaves_warm_decode_unproven(campaign, monkeypatch):
    report, evidence, _, _ = run(campaign, monkeypatch, "degenerate")
    assert report["outcome"] == "partial"
    assert "warm_decode_unproven" in report["summary"]
    assert not any(row["metric"] == "warm_decode_tok_s" for row in report["results"])
    assert evidence["arms"]["candidate"]["requests"]["extended"]["output_ids"] == [0]


@pytest.mark.parametrize(("fresh_cache", "extended_cache", "output_ids", "verified"), [
    (0, 4, [0, 17], True),
    (0, 5, [12, 17], True),
    (0, 5, [0, 17], False),
    (0, 3, [0, 17], False),
    (1, 4, [0, 17], False),
])
def test_prefix_proof_accounts_for_only_the_immediately_preceding_tokens(fresh_cache, extended_cache, output_ids, verified):
    fresh = dict(input_ids=FRESH_IDS, output_ids=output_ids, cached_prompt_tokens=fresh_cache, complete=True)
    extended = dict(input_ids=EXTENDED_IDS, cached_prompt_tokens=extended_cache, complete=True)
    assert paired._prefix_reused(fresh, extended) is verified


def test_manager_composes_stock_and_retained_candidate_with_their_own_identities(campaign, tmp_path, monkeypatch):
    package, _, _ = campaign
    contract = package["contract"]["document"]
    task = package["lab_task"]
    wrapper = package["release"]
    with Store(tmp_path / "factory") as store:
        store.create_task(dict(task_id="campaign", objective=contract["purpose"], contract_id=contract["contract_id"]))
        manager = LabManager(store, mailbox=Mailbox(tmp_path / "mailbox"), route="mailbox")
        monkeypatch.setattr(manager, "_contract", lambda *_args: (contract, package["contract"]["sha256"]))
        monkeypatch.setattr(manager, "_release", lambda *_args: wrapper["document"])
        monkeypatch.setattr(manager, "_verify_subject",
                            lambda _task, _name, subject: dict(verified=subject["kind"] == "container_image",
                                                              against=subject.get("build_attempt_id")))
        sealed = manager.compose("campaign", task, release=wrapper["digest"])
        assert sealed["subjects"]["candidate"]["against"] == "variant-build"
        assert sealed["subjects"]["baseline"]["verified"] is False
        task["subjects"]["baseline"]["identity"]["id"] = CANDIDATE_IMAGE
        with pytest.raises(ValueError, match="must cite the successful build"):
            manager.compose("campaign", task, release=wrapper["digest"])


@pytest.mark.parametrize(("mode", "verified"), [("counter_pass", True), ("counter_zero", False),
                                              ("counter_unchanged", False)])
def test_shutdown_counter_requires_increased_activity_after_readiness(campaign, monkeypatch, mode, verified):
    package, admission, work = campaign
    extension = package["contract"]["document"]["extensions"][paired.EXTENSION]
    extension.update(marker="quantized_matmul_kernel: stats", activity_counter="dispatches")
    wrapper = package["release"]
    arms = wrapper["document"]["launch"]["arms"]
    for arm in arms.values():
        arm["argv"].append("--no-warmup")
    wrapper["document"]["launch"] = release.launch_section(arms)
    wrapper["digest"] = release.digest_of(wrapper["document"])
    admission.update(release_digest=wrapper["digest"], launch_digest=wrapper["document"]["launch"]["digest"])
    (work / "release.json").write_text(json.dumps(wrapper))

    report, evidence, _, files = run(campaign, monkeypatch, mode)
    assert report["outcome"] == ("completed" if verified else "partial")
    candidate = evidence["arms"]["candidate"]
    assert candidate["marker_in_full_log"]
    assert all(not row["activation_marker"] for row in candidate["requests"].values())
    assert bool(candidate["activity_witnesses"]) is verified
    assert "dispatches=" in files[candidate["log"]].read_text()

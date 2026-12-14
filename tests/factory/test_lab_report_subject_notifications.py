"""Report-context regressions through the real Store and a local webhook only.

Model/GPU observations here are explicit fixtures; no inference is performed.
"""
from contextlib import contextmanager
import hashlib
import json
from lab_discord_fixture import _parse_multipart, _start_mock_discord
from test_lab_discord_notifications import (
    STAR_CONTRACT, _sample_collected, _windows_posix_compat,  # noqa: F401
)
from jiuwenswarm.factory import lab_discord
from jiuwenswarm.factory.lab_agent import LabAgent
from jiuwenswarm.factory.lab_mailbox import Mailbox
from jiuwenswarm.factory.lab_manager import LabManager
from jiuwenswarm.factory.store import Store

SECRET = "DO_NOT_PUBLISH_FACTORY_TOKEN_731"
PRIVATE = "/private-subject-fixture/credentials-and-models"
PROMPT = "DO_NOT_PUBLISH_PRIVATE_PROMPT_947"
MODEL = "Qwen2.5-1.5B Q4-K-M fixture"
BUNDLE = "b" * 64


@contextmanager
def stored_subject_report(tmp_path):
    """Publish schema-valid synthetic evidence, then collect it into a real Store."""
    mailbox = Mailbox(tmp_path / "mailbox")
    doc = json.loads(STAR_CONTRACT.read_text(encoding="utf-8"))
    doc["contract_id"] = "subject-notification-fixture"
    doc["subject"]["engine"] = {"name": "llama.cpp", "revision": "fixture-engine-revision"}
    doc["subject"]["model"] = {
        "name": MODEL, "files": [{"name": "qwen-fixture.gguf", "size": 3, "sha256": "a" * 64}],
    }
    doc["workload"]["tool"] = "llama-server"
    doc["workload"]["env"] = {"API_TOKEN": SECRET}
    doc["workload"]["argv"] = ["--private-file", PRIVATE + "/token"]
    doc["workload"]["requests"] = [
        {"id": "p512", "params": {"n_predict": 12, "prompt": PROMPT}},
        {"id": "sol-0", "params": {"benchmark": "sol_execbench", "workload_uuid": "fixture-workload"}},
    ]
    doc["measurement"]["metrics"]["sol_kernel_latency_ms"] = {
        "unit": "ms", "better": "lower", "how": "Synthetic kernel-latency fixture.",
    }
    doc["correctness"]["checks"].append({
        "id": "sol_correctness", "does": "Check this synthetic fixture.", "applies_to": ["C3"],
    })
    doc["extensions"] = {"factory.sol-execbench": {
        "bundle_sha256": BUNDLE, "definition": {"name": "tiny_add"},
        "workloads": [{"uuid": "fixture-workload"}],
    }}
    contract_path = tmp_path / "contract.json"
    contract_path.write_text(json.dumps(doc), encoding="utf-8")
    task_id = "report-subject-test"
    with Store(tmp_path / "factory") as store:
        store.create_task(dict(task_id=task_id, objective="Verify readable report context.", contract_id=str(contract_path)))
        subjects = {name: dict(kind="stock", identity=dict(name=name)) for name in ("stock", "cache")}
        task = dict(
            schema="factory.lab-task/1", lab_task_id="subject-fixture", purpose="Synthetic notification boundary.",
            contract=dict(id=doc["contract_id"]), subjects=subjects,
            arms=dict(A=dict(subject="stock"), C3=dict(subject="cache")),
            tests=[
                dict(id="parity", check="gate_unset_parity", arms=["C3"]),
                dict(id="ttft", measure=["client_ttft_ms"], arms=["A", "C3"], requests=["p512"]),
                dict(id="sol-correctness", check="sol_correctness", arms=["C3"]),
                dict(id="sol-execbench-0", measure=["sol_kernel_latency_ms"], arms=["C3"], requests=["sol-0"]),
            ],
            deliverables=dict(raw_samples=True, files=[]),
        )
        manager = LabManager(store, mailbox=mailbox, route="mailbox")
        composed = manager.compose(task_id, task)
        rid = manager.send(task_id, composed["package_id"], "subject-once")["request_id"]
        telemetry = {
            "model": PRIVATE + "/qwen-fixture.gguf", "hardware": "fixture-host/spark-gb10",
            "physical_device_id": "fixture-host/spark-gb10",
            "pre_gpu": {"status": "ok", "raw": "NVIDIA GB10, 580.fixture, 0, 30, 4"},
            "execution": {"execution_mode": "local_llama_server", "executable_sha256": "e" * 64,
                          "argv": ["--token", SECRET], "environment": {"API_TOKEN": SECRET}},
            "private_diagnostic": PRIVATE, "prompts": [PROMPT],
        }
        sol = {
            "schema": "factory.sol-execbench-result/1", "status": "completed", "passed": True,
            "bundle_sha256": BUNDLE, "definition_name": "tiny_add", "solution_name": "fixture-solution",
            "workload_count": 1, "passed_count": 1, "score_scope": "local_hardware_only", "official_score": None,
            "results": [{"workload_uuid": "fixture-workload", "status": "PASSED", "latency_ms": 0.01}],
            "environment": {"hardware": "NVIDIA GB10"},
        }
        attached = {}
        for name, content in (("spark-telemetry.json", telemetry), ("sol-execbench.json", sol)):
            path = tmp_path / name
            path.write_text(json.dumps(content), encoding="utf-8")
            attached[name] = path
        agent = LabAgent(mailbox, "synthetic-notification-lab", "operator", "spark-gb10")
        agent.accept(rid)
        report = dict(
            outcome="completed", summary="Synthetic reporting fixture; no GPU measurement was performed.",
            setup=dict(profile="spark-gb10", runner="fixture", started_at="2026-01-01T00:00:00Z", ended_at="2026-01-01T00:00:01Z"),
            results=[
                dict(test_id="ttft", arm="A", request="p512", metric="client_ttft_ms", unit="ms", samples=[50.0]),
                dict(test_id="ttft", arm="C3", request="p512", metric="client_ttft_ms", unit="ms", samples=[25.0]),
                dict(test_id="sol-execbench-0", arm="C3", request="sol-0", metric="sol_kernel_latency_ms", unit="ms", samples=[0.01]),
            ],
            checks=[dict(test_id="parity", check="gate_unset_parity", arm="C3", verdict="pass"),
                    dict(test_id="sol-correctness", check="sol_correctness", arm="C3", verdict="pass")],
            limits=["Synthetic notification fixture, not real hardware qualification."],
        )
        message = agent.report(rid, report, attached)
        receipt = manager.report(task_id, rid)
        assert receipt["valid"], receipt["problems"]
        raw = store.artifact_bytes(task_id, f"{rid}:report.json")
        yield store, task_id, rid, message["id"], raw


def test_stored_report_context_reaches_embed_and_complete_markdown(tmp_path):
    url, server, state = _start_mock_discord()
    try:
        with stored_subject_report(tmp_path) as (store, task_id, rid, message_id, original):
            collected = lab_discord.stored_report(store, task_id, rid)
            assert collected["report_message_id"] == message_id
            assert collected["report_sha256"] == hashlib.sha256(original).hexdigest()
            notifier = lab_discord.DiscordReportNotifier(
                lab_discord.DiscordWebhookConfig.from_sources(webhook_url=url, allow_local=True, env={}),
                state_file=store.home / "discord-notifications.json",
            )
            sent = notifier.notify_report(collected, task_id=task_id, store=store)
            assert sent["status"] == "sent" and len(state["received"]) == 1
            payload, attachment = _parse_multipart(state["received"][0]["content_type"], state["received"][0]["body"])
            fields = {field["name"]: field["value"] for field in payload["embeds"][0]["fields"]}
            subject = fields["Test target"]
            coverage = fields["Benchmarks / Test cases"]
            for value in (MODEL, "llama.cpp", "NVIDIA GB10"):
                assert value in subject
            assert "SOL-ExecBench" in coverage and "fixture-workload" in coverage
            assert "ttft" in coverage and "p512" in coverage
            assert attachment is not None
            markdown = attachment[1].decode("utf-8")
            # These are absent from the old fallback; metrics alone do not prove rich rendering.
            for value in ("## 2. Setup and execution", "Mailbox message", message_id, MODEL, "NVIDIA GB10", "SOL-ExecBench"):
                assert value in markdown
            for secret in (SECRET, PRIVATE, PROMPT):
                assert secret not in json.dumps(payload) and secret not in markdown
            assert payload["allowed_mentions"] == {"parse": []}
            assert store.artifact_bytes(task_id, f"{rid}:report.json") == original
            assert notifier.notify_report(collected, task_id=task_id, store=store)["status"] == "already_sent"
            assert len(state["received"]) == 1
    finally:
        server.shutdown()
        server.server_close()


def test_legacy_report_without_subject_does_not_invent_model_or_hardware():
    collected = _sample_collected()
    collected["report"].update(lab={"name": "legacy", "kind": "operator"}, results=[], checks=[], summary="Legacy report.")
    embed = lab_discord.build_embed(collected, task_id="legacy-task")
    fields = {field["name"]: field["value"] for field in embed["fields"]}
    for label in ("Model", "Engine", "Hardware"):
        assert label in fields["Test target"]
    assert "unknown" in fields["Test target"].lower()
    assert "GB10" not in fields["Test target"] and "Qwen" not in fields["Test target"]
    markdown = lab_discord._fallback_markdown(collected, task_id="legacy-task")
    assert "Test target" in markdown and "unknown" in markdown.lower()
    assert "Benchmarks and test cases" in markdown


def test_requested_benchmark_without_execution_is_not_listed_as_completed():
    from jiuwenswarm.factory.lab_report_context import build_context
    package = {"lab_task": {"tests": [
        {"id": "gsm8k_sample", "requests": ["gsm8k_sample"], "measure": ["gsm8k_exact_match"]},
        {"id": "ruler_sample", "requests": ["ruler_sample"], "measure": ["ruler_match"]},
    ]}, "contract": {"document": {"workload": {"tool": "ifbench", "requests": [
        {"id": "gsm8k_sample", "params": {"prompt": PROMPT}},
        {"id": "ruler_sample", "params": {}},
    ]}}}}
    report = {"results": [{"test_id": "gsm8k_sample", "request": "gsm8k_sample", "metric": "gsm8k_exact_match", "value": 1.0}],
              "checks": [], "not_run": [{"test_id": "ruler_sample", "reason": PRIVATE + "/missing"}]}
    context = build_context(report, package)
    lines = context["benchmarks"]
    ruler = next(line for line in lines if "ruler_sample" in line)
    assert any(mark in ruler.lower() for mark in ("not_run", "not run", "unavailable", "skipped"))
    assert "completed" not in ruler.lower() and "passed" not in ruler.lower()
    assert any("gsm8k_sample" in line for line in lines)
    assert PRIVATE not in str(context) and PROMPT not in str(context)


def test_long_context_preserves_discord_and_utf8_attachment_budgets(monkeypatch):
    collected = _sample_collected()
    collected["report"]["summary"] = "summary " * 1000
    collected["evidence_id"] = "e" * 3000
    context = {"subject": ["Model: 模型引擎 " * 1000] * 12,
               "benchmarks": ["SOL-ExecBench 测试 " * 1000] * 12}
    embed = lab_discord.build_embed(collected, task_id="long-task", report_context=context)
    assert len(embed["fields"]) <= 25
    total = len(embed["title"]) + len(embed["description"]) + len(embed["footer"]["text"])
    for field in embed["fields"]:
        assert len(field["name"]) <= 256 and 0 < len(field["value"]) <= 1024
        total += len(field["name"]) + len(field["value"])
    assert total <= 6000
    monkeypatch.setattr(lab_discord, "MAX_ATTACHMENT_BYTES", 1024)
    _, attachment = lab_discord.render_markdown_attachment(
        None, task_id="long-task", request_id=collected["request_id"], collected=collected, report_context=context,
    )
    assert len(attachment) <= 1024
    assert "Truncated" in attachment.decode("utf-8")

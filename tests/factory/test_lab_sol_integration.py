"""SOL package/report boundaries; evaluator and inference are explicit test doubles.

GPU execution and real Discord delivery are covered by the opt-in live run.
"""
import json
from pathlib import Path
import sys
import threading
import zipfile

import pytest

from deploy.lab_agent.lab_loop_manager import NSparkLabManager
from deploy.lab_agent import sol_execbench, spark_command_adapter
from deploy.lab_agent.sol_lab import METRIC, CHECK, EXTENSION
from jiuwenswarm.factory.lab_agent import LabAgent
from jiuwenswarm.factory.lab_http import MailboxServer, RemoteMailbox
from jiuwenswarm.factory.lab_mailbox import Mailbox

FACTORY, LAB = "factory-sol-test-token", "lab-sol-test-token"


def submission():
    return {
        "definition": {
            "name": "tiny_add", "reference": "import torch\ndef run(x): return x + 1",
            "axes": {"N": {"type": "var"}},
            "inputs": {"x": {"shape": ["N"], "dtype": "float32"}},
            "outputs": {"out": {"shape": ["N"], "dtype": "float32"}},
        },
        "workloads": [{"uuid": "tiny-a", "axes": {"N": 4}, "inputs": {"x": {"type": "random"}}},
                      {"uuid": "tiny-b", "axes": {"N": 8}, "inputs": {"x": {"type": "random"}}}],
        "solution": {
            "name": "submitted-add", "definition": "tiny_add",
            "spec": {"languages": ["pytorch"], "entry_point": "kernel.py::run", "destination_passing_style": False},
            "sources": [{"path": "kernel.py", "content": "import torch\ndef run(x): return x + 1"}],
        },
    }


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    mailbox = Mailbox(tmp_path / "mailbox")
    httpd = MailboxServer(("127.0.0.1", 0), mailbox, {"factory": FACTORY, "lab": LAB})
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_port}"
    (tmp_path / "factory.token").write_text(FACTORY)
    (tmp_path / "lab.token").write_text(LAB)
    config = {
        "factory_home": str(tmp_path / "factory"),
        "factory_token_file": str(tmp_path / "factory.token"),
        "rsi_token_file": str(tmp_path / "factory.token"),
        "targets": [{"target_id": "sol-target", "team_id": "team-b", "profile": "spark-gb10", "enabled": True,
                     "mailbox_url": base, "factory_token_file": str(tmp_path / "factory.token"),
                     "lab_token_file": str(tmp_path / "lab.token")}],
    }
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config))
    manager = NSparkLabManager(path)
    # Host readiness belongs to the live check; retain real package HTTP transport here.
    monkeypatch.setattr(manager, "_select_target_for_package", lambda package: "sol-target")
    try:
        yield manager, RemoteMailbox(base, LAB, cache=tmp_path / "cache")
    finally:
        manager.close()
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.parametrize("sol_status, expected_outcome, expected_check", [
    ("completed", "completed", "pass"), ("failed", "failed", "fail"),
    ("unavailable", "partial", "not_run"),
])
def test_manager_seals_submission_agent_reports_and_manager_indexes(gateway, tmp_path, monkeypatch, sol_status, expected_outcome, expected_check):
    manager, mailbox = gateway
    sent = manager.submit_experiment({"wait": False, "idem_key": "sol-boundary",
        "target_profile": "spark-gb10", "sol_execbench": submission(), "stream": True, "n_predict": 12,
        "auto_request_diagnosis": False})
    manager._publish_experiment(manager.runs[sent["run_id"]])
    record = manager.run(sent["run_id"])
    package = mailbox.package(record["request_id"])
    doc = package["contract"]["document"]
    sealed = doc["extensions"][EXTENSION]
    assert sealed == sol_execbench.normalize_request(submission())
    assert sealed["solution"]["sources"][0]["content"] == submission()["solution"]["sources"][0]["content"]
    tests = {test["id"]: test for test in package["lab_task"]["tests"]}
    assert METRIC not in tests["measure"]["measure"]
    assert tests["measure"]["requests"] == ["short-12"]
    assert tests["sol-execbench-0"]["requests"] == ["sol-0"]
    assert tests["sol-execbench-1"]["requests"] == ["sol-1"]
    assert [plan["request_id"] for plan in spark_command_adapter._resolve_request_plans(doc, package["lab_task"], doc["extensions"]["factory.lab-loop"])] == ["short-12"]

    events = []
    def inference(*args, **kwargs):
        events.append("inference")
        bucket = {"decode_tokens_per_second": [7.0], "prefill_tokens_per_second": [20.0],
                  "client_ttft_ms": [2.0], "ttft_ms": [2.0], "total_request_duration_ms": [4.0],
                  "server_prompt_eval_ms": [1.0], "peak_memory": [1234],
                  "ttft_sources": ["client_stream_first_token"], "stream": True,
                  "completions": [{"content": "test double", "tokens_predicted": 12}]}
        return {**bucket, "by_request": {"short-12": bucket}}

    def evaluator(spec, out):
        assert events == ["inference"]
        events.append("sol")
        assert spec == sealed
        out.mkdir()
        (out / "definition.json").write_text(json.dumps(spec["definition"]))
        (out / "trace.jsonl").write_text("explicit test double\n")
        rows = [{"workload_uuid": "tiny-b", "latency_ms": 0.02},
                {"workload_uuid": "tiny-a", "latency_ms": 0.01}] if sol_status == "completed" else []
        return {"schema": "factory.sol-execbench-result/1", "status": sol_status,
                "passed": sol_status == "completed", "results": rows,
                "reason": "test evaluator unavailable" if sol_status == "unavailable" else "test incorrect output",
                "provenance": {"bundle_sha256": spec["bundle_sha256"]},
                "artifacts": ["definition.json", "trace.jsonl"]}

    monkeypatch.setattr(spark_command_adapter, "run_local_llama_server", inference)
    monkeypatch.setattr(spark_command_adapter, "gpu_telemetry", lambda: {})
    monkeypatch.setattr(sol_execbench, "run", evaluator)
    monkeypatch.delenv("FACTORY_LAB_RELEASE", raising=False)
    monkeypatch.delenv("FACTORY_LAB_PROFILE", raising=False)
    work = tmp_path / record["request_id"]
    work.mkdir()
    package_file = work / "package.json"
    package_file.write_text(json.dumps(package))
    output = work / "out"
    monkeypatch.setattr(sys, "argv", [spark_command_adapter.__file__, str(package_file), str(output)])
    assert spark_command_adapter.main() == 0
    report = json.loads((output / "report.json").read_text())
    assert report["outcome"] == expected_outcome
    assert next(row for row in report["checks"] if row["check"] == CHECK)["verdict"] == expected_check
    assert next(row for row in report["checks"] if row["check"] == "smoke")["verdict"] == "pass"
    sol_rows = [row for row in report["results"] if row["metric"] == METRIC]
    assert len(sol_rows) == (2 if sol_status == "completed" else 0)
    if sol_rows:
        assert {row["request"]: row["value"] for row in sol_rows} == {"sol-0": 0.01, "sol-1": 0.02}
    files = {p.name: p for p in (output / "files").iterdir() if p.is_file()}
    assert "sol-execbench.json" in files and "sol-execbench-evidence.zip" in files
    with zipfile.ZipFile(files["sol-execbench-evidence.zip"]) as archive:
        assert set(archive.namelist()) == {"definition.json", "trace.jsonl"}
    result = json.loads(files["sol-execbench.json"].read_text())
    assert result["official_score"] is None
    agent = LabAgent(mailbox, "sol-target", "command", profile="spark-gb10", state=tmp_path / "agent-state")
    agent.accept(record["request_id"])
    agent.report(record["request_id"], report, files)
    manager._collect_experiment(manager.runs[sent["run_id"]])
    received = manager.run(sent["run_id"])
    assert received["state"] == "reported"
    assert received["report_valid"] is True, received.get("problems")
    assert received["outcome"] == expected_outcome
    assert {row["metric"] for row in received["results"]} >= {"decode_tokens_per_second"}
    assert any(row["name"] == "sol-execbench.json" for row in received["files"])
    index = json.loads(files["measurement-record.json"].read_text())
    metrics = [row for row in index["measurements"] if row["original_metric"] == METRIC]
    assert len(metrics) == 2
    queried = manager.index.query({"request_id": record["request_id"], "metric": METRIC})
    assert queried["count"] == 2
    indexed = {row["workload"]: row for row in queried["measurements"]}
    for row in metrics:
        stored = indexed[row["workload"]]
        for field in ("value", "unit", "measurement_status", "timing_source", "report_pointer"):
            assert stored[field] == row[field]
        assert stored["request_id"] == record["request_id"]
        assert stored["report_sha256"] == received["report_sha256"]
    if sol_rows:
        assert metrics[0]["report_pointer"].endswith("/results/1")
        assert metrics[1]["report_pointer"].endswith("/results/0")


def test_invalid_or_tampered_submission_is_rejected_before_queueing(gateway):
    manager, _ = gateway
    spec = sol_execbench.normalize_request(submission())
    spec["solution"]["sources"][0]["content"] += "\n# tampered"
    with pytest.raises(ValueError, match="SHA-256"):
        manager.submit_experiment({"wait": False, "sol_execbench": spec})
    assert manager.list_runs() == []
    with pytest.raises(ValueError):
        manager.submit_experiment({"wait": False, "sol_execbench": {"command": "arbitrary"}})
    assert manager.list_runs() == []


def test_host_disabled_runner_is_visible_and_never_reports_pass(tmp_path, monkeypatch):
    from deploy.lab_agent.sol_lab import execute
    monkeypatch.delenv("FACTORY_LAB_SOL_ENABLED", raising=False)
    spec = sol_execbench.normalize_request(submission())
    lab_task = {"tests": [{"id": CHECK, "check": CHECK, "arms": ["candidate"]},
        {"id": "sol-execbench-0", "arms": ["candidate"], "measure": [METRIC], "requests": ["sol-0"]}]}
    result = execute(spec, tmp_path / "work", tmp_path / "files", lab_task)
    assert result["result"]["status"] == "unavailable"
    assert result["checks"][0]["verdict"] == "not_run"
    assert result["not_run"] and result["results"] == []
    assert not result["failed"]
    assert "not enabled" in result["result"]["reason"]
    assert (tmp_path / "files/sol-execbench-evidence.zip").is_file()

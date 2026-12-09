"""Opt-in real-engine acceptance for #119. All services and artifacts are isolated.

Set FACTORY_LAB_E2E_LLAMA_SERVER and FACTORY_LAB_E2E_MODEL to existing local
assets. The test uses CPU inference, bounded requests, and ephemeral HTTP ports;
it never changes an installed service, model, or engine.
"""
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import shlex
import socket
import sys
import threading
import time
import urllib.parse

import pytest

from deploy.lab_agent.lab_loop_manager import NSparkLabManager, make_handler
from jiuwenswarm.factory.contract_v2 import file_sha256
from jiuwenswarm.factory.lab_agent import CommandAdapter, LabAgent, serve
from jiuwenswarm.factory.lab_http import RemoteMailbox
from jiuwenswarm.factory.store import Store
from test_lab_http import FACTORY, LAB, server  # noqa: F401
from test_lab_rsi_features import _http_json, _make_gateway


def _wait_run(base, run_id, predicate, timeout=30):
    deadline = time.monotonic() + timeout
    record = None
    while time.monotonic() < deadline:
        status, record = _http_json(f"{base}/v1/runs/{run_id}")
        assert status == 200, record
        if predicate(record):
            return record
        assert record["state"] not in {"failed", "cancelled", "refused"}, record
        time.sleep(0.1)
    pytest.fail(f"Run did not reach the expected state: {record}")


def _stored_file(gateway, record, name):
    ref = next(f for f in record["files"] if f["name"] == name)
    artifact_id = f"{record['request_id']}:file:{ref['sha256'][:16]}:{name}"
    with Store(gateway.factory_home) as store:
        raw = store.artifact_bytes(record["task_id"], artifact_id)
    import hashlib
    assert hashlib.sha256(raw).hexdigest() == ref["sha256"]
    return json.loads(raw)


def test_real_engine_http_agent_report_index_restart_and_diagnostics(tmp_path, server, monkeypatch):
    engine_env = os.environ.get("FACTORY_LAB_E2E_LLAMA_SERVER")
    model_env = os.environ.get("FACTORY_LAB_E2E_MODEL")
    if not engine_env or not model_env:
        pytest.skip("Set FACTORY_LAB_E2E_LLAMA_SERVER and FACTORY_LAB_E2E_MODEL for real inference")
    engine, model = Path(engine_env).resolve(), Path(model_env).resolve()
    assert engine.is_file() and model.is_file()
    before = [(p.stat().st_size, p.stat().st_mtime_ns) for p in (engine, model)]
    identities = {"engine_sha256": file_sha256(engine), "model_sha256": file_sha256(model)}
    monkeypatch.delenv("FACTORY_LAB_PHYSICAL_DEVICE_ID", raising=False)
    monkeypatch.delenv("FACTORY_LAB_RELEASE", raising=False)
    target = "pr120-isolated-cpu"
    profile = "cpu-local"
    url, _ = server
    gateway = _make_gateway(tmp_path, url, profile=profile, target_id=target)
    mailbox = RemoteMailbox(url, LAB, cache=tmp_path / "agent-cache")
    agent = LabAgent(mailbox, target, "command", profile=profile, state=tmp_path / "agent-state")
    script = Path(__file__).resolve().parents[2] / "deploy/lab_agent/spark_command_adapter.py"
    command = shlex.join([sys.executable, str(script), "{package}", "{output}", "{payloads}"])
    adapter = CommandAdapter(command, tmp_path / "agent-work", timeout_s=300)
    # Keep the tiny real-model check bounded on shared hosts.
    monkeypatch.setenv("OMP_NUM_THREADS", "4")
    monkeypatch.setenv("LLAMA_ARG_THREADS", "4")
    monkeypatch.setenv("LLAMA_ARG_THREADS_BATCH", "4")
    gateway.start()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(gateway))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_port}"
    evidence = {"schema": "pr120.live-e2e/1", **identities, "hardware": f"{socket.gethostname()}/{profile}"}

    def execute(payload):
        status, run = _http_json(f"{base}/v1/experiments", "POST", {
            "wait": False, "target_profile": profile, "target_affinity": target,
            "stream": True, "n_predict": 12, "ngl": 0, "context": 1024,
            "prompts": ["Continue counting to one hundred: 1, 2, 3, 4, 5,"],
            "llama_server": str(engine), "model_path": str(model),
            "engine_revision": identities["engine_sha256"], "auto_request_diagnosis": False,
            **payload,
        }, token=FACTORY)
        assert status == 200, run
        run = _wait_run(base, run["run_id"], lambda r: r["state"] == "requested")
        # The unchanged production CommandAdapter claims, fetches, executes and
        # uploads the sealed report over HTTP. No fabricated engine responses.
        for _ in range(3):
            serve(agent, adapter, once=True)
            if mailbox.thread(run["request_id"])["state"] == "reported":
                break
        run = _wait_run(base, run["run_id"], lambda r: r["state"] == "reported")
        assert run["report_valid"] is True and run["outcome"] == "completed", run
        assert run["problems"] == []
        return run

    try:
        status, catalog = _http_json(f"{base}/v1/diagnostics")
        assert status == 200
        assert all(d["default_enabled"] is False for d in catalog["optional_diagnostics"])
        baseline = execute({"idem_key": "real-stream-12"})
        attachment = _stored_file(gateway, baseline, "measurement-record.json")
        summary = _stored_file(gateway, baseline, "summary.json")
        assert summary["live"]["completions"][0]["tokens_predicted"] == 12
        assert len(summary["live"]["completions"]) == 1
        hardware = attachment["run_context"]["hardware"]
        assert hardware == attachment["run_context"]["physical_device_id"] == evidence["hardware"]
        assert not summary["live"].get("diagnostics")
        sources = {"client_stream_first_token", "client_request_wall_clock", "server_timings.prompt_ms"}
        measured = {m["timing_source"]: m for m in attachment["measurements"]
                    if m["measurement_status"] == "measured" and m["timing_source"] in sources}
        assert set(measured) == sources
        assert measured["client_request_wall_clock"]["value"] >= measured["client_stream_first_token"]["value"] > 0
        assert measured["server_timings.prompt_ms"]["value"] >= 0

        def indexed_rows(alias):
            query = urllib.parse.urlencode({alias: hardware, "request_id": baseline["request_id"]})
            code, result = _http_json(f"{base}/v1/measurements?{query}")
            assert code == 200 and result["count"] > 0
            rows = result["measurements"]
            assert all(r["hardware"] == hardware and r["target_id"] == target for r in rows)
            assert all(r["report_sha256"] == baseline["report_sha256"] for r in rows)
            indexed = {r["timing_source"]: r for r in rows if r["timing_source"] in sources}
            assert set(indexed) == sources
            for source in sources:
                for field in ("value", "unit", "boundary", "unified_metric", "report_pointer"):
                    assert indexed[source][field] == measured[source][field]
            return rows

        original_rows = indexed_rows("hardware")
        assert indexed_rows("physical_device_id") == original_rows
        evidence["baseline"] = {"request_id": baseline["request_id"], "report_sha256": baseline["report_sha256"],
                                "timings": measured, "indexed_rows": len(original_rows)}

        diagnostics = execute({
            "idem_key": "real-standalone-diagnostics", "diagnostic_tests": [
                "repeat_variance", "long_context_probe", "prefill_sweep", "nsys_profile",
            ],
            "diagnostic_params": {
                "repeat_variance": {"repeats": 2, "n_predict": 4},
                "long_context_probe": {"target_prompt_words": 64, "n_predict": 4},
                "prefill_sweep": {"prompt_word_lengths": [32, 64], "n_predict": 4},
                "nsys_profile": {"n_predict": 4},
            },
        })
        probes = _stored_file(gateway, diagnostics, "diagnostics.json")
        assert probes["schema"] == "factory.lab-diagnostics/1"
        for diag_id in ("repeat_variance", "long_context_probe", "prefill_sweep"):
            assert probes["diagnostics"][diag_id]["status"] == "completed", probes
            query = urllib.parse.urlencode({"request_id": diagnostics["request_id"], "workload": f"diagnostic:{diag_id}"})
            code, rows = _http_json(f"{base}/v1/measurements?{query}")
            assert code == 200 and rows["count"] > 0
            assert all(r["measurement_status"] == "measured" for r in rows["measurements"])
        profiler = probes["diagnostics"]["nsys_profile"]
        assert profiler["status"] in {"completed", "unavailable"}, profiler
        if profiler["status"] == "unavailable":
            assert profiler["reason"] and profiler["metrics"] == {}
        evidence["diagnostics"] = {"request_id": diagnostics["request_id"], "report_sha256": diagnostics["report_sha256"],
                                   "results": probes["diagnostics"]}

        gateway.close()
        httpd.shutdown()
        httpd.server_close()
        gateway = NSparkLabManager(tmp_path / "sparks.json")
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(gateway))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{httpd.server_port}"
        assert gateway.run(baseline["run_id"])["request_id"] == baseline["request_id"]
        code, rebuilt = _http_json(f"{base}/v1/measurements/rebuild", "POST", {}, token=FACTORY)
        assert code == 200, rebuilt
        assert indexed_rows("physical_device_id") == original_rows
        evidence["restart_and_rebuild"] = "passed"
        assert [(p.stat().st_size, p.stat().st_mtime_ns) for p in (engine, model)] == before
        (tmp_path / "live-e2e-result.json").write_text(json.dumps(evidence, indent=2) + "\n")
        print(f"LIVE_E2E_EVIDENCE={tmp_path / 'live-e2e-result.json'}")
    finally:
        gateway.close()
        httpd.shutdown()
        httpd.server_close()

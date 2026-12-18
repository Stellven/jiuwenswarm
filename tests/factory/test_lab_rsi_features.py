"""Tests for RSI-Lab features:
1) Honor stream: true and publish client TTFT, total request duration, and server prompt-eval time separately.
2) Consistent physical-device ID across measurement-record.json and SQLite index (keeping routing name in target_id).
3) Optional diagnostic tests discovery (GET /v1/experiments, GET /v1/diagnostics) and standalone execution via POST /v1/experiments.
"""
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import urllib.error
import urllib.request

import pytest

from deploy.lab_agent.lab_loop_manager import NSparkLabManager, make_handler
from jiuwenswarm.factory.lab_agent import LabAgent
from jiuwenswarm.factory.lab_mailbox import Mailbox
from test_lab_http import FACTORY, LAB, server  # noqa: F401


def _round2_package(tmp_path, requests, selected, extension=None):
    model = tmp_path / "fixture.gguf"
    model.write_bytes(b"gguf-placeholder")
    return {
        "package_id": "labpkg-round2-fixture",
        "contract": {"document": {
            "target": {"profile": "cpu-local"},
            "workload": {"requests": requests},
            "extensions": {"factory.lab-loop": {
                "llama_server": str(_write_mock_llama_server(tmp_path)),
                "model_path": str(model),
                **(extension or {}),
            }},
        }},
        "lab_task": {"tests": [{
            "id": "measure", "arms": ["candidate"], "requests": selected,
            "measure": ["ttft_ms", "decode_tokens_per_second"],
        }]},
    }


@pytest.mark.parametrize("extension,expected_prompt", [
    ({}, "request prompt"),
    ({"prompt": "extension prompt"}, "extension prompt"),
    ({"prompts": ["extension prompts"]}, "extension prompts"),
    ({"prompt": "extension prompt", "prompts_by_request": {"short": ["specific prompt"]}}, "specific prompt"),
])
def test_selected_requests_and_prompt_precedence_reach_the_engine(tmp_path, extension, expected_prompt):
    package = _round2_package(tmp_path, [
        {"id": "short", "params": {"prompt": "request prompt", "n_predict": 2, "stream": True}},
        {"id": "long", "params": {"prompt": "unselected-request-fails", "n_predict": 200}},
    ], ["short"], extension)
    report, record, out = _run_adapter_subprocess(tmp_path, "labreq-subset", package)
    assert report["outcome"] == "completed"
    completions = json.loads((out / "files/summary.json").read_text())["live"]["completions"]
    assert len(completions) == 1
    assert completions[0]["request_id"] == "short"
    assert completions[0]["prompt"] == expected_prompt
    assert completions[0]["tokens_predicted"] == 2
    assert {r["request"] for r in report["results"]} == {"short"}


def test_mixed_tokenless_stream_summary_never_labels_batch_prompt_time_as_client_ttft(tmp_path):
    package = _round2_package(tmp_path, [
        {"id": "empty-stream", "params": {"prompt": "stream", "n_predict": 0, "stream": True}},
        {"id": "batch", "params": {"prompt": "batch", "n_predict": 1, "stream": False}},
    ], ["empty-stream", "batch"])
    report, record, _ = _run_adapter_subprocess(tmp_path, "labreq-tokenless", package)
    assert not report.get("problems")
    assert "client_ttft=unavailable" in report["summary"]
    assert not any(m["timing_source"] == "client_stream_first_token" and m["value"] is not None
                   for m in record["measurements"])


def test_tokenless_latency_probe_preserves_batch_baseline_and_has_no_measured_ttft(tmp_path):
    package = _round2_package(tmp_path, [
        {"id": "batch", "params": {"prompt": "batch", "n_predict": 2, "stream": False}},
    ], ["batch"], {"diagnostic_tests": [{"id": "streaming_latency", "params": {"prompt": "empty stream"}}]})
    report, record, out = _run_adapter_subprocess(tmp_path, "labreq-empty-probe", package)
    assert report["outcome"] == "completed"
    diagnostics = json.loads((out / "files/diagnostics.json").read_text())["diagnostics"]
    assert diagnostics["streaming_latency"]["status"] == "unavailable"
    rows = [row for row in record["measurements"] if row["workload"] == "diagnostic:streaming_latency"]
    assert {row["timing_source"] for row in rows if row["measurement_status"] == "measured"} == {
        "client_request_wall_clock", "server_timings.prompt_ms",
    }


@pytest.mark.parametrize("failure", ["invalid_params", "launch", "cleanup"])
def test_optional_profiler_failures_preserve_completed_baseline_report(tmp_path, monkeypatch, failure):
    from deploy.lab_agent import spark_command_adapter as sca

    package = _round2_package(tmp_path, [], [], {
        "diagnostic_tests": [{"id": "nsys_profile", "params": {
            "n_predict": "invalid" if failure == "invalid_params" else 4,
        }}],
    })
    package_path = tmp_path / "package.json"
    package_path.write_text(json.dumps(package))
    output = tmp_path / "out"
    monkeypatch.setattr(sys, "argv", [sca.__file__, str(package_path), str(output)])
    monkeypatch.delenv("FACTORY_LAB_RELEASE", raising=False)
    monkeypatch.setattr(sca, "gpu_telemetry", lambda: {})
    monkeypatch.setattr(sca, "run_local_llama_server", lambda *a, **kw: {
        "decode_tokens_per_second": [7.5], "ttft_ms": [12.0],
        "ttft_sources": ["server_timings.prompt_ms"], "completions": [{"content": "baseline survived"}],
    })
    monkeypatch.setattr(sca.shutil, "which", lambda _: "/test/nsys")

    def broken_launch(*a, **kw):
        raise PermissionError("profiler launch denied")

    class BrokenCleanup:
        returncode = None
        def poll(self):
            return None
        def terminate(self):
            raise OSError("profiler cleanup failed")

    monkeypatch.setattr(sca.subprocess, "Popen", broken_launch if failure == "launch" else lambda *a, **kw: BrokenCleanup())
    monkeypatch.setattr(sca, "http_json", lambda *a, **kw: (200, {"status": "ok"}))
    monkeypatch.setattr(sca, "_run_completion_request", lambda *a, **kw: {})
    assert sca.main() == 0
    report = json.loads((output / "report.json").read_text())
    assert report["outcome"] == "completed"
    assert next(r["value"] for r in report["results"] if r["metric"] == "decode_tokens_per_second") == 7.5
    diagnostic = json.loads((output / "files/diagnostics.json").read_text())["diagnostics"]["nsys_profile"]
    assert diagnostic["status"] == "failed"
    assert diagnostic["metrics"] == {}


@pytest.mark.parametrize("exit_code,capture,expected", [
    (0, False, "failed"), (2, True, "failed"), (-15, True, "completed"), (143, True, "completed"),
])
def test_profiler_requires_current_capture_and_expected_exit(tmp_path, monkeypatch, exit_code, capture, expected):
    from deploy.lab_agent import spark_command_adapter as sca

    binary, model = tmp_path / "llama-server", tmp_path / "model.gguf"
    binary.write_text("fixture")
    model.write_text("fixture")
    (tmp_path / "nsys-profile.nsys-rep").write_bytes(b"stale capture")
    monkeypatch.setattr(sca.shutil, "which", lambda _: "/test/nsys")
    monkeypatch.setattr(sca, "http_json", lambda *a, **kw: (200, {"status": "ok"}))
    monkeypatch.setattr(sca, "_run_completion_request", lambda *a, **kw: {
        "total_request_duration_ms": 42.0, "client_ttft_ms": 10.0, "server_prompt_eval_ms": 5.0,
    })

    class Profiler:
        def __init__(self, cmd, **kw):
            self.returncode = None
            self.prefix = Path(cmd[cmd.index("-o") + 1])
        def poll(self):
            return self.returncode
        def terminate(self):
            if capture:
                self.prefix.with_suffix(".nsys-rep").write_bytes(b"current capture")
            self.returncode = exit_code
        def wait(self, timeout):
            return self.returncode

    monkeypatch.setattr(sca.subprocess, "Popen", Profiler)
    result = sca._run_nsys_profile_diagnostic(
        llama_bin=binary, model_path=model, prompt="hello", n_predict=4, ngl=0, context=128,
        extra=(), env=None, files_dir=tmp_path, stream=True,
    )
    assert result["status"] == expected
    assert "nsys-profile.nsys-rep" not in result["report_files"]
    if exit_code == 2:
        assert "unexpected code 2" in result["reason"]


@pytest.mark.parametrize("case", ["stop_keepalive", "error_event", "late_json"])
def test_stream_terminal_events_and_post_read_deadline(case):
    from http.server import BaseHTTPRequestHandler
    import time
    from deploy.lab_agent import spark_command_adapter as sca

    release_connection = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        def log_message(self, *args):
            pass
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            if case == "late_json":
                data = json.dumps({"content": "slow body"}).encode()
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                try:
                    for byte in data:
                        self.wfile.write(bytes([byte]))
                        self.wfile.flush()
                        time.sleep(0.02)
                except OSError:
                    pass
                return
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            if case == "error_event":
                self.wfile.write(b'data: {"error": {"message": "engine failed"}}\n\n')
            else:
                self.wfile.write(b'data: {"content": "hello", "stop": false}\n\n')
                self.wfile.write(b'data: {"content": "", "stop": true, "timings": {"prompt_ms": 5}}\n\n')
                self.wfile.write(b'data: {"content": "must not be accepted"}\n\n')
            self.wfile.flush()
            release_connection.wait(2)
            self.close_connection = True

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=httpd.serve_forever, daemon=True)
    worker.start()
    try:
        if case == "error_event":
            with pytest.raises(RuntimeError, match="SSE error event"):
                sca._run_completion_request(httpd.server_port, "hi", 4, stream=True, timeout=0.3)
        elif case == "late_json":
            with pytest.raises(TimeoutError):
                sca._run_completion_request(httpd.server_port, "hi", 4, timeout=0.2)
        else:
            result = sca._run_completion_request(httpd.server_port, "hi", 4, stream=True, timeout=0.3)
            assert result["content"] == "hello"
            assert result["server_prompt_eval_ms"] == 5.0
    finally:
        release_connection.set()
        httpd.shutdown()
        httpd.server_close()


MOCK_SSE_LLAMA_SERVER = """#!/usr/bin/env python3
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import time


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    args, _ = parser.parse_known_args()
    # The variance probe gets a cold sample followed by three measured repeats.
    variance_prompt_ms = iter([1000.0, 10.0, 20.0, 30.0])

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *a):
            pass

        def do_GET(self):
            if self.path == "/health":
                body = json.dumps({"status": "ok"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self):
            if self.path != "/completion":
                self.send_response(404)
                self.end_headers()
                return
            length = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(length).decode("utf-8"))
            if req.get("prompt") == "unselected-request-fails":
                self.send_error(500, "An unselected request executed")
                return
            n_predict = int(req.get("n_predict", 12))
            stream = bool(req.get("stream", False))
            prompt_words = len(str(req.get("prompt") or "").split())
            timings = {
                "prompt_ms": 17.966,
                "prompt_per_second": round(300.0 + prompt_words * 1.5, 3),
                "predicted_per_second": 95.5,
            }
            if req.get("prompt") == "variance fixture":
                timings["prompt_ms"] = next(variance_prompt_ms)
            elif req.get("prompt") == "Diagnostic baseline prompt.":
                timings["prompt_ms"] = 8.0
            if stream:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()

                def send_event(obj):
                    chunk = f"data: {json.dumps(obj)}\\n\\n".encode("utf-8")
                    self.wfile.write(chunk)
                    self.wfile.flush()

                # Initial empty chunk must NOT trigger client TTFT.
                time.sleep(0.03)
                send_event({"content": "", "stop": False})
                # First nonempty streamed token arrives ~75ms after request start.
                time.sleep(0.045)
                tokens = [f"tok{i}" for i in range(1, n_predict + 1)]
                if req.get("prompt") == "empty stream":
                    tokens = []
                for idx, tok in enumerate(tokens):
                    if idx > 0:
                        time.sleep(0.008)
                    send_event({"content": tok + " ", "stop": False})
                time.sleep(0.02)
                send_event({
                    "content": "",
                    "stop": True,
                    "tokens_predicted": len(tokens),
                    "timings": timings,
                })
                self.close_connection = True
                return

            time.sleep(0.05)
            body = json.dumps({
                "content": " ".join(f"tok{i}" for i in range(1, n_predict + 1)),
                "tokens_predicted": n_predict,
                "timings": timings,
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
"""


def _http_json(url: str, method: str = "GET", body: dict | None = None, token: str | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def _make_gateway(tmp_path: Path, url: str, *, profile="spark-gb10", target_id="tpc-spark-001", discord=None) -> NSparkLabManager:
    factory_token, lab_token = tmp_path / "factory.token", tmp_path / "lab.token"
    factory_token.write_text(FACTORY)
    lab_token.write_text(LAB)
    config = tmp_path / "sparks.json"
    config.write_text(
        json.dumps(
            dict(
                factory_home=str(tmp_path / "factory"),
                factory_token_file=str(factory_token),
                rsi_token_file=str(factory_token),
                **({"discord": discord} if discord is not None else {}),
                targets=[
                    dict(
                        target_id=target_id,
                        team_id="team-b",
                        profile=profile,
                        enabled=True,
                        mailbox_url=url,
                        factory_token_file=str(factory_token),
                        lab_token_file=str(lab_token),
                    )
                ],
            )
        )
    )
    return NSparkLabManager(config)


def _write_mock_llama_server(tmp_path: Path) -> Path:
    script = tmp_path / "mock_llama_server.py"
    script.write_text(MOCK_SSE_LLAMA_SERVER, encoding="utf-8")
    return script


def _run_adapter_subprocess(
    tmp_path: Path,
    request_id: str,
    package: dict,
    *,
    env_extra: dict[str, str] | None = None,
) -> tuple[dict, dict, Path]:
    req_dir = tmp_path / "work" / request_id
    req_dir.mkdir(parents=True, exist_ok=True)
    pkg_file = req_dir / "package.json"
    pkg_file.write_text(json.dumps(package), encoding="utf-8")
    out_dir = req_dir / "out"
    out_dir.mkdir(exist_ok=True)
    adapter = Path(__file__).resolve().parents[2] / "deploy" / "lab_agent" / "spark_command_adapter.py"
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        [sys.executable, str(adapter), str(pkg_file), str(out_dir)],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    assert proc.returncode == 0
    report_doc = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
    rec_doc = json.loads((out_dir / "files" / "measurement-record.json").read_text(encoding="utf-8"))
    return report_doc, rec_doc, out_dir


def test_streaming_honors_stream_true_and_separates_client_ttft_total_and_server_prompt_time(tmp_path, server):
    """Acceptance test #1: one-prompt 12-token stream: true run publishes distinct client TTFT, total duration, and server prompt time."""
    url, mailbox = server
    gateway = _make_gateway(tmp_path, url)
    mock_server = _write_mock_llama_server(tmp_path)
    fake_model = tmp_path / "qwen-test.gguf"
    fake_model.write_bytes(b"gguf-placeholder")

    # Part A: Submit via POST /v1/experiments with stream: true, one prompt, 12 tokens
    submitted = gateway.submit_experiment(
        dict(
            wait=False,
            idem_key="STREAM-12TOK-A",
            stream=True,
            n_predict=12,
            prompts=["Write twelve short tokens explaining KV cache."],
            llama_server=str(mock_server),
            model_path=str(fake_model),
            auto_request_diagnosis=False,
        )
    )
    gateway._publish_experiment(gateway.runs[submitted["run_id"]])
    submitted = gateway.run(submitted["run_id"])

    agent = LabAgent(Mailbox(mailbox), "tpc-spark-001", "command")
    agent.accept(submitted["request_id"])
    package = agent.mailbox.package(submitted["request_id"])
    assert package["contract"]["document"]["workload"]["requests"][0]["params"]["stream"] is True

    report_doc, rec_doc, out_dir = _run_adapter_subprocess(
        tmp_path,
        submitted["request_id"],
        package,
        env_extra={"FACTORY_LAB_PHYSICAL_DEVICE_ID": "gn100-730a"},
    )
    files_map = {p.name: str(p) for p in (out_dir / "files").iterdir() if p.is_file()}
    agent.report(submitted["request_id"], report_doc, files=files_map)
    gateway._collect_experiment(gateway.runs[submitted["run_id"]])
    collected = gateway.run(submitted["run_id"])
    assert collected["report_valid"] is True

    # Verify attachment has all 3 distinct timing measurements with their own timing sources
    assert not (out_dir / "files/diagnostics.json").exists()
    by_source_att = {m["timing_source"]: m for m in rec_doc["measurements"] if m["measurement_status"] == "measured"}
    assert "client_stream_first_token" in by_source_att
    assert "client_request_wall_clock" in by_source_att
    assert "server_timings.prompt_ms" in by_source_att

    client_ttft = by_source_att["client_stream_first_token"]
    total_dur = by_source_att["client_request_wall_clock"]
    server_prompt = by_source_att["server_timings.prompt_ms"]

    assert client_ttft["unified_metric"] == "ttft"
    assert client_ttft["boundary"] == "client_request_to_first_token"
    assert total_dur["unified_metric"] == "whole_request_latency"
    assert total_dur["boundary"] == "client_request_start_to_response_complete"
    assert server_prompt["unified_metric"] == "server_prompt_eval_time"
    assert server_prompt["boundary"] == "server_prompt_eval_ms"

    # Server prompt_ms is 17.966; empty chunk waited 30ms + first nonempty token waited 45ms (>= 60ms);
    # remaining 11 tokens + stop chunk push total duration strictly above client TTFT.
    assert abs(server_prompt["value"] - 17.966) < 0.001
    assert client_ttft["value"] >= 55.0
    assert total_dur["value"] > client_ttft["value"] + 40.0

    # Verify SQLite index exposes all 3 distinct timing rows for the same request_id
    indexed = gateway.index.query({"request_id": submitted["request_id"], "measurement_status": "measured"})
    by_source_sql = {r["timing_source"]: r for r in indexed["measurements"]}
    assert abs(by_source_sql["server_timings.prompt_ms"]["value"] - 17.966) < 0.001
    assert abs(by_source_sql["client_stream_first_token"]["value"] - client_ttft["value"]) < 0.001
    assert abs(by_source_sql["client_request_wall_clock"]["value"] - total_dur["value"]) < 0.001
    assert by_source_sql["client_stream_first_token"]["unified_metric"] == "ttft"
    assert by_source_sql["server_timings.prompt_ms"]["unified_metric"] == "server_prompt_eval_time"
    assert by_source_sql["client_request_wall_clock"]["unified_metric"] == "whole_request_latency"

    # Part B: Contract with legacy ttft_ms metric in lab_task + stream: true sealed in workload.requests[0].params BEFORE publication
    from jiuwenswarm.factory.contract_v2 import file_sha256
    from jiuwenswarm.factory.lab_manager import LabManager
    from jiuwenswarm.factory.store import Store

    legacy_contract_id = "legacy-stream-ttft-v1"
    legacy_contract_path = gateway.contracts_dir / f"{legacy_contract_id}.json"
    legacy_contract_doc = {
        "schema": "factory.contract/2",
        "contract_id": legacy_contract_id,
        "version": 1,
        "title": "Legacy ttft_ms streaming contract",
        "purpose": "Verify sealed workload.requests[0].params.stream=true separates all three timing sources.",
        "scope": {"covers": ["Legacy ttft_ms streaming fixture"], "excludes": []},
        "target": {"profile": "spark-gb10"},
        "subject": {"engine": {"name": "llama-server-spark-gb10", "revision": "target-local-build"}},
        "workload": {
            "tool": "lab_command_adapter",
            "argv": ["--live"],
            "requests": [
                {"id": "short-12", "params": {"n_predict": 12, "stream": True, "prompt": "One prompt twelve token test."}},
            ],
        },
        "arms": [{"id": "candidate", "role": "candidate", "summary": "Candidate engine"}],
        "measurement": {
            "primary": "ttft_ms",
            "metrics": {
                "ttft_ms": {"unit": "ms", "better": "lower", "how": "Legacy TTFT metric"},
            },
            "protocol": {"repeats": 1, "order": "sequential"},
        },
        "correctness": {
            "equivalence": "approximate",
            "checks": [{"id": "smoke", "does": "Smoke check", "applies_to": ["candidate"]}],
        },
        "execution": {"by": "lab_agent"},
        "extensions": {
            "factory.lab-loop": {
                "llama_server": str(mock_server),
                "model_path": str(fake_model),
            }
        },
    }
    legacy_contract_path.write_text(json.dumps(legacy_contract_doc, indent=2) + "\n", encoding="utf-8")
    legacy_contract_sha = file_sha256(legacy_contract_path)

    legacy_task_id = "task-legacy-stream-sealed"
    with Store(gateway.factory_home) as store:
        store.create_task(dict(
            task_id=legacy_task_id,
            objective="Sealed legacy streaming ttft_ms test",
            contract_id=str(legacy_contract_path),
            constraints={"contract_sha256": legacy_contract_sha},
        ))
        lm = LabManager(store, gateway._mailbox("tpc-spark-001", "factory"), route="mailbox")
        subjects = {"engine_candidate": {"kind": "stock", "identity": {"name": "llama-server-spark-gb10", "revision": "target-local-build"}}}
        draft = lm.draft_task(
            legacy_task_id,
            arm_subjects={"candidate": "engine_candidate"},
            subjects=subjects,
            contract_id=legacy_contract_id,
            lab_task_id="legacy-stream-lab",
            purpose="Verify sealed legacy streaming ttft_ms contract",
        )
        composed = lm.compose(legacy_task_id, draft["lab_task"], contract_id=legacy_contract_id)
        sent_legacy = lm.send(legacy_task_id, composed["package_id"], "STREAM-12TOK-LEGACY-SEALED")
    legacy_req_id = sent_legacy["request_id"]
    legacy_run_id = "labrun-legacy-stream-sealed"
    gateway.req_to_target[legacy_req_id] = "tpc-spark-001"
    gateway.runs[legacy_run_id] = dict(
        run_id=legacy_run_id,
        task_id=legacy_task_id,
        contract_id=legacy_contract_id,
        factory_run_id="frun-legacy-stream-sealed",
        target_id="tpc-spark-001",
        team_id="team-b",
        purpose="fast_screening",
        idem_key="STREAM-12TOK-LEGACY-SEALED",
        request_id=legacy_req_id,
        package_id=composed["package_id"],
        state="requested",
        _instructions={"auto_request_diagnosis": False},
    )

    agent.accept(legacy_req_id)
    pkg2 = agent.mailbox.package(legacy_req_id)
    # Sealed BEFORE publication — no post-publication mutation!
    assert pkg2["contract"]["document"]["workload"]["requests"][0]["params"]["stream"] is True
    rep2, rec2, out2 = _run_adapter_subprocess(
        tmp_path,
        legacy_req_id,
        pkg2,
        env_extra={"FACTORY_LAB_PHYSICAL_DEVICE_ID": "gn100-730a"},
    )
    # ttft_ms in report.json MUST be client TTFT (NOT 17.966 server prompt_ms)
    ttft_rows = [r for r in rep2["results"] if r["metric"] == "ttft_ms"]
    assert len(ttft_rows) == 1
    assert ttft_rows[0]["value"] >= 55.0

    # All 3 distinct timing sources must still appear in measurement-record.json and SQLite
    by_src2 = {m["timing_source"]: m for m in rec2["measurements"] if m["measurement_status"] == "measured"}
    assert "client_stream_first_token" in by_src2
    assert "client_request_wall_clock" in by_src2
    assert "server_timings.prompt_ms" in by_src2
    assert abs(by_src2["server_timings.prompt_ms"]["value"] - 17.966) < 0.001
    assert by_src2["client_stream_first_token"]["value"] >= 55.0
    assert by_src2["client_request_wall_clock"]["value"] > by_src2["client_stream_first_token"]["value"] + 40.0

    files2 = {p.name: str(p) for p in (out2 / "files").iterdir() if p.is_file()}
    agent.report(legacy_req_id, rep2, files=files2)
    gateway._collect_experiment(gateway.runs[legacy_run_id])
    col2 = gateway.run(legacy_run_id)
    assert col2["report_valid"] is True

    for phase in ("initial", "rebuilt"):
        if phase == "rebuilt":
            gateway.index.rebuild_from_store()
        sql2 = gateway.index.query({"request_id": legacy_req_id, "measurement_status": "measured"})
        sql2_by_src = {r["timing_source"]: r for r in sql2["measurements"]}
        assert set(sql2_by_src.keys()) >= {
            "client_stream_first_token",
            "client_request_wall_clock",
            "server_timings.prompt_ms",
        }, f"Missing timing sources on {phase}: {sql2_by_src.keys()}"
        assert abs(sql2_by_src["server_timings.prompt_ms"]["value"] - 17.966) < 0.001
        assert sql2_by_src["client_stream_first_token"]["value"] >= 55.0
        assert sql2_by_src["client_request_wall_clock"]["value"] > sql2_by_src["client_stream_first_token"]["value"] + 40.0


def test_consistent_physical_device_id_across_attachment_and_sqlite_index(tmp_path, server):
    """Acceptance test #2: querying SQLite/HTTP by the physical-device ID from the attachment returns that same report."""
    url, mailbox = server
    gateway = _make_gateway(tmp_path, url)
    mock_server = _write_mock_llama_server(tmp_path)
    fake_model = tmp_path / "qwen-device.gguf"
    fake_model.write_bytes(b"gguf-placeholder")

    submitted = gateway.submit_experiment(
        dict(
            wait=False,
            idem_key="PHYS-DEV-1",
            stream=True,
            n_predict=8,
            prompts=["Device ID consistency check."],
            llama_server=str(mock_server),
            model_path=str(fake_model),
            auto_request_diagnosis=False,
        )
    )
    gateway._publish_experiment(gateway.runs[submitted["run_id"]])
    submitted = gateway.run(submitted["run_id"])

    agent = LabAgent(Mailbox(mailbox), "tpc-spark-001", "command")
    agent.accept(submitted["request_id"])
    package = agent.mailbox.package(submitted["request_id"])

    report_doc, rec_doc, out_dir = _run_adapter_subprocess(
        tmp_path,
        submitted["request_id"],
        package,
        env_extra={"FACTORY_LAB_PHYSICAL_DEVICE_ID": "gn100-730a"},
    )
    att_device_id = rec_doc["run_context"]["hardware"]
    assert att_device_id == "gn100-730a/spark-gb10"
    assert rec_doc["run_context"]["physical_device_id"] == att_device_id

    files_map = {p.name: str(p) for p in (out_dir / "files").iterdir() if p.is_file()}
    agent.report(submitted["request_id"], report_doc, files=files_map)
    gateway._collect_experiment(gateway.runs[submitted["run_id"]])
    collected = gateway.run(submitted["run_id"])
    assert collected["report_valid"] is True

    # Acceptance test: querying by physical-device ID from the attachment returns that same report
    by_hw = gateway.index.query({"hardware": att_device_id})
    assert by_hw["count"] >= 3
    for row in by_hw["measurements"]:
        assert row["request_id"] == submitted["request_id"]
        assert row["report_sha256"] == collected["report_sha256"]
        assert row["hardware"] == "gn100-730a/spark-gb10"
        assert row["physical_device_id"] == "gn100-730a/spark-gb10"
        assert row["target_id"] == "tpc-spark-001"

    # Querying by routing name as hardware MUST NOT match
    assert gateway.index.query({"hardware": "tpc-spark-001/spark-gb10"})["count"] == 0

    # Rebuild from immutable store preserves physical-device ID and target_id separation
    gateway.index.rebuild_from_store()
    rebuilt_q = gateway.index.query({"physical_device_id": att_device_id})
    assert rebuilt_q["count"] == by_hw["count"]
    assert all(r["target_id"] == "tpc-spark-001" for r in rebuilt_q["measurements"])

    # HTTP GET /v1/measurements?hardware=<att_device_id> & ?physical_device_id=<att_device_id>
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(gateway))
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{httpd.server_port}"
        st1, body1 = _http_json(f"{base}/v1/measurements?hardware={att_device_id}")
        assert st1 == 200
        assert body1["count"] == by_hw["count"]
        assert body1["measurements"][0]["request_id"] == submitted["request_id"]
        st2, body2 = _http_json(f"{base}/v1/measurements?physical_device_id={att_device_id}&target_id=tpc-spark-001")
        assert st2 == 200
        assert body2["count"] == by_hw["count"]
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_streaming_latency_submission_bounds(tmp_path, server):
    url, mailbox = server
    gateway = _make_gateway(tmp_path, url)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(gateway))
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        endpoint = f"http://127.0.0.1:{httpd.server_port}/v1/experiments"
        for params in (
            {"n_predict": 0}, {"n_predict": 33}, {"n_predict": True}, {"n_predict": 2.5}, {"n_predict": "8"},
            {"prompt": 42}, {"prompt": "  "}, {"prompt": "x" * 513}, {"stream": False}, {"cache_prompt": True}, [],
        ):
            submission = dict(wait=False, diagnostic_tests=["streaming_latency"],
                              diagnostic_params={"streaming_latency": params})
            status, error = _http_json(endpoint, "POST", submission, token=FACTORY)
            assert status == 400, (params, error)
        for params in ({"repeats": 1}, {"repeats": 21}, {"repeats": True}, {"n_predict": 513}, {"seed": 0}):
            submission = dict(wait=False, diagnostic_tests=[dict(id="repeat_variance", params=params)])
            status, error = _http_json(endpoint, "POST", submission, token=FACTORY)
            assert status == 400, (params, error)
        assert gateway.list_runs() == []

        for limit, prompt in ((1, "a"), (32, "x" * 512)):
            submission = dict(
                wait=False, idem_key=f"DIAG-LIMIT-{limit}",
                diagnostic_tests=[{"id": "streaming_latency", "params": {"prompt": prompt}}],
                diagnostic_params={"streaming_latency": {"n_predict": limit}},
            )
            status, queued = _http_json(endpoint, "POST", submission, token=FACTORY)
            assert status == 200, queued
            gateway._publish_experiment(gateway.runs[queued["run_id"]])
            package = Mailbox(mailbox).package(gateway.run(queued["run_id"])["request_id"])
            loop = package["contract"]["document"]["extensions"]["factory.lab-loop"]
            assert loop["diagnostic_tests"] == [
                {"id": "streaming_latency", "params": {"prompt": prompt, "n_predict": limit}},
            ]
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_optional_diagnostics_discovery_and_standalone_execution(tmp_path, server):
    """RSI discovers active experiments + optional diagnostics via GET /v1/experiments and submits a standalone diagnostic run via POST /v1/experiments."""
    url, mailbox = server
    gateway = _make_gateway(tmp_path, url)
    mock_server = _write_mock_llama_server(tmp_path)
    fake_model = tmp_path / "qwen-diag.gguf"
    fake_model.write_bytes(b"gguf-placeholder")

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(gateway))
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{httpd.server_port}"

        # 1. GET /v1/experiments returns active experiments (empty) + optional diagnostic catalog (all off by default)
        st, listing = _http_json(f"{base}/v1/experiments")
        assert st == 200
        assert listing["schema"] == "lab-loop.experiments/1"
        assert listing["active_experiments"] == []
        assert listing["active_count"] == 0
        catalog = {d["id"]: d for d in listing["optional_diagnostics"]}
        expected = {"streaming_latency", "repeat_variance", "long_context_probe", "prefill_sweep", "nsys_profile"}
        assert expected <= catalog.keys()
        assert all(d["default_enabled"] is False for d in listing["optional_diagnostics"])

        st_d, diag_cat = _http_json(f"{base}/v1/diagnostics")
        assert st_d == 200
        assert diag_cat["optional_diagnostics"] == listing["optional_diagnostics"]
        assert "prefill_sweep_max_server_prompt_eval_ms" in catalog["prefill_sweep"]["metrics"]
        assert catalog["streaming_latency"]["default_params"]["n_predict"] == 12
        assert catalog["streaming_latency"]["limits"] == {"n_predict": [1, 32], "prompt_max_chars": 512}
        assert catalog["repeat_variance"]["default_params"]["repeats"] == 5
        assert catalog["repeat_variance"]["limits"]["repeats"] == [2, 20]
        assert "server_prompt_eval_cv_pct" in catalog["repeat_variance"]["metrics"]

        # 2. Unknown optional diagnostic test is rejected with HTTP 400
        st_bad, err_bad = _http_json(
            f"{base}/v1/experiments",
            method="POST",
            body={"wait": False, "idem_key": "DIAG-BAD", "diagnostic_tests": ["unknown_probe"]},
            token=FACTORY,
        )
        assert st_bad == 400
        assert "unknown_probe" in err_bad["error"]

        # 3. Submit a standalone diagnostic run via POST /v1/experiments
        st_post, submitted = _http_json(
            f"{base}/v1/experiments",
            method="POST",
            body={
                "wait": False,
                "idem_key": "DIAG-STANDALONE-1",
                "stream": True,
                "n_predict": 6,
                "prompts": ["Diagnostic baseline prompt."],
                "llama_server": str(mock_server),
                "model_path": str(fake_model),
                "auto_request_diagnosis": False,
                "diagnostic_tests": [
                    "streaming_latency",
                    "repeat_variance",
                    {"id": "prefill_sweep", "params": {"prompt_word_lengths": [32, 64], "n_predict": 4}},
                    "long_context_probe",
                ],
                "diagnostic_params": {
                    "repeat_variance": {"prompt": "variance fixture", "repeats": 3, "n_predict": 4},
                    "long_context_probe": {"target_prompt_words": 80, "n_predict": 4},
                },
            },
            token=FACTORY,
        )
        assert st_post == 200
        assert submitted["purpose"] == "diagnostic_profiling"
        assert submitted["diagnostic_tests"] == [
            "streaming_latency", "repeat_variance", "prefill_sweep", "long_context_probe",
        ]

        # 4. While active, GET /v1/experiments shows the experiment in active_experiments
        st_active, active_view = _http_json(f"{base}/v1/experiments")
        assert st_active == 200
        assert active_view["active_count"] == 1
        assert active_view["active_experiments"][0]["run_id"] == submitted["run_id"]

        # 5. Execute on Spark adapter and collect report
        gateway._publish_experiment(gateway.runs[submitted["run_id"]])
        submitted = gateway.run(submitted["run_id"])
        agent = LabAgent(Mailbox(mailbox), "tpc-spark-001", "command")
        agent.accept(submitted["request_id"])
        package = agent.mailbox.package(submitted["request_id"])

        report_doc, rec_doc, out_dir = _run_adapter_subprocess(
            tmp_path,
            submitted["request_id"],
            package,
            env_extra={"FACTORY_LAB_PHYSICAL_DEVICE_ID": "gn100-730a"},
        )
        diag_file = out_dir / "files" / "diagnostics.json"
        assert diag_file.is_file()
        diag_doc = json.loads(diag_file.read_text(encoding="utf-8"))
        assert diag_doc["schema"] == "factory.lab-diagnostics/1"
        assert diag_doc["requested"] == submitted["diagnostic_tests"]
        latency = diag_doc["diagnostics"]["streaming_latency"]
        assert latency["status"] == "completed"
        assert latency["first_nonempty_chunk_index"] == 1
        assert latency["tokens_predicted"] == 12
        timings = latency["metrics"]
        assert set(timings) == set(catalog["streaming_latency"]["metrics"])
        assert {name: metric["timing_source"] for name, metric in timings.items()} == {
            "client_ttft_ms": "client_stream_first_token",
            "total_request_duration_ms": "client_request_wall_clock",
            "server_prompt_eval_ms": "server_timings.prompt_ms",
        }
        assert timings["server_prompt_eval_ms"]["value"] == 17.966
        assert timings["client_ttft_ms"]["value"] < timings["total_request_duration_ms"]["value"]
        variance = diag_doc["diagnostics"]["repeat_variance"]
        assert variance["status"] == "completed"
        assert variance["params"]["warmup_repeats"] == 1
        assert [r["server_prompt_eval_ms"] for r in variance["runs"]] == [10.0, 20.0, 30.0]
        assert variance["stats"]["server_prompt_eval_ms"]["median"] == 20.0
        assert variance["stats"]["server_prompt_eval_ms"]["range"] == 20.0
        assert diag_doc["diagnostics"]["prefill_sweep"]["status"] == "completed"
        assert len(diag_doc["diagnostics"]["prefill_sweep"]["points"]) == 2
        assert diag_doc["diagnostics"]["long_context_probe"]["status"] == "completed"

        files_map = {p.name: str(p) for p in (out_dir / "files").iterdir() if p.is_file()}
        agent.report(submitted["request_id"], report_doc, files=files_map)
        gateway._collect_experiment(gateway.runs[submitted["run_id"]])
        collected = gateway.run(submitted["run_id"])
        assert collected["report_valid"] is True

        # 6. Diagnostic metrics are indexed in SQLite and queryable via HTTP
        st_rv, rv_meas = _http_json(f"{base}/v1/measurements?workload=diagnostic:repeat_variance&measurement_status=measured")
        assert st_rv == 200
        rv_metrics = {m["original_metric"] for m in rv_meas["measurements"]}
        assert {"decode_rate_cv_pct", "client_ttft_cv_pct", "total_request_duration_cv_pct"}.issubset(rv_metrics)
        server_cv, = [row for row in rv_meas["measurements"] if row["original_metric"] == "server_prompt_eval_cv_pct"]
        assert server_cv["samples"] == [10.0, 20.0, 30.0]
        assert server_cv["sample_count"] == 3 and server_cv["value"] == 50.0

        st_ps, ps_meas = _http_json(f"{base}/v1/measurements?workload=diagnostic:prefill_sweep&measurement_status=measured")
        assert st_ps == 200
        ps_metrics = {m["original_metric"] for m in ps_meas["measurements"]}
        assert {"prefill_sweep_min_tps", "prefill_sweep_max_tps", "prefill_sweep_max_ttft_ms"}.issubset(ps_metrics)

        st_lc, lc_meas = _http_json(f"{base}/v1/measurements?workload=diagnostic:long_context_probe&measurement_status=measured")
        assert st_lc == 200
        lc_metrics = {m["original_metric"] for m in lc_meas["measurements"]}
        assert {"long_context_prefill_tokens_per_second", "long_context_client_ttft_ms"}.issubset(lc_metrics)

        # The probes share timing names with the baseline but must never replace its values.
        baseline = {
            row["unified_metric"]: row["value"] for row in rec_doc["measurements"]
            if row["measurement_status"] == "measured" and not row["workload"].startswith("diagnostic:")
        }
        assert baseline["server_prompt_eval_time"] == 8.0
        for rebuild in (False, True):
            if rebuild:
                gateway.index.rebuild_from_store()
            status, indexed = _http_json(f"{base}/v1/measurements?workload=diagnostic:streaming_latency")
            assert status == 200 and indexed["count"] == 3
            assert {row["original_metric"] for row in indexed["measurements"]} == set(timings)
            assert {row["report_sha256"] for row in indexed["measurements"]} == {collected["report_sha256"]}
            for row in indexed["measurements"]:
                metric = timings[row["original_metric"]]
                assert row["value"] == metric["value"] and row["timing_source"] == metric["timing_source"]
            status, comparison = _http_json(f"{base}/v1/comparisons")
            assert status == 200
            compared, = comparison["reports_found"]
            assert compared["request_id"] == submitted["request_id"]
            assert compared["metrics"] == baseline

        # 7. After completion, active_count drops to 0 and ?include_completed=true lists the finished run
        st_done, done_view = _http_json(f"{base}/v1/experiments?include_completed=true")
        assert st_done == 200
        assert done_view["active_count"] == 0
        assert any(r["run_id"] == submitted["run_id"] for r in done_view["completed_experiments"])
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_p0_1_mixed_workload_preserves_per_request_settings_and_samples(tmp_path):
    """P0-1: mixed streaming + non-streaming requests keep distinct n_predict, stream, and timing samples per request ID."""
    mock_server = _write_mock_llama_server(tmp_path)
    fake_model = tmp_path / "qwen-mixed.gguf"
    fake_model.write_bytes(b"gguf-placeholder")

    package = {
        "package_id": "labpkg-mixed-01",
        "contract": {
            "id": "mixed-workload-v1",
            "sha256": "a" * 64,
            "document": {
                "schema": "factory.contract/2",
                "contract_id": "mixed-workload-v1",
                "target": {"profile": "spark-gb10"},
                "workload": {
                    "tool": "lab_command_adapter",
                    "requests": [
                        {"id": "req_stream", "params": {"stream": True, "n_predict": 10, "prompt": "Stream ten tokens."}},
                        {"id": "req_batch", "params": {"stream": False, "n_predict": 4, "prompt": "Batch four tokens."}},
                    ],
                },
                "arms": [{"id": "candidate", "role": "candidate"}],
                "measurement": {
                    "primary": "decode_tokens_per_second",
                    "metrics": {
                        "decode_tokens_per_second": {"unit": "tokens/s"},
                        "ttft_ms": {"unit": "ms"},
                    },
                },
                "extensions": {
                    "factory.lab-loop": {
                        "llama_server": str(mock_server),
                        "model_path": str(fake_model),
                    }
                },
            },
        },
        "lab_task": {
            "lab_task_id": "mixed-lab-task",
            "tests": [
                {"id": "t_stream", "arms": ["candidate"], "requests": ["req_stream"], "measure": ["decode_tokens_per_second", "ttft_ms"]},
                {"id": "t_batch", "arms": ["candidate"], "requests": ["req_batch"], "measure": ["decode_tokens_per_second", "ttft_ms"]},
            ],
        },
    }

    rep, rec, out_dir = _run_adapter_subprocess(
        tmp_path,
        "labreq-mixed0000000000000001",
        package,
        env_extra={"FACTORY_LAB_PHYSICAL_DEVICE_ID": "gn100-730a"},
    )
    summary = json.loads((out_dir / "files" / "summary.json").read_text(encoding="utf-8"))
    comps = {c["request_id"]: c for c in summary["live"]["completions"]}
    assert comps["req_stream"]["stream_requested"] is True
    assert comps["req_stream"]["n_predict"] == 10
    assert comps["req_stream"]["tokens_predicted"] == 10
    assert comps["req_batch"]["stream_requested"] is False
    assert comps["req_batch"]["n_predict"] == 4
    assert comps["req_batch"]["tokens_predicted"] == 4

    # ttft_ms rows must NOT pool samples across request IDs.
    ttft_by_req = {r["request"]: r for r in rep["results"] if r["metric"] == "ttft_ms"}
    assert len(ttft_by_req["req_stream"]["samples"]) == 1
    assert len(ttft_by_req["req_batch"]["samples"]) == 1
    assert ttft_by_req["req_stream"]["value"] >= 55.0
    assert abs(ttft_by_req["req_batch"]["value"] - 17.966) < 0.001

    # Measurement record keeps per-request timing sources distinct and does not emit client_ttft_ms for req_batch.
    meas_stream = [m for m in rec["measurements"] if m["test_id"] == "t_stream" and m["measurement_status"] == "measured"]
    meas_batch = [m for m in rec["measurements"] if m["test_id"] == "t_batch" and m["measurement_status"] == "measured"]
    assert {m["timing_source"] for m in meas_stream} >= {"client_stream_first_token", "client_request_wall_clock", "server_timings.prompt_ms"}
    assert "client_stream_first_token" not in {m["timing_source"] for m in meas_batch}
    assert "server_timings.prompt_ms" in {m["timing_source"] for m in meas_batch}


def test_p0_2_companion_sqlite_rows_preserve_distinct_test_ids_across_rebuild(tmp_path, server):
    """P0-2: two measure tests on the same arm & workload both survive initial SQLite indexing and rebuild."""
    url, mailbox = server
    gateway = _make_gateway(tmp_path, url)
    submitted = gateway.submit_experiment(dict(wait=False, idem_key="P02-TWOTESTS", auto_request_diagnosis=False))
    gateway._publish_experiment(gateway.runs[submitted["run_id"]])
    submitted = gateway.run(submitted["run_id"])

    agent = LabAgent(Mailbox(mailbox), "tpc-spark-001", "command")
    agent.accept(submitted["request_id"])

    rec_path = tmp_path / "measurement-record.json"
    rec_path.write_text(json.dumps({
        "schema": "factory.lab-measurement-record/1",
        "run_context": {
            "model": "qwen-test",
            "hardware": "gn100-730a/spark-gb10",
            "physical_device_id": "gn100-730a/spark-gb10",
            "target_profile": "spark-gb10",
            "outcome": "completed",
        },
        "measurements": [
            {
                "test_id": "measure_a",
                "arm": "candidate",
                "workload": "lab_command_adapter:short-32",
                "original_metric": "client_ttft_ms",
                "unified_metric": "ttft",
                "value": 61.5,
                "unit": "ms",
                "timing_source": "client_stream_first_token",
                "boundary": "client_request_to_first_token",
                "aggregation": "single",
                "sample_count": 1,
                "samples": [61.5],
                "measurement_status": "measured",
                "report_pointer": "/files/summary.json#/live/client_ttft_ms",
            },
            {
                "test_id": "measure_b",
                "arm": "candidate",
                "workload": "lab_command_adapter:short-32",
                "original_metric": "client_ttft_ms",
                "unified_metric": "ttft",
                "value": 82.0,
                "unit": "ms",
                "timing_source": "client_stream_first_token",
                "boundary": "client_request_to_first_token",
                "aggregation": "single",
                "sample_count": 1,
                "samples": [82.0],
                "measurement_status": "measured",
                "report_pointer": "/files/summary.json#/live/client_ttft_ms",
            },
        ],
    }), encoding="utf-8")

    agent.report(
        submitted["request_id"],
        dict(
            outcome="completed",
            summary="Two companion tests on same arm and workload",
            checks=[dict(test_id="smoke", check="smoke", arm="candidate", verdict="pass")],
            results=[
                dict(test_id="measure", arm="candidate", metric="decode_tokens_per_second", unit="tokens/s", request="short-32", value=100.0, samples=[100.0]),
                dict(test_id="measure", arm="candidate", metric="prefill_tokens_per_second", unit="tokens/s", request="short-32", value=200.0, samples=[200.0]),
                dict(test_id="measure", arm="candidate", metric="ttft_ms", unit="ms", request="short-32", value=61.5, samples=[61.5]),
                dict(test_id="measure", arm="candidate", metric="peak_memory", unit="bytes", request="short-32", value=1024, samples=[1024]),
            ],
            sections=dict(setup="physical_device_id=gn100-730a/spark-gb10", results="ok", deviations="None"),
        ),
        files={"measurement-record.json": str(rec_path)},
    )
    gateway._collect_experiment(gateway.runs[submitted["run_id"]])
    for phase in ("initial", "rebuilt"):
        if phase == "rebuilt":
            gateway.index.rebuild_from_store()
        rows = gateway.index.query({"request_id": submitted["request_id"], "metric": "ttft"})["measurements"]
        by_tid = {r["test_id"]: r["value"] for r in rows}
        assert by_tid == {"measure_a": 61.5, "measure_b": 82.0}, f"Overwrite detected on {phase}: {by_tid}"


def test_p1_1_and_p1_2_sse_framing_termination_bounds_and_deadline():
    """P1-1 & P1-2: multiline SSE data, [DONE] termination, premature EOF, malformed JSON, size caps, and total deadline."""
    from http.server import BaseHTTPRequestHandler
    import time
    import pytest
    from deploy.lab_agent import spark_command_adapter as sca

    mode = {"case": "multiline_done"}

    class CustomHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *a):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            c = mode["case"]
            if c == "multiline_done":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                # Multiline data: event forming one JSON object, followed by [DONE] and trailing garbage that must be ignored.
                self.wfile.write(b'data: {"content": "hello ",\n')
                self.wfile.write(b'data: "stop": false}\n\n')
                self.wfile.write(b'data: {"content": "world", "timings": {"prompt_ms": 11.5, "predicted_per_second": 50.0}, "tokens_predicted": 2}\n\n')
                self.wfile.write(b'data: [DONE]\n\n')
                self.wfile.write(b'data: {MALFORMED_AFTER_DONE\n\n')
                self.wfile.flush()
                self.close_connection = True
            elif c == "premature_eof":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(b'data: {"content": "partial", "stop": false}\n\n')
                self.wfile.flush()
                self.close_connection = True
            elif c == "malformed_json":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(b'data: {not-valid-json\n\n')
                self.wfile.flush()
                self.close_connection = True
            elif c == "trickle_deadline":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                for _ in range(12):
                    try:
                        self.wfile.write(b': keepalive\n')
                        self.wfile.flush()
                        time.sleep(0.08)
                    except OSError:
                        break
                self.close_connection = True
            elif c == "oversize_json":
                body = json.dumps({"content": "x" * 2048}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif c == "huge_error":
                body = b"E" * 20000
                self.send_response(500)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), CustomHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        port = srv.server_port

        # 1. Multiline SSE + [DONE] stops cleanly before post-[DONE] garbage and retains timings.
        mode["case"] = "multiline_done"
        res = sca._run_completion_request(port, "hi", 4, stream=True, timeout=5.0)
        assert res["content"] == "hello world"
        assert res["stream_terminated"] is True
        assert abs(res["server_prompt_eval_ms"] - 11.5) < 0.001

        # 2. Premature EOF raises instead of returning partial output as success.
        mode["case"] = "premature_eof"
        with pytest.raises(RuntimeError, match="premature EOF"):
            sca._run_completion_request(port, "hi", 4, stream=True, timeout=5.0)

        # 3. Malformed JSON SSE event raises.
        mode["case"] = "malformed_json"
        with pytest.raises(RuntimeError, match="Malformed JSON"):
            sca._run_completion_request(port, "hi", 4, stream=True, timeout=5.0)

        # 4. Trickling SSE stream cannot outlive total monotonic deadline.
        mode["case"] = "trickle_deadline"
        t0 = time.monotonic()
        with pytest.raises((TimeoutError, OSError)):
            sca._run_completion_request(port, "hi", 4, stream=True, timeout=0.25)
        assert time.monotonic() - t0 < 1.5

        # 5. Oversize non-streaming JSON body is rejected by max_json_bytes.
        mode["case"] = "oversize_json"
        with pytest.raises(RuntimeError, match="maximum size"):
            sca._run_completion_request(port, "hi", 4, stream=False, timeout=5.0, max_json_bytes=512)

        # 6. Oversize HTTP error body is bounded cleanly.
        mode["case"] = "huge_error"
        with pytest.raises(RuntimeError, match="HTTP 500"):
            sca._run_completion_request(port, "hi", 4, stream=False, timeout=5.0)
    finally:
        srv.shutdown()
        srv.server_close()


def test_p1_3_p1_4_p1_5_p2_2_diagnostics_isolation_sweep_memory_and_variance(monkeypatch):
    """P1-3 (sweep client TTFT vs server prompt), P1-4 (probe isolation), P1-5 (baseline peak memory before probes), P2-2 (variance >=2)."""
    from deploy.lab_agent import spark_command_adapter as sca

    # P2-2: single sample and zero-mean return None for stdev / cv_pct
    s1 = sca._summarize_samples([42.0])
    assert s1["stdev"] is None and s1["cv_pct"] is None
    s_zero = sca._summarize_samples([0.0, 0.0])
    assert s_zero["stdev"] == 0.0 and s_zero["cv_pct"] is None
    s2 = sca._summarize_samples([10.0, 20.0])
    assert s2["stdev"] is not None and s2["cv_pct"] is not None

    # P1-3 + P1-4 + P1-5: mock server calls in benchmark_server
    events = []
    mem_state = {"bytes": 100_000_000}

    monkeypatch.setattr(sca, "http_json", lambda url, timeout=2.0: (200, {"status": "ok"}))

    def fake_completion(port, prompt, n_predict, *, stream=False, timeout=120.0):
        events.append(("req", prompt[:20], n_predict, stream))
        if "Summarize" in prompt and len(prompt.split()) > 100:
            # Simulate long_context_probe raising and spiking memory AFTER baseline
            mem_state["bytes"] = 999_000_000
            raise RuntimeError("simulated long-context OOM")
        if "Summarize" in prompt:
            # Simulate prefill_sweep point producing NO nonempty streamed token (client_ttft_ms=None)
            mem_state["bytes"] = 500_000_000
            return {
                "stream_requested": stream,
                "stream_sse_received": stream,
                "stream_chunks": 1,
                "first_nonempty_chunk_index": None,
                "content": "",
                "tokens_predicted": 0,
                "timings": {"prompt_ms": 44.0, "prompt_per_second": 250.0},
                "decode_tps": None,
                "prefill_tps": 250.0,
                "client_ttft_ms": None,
                "total_request_duration_ms": 60.0,
                "server_prompt_eval_ms": 44.0,
            }
        # Baseline request
        return {
            "stream_requested": stream,
            "stream_sse_received": stream,
            "stream_chunks": 4,
            "first_nonempty_chunk_index": 0,
            "content": "ok baseline",
            "tokens_predicted": n_predict,
            "timings": {"prompt_ms": 15.0, "prompt_per_second": 300.0, "predicted_per_second": 80.0},
            "decode_tps": 80.0,
            "prefill_tps": 300.0,
            "client_ttft_ms": 55.0 if stream else None,
            "total_request_duration_ms": 120.0,
            "server_prompt_eval_ms": 15.0,
        }

    monkeypatch.setattr(sca, "_run_completion_request", fake_completion)

    def snap_mem():
        events.append(("snap_mem", mem_state["bytes"]))
        return mem_state["bytes"], "container_cgroup_memory_peak"

    live = sca.benchmark_server(
        port=12345,
        prompts=["baseline prompt"],
        n_predict=8,
        check_alive=lambda: None,
        stream=True,
        diagnostic_tests=[
            {"id": "long_context_probe", "params": {"target_prompt_words": 200, "n_predict": 4}},
            {"id": "prefill_sweep", "params": {"prompt_word_lengths": [32, 64], "n_predict": 4}},
        ],
        context=2048,
        snapshot_baseline_memory=snap_mem,
    )

    # P1-5: baseline memory was captured BEFORE probes spiked memory to 999MB.
    assert live["peak_memory"] == [100_000_000]
    assert events[0][0] == "req" and events[1] == ("snap_mem", 100_000_000)

    # P1-4: baseline results preserved AND prefill_sweep still completed despite long_context_probe failure!
    assert live["decode_tokens_per_second"] == [80.0]
    assert live["diagnostics"]["long_context_probe"]["status"] == "failed"
    assert "OOM" in live["diagnostics"]["long_context_probe"]["reason"]
    assert live["diagnostics"]["prefill_sweep"]["status"] == "completed"

    # P1-3: streaming prefill_sweep with no nonempty tokens must NOT publish server prompt_ms as client_stream_first_token!
    ps_metrics = live["diagnostics"]["prefill_sweep"]["metrics"]
    assert "prefill_sweep_max_ttft_ms" not in ps_metrics
    assert "prefill_sweep_max_server_prompt_eval_ms" in ps_metrics
    assert ps_metrics["prefill_sweep_max_server_prompt_eval_ms"]["timing_source"] == "server_timings.prompt_ms"
    assert abs(ps_metrics["prefill_sweep_max_server_prompt_eval_ms"]["value"] - 44.0) < 0.001


def test_p1_6_and_p2_1_nsys_requires_clean_capture_and_honors_budget(tmp_path, monkeypatch):
    """P1-6 & P2-1: nsys_profile fails when killed or lacking a nonempty capture file, succeeds with .nsys-rep, and honors n_predict."""
    from deploy.lab_agent import spark_command_adapter as sca

    fake_bin = tmp_path / "llama-server"
    fake_model = tmp_path / "m.gguf"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_model.write_bytes(b"gguf")
    monkeypatch.setattr(sca.shutil, "which", lambda name: "/usr/bin/nsys" if name == "nsys" else None)
    monkeypatch.setattr(sca, "http_json", lambda url, timeout=2.0: (200, {"status": "ok"}))

    seen_n_predict = []

    def fake_req(port, prompt, n_predict, *, stream=False, timeout=120.0):
        seen_n_predict.append(n_predict)
        return {"total_request_duration_ms": 99.0, "client_ttft_ms": 40.0, "server_prompt_eval_ms": 12.0}

    monkeypatch.setattr(sca, "_run_completion_request", fake_req)

    # Case A: nsys exits without writing any .nsys-rep capture (only log exists) -> MUST fail!
    class FakeProc:
        def __init__(self, *, timeout_on_wait=False, write_rep=False, rep_path=None):
            self.returncode = None
            self._timeout = timeout_on_wait
            self._write_rep = write_rep
            self._rep_path = rep_path

        def poll(self):
            return self.returncode

        def terminate(self):
            if not self._timeout:
                if self._write_rep and self._rep_path is not None:
                    self._rep_path.write_bytes(b"NSYS-CAPTURE-DATA")
                self.returncode = 0

        def wait(self, timeout=None):
            if self._timeout and self.returncode is None:
                raise subprocess.TimeoutExpired("nsys", timeout or 1)
            return self.returncode

        def kill(self):
            self.returncode = -9

    files_a = tmp_path / "nsys-a"
    files_a.mkdir()
    monkeypatch.setattr(sca.subprocess, "Popen", lambda *a, **kw: FakeProc(write_rep=False))
    res_no_cap = sca._run_nsys_profile_diagnostic(
        llama_bin=fake_bin, model_path=fake_model, prompt="hi", n_predict=48,
        ngl=99, context=2048, extra=(), env=None, files_dir=files_a, stream=True,
    )
    assert res_no_cap["status"] == "failed"
    assert seen_n_predict[-1] == 48  # P2-1: explicit budget honored (not clamped to 32 or baseline)

    # Case B: nsys hangs on terminate and must be killed -> MUST fail even if partial file exists!
    files_b = tmp_path / "nsys-b"
    files_b.mkdir()
    monkeypatch.setattr(sca.subprocess, "Popen", lambda *a, **kw: FakeProc(timeout_on_wait=True))
    res_killed = sca._run_nsys_profile_diagnostic(
        llama_bin=fake_bin, model_path=fake_model, prompt="hi", n_predict=16,
        ngl=99, context=2048, extra=(), env=None, files_dir=files_b, stream=True,
    )
    assert res_killed["status"] == "failed"
    assert "killed" in res_killed["reason"].lower()

    # Case C: nsys finalizes cleanly and produces nonempty .nsys-rep -> completed, log excluded from report_files!
    files_c = tmp_path / "nsys-c"
    files_c.mkdir()
    def capture_proc(cmd, **kwargs):
        return FakeProc(write_rep=True, rep_path=Path(cmd[cmd.index("-o") + 1]).with_suffix(".nsys-rep"))
    monkeypatch.setattr(sca.subprocess, "Popen", capture_proc)
    res_ok = sca._run_nsys_profile_diagnostic(
        llama_bin=fake_bin, model_path=fake_model, prompt="hi", n_predict=24,
        ngl=99, context=2048, extra=(), env=None, files_dir=files_c, stream=True,
    )
    assert res_ok["status"] == "completed"
    assert len(res_ok["report_files"]) == 1
    assert res_ok["report_files"][0].startswith("nsys-profile-")
    assert res_ok["report_files"][0].endswith(".nsys-rep")
    assert res_ok["params"]["n_predict"] == 24


def test_p1_7_p1_8_and_pr83_device_id_experiments_auth_and_run_aware_request_id(tmp_path, server, monkeypatch):
    """P1-7 (device ID precedence & None fallback), P1-8 (/v1/experiments queue auth & stale refresh), Cross-PR #83 (authoritative send() request_id)."""
    from deploy.lab_agent import lab_loop_manager as llm

    # P1-7: explicit physical_device_id in sections.setup beats telemetry.host; missing device/host returns None (never routing target_id).
    dev_explicit = llm._resolve_physical_device_id(
        run_ctx={},
        telemetry={"host": "generic-host"},
        body={"sections": {"setup": "host=generic-host, physical_device_id=gn100-730a/spark-gb10, mode=docker_oci"}},
        target_id="tpc-spark-001",
        target_profile="spark-gb10",
    )
    assert dev_explicit == "gn100-730a/spark-gb10"

    dev_unknown = llm._resolve_physical_device_id(
        run_ctx={},
        telemetry={},
        body={"sections": {"setup": "Fixture"}},
        target_id="tpc-spark-001",
        target_profile="spark-gb10",
    )
    assert dev_unknown is None

    # P1-8: GET /v1/experiments hides active_deliveries without Factory token, and refreshes/preserves stale with Factory token.
    url, mailbox = server
    gateway = _make_gateway(tmp_path, url)
    gateway.delivery_views["tpc-spark-001"] = {
        "pending": [{"request_id": "labreq-cached000000000001", "state": "requested", "receipt_sequence": 1}],
        "through_sequence": 1,
    }
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(gateway))
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{httpd.server_port}"
        st_unauth, unauth = _http_json(f"{base}/v1/experiments")
        assert st_unauth == 200
        assert unauth["active_deliveries_authorized"] is False
        assert "active_deliveries" not in unauth

        # With Factory bearer token, /v1/experiments refreshes via list_delivery_queue() (preserving stale fallback if offline).
        st_auth, auth_view = _http_json(f"{base}/v1/experiments", token=FACTORY)
        assert st_auth == 200
        assert auth_view["active_deliveries_authorized"] is True
        assert isinstance(auth_view["active_deliveries"], list)
        assert "unavailable_targets" in auth_view
        # Live mailbox is empty, so stale cached delivery from pre-populated delivery_views was refreshed away!
        assert auth_view["active_deliveries"] == []

        # When the upstream mailbox is offline, authorized /v1/experiments preserves stale cached deliveries + unavailable_targets.
        gateway.delivery_views["tpc-spark-001"] = {
            "pending": [{"request_id": "labreq-offline000000000001", "state": "requested", "receipt_sequence": 2}],
            "through_sequence": 2,
        }
        orig_mb_url = gateway.targets_cfg["tpc-spark-001"]["mailbox_url"]
        gateway.targets_cfg["tpc-spark-001"]["mailbox_url"] = "http://127.0.0.1:1"
        try:
            st_stale, stale_view = _http_json(f"{base}/v1/experiments", token=FACTORY)
            assert st_stale == 200
            assert stale_view["active_deliveries_authorized"] is True
            assert len(stale_view["active_deliveries"]) == 1
            assert stale_view["active_deliveries"][0]["request_id"] == "labreq-offline000000000001"
            assert stale_view["active_deliveries"][0]["stale"] is True
            assert "tpc-spark-001" in stale_view["unavailable_targets"]
        finally:
            gateway.targets_cfg["tpc-spark-001"]["mailbox_url"] = orig_mb_url
    finally:
        httpd.shutdown()
        httpd.server_close()

    # Cross-PR #83: _publish_experiment adopts authoritative request_id returned by LabManager.send().
    from jiuwenswarm.factory.lab_manager import LabManager

    orig_send = LabManager.send
    sentinel_req_id = "labreq-runaware000000000001"

    def run_aware_send(self, task_id, package_id, idem_key, **kw):
        res = orig_send(self, task_id, package_id, idem_key, **kw)
        return dict(res, request_id=sentinel_req_id)

    monkeypatch.setattr(LabManager, "send", run_aware_send)
    sub = gateway.submit_experiment(dict(wait=False, idem_key="PR83-SYNC", auto_request_diagnosis=False))
    gateway._publish_experiment(gateway.runs[sub["run_id"]])
    updated = gateway.run(sub["run_id"])
    assert updated["request_id"] == sentinel_req_id
    assert gateway.req_to_target[sentinel_req_id] == "tpc-spark-001"

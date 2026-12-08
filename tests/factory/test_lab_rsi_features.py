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

from deploy.lab_agent.lab_loop_manager import NSparkLabManager, make_handler
from jiuwenswarm.factory.lab_agent import LabAgent
from jiuwenswarm.factory.lab_mailbox import Mailbox
from test_lab_http import FACTORY, LAB, server  # noqa: F401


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
            n_predict = int(req.get("n_predict", 12))
            stream = bool(req.get("stream", False))
            prompt_words = len(str(req.get("prompt") or "").split())
            timings = {
                "prompt_ms": 17.966,
                "prompt_per_second": round(300.0 + prompt_words * 1.5, 3),
                "predicted_per_second": 95.5,
            }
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


def _http_json(url: str, method: str = "GET", body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def _make_gateway(tmp_path: Path, url: str) -> NSparkLabManager:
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
                targets=[
                    dict(
                        target_id="tpc-spark-001",
                        team_id="team-b",
                        profile="spark-gb10",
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

    # Part B: Contract with legacy ttft_ms metric in lab_task + stream: true in workload.requests[0].params
    s2 = gateway.submit_experiment(
        dict(
            wait=False,
            idem_key="STREAM-12TOK-LEGACY-CONTRACT",
            n_predict=12,
            prompts=["One prompt twelve token test."],
            llama_server=str(mock_server),
            model_path=str(fake_model),
            auto_request_diagnosis=False,
        )
    )
    gateway._publish_experiment(gateway.runs[s2["run_id"]])
    s2 = gateway.run(s2["run_id"])
    agent.accept(s2["request_id"])
    pkg2 = agent.mailbox.package(s2["request_id"])
    # Simulate an external stored contract carrying stream: true inside workload.requests[0].params
    pkg2["contract"]["document"]["workload"]["requests"][0]["params"]["stream"] = True
    rep2, rec2, out2 = _run_adapter_subprocess(
        tmp_path,
        s2["request_id"],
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
    agent.report(s2["request_id"], rep2, files=files2)
    gateway._collect_experiment(gateway.runs[s2["run_id"]])
    col2 = gateway.run(s2["run_id"])
    assert col2["report_valid"] is True

    sql2 = gateway.index.query({"request_id": s2["request_id"], "measurement_status": "measured"})
    sql2_by_src = {r["timing_source"]: r for r in sql2["measurements"]}
    assert set(sql2_by_src.keys()) >= {
        "client_stream_first_token",
        "client_request_wall_clock",
        "server_timings.prompt_ms",
    }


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
        opt_ids = {d["id"] for d in listing["optional_diagnostics"]}
        assert {"repeat_variance", "long_context_probe", "prefill_sweep", "nsys_profile"}.issubset(opt_ids)
        assert all(d["default_enabled"] is False for d in listing["optional_diagnostics"])

        st_d, diag_cat = _http_json(f"{base}/v1/diagnostics")
        assert st_d == 200
        assert {d["id"] for d in diag_cat["optional_diagnostics"]} == opt_ids

        # 2. Unknown optional diagnostic test is rejected with HTTP 400
        st_bad, err_bad = _http_json(
            f"{base}/v1/experiments",
            method="POST",
            body={"wait": False, "idem_key": "DIAG-BAD", "diagnostic_tests": ["unknown_probe"]},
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
                    "repeat_variance",
                    {"id": "prefill_sweep", "params": {"prompt_word_lengths": [32, 64], "n_predict": 4}},
                    "long_context_probe",
                ],
                "diagnostic_params": {
                    "repeat_variance": {"repeats": 3, "n_predict": 4},
                    "long_context_probe": {"target_prompt_words": 80, "n_predict": 4},
                },
            },
        )
        assert st_post == 200
        assert submitted["purpose"] == "diagnostic_profiling"
        assert submitted["diagnostic_tests"] == ["repeat_variance", "prefill_sweep", "long_context_probe"]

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
        assert diag_doc["diagnostics"]["repeat_variance"]["status"] == "completed"
        assert len(diag_doc["diagnostics"]["repeat_variance"]["runs"]) == 3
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

        st_ps, ps_meas = _http_json(f"{base}/v1/measurements?workload=diagnostic:prefill_sweep&measurement_status=measured")
        assert st_ps == 200
        ps_metrics = {m["original_metric"] for m in ps_meas["measurements"]}
        assert {"prefill_sweep_min_tps", "prefill_sweep_max_tps", "prefill_sweep_max_ttft_ms"}.issubset(ps_metrics)

        st_lc, lc_meas = _http_json(f"{base}/v1/measurements?workload=diagnostic:long_context_probe&measurement_status=measured")
        assert st_lc == 200
        lc_metrics = {m["original_metric"] for m in lc_meas["measurements"]}
        assert {"long_context_prefill_tokens_per_second", "long_context_client_ttft_ms"}.issubset(lc_metrics)

        # 7. After completion, active_count drops to 0 and ?include_completed=true lists the finished run
        st_done, done_view = _http_json(f"{base}/v1/experiments?include_completed=true")
        assert st_done == 200
        assert done_view["active_count"] == 0
        assert any(r["run_id"] == submitted["run_id"] for r in done_view["completed_experiments"])
    finally:
        httpd.shutdown()
        httpd.server_close()

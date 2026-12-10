"""Tests for cross-run SQLite measurement index, shared vocabulary, and cgroup peak_memory boundaries."""
import json
from http.server import ThreadingHTTPServer
import threading
import urllib.request

from deploy.lab_agent.lab_loop_manager import NSparkLabManager, SHARED_VOCABULARY, make_handler
from jiuwenswarm.factory.lab_agent import LabAgent
from jiuwenswarm.factory.lab_mailbox import Mailbox
from test_lab_http import FACTORY, LAB, server  # noqa: F401


def _get_json(url: str, method: str = "GET") -> dict:
    req = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


def test_sqlite_measurement_index_shared_vocab_and_cgroup_pool_exclusion(tmp_path, server):
    url, mailbox = server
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
    gateway = NSparkLabManager(config)
    submitted = gateway.submit_experiment(dict(wait=False, idem_key="IDX-1"))
    gateway._publish_experiment(gateway.runs[submitted["run_id"]])
    submitted = gateway.run(submitted["run_id"])

    agent = LabAgent(Mailbox(mailbox), "tpc-spark-001", "command")
    agent.accept(submitted["request_id"])
    package = agent.mailbox.package(submitted["request_id"])

    telemetry_path = tmp_path / "spark-telemetry.json"
    telemetry_path.write_text(
        json.dumps(
            {
                "host": "gn100-730a",
                "model": "qwen2.5-1.5b-instruct-q8_0.gguf",
                "execution": {"execution_mode": "docker_oci", "image_id": "sha256:e02e7b5e9b4b0803d96c"},
                "measurement_semantics": {
                    "decode_tokens_per_second": {
                        "unified_term": "decode_rate",
                        "unit": "tokens/s",
                        "boundary": "server_decode_after_first_token",
                        "memory_pool": None,
                    },
                    "peak_memory": {
                        "unified_term": "peak_memory",
                        "unit": "bytes",
                        "boundary": "container_cgroup_memory_peak",
                        "memory_pool": None,
                    },
                },
            }
        )
    )

    checks = [dict(test_id="smoke", check="smoke", arm="candidate", verdict="pass")]
    results = [
        dict(test_id="measure", arm="candidate", metric="decode_tokens_per_second", unit="tokens/s", request="short-32", value=124.33, samples=[124.33]),
        dict(test_id="measure", arm="candidate", metric="prefill_tokens_per_second", unit="tokens/s", request="short-32", value=127.77, samples=[127.77]),
        dict(test_id="measure", arm="candidate", metric="ttft_ms", unit="ms", request="short-32", value=148.7, samples=[148.7]),
        dict(test_id="measure", arm="candidate", metric="peak_memory", unit="bytes", request="short-32", value=884068352, samples=[884068352]),
    ]
    agent.report(
        submitted["request_id"],
        dict(
            outcome="completed",
            summary="Live GB10 docker_oci run completed",
            checks=checks,
            results=results,
            sections=dict(setup="Fixture", results="Passed", deviations="None"),
        ),
        files={"spark-telemetry.json": str(telemetry_path)},
    )
    gateway._collect_experiment(gateway.runs[submitted["run_id"]])
    collected = gateway.run(submitted["run_id"])
    assert collected["state"] == "reported"
    assert collected["report_valid"] is True
    assert collected["indexed_measurements"] == 4

    # 1. Unified vocabulary query: decode_rate matches original decode_tokens_per_second
    decode_res = gateway.index.query({"metric": "decode_rate", "target_id": "tpc-spark-001"})
    assert decode_res["count"] == 1
    row = decode_res["measurements"][0]
    assert row["unified_metric"] == "decode_rate"
    assert row["original_metric"] == "decode_tokens_per_second"
    assert row["timing_source"] == "server_timings.predicted_per_second"
    assert row["boundary"] == "server_decode_after_first_token"
    assert row["aggregation"] == "single"
    assert row["sample_count"] == 1
    assert row["measurement_status"] == "measured"
    assert row["model"] == "qwen2.5-1.5b-instruct-q8_0.gguf"
    assert row["hardware"] == "gn100-730a/spark-gb10"
    assert row["physical_device_id"] == "gn100-730a/spark-gb10"
    assert row["target_id"] == "tpc-spark-001"
    assert row["report_pointer"] == "/body/results/0"
    assert row["report_sha256"] == collected["report_sha256"]
    assert any(f["name"] == "spark-telemetry.json" for f in row["supporting_files"])

    # Idempotency: indexing the same report twice yields one set of rows
    assert gateway.index.index_request(collected["task_id"], collected["request_id"]) == 4
    assert gateway.index.query({"metric": "decode_rate"})["count"] == 1

    # 2. Container cgroup peak_memory keeps accounting boundary and leaves memory_pool unspecified
    peak_res = gateway.index.query({"metric": "peak_memory"})
    assert peak_res["count"] == 1
    peak_row = peak_res["measurements"][0]
    assert peak_row["value"] == 884068352.0
    assert peak_row["boundary"] == "container_cgroup_memory_peak"
    assert peak_row["memory_pool"] is None

    # 3. Query for GPU memory pool MUST exclude unspecified cgroup peak_memory
    gpu_peak_res = gateway.index.query({"metric": "peak_memory", "memory_pool": "gpu"})
    assert gpu_peak_res["count"] == 0

    # 4. Deterministic rebuild from immutable Factory SHA-256 artifact store
    rebuilt = gateway.index.rebuild_from_store()
    assert rebuilt["reports_indexed"] == 1
    assert rebuilt["measurements_indexed"] == 4

    # 5. HTTP endpoints (/v1/dictionary, /v1/measurements, /v1/measurements/rebuild)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(gateway))
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{httpd.server_port}"
        dct = _get_json(f"{base}/v1/dictionary")
        assert dct["terms"]["decode"]["unified_term"] == SHARED_VOCABULARY["decode"]["unified_term"]
        http_meas = _get_json(f"{base}/v1/measurements?metric=decode_rate&target_id=tpc-spark-001")
        assert http_meas["count"] == 1
        http_gpu = _get_json(f"{base}/v1/measurements?metric=peak_memory&memory_pool=gpu")
        assert http_gpu["count"] == 0
        http_reb = _get_json(f"{base}/v1/measurements/rebuild", method="POST")
        assert http_reb["measurements_indexed"] == 4
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_simulated_failure_null_values_and_measurement_record(tmp_path, server):
    """Simulated failures record measurement_status='simulated' and value=None (no 0/9999 placeholders)."""
    import subprocess
    import sys
    from pathlib import Path

    url, mailbox = server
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
    gateway = NSparkLabManager(config)
    submitted = gateway.submit_experiment(dict(wait=False, idem_key="SIM-1", simulate_failure=True, auto_request_diagnosis=False))
    gateway._publish_experiment(gateway.runs[submitted["run_id"]])
    submitted = gateway.run(submitted["run_id"])

    agent = LabAgent(Mailbox(mailbox), "tpc-spark-001", "command")
    agent.accept(submitted["request_id"])
    package = agent.mailbox.package(submitted["request_id"])

    req_dir = tmp_path / "work" / submitted["request_id"]
    req_dir.mkdir(parents=True)
    pkg_file = req_dir / "package.json"
    pkg_file.write_text(json.dumps(package), encoding="utf-8")
    out_dir = req_dir / "out"
    out_dir.mkdir()
    adapter = Path(__file__).resolve().parents[2] / "deploy" / "lab_agent" / "spark_command_adapter.py"
    proc = subprocess.run([sys.executable, str(adapter), str(pkg_file), str(out_dir)], capture_output=True, text=True, check=True)
    assert proc.returncode == 0

    report_doc = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
    assert report_doc["outcome"] == "failed"
    assert report_doc["results"] == []
    assert any(nr["test_id"] == "measure" for nr in report_doc["not_run"])

    rec_path = out_dir / "files" / "measurement-record.json"
    rec_doc = json.loads(rec_path.read_text(encoding="utf-8"))
    assert rec_doc["schema"] == "factory.lab-measurement-record/1"
    assert len(rec_doc["measurements"]) >= 3
    for item in rec_doc["measurements"]:
        assert item["measurement_status"] == "simulated"
        assert item["value"] is None
        assert item["sample_count"] == 0
        assert item["report_pointer"].startswith("/body/not_run/")

    files_map = {p.name: str(p) for p in (out_dir / "files").iterdir() if p.is_file()}
    agent.report(submitted["request_id"], report_doc, files=files_map)
    gateway._collect_experiment(gateway.runs[submitted["run_id"]])
    collected = gateway.run(submitted["run_id"])
    assert collected["report_valid"] is True

    # Excluded from measured performance queries
    measured_only = gateway.index.query({"metric": "decode_rate", "measurement_status": "measured"})
    assert measured_only["count"] == 0

    # Preserved with value=None for diagnosis queries
    sim_rows = gateway.index.query({"metric": "decode_rate", "measurement_status": "simulated"})
    assert sim_rows["count"] == 1
    assert sim_rows["measurements"][0]["value"] is None
    assert sim_rows["measurements"][0]["outcome"] == "failed"
    assert sim_rows["measurements"][0]["measurement_status"] == "simulated"

    # Rebuild preserves simulated null rows without duplicating
    rebuilt = gateway.index.rebuild_from_store()
    assert rebuilt["reports_indexed"] == 1
    assert gateway.index.query({"metric": "decode_rate", "measurement_status": "simulated"})["count"] == 1


def test_ttft_fallback_and_legacy_simulated_failure_sanitization(tmp_path, server):
    """Whole-request fallback latency is separated from ttft; legacy simulated 0/9999 rows are nulled."""
    url, mailbox = server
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
    gateway = NSparkLabManager(config)
    agent = LabAgent(Mailbox(mailbox), "tpc-spark-001", "command")

    # Run 1: Fallback whole-request latency recorded via measurement-record.json
    s1 = gateway.submit_experiment(dict(wait=False, idem_key="TTFT-FB-1"))
    gateway._publish_experiment(gateway.runs[s1["run_id"]])
    s1 = gateway.run(s1["run_id"])
    agent.accept(s1["request_id"])
    rec1 = tmp_path / "measurement-record.json"
    rec1.write_text(
        json.dumps(
            {
                "schema": "factory.lab-measurement-record/1",
                "run_context": {"model": "mimo-q2", "environment": "docker_oci|gn100-730a", "outcome": "completed"},
                "measurements": [
                    {
                        "test_id": "measure",
                        "arm": "candidate",
                        "workload": "short-32",
                        "original_metric": "ttft_ms",
                        "unified_metric": "whole_request_latency",
                        "value": 412.5,
                        "unit": "ms",
                        "timing_source": "client_whole_request_fallback",
                        "boundary": "client_whole_request_elapsed_ms",
                        "memory_pool": None,
                        "aggregation": "median",
                        "sample_count": 3,
                        "measurement_status": "measured",
                        "report_pointer": "/body/results/0",
                    }
                ],
            }
        )
    )
    agent.report(
        s1["request_id"],
        dict(
            outcome="completed",
            summary="Fallback timing run",
            checks=[dict(test_id="smoke", check="smoke", arm="candidate", verdict="pass")],
            results=[
                dict(test_id="measure", arm="candidate", metric="decode_tokens_per_second", unit="tokens/s", request="short-32", value=120.0, statistic="median", samples=[119.0, 120.0, 121.0]),
                dict(test_id="measure", arm="candidate", metric="prefill_tokens_per_second", unit="tokens/s", request="short-32", value=1200.0, statistic="median", samples=[1190.0, 1200.0, 1210.0]),
                dict(test_id="measure", arm="candidate", metric="ttft_ms", unit="ms", request="short-32", value=412.5, statistic="median", samples=[400.0, 412.5, 425.0]),
                dict(test_id="measure", arm="candidate", metric="peak_memory", unit="bytes", request="short-32", value=512000000, statistic="max", samples=[512000000]),
            ],
            sections=dict(setup="Fixture", results="Passed", deviations="None"),
        ),
        files={"measurement-record.json": str(rec1)},
    )
    gateway._collect_experiment(gateway.runs[s1["run_id"]])

    # Must NOT appear under unified_metric='ttft' when querying measured TTFT
    wrl = gateway.index.query({"metric": "whole_request_latency", "measurement_status": "measured"})
    assert wrl["count"] == 1
    assert wrl["measurements"][0]["timing_source"] == "client_whole_request_fallback"
    assert wrl["measurements"][0]["aggregation"] == "median"
    assert wrl["measurements"][0]["sample_count"] == 3
    assert gateway.index.query({"metric": "ttft", "boundary": "server_prompt_eval_ms"})["count"] == 0

    # Run 2: Legacy simulated failure report (0.0 / 9999.0 without measurement-record.json)
    s2 = gateway.submit_experiment(dict(wait=False, idem_key="LEG-SIM-1", auto_request_diagnosis=False))
    gateway._publish_experiment(gateway.runs[s2["run_id"]])
    s2 = gateway.run(s2["run_id"])
    agent.accept(s2["request_id"])
    tel2 = tmp_path / "spark-telemetry.json"
    tel2.write_text(json.dumps({"host": "gn100-730a", "execution": {"execution_mode": "simulated_failure"}}))
    agent.report(
        s2["request_id"],
        dict(
            outcome="failed",
            summary="Legacy simulated failure",
            checks=[dict(test_id="smoke", check="smoke", arm="candidate", verdict="fail")],
            results=[
                dict(test_id="measure", arm="candidate", metric="decode_tokens_per_second", unit="tokens/s", request="short-32", value=0.0, samples=[0.0]),
                dict(test_id="measure", arm="candidate", metric="prefill_tokens_per_second", unit="tokens/s", request="short-32", value=0.0, samples=[0.0]),
                dict(test_id="measure", arm="candidate", metric="ttft_ms", unit="ms", request="short-32", value=9999.0, samples=[9999.0]),
                dict(test_id="measure", arm="candidate", metric="peak_memory", unit="bytes", request="short-32", value=0, samples=[0]),
            ],
            sections=dict(setup="Fixture", results="Failed", deviations="Simulated"),
        ),
        files={"spark-telemetry.json": str(tel2)},
    )
    gateway._collect_experiment(gateway.runs[s2["run_id"]])

    assert gateway.index.query({"metric": "decode_rate", "measurement_status": "measured"})["count"] == 0
    leg_sim = gateway.index.query({"metric": "decode_rate", "measurement_status": "simulated"})
    assert leg_sim["count"] == 1
    assert leg_sim["measurements"][0]["value"] is None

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
    assert row["boundary"] == "server_decode_after_first_token"
    assert row["model"] == "qwen2.5-1.5b-instruct-q8_0.gguf"
    assert row["report_pointer"] == "/body/results/0"
    assert row["report_sha256"] == collected["report_sha256"]
    assert any(f["name"] == "spark-telemetry.json" for f in row["supporting_files"])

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

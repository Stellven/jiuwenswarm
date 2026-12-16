"""Offline checks for the Spark latency and repeat-variance diagnostics."""
import json
from unittest.mock import Mock, call

import pytest

from deploy.lab_agent import spark_command_adapter as adapter


def _run_preset(probe, *, params=None, stream=False):
    return adapter._run_server_diagnostics(
        5175, ["baseline prompt"], 128, stream=stream,
        diagnostic_tests=[{"id": probe, "params": params}], context=2048,
    )[probe]


@pytest.fixture
def streaming_sample():
    return {
        "stream_sse_received": True,
        "stream_terminated": True,
        "stream_chunks": 4,
        "first_nonempty_chunk_index": 1,
        "tokens_predicted": 2,
        "client_ttft_ms": 70.0,
        "total_request_duration_ms": 120.0,
        "server_prompt_eval_ms": 14.0,
    }


def test_latency_uses_one_short_stream_with_independent_timing_sources(monkeypatch, streaming_sample):
    request = Mock(return_value=streaming_sample)
    monkeypatch.setattr(adapter, "_run_completion_request", request)
    result = _run_preset("streaming_latency")

    request.assert_called_once_with(5175, adapter._STREAMING_LATENCY_PROMPT, 12, stream=True)
    assert result["status"] == "completed"
    assert result["first_nonempty_chunk_index"] == 1
    assert {
        name: (row["value"], row["timing_source"]) for name, row in result["metrics"].items()
    } == {
        "client_ttft_ms": (70.0, "client_stream_first_token"),
        "total_request_duration_ms": (120.0, "client_request_wall_clock"),
        "server_prompt_eval_ms": (14.0, "server_timings.prompt_ms"),
    }


@pytest.mark.parametrize("params", [
    {"prompt": " "}, {"prompt": "x" * 513}, {"n_predict": 0}, {"n_predict": 33}, {"n_predict": True}, {"stream": False},
])
def test_invalid_latency_settings_do_not_issue_a_request(monkeypatch, params):
    request = Mock()
    monkeypatch.setattr(adapter, "_run_completion_request", request)
    assert _run_preset("streaming_latency", params=params)["status"] == "failed"
    request.assert_not_called()


@pytest.mark.parametrize("params", [
    {"repeats": 1}, {"repeats": 21}, {"repeats": True}, {"n_predict": 513}, {"prompt": "x" * 4097}, {"seed": 0},
])
def test_invalid_variance_settings_are_rejected_before_warmup(monkeypatch, params):
    request = Mock()
    monkeypatch.setattr(adapter, "_run_completion_request", request)
    assert _run_preset("repeat_variance", params=params)["status"] == "failed"
    request.assert_not_called()


@pytest.mark.parametrize("invalid", [True, -1, float("inf"), float("nan"), 10 ** 400])
def test_bad_server_timing_does_not_invent_a_sample_or_discard_client_measurements(monkeypatch, invalid):
    response = Mock(status=200)
    response.getheader.return_value = "text/event-stream"
    timings = dict(prompt_ms=invalid, predicted_per_second=invalid, prompt_per_second=invalid)
    event = json.dumps(dict(content="token", timings=timings, stop=True))
    response.readline.side_effect = [f"data: {event}\n".encode(), b"\n"]
    connection = Mock()
    connection.getresponse.return_value = response
    monkeypatch.setattr(adapter.http.client, "HTTPConnection", Mock(return_value=connection))
    sample = adapter._run_completion_request(5175, "test", 1, stream=True)
    assert sample["server_prompt_eval_ms"] is sample["decode_tps"] is sample["prefill_tps"] is None
    assert sample["total_request_duration_ms"] >= sample["client_ttft_ms"] >= 0


@pytest.mark.parametrize("terminal", [b'data: {"stop":true}\n', b"data: [DONE]\n", b""])
def test_latency_distinguishes_completion_from_disconnection(monkeypatch, terminal):
    response = Mock(status=200)
    response.getheader.return_value = "text/event-stream"
    response.readline.side_effect = [
        b'data: {"content":""}\n', b"\n",
        b'data: {"content":"token","timings":{"prompt_ms":2}}\n', b"\n",
        terminal, b"\n",
    ]
    connection = Mock()
    connection.getresponse.return_value = response
    monkeypatch.setattr(adapter.http.client, "HTTPConnection", Mock(return_value=connection))
    result = _run_preset("streaming_latency", params={"prompt": "custom", "n_predict": 32})

    payload = json.loads(connection.request.call_args.kwargs["body"])
    assert payload == {"prompt": "custom", "n_predict": 32, "stream": True,
                       "temperature": 0.0, "seed": 42, "cache_prompt": False}
    if terminal:
        assert result["status"] == "completed"
        assert result["first_nonempty_chunk_index"] == 1
        metrics = result["metrics"]
        assert metrics["server_prompt_eval_ms"]["value"] == 2
        assert metrics["client_ttft_ms"]["value"] <= metrics["total_request_duration_ms"]["value"]
    else:
        assert result["status"] == "failed"
        assert "Incomplete SSE stream" in result["reason"]
        assert not result["metrics"]
    connection.close.assert_called_once()


@pytest.mark.parametrize("overrides,available", [
    ({"stream_sse_received": False}, set()),
    ({"client_ttft_ms": None, "first_nonempty_chunk_index": None}, {"total_request_duration_ms", "server_prompt_eval_ms"}),
    ({"server_prompt_eval_ms": None}, {"client_ttft_ms", "total_request_duration_ms"}),
    ({"server_prompt_eval_ms": float("inf")}, {"client_ttft_ms", "total_request_duration_ms"}),
])
def test_partial_timings_keep_observations_and_missing_status(tmp_path, monkeypatch, streaming_sample, overrides, available):
    monkeypatch.setattr(adapter, "_run_completion_request", Mock(return_value={**streaming_sample, **overrides}))
    probe = "streaming_latency"
    result = _run_preset(probe)
    assert result["status"] == "unavailable" and result["reason"]
    assert set(result["metrics"]) == available

    package = tmp_path / "package.json"
    output = tmp_path / "output"
    source = {"request_id": "labreq-" + "a" * 32, "report_sha256": "b" * 64, "question": "Slow first token?"}
    options = {"diagnostic_tests": [probe], "diagnostic_source": source}
    package.write_text(json.dumps({
        "contract": {"document": {"extensions": {"factory.lab-loop": options}}},
        "lab_task": {"tests": []},
    }))
    monkeypatch.setattr(adapter.sys, "argv", [adapter.__file__, str(package), str(output)])
    monkeypatch.delenv("FACTORY_LAB_RELEASE", raising=False)
    monkeypatch.setattr(adapter, "gpu_telemetry", lambda: {})
    monkeypatch.setattr(adapter, "run_local_llama_server", lambda *args, **kwargs: {
        "completions": [{"content": "baseline"}], "diagnostics": {probe: result},
    })
    assert adapter.main() == 0
    diagnostic = json.loads((output / "files/diagnostics.json").read_text())
    assert diagnostic["source"] == source and diagnostic["diagnostics"][probe] == result
    records = json.loads((output / "files/measurement-record.json").read_text())["measurements"]
    rows = {r["original_metric"]: r for r in records if r["workload"] == "diagnostic:" + probe}
    missing = rows.pop(probe)
    assert missing["measurement_status"] == "missing" and missing["boundary"] == "unavailable"
    assert set(rows) == available and all(row["measurement_status"] == "measured" for row in rows.values())
    assert json.loads((output / "report.json").read_text())["outcome"] == "completed"


@pytest.mark.parametrize("stream", [False, True])
def test_variance_excludes_warmup_and_reports_samples_median_and_range(monkeypatch, stream):
    request = Mock(side_effect=[
        {"decode_tps": speed, "client_ttft_ms": speed if stream else None,
         "server_prompt_eval_ms": speed + 1, "total_request_duration_ms": speed + 2}
        for speed in [1000.0, 17.0, 15.0, 19.0, 12.0, 18.0]
    ])
    monkeypatch.setattr(adapter, "_run_completion_request", request)
    result = _run_preset("repeat_variance", stream=stream, params={"prompt": "custom prompt", "n_predict": 16})

    assert request.call_args_list == [call(5175, "custom prompt", 16, stream=stream, timeout=120.0)] * 6
    assert result["params"] == {"warmup_repeats": 1, "repeats": 5, "n_predict": 16,
                                "seed": 42, "cache_prompt": False, "stream": stream}
    assert [run["decode_tps"] for run in result["runs"]] == [17.0, 15.0, 19.0, 12.0, 18.0]
    stats = result["stats"]["decode_tokens_per_second"]
    assert (stats["count"], stats["median"], stats["range"]) == (5, 17.0, 7.0)
    metrics = result["metrics"]
    assert metrics["server_prompt_eval_cv_pct"]["timing_source"] == "server_timings.prompt_ms"
    assert ("client_ttft_cv_pct" in metrics) is stream
    assert "ttft_cv_pct" not in metrics
    for row in metrics.values():
        assert row["sample_count"] == 5 and max(row["samples"]) < 1000


def test_failed_warmup_skips_repeats_without_losing_baseline_or_other_probe(monkeypatch, streaming_sample):
    baseline = {
        **streaming_sample,
        "decode_tps": 18.0, "prefill_tps": 220.0, "content": "completion", "timings": {}, "stream_requested": False,
    }
    monkeypatch.setattr(adapter, "_wait_for_server", lambda *args: None)
    request = Mock(side_effect=[baseline, OSError("Warm-up timed out"), streaming_sample])
    monkeypatch.setattr(adapter, "_run_completion_request", request)

    results = adapter.benchmark_server(5175, ["baseline prompt"], 8, lambda: None, diagnostic_tests=[
        {"id": "repeat_variance"}, {"id": "streaming_latency"},
    ])
    assert request.call_count == 3
    assert results["decode_tokens_per_second"] == [18.0]
    assert results["diagnostics"]["repeat_variance"]["status"] == "failed"
    assert results["diagnostics"]["streaming_latency"]["status"] == "completed"

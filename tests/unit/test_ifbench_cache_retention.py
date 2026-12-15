"""Offline checks for a versioned single-slot retention experiment."""
import io
from types import SimpleNamespace

import pytest

from benchmarks.ifbench import cache_retention as retention, engine


def config(**opts):
    return {"server": {"base_url": "http://fixture", "model": "test"},
            "checkpoint": {"hash": True}, "generation": {"seed": 1, "temperature": 0},
            "cache_retention": opts}


@pytest.mark.parametrize("options", [
    {"pressure_requests": 0}, {"pressure_requests": True}, {"pressure_requests": 9},
    {"pause_s": -1}, {"pause_s": float("nan")}, {"max_tokens": 0}, {"prefix_tokens": 10},
    {"ignored_typo": 1},
])
def test_invalid_configuration_cannot_run(options):
    with pytest.raises(ValueError):
        retention.settings(config(**options))


def test_requires_pinned_checkpoint_and_controlled_generation():
    cfg = config()
    cfg["checkpoint"]["hash"] = False
    with pytest.raises(ValueError, match="hashed checkpoint"):
        retention.settings(cfg)
    cfg = config()
    cfg["generation"]["cache_prompt"] = True
    with pytest.raises(ValueError, match="only temperature"):
        retention.settings(cfg)


def test_stream_requires_completion_and_no_error_events(monkeypatch):
    def query(extra, strict=True):
        body = b'data: {"choices":[{"text":"7","finish_reason":"length"}],"usage":{"completion_tokens":1}}\n\n' + extra
        monkeypatch.setattr(engine, "_post", lambda *a, **kw: io.BytesIO(body))
        return engine.stream_completion("http://fixture", "test", [1], 1, {}, strict_stream=strict)

    assert query(b"", strict=False)["ok"]  # Other IFBench clients retain their existing behavior.
    assert not query(b"")["ok"]
    assert not query(b'data: {"error":"failed"}\n\ndata: [DONE]\n\n')["ok"]
    assert query(b"data: [DONE]\n\n")["ok"]


@pytest.fixture
def experiment(monkeypatch, tmp_path):
    """Drive the schedule with a logical clock and synthetic engine responses."""
    cfg = config(pause_s=2, pressure_requests=1, prefix_tokens=128)
    head = [1] * 128
    prompts = dict(warmup=[7], prime=head, followup=head + [8], unrelated=[2] * 129,
                   traffic=[[3] * 128], rewrite=[4, 8])
    monkeypatch.setattr(retention, "_prompts", lambda *args: prompts)
    monkeypatch.setattr(retention, "get_json", lambda url: {"total_slots": 1})
    sampler = SimpleNamespace(window=lambda *args: [{"proc_mem": {"rss": 1}}, {"proc_mem": {"rss": 2}}])

    def execute(*, counters=True, reuse=128, traffic_s=0.25, override=None):
        now = 0.0
        previous = []

        def advance(seconds):
            nonlocal now
            now += seconds

        def respond(base, model, ids, maximum, gen, **kwargs):
            nonlocal previous
            cached = reuse if previous == head and ids == prompts["followup"] else 0
            previous = ids
            advance(traffic_s if ids in prompts["traffic"] else 0.1)
            response = dict(ok=True, text="7", output_tokens=1, usage={"prompt_tokens": len(ids)},
                            total_ms=100, ttft_ms=10, finish_reason="stop")
            if counters:
                response["timings"] = {"prompt_n": len(ids) - cached, "cache_n": cached}
            if override:
                override(ids, response, prompts)
            return response

        monkeypatch.setattr(retention, "time", SimpleNamespace(
            sleep=advance, monotonic=lambda: now, time=lambda: now))
        monkeypatch.setattr(retention, "stream_completion", respond)
        return retention.run(cfg, retention.settings(cfg), tmp_path, sampler)

    return execute


def test_retention_compares_equal_intervals_and_sampled_process_memory(experiment):
    result = experiment()
    assert result["outcome"] == "ok"
    probes = {r["case"]: r for r in result["requests"] if r["role"] == "probe"}
    assert probes["pressure"]["gap_s"] == pytest.approx(probes["paused"]["gap_s"])
    assert probes["pressure"]["peak_rss_gib"] == 2
    assert result["comparison"]["pressure_delta_tokens"] == -128
    assert result["comparison"]["rewrite_input_delta"] == -127


def test_missing_cache_counters_are_distinct_from_observed_zero(experiment):
    missing = experiment(counters=False)
    assert missing["outcome"] == "ok"
    assert all(r["cached_prompt_tokens"] is None and r["cache_status"] == "unavailable"
               for r in missing["requests"])
    assert missing["comparison"]["reuse_observed"] is None
    assert missing["comparison"]["pressure_changed_reuse"] is None
    zero = experiment(reuse=0)
    assert zero["outcome"] == "ok"
    assert zero["comparison"]["reuse_observed"] is False
    assert zero["comparison"]["pressure_changed_reuse"] is False


def test_equal_latency_does_not_prove_reuse_or_hide_an_overrun(experiment):
    result = experiment(traffic_s=2.5)
    assert result["outcome"] == "incomplete"
    assert result["comparison"]["pause_matched"] is False
    assert result["comparison"]["pressure_changed_reuse"] is None
    assert result["comparison"]["reuse_observed"] is True


def test_unattributed_cache_hits_are_kept_but_not_credited(experiment):
    def bogus_hit(ids, response, prompts):
        if ids == prompts["followup"]:
            response["timings"] = {"cache_n": 128, "prompt_n": 1}

    result = experiment(override=bogus_hit)
    probe, = [r for r in result["requests"] if r["case"] == "pressure" and r["role"] == "probe"]
    assert (probe["cached_prompt_tokens"], probe["cache_status"]) == (128, "unattributed")
    assert result["comparison"]["pressure_changed_reuse"] is None


@pytest.mark.parametrize("bad", [
    {"text": "70"}, {"ok": False, "error": "timeout"}, {"output_tokens": None},
    {"usage": {"prompt_tokens": 3}}, {"usage": {}, "timings": {}},
    {"timings": {"cache_n": -1}}, {"timings": {"cache_n": True}},
    {"timings": {"prompt_n": 128, "cache_n": 128}},
    {"usage": {"prompt_tokens": 129, "prompt_tokens_details": {"cached_tokens": 17}}},
])
def test_wrong_answers_and_bad_evidence_cannot_pass(experiment, bad):
    def corrupt(ids, response, prompts):
        if ids == prompts["followup"]:
            response.update(bad)

    result = experiment(override=corrupt)
    assert result["outcome"] == "incomplete"
    assert any(r["error"] for r in result["requests"])
    assert result["comparison"]["reuse_observed"] is None


def test_multiple_slots_block_the_comparison_before_any_request(tmp_path, monkeypatch):
    monkeypatch.setattr(retention, "get_json", lambda url: {"total_slots": 2})
    result = retention.run(config(), retention.settings(config()), tmp_path, None)
    assert result["outcome"] == "incomplete" and "one-slot" in result["reason"]
    assert result["requests"] == []

"""Run 2 promotion through the Spark adapter and sealed report boundary."""

import json

import pytest

from deploy.lab_agent import activation_parity_prefix as paired
from deploy.lab_agent import spark_command_adapter as adapter
from jiuwenswarm.factory import release
from jiuwenswarm.factory.lab_manager import verdict_of
from tests.unit_tests.lab_agent.test_activation_parity_prefix_141 import (
    CANDIDATE_IMAGE,
    EXTENDED_IDS,
    FRESH_IDS,
    STOCK_IMAGE,
    campaign,
    run,
)


def seal_launch(campaign, arms):
    package, admission, work = campaign
    wrapper = package["release"]
    wrapper["document"]["launch"] = launch = release.launch_section(arms)
    wrapper["digest"] = release.digest_of(wrapper["document"])
    admission.update(release_digest=wrapper["digest"], launch_digest=launch["digest"])
    (work / "release.json").write_text(json.dumps(wrapper))


@pytest.fixture
def promotion(campaign):
    package, _, _ = campaign
    contract = package["contract"]["document"]
    contract["extensions"][paired.EXTENSION][paired.PROMOTE_WARMED] = True
    contract["limits"] = {"gpu_launches": 4}
    package["lab_task"]["constraints"] = {"max_gpu_launches": 4}
    package["lab_task"]["deliverables"]["sections"] += ["smoke", "warmed_benchmark"]
    arms = package["release"]["document"]["launch"]["arms"]
    for arm in arms.values():
        arm["argv"][-2:] = ["--ctx-size", "2048", "--no-warmup", "--no-slots"]
    seal_launch(campaign, arms)
    return campaign


def test_smoke_pass_promotes_and_seals_warmed_metrics(promotion, monkeypatch):
    peak = 123456
    monkeypatch.setattr(adapter, "_read_container_cgroup_peak_memory",
                        lambda _cid: (peak, "container_cgroup_memory_peak"))
    report, evidence, docker, files = run(promotion, monkeypatch)

    assert verdict_of(report) == "pass"
    assert report["sections"]["smoke"].startswith("Passed.")
    section = report["sections"]["warmed_benchmark"]
    for expected in ("Fresh medians", "Reused prefix medians", "TTFT", "decode tok/s", "prefill tok/s", str(peak)):
        assert expected in section
    assert section in files["report.md"].read_text()
    assert docker.reaped == ["baseline", "candidate", "opt_out", "candidate"]
    assert all("--no-warmup" in argv for argv in docker.launches[:3])
    warmed_argv = docker.launches[3]
    assert CANDIDATE_IMAGE in warmed_argv and STOCK_IMAGE not in warmed_argv
    assert "--no-warmup" not in warmed_argv and "--warmup" in warmed_argv
    assert "--no-slots" not in warmed_argv and "--slots" in warmed_argv
    assert "--ctx-size" not in warmed_argv and warmed_argv[warmed_argv.index("-c") + 1] == "4096"
    assert sum(path == "/slots/0?action=erase" for _, path, _ in docker.requests) == 3
    warmed_requests = [payload for _, path, payload in docker.requests if path == "/completion"][-6:]
    assert [row["prompt"] for row in warmed_requests] == [FRESH_IDS, EXTENDED_IDS] * 3
    assert all(row["cache_prompt"] is True and row["n_predict"] >= 128 for row in warmed_requests)

    warmed = evidence["warmed_benchmark"]
    assert warmed["status"] == "completed" and warmed["peak_memory_bytes"] == peak
    assert [sample["slot_reset"]["response"]["n_erased"] for sample in warmed["samples"]] == [0, 6, 6]
    for group, prefill in (("fresh", 1000), ("reused_prefix", 1500)):
        assert warmed[group]["prefill_tok_s"] == {"median": prefill, "sample_count": 3}
        for metric in ("ttft_ms", "decode_tok_s"):
            assert warmed[group][metric]["median"] > 0
            assert warmed[group][metric]["sample_count"] == 3


@pytest.mark.parametrize("failure", ["absent_marker", "token_mismatch"])
def test_smoke_failure_skips_warmed_launch(promotion, monkeypatch, failure):
    report, evidence, docker, _ = run(promotion, monkeypatch, failure)

    assert verdict_of(report) == "fail"
    assert report["sections"]["smoke"].startswith("Failed.")
    assert report["sections"]["warmed_benchmark"].startswith("Not run")
    assert evidence["warmed_benchmark"] == {"status": "not_run"}
    assert docker.reaped == ["baseline", "candidate", "opt_out"]
    assert all("--no-warmup" in argv for argv in docker.launches)
    assert all(path != "/slots/0?action=erase" for _, path, _ in docker.requests)


def test_warmed_report_requires_proven_reuse_and_peak(promotion, monkeypatch):
    monkeypatch.setattr(adapter, "_read_container_cgroup_peak_memory",
                        lambda _cid: (123456, "container_cgroup_memory_current"))
    report, evidence, docker, _ = run(promotion, monkeypatch, "no_reuse")

    assert len(docker.launches) == 4
    assert evidence["smoke"]["status"] == "passed"
    assert verdict_of(report) == "incomplete"
    warmed = evidence["warmed_benchmark"]
    assert warmed["status"] == "partial"
    assert warmed["fresh"]["ttft_ms"]["sample_count"] == 3
    assert warmed["reused_prefix"]["ttft_ms"] == {"median": None, "sample_count": 0}
    assert warmed["peak_memory_bytes"] is None


@pytest.mark.parametrize("candidate_args", [[], ["-ncmoe", "4"], ["--n-cpu-moe", "0"]])
def test_candidate_controls_moe_placement_with_stock_pin_intact(promotion, monkeypatch, candidate_args):
    package, _, _ = promotion
    arms = package["release"]["document"]["launch"]["arms"]
    stock_args = ["--n-cpu-moe", "40"]
    arms["stock"]["argv"].extend(stock_args)
    arms["variant"]["argv"].extend(candidate_args)
    package["contract"]["document"]["workload"]["argv"] = arms["stock"]["argv"][:]
    seal_launch(promotion, arms)

    _, evidence, docker, _ = run(promotion, monkeypatch)
    assert evidence["smoke"]["status"] == "passed"
    for argv, expected in zip(docker.launches, (stock_args, candidate_args, candidate_args, candidate_args), strict=True):
        placement = [arg for index, arg in enumerate(argv)
                     if arg in ("--n-cpu-moe", "-ncmoe") or argv[index - 1] in ("--n-cpu-moe", "-ncmoe")]
        assert placement == expected

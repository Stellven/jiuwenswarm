import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from jiuwenswarm.factory.capability_capsules.speculative_decode_suite.run import debug_batch_parity


def _capture(batch, *events):
    return {
        "batch": batch, "observed_batch": batch, "mode": "ngram-cache",
        "env": {"LLAMA_M6_MAMBA_SPEC": "1"}, "tokens": [17, 89], "events": list(events),
    }


def _probe(phase="forward"):
    return {
        "workload": "code_gen", "position": 54, "layer": 0,
        "op": "mul_mat", "probe": "mamba_input", "phase": phase,
        "prefix_sha256": hashlib.sha256(b"54,17").hexdigest(),
        "values": [0.125, -0.5], "dispatch": "mmvq",
    }


@pytest.mark.parametrize("batch", [2, 3, 4, 5, 6, 7, 8])
def test_issue_278_distinguishes_forward_math_and_rollback(batch):
    forward, resumed = _probe(), _probe("post_rollback")
    reference = _capture(1, forward, resumed)
    candidate = _capture(batch, resumed, dict(forward, values=[0.125, -0.375], dispatch="mmq"))

    first = debug_batch_parity(reference, [candidate])["batches"][0]["first_divergence"]
    assert first == {
        "probe": ("code_gen", 54, 0, "mul_mat", "mamba_input"),
        "reason": "numerical_delta", "max_abs_error": 0.125, "phase": "forward",
        "dispatch": {"reference": "mmvq", "candidate": "mmq"},
    }

    rejected = _capture(batch, forward, dict(resumed, values=[0.125, -0.25]))
    first = debug_batch_parity(reference, [rejected])["batches"][0]["first_divergence"]
    assert first["phase"] == "post_rollback"
    assert first["max_abs_error"] == 0.25
    assert debug_batch_parity(reference, [_capture(batch, resumed, forward)])["passed"]


def test_issue_278_exact_rollback_detects_signed_zero_and_missing_phase():
    forward, resumed = _probe(), dict(_probe("post_rollback"), values=[0.0])
    reference = _capture(1, forward, resumed)

    signed_zero = _capture(4, forward, dict(resumed, values=[-0.0]))
    first = debug_batch_parity(reference, [signed_zero])["batches"][0]["first_divergence"]
    assert first["reason"] == "different_zero_sign"
    assert first["phase"] == "post_rollback"

    missing = debug_batch_parity(reference, [_capture(4, forward)])["batches"][0]
    assert missing["missing_probes"] == 1
    assert missing["first_divergence"]["phase"] == "post_rollback"
    assert missing["first_divergence"]["reason"] == "missing_probe"


@pytest.mark.skipif(os.getenv("BLUEZONE_LIVE") != "1", reason="requires Bluezone CUDA and Granite GGUFs")
@pytest.mark.parametrize("gpu", [0, 1])
def test_issue_278_live_tier2_greedy_parity(gpu, tmp_path):
    root = Path(os.environ.get("BLUEZONE_278_ROOT", Path.home() / "studio-runs/fix-278-spec-parity"))
    assert (root / "build/bin/llama-server").is_file()
    subprocess.run(
        [sys.executable, str(root / "tier2.py"), "after", "--gpu", str(gpu),
         "--label", str(tmp_path), "--batches", "4", "6",
         "--modes", "ngram-mod", "ngram-cache", "draft-model", "--repeats", "2"],
        check=True, timeout=540,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2])},
    )
    rows = json.loads((tmp_path / f"tier2-gpu{gpu}.json").read_text())
    assert len(rows) == 8
    for row in rows:
        assert row.get("parity") is True, f"{row['arm']}: {row.get('parity_by_workload', row.get('error'))}"
        assert len(row["parity_by_workload"]) == 4
        if row["arm"] not in ("stock", "champion"):
            assert max(row["observed_verification_batches"]) == int(row["arm"].split("-b")[1].split("-")[0])
            assert row["partial_acceptance_steps"] > 0

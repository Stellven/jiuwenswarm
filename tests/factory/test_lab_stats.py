"""Statistical helpers and source-free variant composition for Lab runs."""

import math
import subprocess

import pytest

from jiuwenswarm.factory.lab_stats import (
    interaction_contrast,
    paired_bootstrap_ci,
    paired_interaction_contrast,
    pareto_frontier,
    useful_decode_tok_s,
)
from jiuwenswarm.factory.variant_matrix import SlotOption, SlotSpec, VariantCombo, compose_variant_tree


def test_useful_decode_excludes_the_first_token():
    assert useful_decode_tok_s(129, 1.0, 3.0) == 64
    assert useful_decode_tok_s(2, 0.0, 0.25) == 4


@pytest.mark.parametrize("args", [
    (0, 1, 2), (1, 1, 2), (2.5, 1, 2), (2, 1, 1), (2, 2, 1),
    (2, math.nan, 3), (2, 1, math.inf), (2, -1e308, 1e308),
])
def test_useful_decode_rejects_invalid_samples(args):
    with pytest.raises(ValueError):
        useful_decode_tok_s(*args)


def test_bootstrap_preserves_pairs_and_supports_either_direction():
    baseline, candidate = [1, 10, 1000], [2, 20, 2000]
    result = paired_bootstrap_ci(baseline, candidate)
    for key in ("point_ratio", "ci_low", "ci_high"):
        assert result[key] == pytest.approx(2)
    assert result["n_pairs"] == 3
    assert result["passes_speedup_gate"] is True
    assert result.passes_speedup_gate(1.95)
    assert not result.passes_speedup_gate(result["ci_low"])
    assert paired_bootstrap_ci(candidate, baseline, higher_is_better=False) == result


def test_bootstrap_geometric_mean_reproducibility_and_strict_gate():
    result = paired_bootstrap_ci([10, 10, 10], [20, 10, 5], seed=99)
    assert result == paired_bootstrap_ci([10, 10, 10], [20, 10, 5], seed=99)
    assert result["point_ratio"] == pytest.approx(1)
    assert result["ci_low"] < result["point_ratio"] < result["ci_high"]
    assert result["passes_speedup_gate"] is False
    boundary = paired_bootstrap_ci([100], [105], n_resamples=1)
    assert boundary["ci_low"] == boundary["ci_high"] == 1.05
    assert boundary["passes_speedup_gate"] is False


@pytest.mark.parametrize(("base", "candidate", "kwargs"), [
    ([], [], {}), ([1], [2, 3], {}), ([1, 2], [3], {}), ([0], [1], {}),
    ([1], [-1], {}), ([math.inf], [1], {}), ([1], [math.nan], {}),
    ([1], [2], {"n_resamples": 0}), ([1], [2], {"n_resamples": 1.5}),
    ([1], [2], {"alpha": 0}), ([1], [2], {"alpha": 1}),
])
def test_bootstrap_rejects_invalid_input(base, candidate, kwargs):
    with pytest.raises(ValueError):
        paired_bootstrap_ci(base, candidate, **kwargs)


def test_interaction_distinguishes_synergy_additivity_and_antagonism():
    assert interaction_contrast(100, 50, 80, 30) == pytest.approx(math.log(0.75))
    assert interaction_contrast(100, 50, 80, 40) == pytest.approx(0, abs=1e-14)
    assert interaction_contrast(100, 50, 80, 60) == pytest.approx(math.log(1.5))


@pytest.mark.parametrize("latency", [0, -1, math.inf, math.nan])
def test_interaction_requires_positive_finite_latencies(latency):
    with pytest.raises(ValueError):
        interaction_contrast(100, 50, latency, 40)


def test_paired_interaction_bootstraps_whole_quadruples():
    arms = ([100, 200], [50, 100], [80, 160], [20, 100])
    result = paired_interaction_contrast(*arms, seed=20)
    assert result == paired_interaction_contrast(*arms, seed=20)
    assert result["point_i"] == pytest.approx((math.log(0.5) + math.log(1.25)) / 2)
    assert result["ci_low"] == pytest.approx(math.log(0.5))
    assert result["ci_high"] == pytest.approx(math.log(1.25))
    assert result["n_pairs"] == 2
    same_contrast = paired_interaction_contrast(*arms[:3], [20, 40])
    assert same_contrast["ci_low"] == pytest.approx(same_contrast["ci_high"])


@pytest.mark.parametrize("arms", [([], [], [], []), ([1], [2], [3], []), ([1], [0], [3], [4])])
def test_paired_interaction_rejects_invalid_pairs(arms):
    with pytest.raises(ValueError):
        paired_interaction_contrast(*arms)


def test_pareto_frontier_preserves_ties_tradeoffs_and_identity():
    fast = dict(useful_decode_tok_s=20, ttft_ms=15, peak_memory_bytes=200)
    low_latency = dict(useful_decode_tok_s=15, ttft_ms=10, peak_memory_bytes=300)
    low_memory = dict(useful_decode_tok_s=15, ttft_ms=15, peak_memory_bytes=100)
    dominated = dict(fast, peak_memory_bytes=201)
    tied = dict(fast, label="second fast row")
    inputs = [dominated, low_memory, fast, low_latency, tied]
    result = pareto_frontier(inputs)
    assert all(a is b for a, b in zip(result, inputs[1:], strict=True))
    assert pareto_frontier(inputs, metrics=(("ttft_ms", "min"),)) == [low_latency]
    assert pareto_frontier([]) == []


@pytest.mark.parametrize("metrics", [(), (("value", "low"),)])
def test_pareto_validates_metric_directions(metrics):
    with pytest.raises(ValueError):
        pareto_frontier([], metrics=metrics)


def test_pareto_requires_present_finite_metrics():
    with pytest.raises(ValueError):
        pareto_frontier([{"time": math.nan}], metrics=(("time", "min"),))
    with pytest.raises(KeyError):
        pareto_frontier([{}])


def test_runtime_only_option_stacks_with_a_patch_without_changing_source(tmp_path):
    repo = tmp_path / "engine"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(
            ["git", "-C", str(repo), "-c", "user.name=Lab Test", "-c", "user.email=lab@localhost",
             "-c", "commit.gpgSign=false", "-c", "core.hooksPath=/dev/null", *args],
        )

    git("init", "-q")
    git("commit", "--allow-empty", "-qm", "base")
    base = git("rev-parse", "HEAD").decode().strip()
    (repo / "compute.c").write_text("int workers = 1;\n")
    git("add", "compute.c")
    git("commit", "-qm", "compute")
    patch = SlotOption("compute", git("format-patch", "-1", "--stdout"))
    stock = SlotOption("stock")
    compute = SlotSpec("compute", ("compute.c",), (stock, patch))
    tuned = SlotOption("pcore_t6_poll100", launch_flags={"-t": "6", "-tb": "12", "--poll": "100"})
    env_only = SlotOption("env_only", env_flags={"ENGINE_OPTION": "1"})
    empty = SlotOption("empty")
    runtime = SlotSpec("runtime", ("server/**",), (stock, tuned, env_only, empty))

    def compose(option, source=patch):
        return compose_variant_tree(repo, base, VariantCombo(((compute, source), (runtime, option))),
                                    tmp_path / option.name)

    control, with_flags = compose(stock), compose(tuned)
    assert control.ok and with_flags.ok
    assert (with_flags.commit, with_flags.tree) == (control.commit, control.tree)
    assert with_flags.variant_id != control.variant_id
    assert with_flags.launch_flags == tuned.launch_flags
    env_result = compose(env_only, source=stock)
    assert env_result.ok and env_result.commit == base
    assert env_result.env_flags == env_only.env_flags
    invalid = compose(empty)
    assert not invalid.ok and invalid.conflict_receipt["stage"] == "apply"
    assert not invalid.worktree_dir.exists()

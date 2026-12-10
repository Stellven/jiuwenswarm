"""Deterministic statistics for matched inference benchmark observations."""

from collections.abc import Iterable
import math
import random
from statistics import fmean


def useful_decode_tok_s(n_tokens: int, t_first_s: float, t_last_s: float) -> float:
    """Return decode throughput between the first and last token timestamps."""
    if type(n_tokens) is not int or n_tokens < 2:
        raise ValueError("Decode throughput requires at least two tokens")
    if not all(math.isfinite(t) for t in (t_first_s, t_last_s)):
        raise ValueError("Token timestamps must be finite")
    elapsed = t_last_s - t_first_s
    if not math.isfinite(elapsed) or elapsed <= 0:
        raise ValueError("Token timestamps must define a positive finite interval")
    return (n_tokens - 1) / elapsed


def _log_positive(value: float) -> float:
    if isinstance(value, bool) or not math.isfinite(value) or value <= 0:
        raise ValueError("Observations must be positive finite numbers")
    return math.log(value)


def _bootstrap_mean_ci(values: Iterable[float], n_resamples: int, seed: int, alpha: float) -> dict:
    if type(n_resamples) is not int or n_resamples < 1:
        raise ValueError("n_resamples must be a positive integer")
    if not 0 < alpha < 1:
        raise ValueError("alpha must be between zero and one")
    values = tuple(values)
    if not values:
        raise ValueError("At least one matched pair is required")

    rng = random.Random(seed)
    means = sorted(fmean(rng.choices(values, k=len(values))) for _ in range(n_resamples))

    def percentile(p):
        rank = p * (n_resamples - 1)
        bottom, top = math.floor(rank), math.ceil(rank)
        return means[bottom] + (rank - bottom) * (means[top] - means[bottom])

    return dict(point=fmean(values), ci_low=percentile(alpha / 2),
                ci_high=percentile(1 - alpha / 2), n_pairs=len(values))


class _SpeedupResult(dict):
    def passes_speedup_gate(self, min_ratio: float = 1.05) -> bool:
        """Require the lower confidence bound to strictly exceed the threshold."""
        return self["ci_low"] > min_ratio


def paired_bootstrap_ci(
    baseline_vals, candidate_vals, *, higher_is_better=True, n_resamples=2000, seed=42, alpha=0.05,
) -> dict:
    """Estimate geometric speedup and a paired percentile interval in log space.

    Supply one matched observation per prompt or stratum. Ratios above one
    favor the candidate in either direction. The result includes a boolean
    `passes_speedup_gate` key at 1.05 and a method for a custom threshold.
    """
    def log_ratio(numerator, denominator):
        log_difference = _log_positive(numerator) - _log_positive(denominator)
        ratio = numerator / denominator
        # Division keeps ratios near the gate accurate even at large scales.
        return math.log(ratio) if 0.5 <= ratio <= 2 else log_difference

    numerators, denominators = ((candidate_vals, baseline_vals) if higher_is_better
                                else (baseline_vals, candidate_vals))
    logs = (log_ratio(numerator, denominator)
            for numerator, denominator in zip(numerators, denominators, strict=True))
    result = _bootstrap_mean_ci(logs, n_resamples, seed, alpha)
    speedup = _SpeedupResult(
        point_ratio=math.exp(result["point"]),
        ci_low=math.exp(result["ci_low"]),
        ci_high=math.exp(result["ci_high"]),
        n_pairs=result["n_pairs"],
    )
    speedup["passes_speedup_gate"] = speedup.passes_speedup_gate()
    return speedup


def interaction_contrast(l0, la, lb, lab) -> float:
    """Return the log-latency interaction, with negative values indicating synergy."""
    return math.fsum((_log_positive(lab), -_log_positive(la),
                      -_log_positive(lb), _log_positive(l0)))


def paired_interaction_contrast(
    l0_seq, la_seq, lb_seq, lab_seq, *, n_resamples=2000, seed=42, alpha=0.05,
) -> dict:
    """Return mean interaction `point_i` and a percentile CI over matched quadruples."""
    contrasts = (interaction_contrast(*row) for row in zip(l0_seq, la_seq, lb_seq, lab_seq, strict=True))
    result = _bootstrap_mean_ci(contrasts, n_resamples, seed, alpha)
    result["point_i"] = result.pop("point")
    return result


def pareto_frontier(
    candidates: list[dict], *,
    metrics=(("useful_decode_tok_s", "max"), ("ttft_ms", "min"), ("peak_memory_bytes", "min")),
) -> list[dict]:
    """Keep original records, in order, that no candidate strictly dominates."""
    metrics = tuple(metrics)
    if not metrics or any(direction not in ("max", "min") for _, direction in metrics):
        raise ValueError("Specify at least one metric with direction 'max' or 'min'")

    scores = []
    for candidate in candidates:
        score = []
        for metric, direction in metrics:
            value = candidate[metric]
            if isinstance(value, bool) or not math.isfinite(value):
                raise ValueError(f"Metric {metric} must be finite")
            score.append(value if direction == "max" else -value)
        scores.append(score)

    return [
        candidate for candidate, score in zip(candidates, scores)
        if not any(other != score and all(a >= b for a, b in zip(other, score)) for other in scores)
    ]

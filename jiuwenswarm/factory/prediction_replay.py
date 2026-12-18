"""Independent evaluation of prediction policies on sequentially released archive data."""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from time import perf_counter
from typing import Callable, Iterable

from .prediction import (
    Candidate, Observation, PolicyPin, Registry, Snapshot,
    decision_document, digest_of, snapshot_document, validate_observation,
)
from .scheduler import select_prediction


@dataclass(frozen=True)
class Campaign:
    id: str
    source_sha256: str
    feature_schema: tuple[str, ...]
    seed: int
    candidate_order: tuple[Candidate, ...]
    stock_order: tuple[str, ...]
    warmup: tuple[str, ...]
    budget: int
    target: float
    release: Callable[[str], Observation]
    # Each stage specifies its first inclusive pick and the eligible settings in that stage.
    stages: tuple[tuple[int, tuple[str, ...]], ...] = ()


@dataclass(frozen=True)
class Checkpoints:
    after: tuple[int, ...] = (8, 22)
    horizon: int = 1


def _validate_campaign(campaign: Campaign) -> None:
    ids = {candidate.id for candidate in campaign.candidate_order}
    if (
        not campaign.id or not campaign.feature_schema
        or type(campaign.budget) is not int
        or not 0 < campaign.budget <= len(ids) == len(campaign.candidate_order)
        or len(campaign.stock_order) != len(ids) or set(campaign.stock_order) != ids
        or len(campaign.warmup) > campaign.budget
        or len(set(campaign.warmup)) != len(campaign.warmup) or not set(campaign.warmup) <= ids
        or not math.isfinite(campaign.target) or campaign.target <= 0
    ):
        raise ValueError("invalid replay campaign")
    boundaries = tuple(first for first, _ in campaign.stages)
    if boundaries and (
        boundaries[0] != 1 or boundaries != tuple(sorted(set(boundaries)))
        or boundaries[-1] > campaign.budget
        or any(not stage or not set(stage) <= ids for _, stage in campaign.stages)
    ):
        raise ValueError("invalid replay stages")


def _snapshot(
    campaign: Campaign,
    pin: PolicyPin,
    candidates: tuple[Candidate, ...],
    observations: tuple[Observation, ...],
    seed: int,
    budget: int,
    fallback: PolicyPin | None = None,
) -> Snapshot:
    return Snapshot(
        campaign_id=campaign.id,
        budget=budget,
        policy=pin,
        candidates=candidates,
        observations=observations,
        seed=seed,
        stock_order=campaign.stock_order,
        fallback=fallback,
    )


def _grade(observation: Observation) -> tuple[bool, float]:
    passing = observation.status == "measured" and observation.parity is True
    return passing, observation.speed if passing else 0.0


def checkpoint_review(
    campaign: Campaign,
    history: tuple[Observation, ...],
    incumbent: PolicyPin,
    policies: Iterable[PolicyPin],
    registry: Registry,
    *,
    horizon: int = 1,
) -> dict:
    """Use only released observations, even when selector recommendations are simulated."""
    policies = tuple(dict.fromkeys((incumbent, *policies)))
    size = len(history) // 2
    folds = 8
    if len(history) < 4 or not 1 <= horizon <= len(history) - size:
        raise ValueError("invalid checkpoint fold horizon")

    scores = dict.fromkeys(policies, 0)
    records = []
    maximum = 2 * (len(history) - size - 1)
    for fold in range(folds):
        offset = fold * len(history) // folds
        ordered = history[offset:] + history[:offset]
        train, held_out = ordered[:size], ordered[size:]
        grades = {obs.candidate.id: _grade(obs) for obs in held_out}
        results = {}
        for policy in policies:
            observed = train
            hidden = {obs.candidate.id: obs for obs in held_out}
            best = total = 0
            choices = []
            for step in range(horizon):
                # Each fold has its own observation copy and reveals only its current pick.
                snapshot = _snapshot(
                    campaign, policy, tuple(obs.candidate for obs in hidden.values()), observed,
                    campaign.seed + 1000 * len(history) + fold + folds * step, len(train) + horizon,
                )
                decision = select_prediction(snapshot, registry)
                chosen = decision.candidate.id
                observed += (hidden.pop(chosen),)
                grade = grades[chosen]
                rank = sum(2 * (grade > other) + (grade == other) for other in grades.values()) - 1
                best = max(best, rank)
                total += best
                choices.append(chosen)
            scores[policy] += total
            results[policy.revision] = {"picks": choices, "score": total / (maximum * horizon)}
        records.append({
            "train": [obs.candidate.id for obs in train],
            "held_out": [obs.candidate.id for obs in held_out],
            "choices": results,
        })

    # Integer midranks preserve exact ties. Iteration starts with the incumbent.
    winner = max(policies, key=scores.__getitem__)
    return {
        "after": len(history),
        "effective_preview_pick": len(history) + 1,
        "previous": asdict(incumbent),
        "selected": asdict(winner),
        "action": "keep" if winner == incumbent else "swap",
        "reason": "incumbent retained on equal or higher rank" if winner == incumbent
                  else "higher released-only sequential midrank",
        "scores": {pin.revision: score / (maximum * horizon * folds) for pin, score in scores.items()},
        "folds": records,
    }


def run(
    campaign: Campaign,
    registry: Registry,
    policy: PolicyPin,
    *,
    stock: PolicyPin,
    review_policies: tuple[PolicyPin, ...] = (),
    checkpoints: Checkpoints = Checkpoints(),
    fallback: PolicyPin | None = None,
) -> dict:
    """Evaluate one fixed or adaptive trajectory with the same choice code as the Scheduler."""
    _validate_campaign(campaign)
    if review_policies and (
        checkpoints.after != tuple(sorted(set(checkpoints.after)))
        or any(not 4 <= n < campaign.budget for n in checkpoints.after)
        or not 1 <= checkpoints.horizon <= min(checkpoints.after, default=4) // 2
    ):
        raise ValueError("invalid replay checkpoints")

    history: tuple[Observation, ...] = ()
    seen: set[str] = set()
    events: list[dict] = []
    reviews: list[dict] = []
    best = None
    first = None
    failures = {"parity_failure": 0, "invalid_build": 0, "missing_measurement": 0}
    stages = iter(campaign.stages)
    next_stage = next(stages, None)
    eligible_ids = {candidate.id for candidate in campaign.candidate_order}
    initial_policy = policy
    for pick in range(1, campaign.budget + 1):
        if next_stage and next_stage[0] == pick:
            eligible_ids = set(next_stage[1])
            next_stage = next(stages, None)
        options = tuple(c for c in campaign.candidate_order if c.id in eligible_ids and c.id not in seen)
        warm = pick <= len(campaign.warmup)
        if warm:
            options = tuple(c for c in options if c.id == campaign.warmup[pick - 1])
        if not options:
            raise ValueError(f"empty eligible replay menu at pick {pick}")

        snapshot = _snapshot(
            campaign, stock if warm else policy, options, history,
            campaign.seed * 100 + pick, campaign.budget, None if warm or fallback == policy else fallback,
        )
        before = perf_counter()
        decision = select_prediction(snapshot, registry)
        seconds = perf_counter() - before
        chosen = decision.candidate
        if chosen not in options or chosen.id in seen:
            raise ValueError("invalid replay choice")
        observation = campaign.release(chosen.id)
        validate_observation(observation)
        if observation.candidate != chosen:
            raise ValueError("released observation differs from chosen setting")
        history += (observation,)
        seen.add(chosen.id)
        passing, speed = _grade(observation)
        if passing:
            best = speed if best is None else max(best, speed)
            if first is None and speed >= campaign.target:
                first = pick
        else:
            status = observation.status
            failures["parity_failure" if status == "measured" else status] += 1
        events.append({
            "pick": pick,
            "warmup": warm,
            "snapshot": snapshot_document(snapshot),
            "decision": decision_document(decision),
            "observation": asdict(observation),
            "overhead_seconds": seconds,
            "best_passing_tok_s": best,
        })
        if review_policies and pick in checkpoints.after:
            review = checkpoint_review(campaign, history, policy, review_policies, registry,
                                       horizon=checkpoints.horizon)
            reviews.append(review)
            policy = PolicyPin(**review["selected"])

    hit_status = "warmup_hit" if first is not None and first <= len(campaign.warmup) else "hit"
    if first is None:
        hit_status = "no_passing_result" if best is None else "miss_at_budget"
    return {
        "campaign_id": campaign.id,
        "source_sha256": campaign.source_sha256,
        "seed": campaign.seed,
        "feature_schema": campaign.feature_schema,
        "warmup": campaign.warmup,
        "budget": campaign.budget,
        "target_tok_s": campaign.target,
        "initial_policy": asdict(initial_policy),
        "mode": "adaptive_preview" if review_policies else "fixed",
        "best_passing_curve": [event["best_passing_tok_s"] for event in events],
        "first_target_pick": first,
        "target_status": hit_status,
        "failures": failures,
        "fallbacks": sum(bool(event["decision"].get("fallback_reason")) for event in events),
        "model_overhead_seconds": sum(event["overhead_seconds"] for event in events),
        "events": events,
        "reviews": reviews,
    }


@dataclass(frozen=True)
class EvaluationRule:
    """Operator-defined promotion guardrails, frozen before opening held-out campaigns."""

    pick: int
    min_gain_tok_s: float
    min_independent_campaigns: int
    max_model_overhead_seconds: float
    independent_source_sha256s: tuple[str, ...] = ()


def compare(
    campaigns: tuple[Campaign, ...],
    registry: Registry,
    incumbent: PolicyPin,
    challenger: PolicyPin,
    *,
    stock: PolicyPin,
    rule: EvaluationRule,
) -> dict:
    """Require matched fixed-policy comparisons and independent campaigns before recommending a swap."""
    if (
        not campaigns or incumbent == challenger or rule.min_independent_campaigns < 1
        or not math.isfinite(rule.min_gain_tok_s) or rule.min_gain_tok_s < 0
        or not math.isfinite(rule.max_model_overhead_seconds) or rule.max_model_overhead_seconds <= 0
        or any(not 1 <= rule.pick <= campaign.budget for campaign in campaigns)
        or len({campaign.id for campaign in campaigns}) != len(campaigns)
    ):
        raise ValueError("invalid fixed-budget prediction evaluation")

    manifest = {
        "rule": asdict(rule),
        "incumbent": asdict(incumbent),
        "challenger": asdict(challenger),
        "stock": asdict(stock),
        "campaigns": [{
            "id": campaign.id,
            "source_sha256": campaign.source_sha256,
            "seed": campaign.seed,
            "feature_schema": campaign.feature_schema,
            "candidate_order": [asdict(candidate) for candidate in campaign.candidate_order],
            "stock_order": campaign.stock_order,
            "warmup": campaign.warmup,
            "budget": campaign.budget,
            "target_tok_s": campaign.target,
            "stages": campaign.stages,
        } for campaign in campaigns],
    }
    manifest_sha256 = digest_of(manifest)
    comparisons = []
    independent = set()
    guardrails = set()
    for campaign in campaigns:
        before = run(campaign, registry, incumbent, stock=stock, fallback=stock)
        after = run(campaign, registry, challenger, stock=stock, fallback=stock)
        baseline = before["best_passing_curve"][rule.pick - 1]
        improvement = after["best_passing_curve"][rule.pick - 1]
        gain = improvement - baseline if baseline is not None and improvement is not None else None
        held_out = campaign.source_sha256 in rule.independent_source_sha256s
        if held_out:
            independent.add(campaign.source_sha256)
            if before["fallbacks"] or after["fallbacks"]:
                guardrails.add("fallback used")
            if gain is None or gain <= rule.min_gain_tok_s:
                guardrails.add("pick-budget throughput gain did not exceed threshold")
            if any(after["failures"][kind] > count for kind, count in before["failures"].items()):
                guardrails.add("challenger increased failures")
            if after["model_overhead_seconds"] > rule.max_model_overhead_seconds:
                guardrails.add("challenger exceeded model overhead allowance")
        comparisons.append({
            "campaign_id": campaign.id, "held_out": held_out, "gain_tok_s": gain,
            "incumbent": before, "challenger": after,
        })

    if len(independent) < rule.min_independent_campaigns:
        guardrails.add("insufficient independent held-out campaigns")
    return {
        "schema": "factory.prediction-evaluation/1",
        "manifest": manifest,
        "manifest_sha256": manifest_sha256,
        "independent_campaign_count": len(independent),
        "action": "keep" if guardrails else "swap",
        "reasons": sorted(guardrails) or ["predeclared throughput threshold and guardrails met"],
        "comparisons": comparisons,
    }

"""Generate a prediction CC from an immutable archive's released warm-up prefix."""

from __future__ import annotations

import argparse
import json
import math
from dataclasses import asdict
from pathlib import Path

from .prediction import Observation, Snapshot, default_registry, digest_of, validate_observation
from .prediction_archives import q2, run6
from .prediction_tree import TreeDefinition, register, registration
from .scheduler import select_prediction

SCHEMA = "factory.prediction-proposal/1"
MIN_TRAIN = 4
MIN_FOLDS = 2
MAX_PREFIX = 16
MIN_FORECAST_ERROR = 0.05
DEFINITIONS = (
    TreeDefinition(trees=8, max_depth=1, min_leaf=1, feature_fraction="all"),
    TreeDefinition(trees=8, max_depth=2, min_leaf=1, feature_fraction="all"),
    TreeDefinition(trees=8, max_depth=3, min_leaf=1, feature_fraction="half"),
    TreeDefinition(trees=8, max_depth=3, min_leaf=2, feature_fraction="half"),
)


def _forecast(registry, pin, candidate, prefix, campaign_id, seed):
    snapshot = Snapshot(
        campaign_id=campaign_id, budget=len(prefix) + 1, policy=pin,
        candidates=(candidate,), observations=prefix, seed=seed, stock_order=(candidate.id,),
    )
    forecast = select_prediction(snapshot, registry).forecast
    if forecast is None:
        raise ValueError("Prediction discovery requires a finite incumbent and challenger forecast")
    return forecast


def discover(
    observations: tuple[Observation, ...],
    *,
    feature_schema: tuple[str, ...],
    campaign_id: str,
    source_sha256: str,
    seed: int,
) -> dict:
    """Measure chronological forecast errors and synthesize one executable definition.

    The caller supplies only already released receipts. There is no archive reader,
    candidate menu, release callback, target or evaluation result in the author input.
    """
    if not 0 < len(observations) <= MAX_PREFIX:
        raise ValueError("Prediction discovery requires a bounded released prefix")
    if len({obs.candidate.id for obs in observations}) != len(observations):
        raise ValueError("Prediction discovery requires unique released settings")
    passing = []
    for position, obs in enumerate(observations, 1):
        validate_observation(obs)
        if len(obs.candidate.features) != len(feature_schema):
            raise ValueError("Prediction discovery observation differs from the feature schema")
        if obs.parity is True:
            passing.append((position, obs))
    if len(passing) < MIN_TRAIN + MIN_FOLDS:
        raise ValueError("Prediction discovery needs at least six released parity-passing observations")

    registry = default_registry()
    incumbent = registry.pin("additive")
    development = {
        "campaign_id": campaign_id, "archive_sha256": source_sha256, "seed": seed,
        "feature_schema": feature_schema,
        "released": [{"candidate_id": obs.candidate.id, "receipt_sha256": obs.receipt_digest,
                      "parity": obs.parity, "status": obs.status} for obs in observations],
    }
    folds = []
    for position, held in passing[MIN_TRAIN:]:
        prior = observations[:position - 1]
        forecast = _forecast(registry, incumbent, held.candidate, prior, campaign_id, seed + position)
        folds.append({
            "pick": position, "candidate_id": held.candidate.id, "observed_tok_s": held.speed,
            "incumbent_forecast_tok_s": forecast,
            "incumbent_relative_error": abs(forecast - held.speed) / held.speed,
        })
    worst = max(folds, key=lambda row: row["incumbent_relative_error"])
    mean_error = math.fsum(row["incumbent_relative_error"] for row in folds) / len(folds)
    diagnosis = {
        "incumbent": asdict(incumbent), "metric": "chronological mean absolute percentage forecast error",
        "material_error_threshold": MIN_FORECAST_ERROR,
        "mean_relative_error": mean_error, "largest_miss": worst, "folds": folds,
    }
    body = {"schema": SCHEMA, "development": development, "diagnosis": diagnosis}
    if worst["incumbent_relative_error"] < MIN_FORECAST_ERROR:
        result = {**body, "action": "retain", "reason": "No material additive forecast miss in the released prefix"}
        return {**result, "proposal_sha256": digest_of(result)}

    trials = []
    for definition in DEFINITIONS:
        pin, manifest = registration(definition)
        entry = {"pin": asdict(pin), "manifest": manifest}
        register(registry, entry)
        errors = []
        for position, held in passing[MIN_TRAIN:]:
            forecast = _forecast(registry, pin, held.candidate, observations[:position - 1],
                                 campaign_id, seed + position)
            errors.append(abs(forecast - held.speed) / held.speed)
        trials.append((math.fsum(errors) / len(folds), entry))
    error, selected = min(trials, key=lambda result: round(result[0], 12))
    result = {
        **body, "action": "propose", "registration": selected,
        "reason": "The Additive ridge incurs material forecast error on the released prefix. A tree can split on "
                  "feature thresholds and express conditional effects absent from its additive fit. The cause "
                  "of the observed miss remains unverified.",
        "hypothesis": "At the same fixed pick budget, the tree ensemble reaches higher best parity-passing "
                      "decode throughput. A tie or loss refutes improvement in the tested comparison.",
        "selection": {
            "rule": "Lowest chronological mean relative error on the released prefix, ties use declaration order",
            "selected_mean_relative_error": error,
            "trials": [{"mean_relative_error": score, **entry["manifest"]["definition"],
                        "revision": entry["pin"]["revision"]} for score, entry in trials],
        },
    }
    return {**result, "proposal_sha256": digest_of(result)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixture", choices=("run6", "q2"))
    parser.add_argument("source", type=Path)
    parser.add_argument("sha256")
    parser.add_argument("--seed", type=int, default=6)
    parser.add_argument("--warmup", type=int, default=8)
    parser.add_argument("--warmup-order", choices=("archive", "seeded"), default="seeded")
    args = parser.parse_args()
    options = {"seed": args.seed, "warmup": args.warmup}
    if args.fixture == "run6":
        campaign = run6(args.source, args.sha256, **options)
    else:
        campaign = q2(args.source, args.sha256, warmup_order=args.warmup_order, **options)
    proposal = discover(
        tuple(campaign.release(cid) for cid in campaign.warmup), feature_schema=campaign.feature_schema,
        campaign_id=campaign.id, source_sha256=campaign.source_sha256, seed=campaign.seed,
    )
    print(json.dumps(proposal, allow_nan=False, separators=(",", ":")))


if __name__ == "__main__":
    main()

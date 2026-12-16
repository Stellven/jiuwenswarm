"""Select a campaign-approved predictor from comparable, already released results."""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from importlib.util import find_spec
from pathlib import Path

from .prediction import (
    AdapterUnavailable, AdaptiveDecision, ModelChoice, ModelInput,
    _bounded, _number, digest_of, snapshot_document,
)
from .prediction_models import _file_digest
from .scheduler import select_prediction

MAX_FOLDS = 3
MIN_TRAINING = 2
MIN_FOLDS = 2
MIN_GAIN = 0.02
METHOD_TIMEOUT_S = 6
METHODS = ("additive", "quadratic_ridge", "stock", "botorch", "tabpfn")
DEPENDENCIES = {
    "additive": ("numpy",),
    "quadratic_ridge": ("numpy",),
    "stock": (),
    "botorch": ("numpy", "torch", "botorch", "gpytorch", "scipy"),
    "tabpfn": ("numpy", "torch", "tabpfn", "sklearn", "scipy"),
}


@dataclass(frozen=True)
class ForecastFolds:
    adapter: object

    def __call__(self, requests):
        return [self.adapter(request) for request in requests]


def _runtime_gaps(methods, checkpoint, checkpoint_sha256):
    gaps = {}
    for method in methods:
        missing = [module for module in DEPENDENCIES[method] if find_spec(module) is None]
        if missing:
            gaps[method] = "Missing runtime dependencies: " + ", ".join(missing)
        elif method == "tabpfn" and checkpoint is None:
            gaps[method] = "Requires a pinned local TabPFN checkpoint"
        elif method == "tabpfn":
            try:
                if _file_digest(checkpoint) != checkpoint_sha256:
                    gaps[method] = "TabPFN checkpoint digest mismatch"
            except OSError:
                gaps[method] = "Pinned TabPFN checkpoint is unreadable"
    return gaps


def _relative_error(estimate, actual):
    # Symmetric relative error is bounded even when a forecast is near zero.
    scale = max(abs(estimate), actual)
    estimate, actual = estimate / scale, actual / scale
    return round(2 * abs(estimate - actual) / (abs(estimate) + actual), 12)


def _forecast_errors(model, requests, targets, timeout_s):
    choices = _bounded(ForecastFolds(model), requests, timeout_s)
    if len(choices) != len(targets) or any(
        not isinstance(choice, ModelChoice) or choice.index != 0 or not _number(choice.forecast)
        for choice in choices
    ):
        raise AdapterUnavailable("Predictor did not return one finite forecast per held-out observation")
    return [
        _relative_error(choice.forecast, row.speed)
        for choice, row in zip(choices, targets, strict=True)
    ]


def _rank_methods(methods, incumbent, errors):
    if incumbent not in errors:
        ranked = sorted(errors, key=lambda method: sum(errors[method]))
        return (*ranked, *(method for method in methods if method not in errors))
    baseline = errors[incumbent]
    challengers = []
    for method in methods:
        if method == incumbent or method not in errors:
            continue
        challenger = errors[method]
        gain = (sum(baseline) - sum(challenger)) / len(baseline)
        wins = sum(test < control for test, control in zip(challenger, baseline, strict=True))
        if gain >= MIN_GAIN and wins > len(baseline) / 2:
            challengers.append(method)
    challengers.sort(key=lambda method: sum(errors[method]))
    return (*challengers, incumbent, *(method for method in methods if method not in {*challengers, incumbent}))


def _requires_snapshot(_):
    raise AdapterUnavailable("Adaptive selection requires the enrolled campaign snapshot")


class AdaptivePrediction:
    """Apply a fixed comparison rule to a frozen allowlist of native predictors."""

    def __init__(self, registry, methods, incumbent, *, checkpoint, checkpoint_sha256):
        self.policies = {method: registry.pin(method) for method in methods}
        self.incumbent = incumbent
        self.unavailable = _runtime_gaps(methods, checkpoint, checkpoint_sha256)
        self.rule = {
            "name": "chronological_passing_forecast_replay",
            "error": "symmetric_relative_absolute_error",
            "max_folds": MAX_FOLDS,
            "min_folds": MIN_FOLDS,
            "min_training": MIN_TRAINING,
            "min_mean_gain": MIN_GAIN,
            "must_win_majority": True,
        }
        self.pin = registry.add("adaptive", digest_of({
            "source_sha256": _file_digest(Path(__file__)),
            "policies": [asdict(pin) for pin in self.policies.values()],
            "incumbent": incumbent,
            "rule": self.rule,
            "method_timeout_s": METHOD_TIMEOUT_S,
        }), _requires_snapshot)

    def qualify(self):
        # Fixture checks promotion and tie behavior before the private controller enrolls.
        errors = {"control": [0.4, 0.4, 0.4], "challenger": [0.1, 0.2, 0.3], "tied": [0.4, 0.4, 0.4]}
        methods = tuple(errors)
        outcome = _rank_methods(methods, "control", errors)
        if outcome != ("challenger", "control", "tied"):
            raise ValueError("Adaptive comparison fixture did not retain the incumbent on tied evidence")
        return digest_of({"pin": asdict(self.pin), "input": errors, "outcome": outcome})

    def select(self, snapshot, registry, *, timeout_s):
        observed = snapshot.observations
        passing = tuple(row for row in observed if row.status == "measured" and row.parity)
        fold_start = max(MIN_TRAINING, len(passing) - MAX_FOLDS)
        targets = passing[fold_start:]
        requests = tuple(ModelInput(
            tuple(row.candidate.features for row in passing[:index]),
            tuple(row.speed for row in passing[:index]),
            (target.candidate.features,),
            snapshot.seed,
        ) for index, target in enumerate(targets, start=fold_start))
        errors = {}
        unavailable = dict(self.unavailable)
        limit = min(timeout_s, METHOD_TIMEOUT_S)
        if len(targets) >= MIN_FOLDS:
            for method, pin in self.policies.items():
                if method == "stock" or method in unavailable:
                    continue
                try:
                    errors[method] = _forecast_errors(registry.model(pin).adapter, requests, targets, limit)
                except AdapterUnavailable as exc:
                    unavailable[method] = str(exc)
        methods = tuple(method for method in self.policies if method not in unavailable)
        incumbent = self.incumbent
        if incumbent is None or incumbent not in methods:
            incumbent = next((method for method in methods if method != "stock"), None)
        if not targets and "stock" in methods and len(passing) < MIN_TRAINING:
            # Earn the minimum prefix using the declared exploration order.
            order = ("stock", *(method for method in methods if method != "stock"))
        elif errors:
            order = _rank_methods(methods, incumbent, errors)
        else:
            order = (*((incumbent,) if incumbent is not None else ()),
                     *(method for method in methods if method != incumbent))
        for method in order:
            child = replace(snapshot, policy=self.policies[method])
            try:
                decision = select_prediction(child, registry, timeout_s=limit)
            except AdapterUnavailable as exc:
                unavailable[method] = str(exc)
            else:
                break
        else:
            raise AdapterUnavailable("No campaign-approved predictor is available: " + str(unavailable))

        if method == "stock":
            reason = "Stock exploration order used with insufficient or unavailable forecasts"
        elif method not in errors:
            reason = "Use the approved forecast policy until enough prior outcomes support comparison"
        elif method == incumbent:
            reason = "Retain incumbent. No available challenger clears the paired forecast rule"
        elif incumbent in errors and order.index(method) < order.index(incumbent):
            reason = "Challenger improved paired forecast error on the released prefix"
        elif incumbent in errors:
            reason = "Use the best available approved method after a selection failure"
        else:
            reason = "Lowest mean paired forecast error among available predictors"
        strategy = {
            "schema": "factory.engine-prediction-strategy/1",
            "controller": asdict(self.pin),
            "policy": asdict(decision.pin),
            "approved_policies": [asdict(pin) for pin in self.policies.values()],
            "requested_incumbent": self.incumbent,
            "incumbent": incumbent,
            "rule": self.rule,
            "reason": reason,
            "prior_receipts": [row.receipt_digest for row in observed],
            "passing_count": len(passing),
            "folds": [
                {"report_sha256": target.receipt_digest, "training_count": index}
                for index, target in enumerate(targets, start=fold_start)
            ] if errors else [],
            "policy_errors": {name: {"fold_errors": values, "mean_error": round(sum(values) / len(values), 12)}
                              for name, values in errors.items()},
            "unavailable": unavailable,
            "candidate_id": decision.candidate.id,
            "policy_snapshot_digest": decision.snapshot_digest,
        }
        return AdaptiveDecision(
            decision.candidate, decision.pin, digest_of(snapshot_document(snapshot)), decision.forecast,
            decision.score, decision.reason, decision.fallback_reason, strategy=strategy,
        )

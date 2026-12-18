"""Private engine campaign adapter for the Scheduler's prediction CC."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from contextlib import closing, contextmanager
from dataclasses import asdict
from importlib.metadata import PackageNotFoundError
from pathlib import Path

from .prediction import (
    AdapterUnavailable, AdaptiveDecision, CampaignContext, Candidate, Observation, Snapshot, _digest, _id,
    decision_document, default_registry, digest_of, snapshot_document, validate_observation, validate_snapshot,
)
from .prediction_adaptive import AdaptivePrediction, METHODS
from .prediction_admission import HumanApproval, PredictionAdmissions, activation_subject
from .prediction_campaign import PredictionCampaign
from .prediction_models import _file_digest
from .engine_generation import DOMAINS, TUNING
from .scheduler import engine_recipe_choices, open_prediction_campaign, select_prediction


MODES = ("ngram-mod", "ngram-simple", "ngram-map-k")
FEATURE_SCHEMA = {
    "version": 3,
    "columns": ("flash_attention", "speculation_disabled", *MODES, "batch_div_8", "lookup_div_32", "exact", *TUNING),
    "runtime_domains": {axis: DOMAINS[axis] for axis in TUNING},
}
WORKER_TIMEOUT = 30
ENROLLMENTS = """
CREATE TABLE IF NOT EXISTS engine_prediction_enrollment (
    campaign_id TEXT PRIMARY KEY,
    snapshot_digest TEXT NOT NULL,
    grant_digest TEXT NOT NULL UNIQUE,
    approval_id TEXT NOT NULL UNIQUE,
    ready INTEGER NOT NULL DEFAULT 0 CHECK (ready IN (0, 1))
)
"""


def _candidate(recipe, executable):
    engine_recipe_choices(recipe)
    speculation = recipe["speculation"]
    mode = speculation["mode"] if speculation else None
    tuning = (speculation or {}).get("tuning", {})
    features = (
        int(recipe["flash_attention"]), int(speculation is None),
        *(int(mode == label) for label in MODES),
        speculation["batch"] / 8 if speculation else 0,
        speculation["lookup"] / 32 if speculation else 0,
        int(speculation["exact"]) if speculation else 0,
        *(tuning.get(axis, DOMAINS[axis][0]) / max(DOMAINS[axis]) for axis in TUNING),
    )
    digest = digest_of({"executable_sha256": executable, "recipe": recipe})
    return Candidate(digest, features, digest)


def _observation(row, executable):
    if not isinstance(row, dict) or row.get("executable_sha256", executable) != executable:
        raise ValueError("Observation executable differs from the frozen engine")
    outcome = Observation(
        _candidate(row["recipe"], executable), row.get("status", "measured"), row["report_sha256"],
        row.get("tok_s"), row.get("correct"),
    )
    validate_observation(outcome)
    return outcome


def _adaptive_context(request):
    from . import prediction_ridge

    methods = request["methods"]
    incumbent = request.get("incumbent_method")
    if (not isinstance(methods, list) or not 2 <= len(methods) <= len(METHODS)
            or any(method not in METHODS for method in methods) or len(set(methods)) != len(methods)
            or incumbent is not None and incumbent not in methods):
        raise ValueError("Adaptive prediction requires an ordered list of distinct, supported methods and an approved incumbent")
    checkpoint = os.getenv("RSI_TABPFN_CHECKPOINT") if "tabpfn" in methods else None
    checkpoint_sha256 = os.getenv("RSI_TABPFN_CHECKPOINT_SHA256") if checkpoint else None
    registry = default_registry(categorical_dims=(0, 1, 2, 3, 4, 7), checkpoint=checkpoint,
                                checkpoint_sha256=checkpoint_sha256)
    if "quadratic_ridge" in methods:
        try:
            prediction_ridge.register(registry)
        except PackageNotFoundError:
            # Pin the source and missing dependency without changing the qualified engine adapter.
            registry.add("quadratic_ridge", digest_of({
                "numpy": None, "source_sha256": _file_digest(prediction_ridge.__file__),
            }), prediction_ridge.choose)
    adaptive = AdaptivePrediction(registry, methods, incumbent, checkpoint=checkpoint,
                                  checkpoint_sha256=checkpoint_sha256)
    return registry, adaptive


def _context(request):
    database = Path(request["database"])
    if not database.is_absolute():
        raise ValueError("Engine prediction database must be an absolute path")
    grant_scope = request["campaign_id"]
    executable = request["executable_sha256"]
    history, recipes, budget = (request[key] for key in ("history", "recipes", "budget"))
    if (not _id(grant_scope) or not _digest(executable) or not isinstance(history, list)
            or not isinstance(recipes, list) or type(budget) is not int or not 1 <= budget <= len(recipes)):
        raise ValueError("Engine prediction requires a pinned executable, eligible menu, history and new-job budget")
    menu = tuple(_candidate(recipe, executable) for recipe in recipes)
    observations = tuple(_observation(row, executable) for row in history)
    if {row.candidate.id for row in observations}.intersection(candidate.id for candidate in menu):
        raise ValueError("Engine prediction menu contains a previously measured or attempted recipe")
    registry, adaptive = _adaptive_context(request) if "methods" in request else (default_registry(), None)
    policy = adaptive.pin if adaptive is not None else registry.pin("additive")
    snapshot = Snapshot(
        grant_scope, budget + len(observations), policy, menu, observations,
        request.get("seed", 0), tuple(row.id for row in menu),
        context=CampaignContext(request["case_id"], request["plan_digest"], digest_of(FEATURE_SCHEMA)),
    )
    validate_snapshot(snapshot)
    return database, snapshot, registry, adaptive, dict(zip((row.id for row in menu), recipes, strict=True))


def _validate_grant(request):
    grant = request.get("grant")
    matching = ("campaign_id", "case_id", "plan_digest", "budget")
    method_key = "methods" if "methods" in request else "method"
    expected = request["methods"] if method_key == "methods" else "additive"
    if (not isinstance(grant, dict) or grant.keys() != {*matching, "approval_id", "operator_id", method_key}
            or grant[method_key] != expected or not _id(grant["approval_id"]) or not _id(grant["operator_id"])
            or type(grant["budget"]) is not int or any(grant[key] != request[key] for key in matching)):
        raise ValueError("Exact human approval for this campaign, methods, plan and new-job budget is required")
    return grant


@contextmanager
def _transaction(database):
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        yield connection


def _enrollment(connection, campaign_id):
    return connection.execute(
        "SELECT snapshot_digest, grant_digest, approval_id, ready FROM engine_prediction_enrollment "
        "WHERE campaign_id = ?", (campaign_id,),
    ).fetchone()


def _qualify(snapshot, registry):
    """Check the frozen adapter's ridge forecast on an independent numeric fixture."""
    from .prediction import ModelInput

    model = registry.model(snapshot.policy)
    result = model.adapter(ModelInput(((0,), (1,)), (100, 110), ((2,), (3,)), 0))
    forecast_expected = 113.33333333333333
    if result.index != 1 or abs(result.forecast - forecast_expected) > 1e-10:
        raise ValueError("Additive adapter disagrees with the independent ridge qualification fixture")
    return digest_of({"policy": asdict(snapshot.policy), "input": {"x": [0, 1], "y": [100, 110], "z": [2, 3]},
                      "index": result.index, "forecast": result.forecast, "reason": result.reason})


def _open(database, snapshot, registry, adaptive):
    admissions = PredictionAdmissions(database, isolated=True)
    options = {"admissions": admissions, "scope": f"engine/{snapshot.campaign_id}",
               "boundary_number": 0, "timeout_s": WORKER_TIMEOUT}
    if adaptive is not None:
        return PredictionCampaign(database, snapshot, registry, selector=adaptive.select, **options)
    return open_prediction_campaign(database, snapshot, registry, **options)


def _enroll(request, database, snapshot, registry, adaptive, snapshot_digest):
    grant = _validate_grant(request)
    grant_digest = digest_of(grant)
    campaign_id = snapshot.campaign_id
    identity = (snapshot_digest, grant_digest, grant["approval_id"])
    with _transaction(database) as connection:
        connection.execute(ENROLLMENTS)
        enrolled = _enrollment(connection, campaign_id)
        if enrolled is None:
            connection.execute("INSERT INTO engine_prediction_enrollment VALUES (?, ?, ?, ?, 0)",
                               (campaign_id, *identity))
        elif enrolled[:3] != identity:
            raise ValueError("Engine prediction campaign already has a different plan or approval")
        elif enrolled[3]:
            return

    admissions = PredictionAdmissions(database, isolated=True)
    pin = snapshot.policy
    scope = f"engine/{campaign_id}"
    qualification = adaptive.qualify() if adaptive is not None else _qualify(snapshot, registry)
    approvals = [
        HumanApproval(digest_of([grant["approval_id"], action]), grant["operator_id"], action, scope, pin, evidence)
        for action, evidence in (
            ("admit", qualification), ("activate", activation_subject(scope, 0, pin, None)),
        )
    ]
    admissions.qualify(pin, qualification)
    admissions.admit(scope, pin, approvals[0])
    admissions.activate(scope, 0, pin, expected_previous=None, approval=approvals[1])
    _open(database, snapshot, registry, adaptive)
    with _transaction(database) as connection:
        connection.execute("UPDATE engine_prediction_enrollment SET ready = 1 WHERE campaign_id = ?", (campaign_id,))


def _require_enrollment(database, campaign_id, snapshot_digest):
    if not database.is_file():
        raise ValueError("Engine prediction campaign requires prior human-approved enrollment")
    uri = database.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        has_table = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'engine_prediction_enrollment'"
        ).fetchone()
        enrolled = _enrollment(connection, campaign_id) if has_table else None
    if enrolled is None or not enrolled[3]:
        raise ValueError("Engine prediction campaign requires prior human-approved enrollment")
    if enrolled[0] != snapshot_digest:
        raise ValueError("Engine prediction inputs differ from the frozen enrollment")


def _response(reservation, menu):
    decision = reservation.decision
    observation = reservation.observation
    result = {
        "request_id": reservation.request_id, "recipe": menu[decision.candidate.id],
        "decision_digest": reservation.decision_digest, "policy": asdict(decision.pin),
        "forecast": decision.forecast, "score": decision.score, "reason": decision.reason,
        "fallback_reason": decision.fallback_reason, "snapshot_digest": decision.snapshot_digest,
        "observation": None if observation is None else {
            "report_sha256": observation.receipt_digest, "tok_s": observation.speed,
            "correct": observation.parity, "status": observation.status,
        },
    }
    if isinstance(decision, AdaptiveDecision):
        result.update(strategy=decision.strategy, strategy_digest=digest_of(decision.strategy))
    return result


def replay_prediction(snapshot, *, strategy=None):
    """Recompute a saved Scheduler choice without reading or changing the campaign journal."""
    if strategy is None:
        if snapshot.policy.method == "adaptive":
            raise ValueError("Adaptive replay requires the recorded strategy")
        return select_prediction(snapshot, default_registry(), timeout_s=WORKER_TIMEOUT)
    if not isinstance(strategy, dict) or strategy.get("schema") != "factory.engine-prediction-strategy/1":
        raise ValueError("Invalid adaptive strategy document")
    registry, adaptive = _adaptive_context({
        "methods": [policy["method"] for policy in strategy["approved_policies"]],
        "incumbent_method": strategy["requested_incumbent"],
    })
    if adaptive.pin != snapshot.policy:
        raise ValueError("Adaptive replay controller disagrees with the frozen snapshot")
    return adaptive.select(snapshot, registry, timeout_s=WORKER_TIMEOUT)


def handle(request):
    if not isinstance(request, dict) or request.get("action") not in ("enroll", "recommend", "reserve", "record", "verify"):
        raise ValueError("Engine prediction action must be enroll, recommend, reserve, record or verify")
    action = request["action"]
    database, snapshot, registry, adaptive, menu = _context(request)
    snapshot_digest = digest_of(snapshot_document(snapshot))
    result = {"action": action, "campaign_id": snapshot.campaign_id}
    if action == "enroll":
        _enroll(request, database, snapshot, registry, adaptive, snapshot_digest)
        result.update(policy=asdict(snapshot.policy), snapshot_digest=snapshot_digest,
                      plan_digest=snapshot.context.plan_digest, budget=request["budget"])
        if adaptive is not None:
            result["policies"] = [asdict(pin) for pin in adaptive.policies.values()]
        return result

    _require_enrollment(database, snapshot.campaign_id, snapshot_digest)
    campaign = _open(database, snapshot, registry, adaptive)
    request_id = request["request_id"]
    if not _id(request_id):
        raise ValueError("Prediction reservation needs a stable request ID")
    strategy_digest = request.get("strategy_digest")
    if adaptive is not None and action == "reserve" and not _digest(strategy_digest):
        raise ValueError("Adaptive reservation requires the selected strategy digest")
    if action == "recommend":
        if adaptive is None:
            raise ValueError("Policy recommendations require an enrolled adaptive campaign")
        reservation = campaign.preview(request_id)
    elif action == "reserve":
        reservation = campaign.reserve(request_id, strategy_digest=strategy_digest)
    elif action == "record":
        reservation = campaign.record(request_id, request["decision_digest"],
                                      _observation(request, request["executable_sha256"]))
    else:
        saved = campaign.decision_snapshot(request_id)
        reservation = campaign.reserve(request_id)
        replayed = replay_prediction(saved, strategy=getattr(reservation.decision, "strategy", None))
        if (replayed != reservation.decision or digest_of(decision_document(replayed)) != reservation.decision_digest
                or request.get("decision_digest", reservation.decision_digest) != reservation.decision_digest
                or strategy_digest is not None and (not isinstance(replayed, AdaptiveDecision)
                                                     or strategy_digest != digest_of(replayed.strategy))):
            raise ValueError("Replayed prediction does not match the reserved choice")
        result["verified"] = True
    return {**result, **_response(reservation, menu)}


def main():
    try:
        answer = handle(json.load(sys.stdin))
    except (AdapterUnavailable, KeyError, TypeError, ValueError, OSError, sqlite3.Error) as exc:
        print(json.dumps({"error": str(exc)}))
        return 1
    print(json.dumps(answer, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

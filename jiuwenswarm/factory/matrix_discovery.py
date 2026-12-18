"""Released matrix evidence -> RSI author brief -> independent isolated trial screening."""
from __future__ import annotations

import json
import sys
from dataclasses import asdict, replace
from pathlib import Path

try:
    from . import cc_factory_program, matrix_program, prediction_replay
    from . import matrix_prediction_models as batch
    from .matrix_prediction import FEATURE_SCHEMA, IDENTITY_BINS, NUMERIC_BINS
    from .prediction import (
        AdapterUnavailable, ModelInput, Snapshot, _bounded, _digest, _id, _observation_from_dict,
        default_registry, digest_of, validate_snapshot,
    )
    from .prediction_models import _file_digest, _runtime
    from .prediction_replay import Campaign, EvaluationRule, compare
    from .scheduler import select_prediction
except ImportError as exc:
    if __name__ != "__main__":
        raise
    print(json.dumps({"status": "error", "error": str(exc)[:512]}))
    raise SystemExit(1) from exc

WIDTH = len(FEATURE_SCHEMA["dimensions"]) * (IDENTITY_BINS + NUMERIC_BINS)
TIMEOUT = 20
SCHEMA = "factory.matrix-prediction-cc/1"


class CandidateRejected(ValueError):
    """The sealed author definition completed screening with a negative outcome."""


def _history(context, limit=None):
    raw = context["history"][:limit]
    if not 5 <= len(raw) <= 128 or not _id(context["case_id"]):
        raise ValueError("Expected a case and 5 to 128 released matrix observations")
    comparison = raw[0]["comparison_digest"]
    if not _digest(comparison) or any(row["comparison_digest"] != comparison for row in raw):
        raise ValueError("Mixed matrix comparison digests")
    observations = tuple(_observation_from_dict(row) for row in raw)
    if any(len(row.candidate.features) != WIDTH for row in observations):
        raise ValueError("History differs from the native matrix feature schema")
    seed = context.get("seed", 0)
    if type(seed) is not int or not 0 <= seed <= (2**32 - 129) // 100:
        raise ValueError("Seed outside the deterministic replay range")
    validate_snapshot(Snapshot(context["campaign_id"], len(raw), default_registry().pin("stock"),
                               (), observations, seed, ()))
    # JSON numbers may round-trip through Node as integers. Canonicalize after
    # validation so booleans never become valid numeric evidence.
    return tuple(replace(row, candidate=replace(row.candidate, features=tuple(map(float, row.candidate.features))),
                         speed=float(row.speed) if row.speed is not None else None)
                 for row in observations), comparison


def _brief(packet):
    case_id, campaign_id, comparison, seed, prefix = packet
    passing = tuple(row for row in prefix if row.parity)
    if len(passing) < 3:
        return {"status": "insufficient_evidence", "reason": "Need three passing prefix observations"}
    errors = []
    for index in range(max(2, len(passing) - 4), len(passing)):
        held = passing[index]
        request = ModelInput(tuple(row.candidate.features for row in passing[:index]),
                             tuple(row.speed for row in passing[:index]), (held.candidate.features,), seed)
        forecasts = {name: fit(request).forecasts[0] for name, fit in matrix_program.FORECASTS.items()}
        errors.append({"receipt_sha256": held.receipt_digest, "passing_training_count": index,
                       "measured_tok_s": held.speed, "forecasts_tok_s": forecasts,
                       "additive_error_tok_s": forecasts["additive"] - held.speed})
    brief = {"schema": "factory.matrix-author-brief/1", "case_id": case_id, "campaign_id": campaign_id,
             "comparison_digest": comparison, "seed": seed, "released_count": len(prefix),
             "passing_count": len(passing), "prefix_sha256": digest_of([asdict(row) for row in prefix]),
             "chronological_errors": errors, "grammar": matrix_program.GRAMMAR}
    return {"status": "ready", "brief": brief, "brief_sha256": digest_of(brief)}


def _screen(packet):
    """Evaluator owns the later observations. Only the chosen result enters each arm."""
    rows, split, seed, campaign_id, definition = packet
    registry = default_registry()
    adapter = matrix_program.ForecastProgram(definition)
    pin = registry.add(matrix_program.METHOD, digest_of(definition), adapter)
    candidates = tuple(row.candidate for row in rows)
    order = tuple(row.id for row in candidates)
    outcomes = {row.candidate.id: row for row in rows}
    passing = [row for row in rows[:split] if row.parity]
    fixture = Snapshot(campaign_id, len(rows), pin, candidates[split:], (), seed, order)
    cold = select_prediction(fixture, registry)
    fit = Snapshot(campaign_id, len(rows), pin, candidates[split:], rows[:split], seed, order)
    first = select_prediction(fit, registry)
    if (cold.candidate != candidates[split] or cold.forecast is not None or first.forecast is None
            or first != select_prediction(fit, registry)):
        raise ValueError("Prediction CC failed cold or repeated fitted selection")
    budget = split + (len(rows) - split) // 2
    target = max(row.speed for row in passing)
    campaign = Campaign(campaign_id, digest_of([asdict(row) for row in rows]),
                        (digest_of(FEATURE_SCHEMA),), seed, candidates, order, order[:split],
                        budget, target, outcomes.__getitem__)
    report = compare((campaign,), registry, registry.pin("additive"), pin, stock=registry.pin("stock"),
                     rule=EvaluationRule(budget, 0, 1, TIMEOUT))
    comparison = report["comparisons"][0]
    summary = {"evidence_class": "developmental_released_suffix", "action": report["action"],
               "reasons": report["reasons"], "warmup_count": split, "budget": budget,
               "gain_tok_s": comparison["gain_tok_s"], "manifest_sha256": report["manifest_sha256"],
               "technical_sha256": digest_of([asdict(cold), asdict(first)])}
    for name in ("incumbent", "challenger"):
        arm = comparison[name]
        if arm["fallbacks"]:
            raise ValueError("Screening cannot qualify a fallback selection")
        summary[name] = {
            "policy": arm["initial_policy"], "failures": arm["failures"],
            "best_passing_tok_s": arm["best_passing_curve"][-1],
            "picks": [event["decision"]["candidate"]["id"] for event in arm["events"][split:]],
            "decision_sha256": [digest_of(event["decision"]) for event in arm["events"][split:]],
        }
    return summary


def _screen_worker(packet):
    try:
        return _screen(packet)
    except (ValueError, AdapterUnavailable, ArithmeticError) as exc:
        # Explicitly distinguish a completed negative check from a dead worker.
        return {"status": "rejected", "error": str(exc)[:512]}


def _provenance(rows, context, origin):
    return {"schema": SCHEMA, "history_count": len(rows),
            "case_id": context["case_id"], "origin_campaign_id": origin, "seed": context.get("seed", 0),
            "history_sha256": digest_of([asdict(row) for row in rows]),
            "runtime": _runtime(("numpy",)), "feature_schema_sha256": digest_of(FEATURE_SCHEMA),
            "sources": {Path(path).name: _file_digest(path) for path in (
                __file__, matrix_program.__file__, cc_factory_program.__file__,
                batch.__file__, prediction_replay.__file__,
            )}}


def handle(request):
    action, context = request["action"], request["prediction_context"]
    if action not in ("prepare", "qualify"):
        raise ValueError("Expected prepare or qualify")
    if len(context["history"]) < 5:
        return {"status": "insufficient_evidence", "reason": "Need five released matrix observations"}
    rows, comparison = _history(context)
    seed, campaign = context.get("seed", 0), context["campaign_id"]
    split = len(rows) - min(8, max(2, len(rows) // 3))
    prepared = _bounded(_brief, (context["case_id"], campaign, comparison, seed, rows[:split]), TIMEOUT)
    if action == "prepare" or prepared["status"] != "ready":
        return prepared
    if request["brief_sha256"] != prepared["brief_sha256"] or not _digest(request["author_sha256"]):
        raise ValueError("Changed author brief or missing author provenance")
    definition = request["definition"]
    try:
        matrix_program.validate(definition)
    except (ValueError, TypeError, KeyError, RecursionError) as exc:
        raise CandidateRejected(str(exc)) from exc
    summary = _bounded(_screen_worker, (rows, split, seed, campaign, definition), TIMEOUT)
    if summary.get("status") == "rejected":
        raise CandidateRejected(summary["error"])
    candidate = {**_provenance(rows, context, campaign), "author_sha256": request["author_sha256"],
                 "brief_sha256": prepared["brief_sha256"], "definition": definition,
                 "comparison_sha256": digest_of(summary)}
    return {"status": "qualified_for_isolated_trial", "comparison": summary,
            "candidate": {**candidate, "revision": digest_of(candidate)}}


def register(context, registry):
    candidate = context["generated_candidate"]
    count = candidate["history_count"]
    if type(count) is not int or not 5 <= count <= len(context["history"]):
        raise ValueError("Missing original qualification history")
    rows, _ = _history(context, count)
    expected = _provenance(rows, context, candidate["origin_campaign_id"])
    keys = ("definition", "brief_sha256", "author_sha256", "comparison_sha256")
    if not all(_digest(candidate[k]) for k in keys[1:]):
        raise ValueError("Incomplete qualification provenance")
    expected.update({k: candidate[k] for k in keys})
    if candidate != {**expected, "revision": digest_of(expected)}:
        raise ValueError("Prediction CC differs from the sealed definition, environment or history")
    matrix_program.validate(candidate["definition"])
    return registry.add(matrix_program.METHOD, candidate["revision"],
                        matrix_program.ForecastProgram(candidate["definition"]))


def verify_enrollment(context):
    candidate = context["generated_candidate"]
    # Replay the original comparison in its authoring campaign. The new scope and
    # campaign are separately bound by the matrix enrollment subject.
    context = {**context, "campaign_id": candidate["origin_campaign_id"],
               "history": context["history"][:candidate["history_count"]]}
    result = handle({"action": "qualify", "prediction_context": context, **candidate})
    if result.get("candidate") != candidate:
        raise ValueError("Prediction CC qualification replay differs from the sealed evidence")
    return candidate["comparison_sha256"]


def main():
    try:
        print(json.dumps(handle(json.load(sys.stdin)), allow_nan=False))
    except CandidateRejected as exc:
        print(json.dumps({"status": "rejected", "code": "screen_rejected", "error": str(exc)[:512]}))
        return 1
    except (KeyError, ValueError, TypeError, RecursionError) as exc:
        print(json.dumps({"status": "rejected", "error": str(exc)[:512]}))
        return 1
    except (AdapterUnavailable, ImportError, OSError) as exc:
        print(json.dumps({"status": "error", "error": str(exc)[:512]}))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

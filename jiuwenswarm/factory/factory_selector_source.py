"""Read the exact approved selector implementation and decision without refitting."""
from contextlib import closing
from dataclasses import asdict
from hashlib import sha256
import inspect
import json
from pathlib import Path
import sqlite3
import sys

from . import matrix_prediction, matrix_prediction_models, prediction_adaptive
from .prediction import digest_of


def _source(module, *members):
    path = Path(module.__file__).resolve(strict=True)
    snippets = []
    for member in members:
        lines, start = inspect.getsourcelines(member)
        snippets.append({"symbol": member.__qualname__, "line": start, "source": "".join(lines).strip()})
    return {"path": "jiuwenswarm/factory/" + path.name,
            "sha256": sha256(path.read_bytes()).hexdigest(), "excerpts": snippets}


def _trace(strategy, observations):
    rule = strategy["rule"]
    passing = [row for row in observations if row["status"] == "measured" and row["parity"] is True]
    fold_start = max(rule["min_training"], len(passing) - rule["max_folds"])
    folds = [{"report_sha256": row["receipt_digest"], "training_count": index}
             for index, row in enumerate(passing[fold_start:], start=fold_start)]
    errors = {name: value["fold_errors"] for name, value in strategy["policy_errors"].items()}
    if (strategy["passing_count"] != len(passing) or strategy["folds"] != (folds if errors else [])
            or strategy["prior_receipts"] != [row["receipt_digest"] for row in observations]
            or any(len(values) != len(folds) for values in errors.values())):
        raise ValueError("Selector replay trace differs from the frozen chronological observations")
    incumbent = strategy["incumbent"]
    baseline = errors.get(incumbent)
    comparisons = []
    if baseline:
        for method, values in errors.items():
            if method == incumbent:
                continue
            gain = (sum(baseline) - sum(values)) / len(baseline)
            wins = sum(challenger < control for challenger, control in zip(values, baseline, strict=True))
            comparisons.append({"challenger": method, "incumbent": incumbent, "challenger_errors": values,
                                "incumbent_errors": baseline, "mean_gain": gain, "strict_fold_wins": wins,
                                "fold_count": len(baseline), "min_mean_gain": rule["min_mean_gain"],
                                "required_wins": len(baseline) // 2 + 1,
                                "gain_met": gain >= rule["min_mean_gain"],
                                "majority_met": wins > len(baseline) / 2,
                                "admissible": gain >= rule["min_mean_gain"] and wins > len(baseline) / 2})
    return {"rule": rule, "comparisons": comparisons, "folds": strategy["folds"],
            "reason": strategy["reason"], "requested_incumbent": strategy["requested_incumbent"],
            "replay_scope": "Chronological held-out forecast errors on prior passing observations. This comparison did not run new physical jobs.",
            "prior_rows": [{"candidate_id": row["candidate"]["id"], "receipt_sha256": row["receipt_digest"],
                            "status": row["status"], "parity": row["parity"], "tok_s": row["speed"]}
                           for row in observations], "passing_count": len(passing)}


def inspect_decision(context, *, approval_subject, boundary, decision_sha256, case_id):
    if context["case_id"] != case_id or type(boundary) is not int or boundary < 0:
        raise ValueError("Selector source lookup needs the enrolled case and boundary")
    path = Path(context["database"])
    if not path.is_absolute():
        raise ValueError("Selector database must be the enrolled absolute path")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        active = db.execute(
            "SELECT method,revision FROM prediction_activations WHERE scope=? AND boundary<=? "
            "ORDER BY boundary DESC LIMIT 1", (context["scope"], boundary)).fetchone()
        approval = db.execute("SELECT approval_subject FROM matrix_prediction_campaign WHERE scope=?",
                              (context["scope"],)).fetchone()
        row = db.execute("SELECT subject,decision FROM matrix_prediction_boundary WHERE scope=? AND boundary=?",
                         (context["scope"], boundary)).fetchone()
    if not active or not row or approval != (approval_subject,):
        return {"status": "unavailable", "reason": "No authenticated native activation and decision for this boundary."}
    model = matrix_prediction.MatrixPrediction({**context, "boundary_number": boundary}, action="prepare")
    controller = asdict(model.pin)
    if dict(zip(("method", "revision"), active)) != controller or context["expected_policy"] != controller:
        return {"status": "unavailable", "reason": "Retained source bytes do not reproduce the activated selector controller."}
    subject, raw = row
    receipt = json.loads(raw)
    strategy = receipt["strategy"]
    approved = [asdict(pin) for pin in model.adaptive.policies.values()]
    if (receipt["decision_digest"] != decision_sha256
            or digest_of({key: value for key, value in receipt.items() if key != "decision_digest"}) != decision_sha256
            or receipt["subject_sha256"] != subject or receipt["boundary"]["boundary_number"] != boundary
            or receipt["boundary"]["snapshot"]["context"]["case_id"] != case_id
            or strategy["controller"] != controller or strategy["approved_policies"] != approved
            or strategy["policy"] not in approved or strategy["rule"] != model.adaptive.rule):
        raise ValueError("Requested selector decision differs from the immutable native boundary")
    if len(receipt["boundary"]["snapshot"]["observations"]) > 128:
        return {"status": "unavailable", "reason": "The native chronology exceeds the bounded selector-source owner payload."}
    trace = _trace(strategy, receipt["boundary"]["snapshot"]["observations"])
    return {"status": "verified", "schema": "rsi.factory-selector-source/1", "case_id": case_id,
            "decision_sha256": decision_sha256, "boundary_number": boundary, "controller": controller,
            "approved_policies": approved, "effective_policy": strategy["policy"],
            "sources": [_source(matrix_prediction, matrix_prediction.MatrixPrediction._fit),
                        _source(prediction_adaptive, prediction_adaptive._relative_error,
                                prediction_adaptive._forecast_errors, prediction_adaptive._rank_methods),
                        _source(matrix_prediction_models)],
            "trace": trace}


def main():
    packet = json.loads(sys.stdin.buffer.read(2 * 1024 * 1024))
    print(json.dumps(inspect_decision(**packet), allow_nan=False))


if __name__ == "__main__":
    main()

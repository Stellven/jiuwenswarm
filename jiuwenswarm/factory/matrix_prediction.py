"""Fit a human-approved prediction policy over the Factory's eligible full CDR menu."""
from __future__ import annotations

import json
import math
import sqlite3
import sys
from contextlib import closing, contextmanager
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path

from .engine_prediction import WORKER_TIMEOUT
from .prediction import (
    AdapterUnavailable, CampaignContext, Candidate, ModelInput, PolicyPin,
    Snapshot, _bounded, _digest, _id, _number, _observation_from_dict, digest_of,
    snapshot_document, validate_snapshot,
)
from . import matrix_prediction_models as batch
from .prediction_adaptive import (
    MAX_FOLDS, MIN_FOLDS, MIN_TRAINING, METHOD_TIMEOUT_S, _forecast_errors, _rank_methods,
)
from .prediction_admission import HumanApproval, PredictionAdmissions, activation_subject
from .variant_matrix import _slot_dimension

# Feature hashing keeps columns stable as later waves add or remove sealed options.
# Separate axis blocks prevent one kind of option from aliasing another kind.
IDENTITY_BINS = 32
NUMERIC_BINS = 16
FEATURE_SCHEMA = {
    "schema": "factory.matrix-features/1", "dimensions": "CDR",
    "identity_bins": IDENTITY_BINS, "numeric_bins": NUMERIC_BINS,
    "encoding": "per-axis signed SHA-256 hashes of sealed categorical options and numeric field paths",
    "numeric_sources": ["identity", "prediction_inputs", "launch_flags", "env_flags"],
    "normalization": "signed log1p magnitude divided by eight; booleans as zero or one",
}
ENROLLMENT = """
CREATE TABLE IF NOT EXISTS matrix_prediction_campaign (
    scope TEXT PRIMARY KEY,
    approval_subject TEXT NOT NULL,
    grant_digest TEXT NOT NULL,
    grant_id TEXT UNIQUE NOT NULL
)
"""
BOUNDARIES = """
CREATE TABLE IF NOT EXISTS matrix_prediction_boundary (
    scope TEXT NOT NULL,
    boundary INTEGER NOT NULL,
    subject TEXT NOT NULL,
    dispatch_count INTEGER NOT NULL,
    decision TEXT NOT NULL,
    PRIMARY KEY(scope, boundary)
)
"""


def option_seal(slot, option):
    return {
        "dimension": _slot_dimension(slot), "slot": slot.name, "cc_id": slot.cc_id,
        "cc_release": slot.cc_release, "option": option.name, "owned_paths": slot.owned_paths,
        "patch_sha256": sha256(option.patch).hexdigest() if option.patch else None,
        "identity": dict(option.matrix_identity),
        "env_flags": dict(option.env_flags), "launch_flags": dict(option.launch_flags),
        "prediction_inputs": dict(option.prediction_inputs), "tactics": option.tactic_ids,
        "traits": option.cdr_traits, "requires": option.requires_traits,
        "conflicts": option.conflicts_with_traits, "gate_policy": option.gate_policy,
    }


def numeric_fields(value, path=(), *, parse_strings=False):
    """Read only launch-time values, keeping each numeric value tied to its field path."""
    if isinstance(value, dict):
        for key, item in sorted(value.items()):
            yield from numeric_fields(item, (*path, key), parse_strings=parse_strings)
    elif isinstance(value, (tuple, list)):
        for index, item in enumerate(value):
            yield from numeric_fields(item, (*path, index), parse_strings=parse_strings)
    elif type(value) is bool:
        yield path, float(value)
    elif _number(value):
        yield path, math.copysign(math.log1p(abs(value)) / 8, value)
    elif parse_strings and isinstance(value, str):
        try:
            number = float(value)
        except ValueError:
            return
        if math.isfinite(number):
            yield path, math.copysign(math.log1p(abs(number)) / 8, number)


def feature_bucket(digest, bins):
    return int(digest[:8], 16) % bins, 1 if int(digest[8], 16) % 2 else -1


def candidate_row(combo, comparison_digest):
    """Seal complete launch identities independently of display IDs and menu order."""
    width = IDENTITY_BINS + NUMERIC_BINS
    features = [0.0] * (len(FEATURE_SCHEMA["dimensions"]) * width)
    seals = []
    for slot, option in sorted(combo.selections, key=lambda pair: pair[0].name):
        seal = option_seal(slot, option)
        seals.append(seal)
        offset = width * FEATURE_SCHEMA["dimensions"].index(seal["dimension"])
        index, sign = feature_bucket(digest_of(seal), IDENTITY_BINS)
        features[offset + index] += sign
        for field in FEATURE_SCHEMA["numeric_sources"]:
            values = numeric_fields(seal[field], parse_strings=field in ("launch_flags", "env_flags"))
            for path, value in values:
                index, sign = feature_bucket(digest_of([slot.name, field, path]), NUMERIC_BINS)
                features[offset + IDENTITY_BINS + index] += value * sign
    digest = digest_of({"comparison_digest": comparison_digest, "sealed_options": seals})
    return Candidate(digest, tuple(features), digest), seals


@contextmanager
def _transaction(path):
    with closing(sqlite3.connect(path, timeout=60)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        yield db


class MatrixPrediction:
    """Trusted host boundary for qualification, admission, and reproducible plan selection."""

    def __init__(self, context, *, action="select", grant=None):
        self.context = context
        self.action = action
        self.grant = grant
        if action not in ("prepare", "enroll", "select"):
            raise ValueError("Invalid matrix prediction operation")
        self.path = Path(context["database"])
        self.scope = context["scope"]
        self.number = context["boundary_number"]
        self.start = context.get("approval_start_boundary", self.number)
        self.end = context.get("approval_end_boundary", self.number)
        self.observations = tuple(_observation_from_dict(row) for row in context["history"])
        self.attempted_ids = {row.candidate.id for row in self.observations}
        if (not self.path.is_absolute() or not _id(self.scope) or type(self.number) is not int or self.number < 0
                or not _id(context["campaign_id"]) or not _id(context["case_id"])
                or not _digest(context["workload_digest"])
                or type(self.start) is not int or type(self.end) is not int
                or not 0 <= self.start <= self.number <= self.end):
            raise ValueError("Matrix prediction requires an absolute journal, case, workload digest and planning boundary")
        # Use the same approved methods, fallback order and paired replay as the engine controller.
        self.registry, self.adaptive = batch.adaptive_context(context)
        # The controller pin binds its child methods. The matrix pin also binds the feature
        # contract and implementation because an engine-runtime admission is a different scope.
        self.pin = PolicyPin("matrix_adaptive", digest_of({
            "controller": asdict(self.adaptive.pin), "feature_schema": FEATURE_SCHEMA,
            "source_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
            "batch_source_sha256": sha256(Path(batch.__file__).read_bytes()).hexdigest(),
        }))
        expected = context.get("expected_policy")
        if action == "select" and (expected is None or PolicyPin(**expected) != self.pin):
            raise ValueError("Requested matrix prediction differs from the approved exact policy")
        self.preparation = None

    def _comparison(self, target_profile, base_commit):
        return digest_of({
            "workload_digest": self.context["workload_digest"], "case_id": self.context["case_id"],
            "target_profile": target_profile, "base_commit": base_commit, "feature_schema": FEATURE_SCHEMA,
        })
    def attempted(self, combo, *, target_profile, base_commit):
        if not self.attempted_ids:
            return False
        candidate, _ = candidate_row(combo, self._comparison(target_profile, base_commit))
        return candidate.id in self.attempted_ids

    def __call__(self, *, anchors, ranked, choose, target_profile, base_commit, budget, slots):
        if not _id(target_profile) or not _id(base_commit) or budget < 1:
            raise ValueError("Prediction requires a pinned source base, target and positive delivery budget")
        comparison = self._comparison(target_profile, base_commit)
        if any(row.get("comparison_digest") != comparison for row in self.context["history"]):
            raise ValueError("Matrix history differs from the frozen workload, source base or target")
        max_dispatch = self.context.get("max_new_dispatch", budget)
        if type(max_dispatch) is not int or max_dispatch < 1:
            raise ValueError("Matrix approval requires a positive maximum new dispatch count")
        approval = {
            "scope": self.scope, "campaign_id": self.context["campaign_id"], "policy": asdict(self.pin),
            "comparison_digest": comparison, "boundaries": [self.start, self.end],
            "allowed_options_sha256": digest_of(sorted(
                digest_of(option_seal(slot, option)) for slot in slots for option in slot.options
            )),
            "max_new_dispatch": max_dispatch,
        }
        if "generated_candidate" in self.context:
            approval["isolated_trial"] = self.context["generated_candidate"]
            approval["seed"] = self.context.get("seed", 0)
        approval_subject = digest_of(approval)
        menu, candidates, ids = [], [], {}
        for affinity, native, combo in [*((None, None, combo) for combo in anchors), *ranked]:
            candidate, seals = candidate_row(combo, comparison)
            candidates.append(candidate)
            ids[tuple(combo.choices.items())] = candidate.id
            menu.append({
                "candidate": asdict(candidate), "choices": combo.choices, "sealed_options": seals,
                "native_forecast_tok_s": native if native is None or math.isfinite(native) else None,
                "native_priority": affinity, "anchor": affinity is None,
            })
        def selected_ids(scores):
            selected = (*anchors, *choose(self._acquisition(ids, scores)))
            return [ids[tuple(combo.choices.items())] for combo in selected]

        native_ids = selected_ids({})
        boundary = {
            "comparison_digest": comparison, "feature_schema": FEATURE_SCHEMA,
            "base_commit": base_commit, "target_profile": target_profile,
            "workload_digest": self.context["workload_digest"], "deliveries_budget": budget,
            "scope": self.scope, "boundary_number": self.number, "menu": menu,
            "approval": approval, "approval_subject_sha256": approval_subject,
            "native_selected_ids": native_ids,
        }
        snapshot = Snapshot(
            self.context["campaign_id"], budget + len(self.observations), self.adaptive.pin,
            tuple(candidates), self.observations, self.context.get("seed", 0), tuple(ids.values()),
            context=CampaignContext(self.context["case_id"], digest_of(boundary), digest_of(FEATURE_SCHEMA)),
            decision_id=str(self.number),
        )
        validate_snapshot(snapshot)
        payload = {**boundary, "snapshot": snapshot_document(snapshot), "policy": asdict(self.pin)}
        subject = digest_of(payload)
        self.preparation = {"subject_sha256": approval_subject, "snapshot_sha256": subject,
                            "policy": asdict(self.pin)}
        if self.action == "enroll":
            self._enroll(approval_subject)
        if self.action != "select":
            return None, self._receipt(payload, subject, {}, None, native_ids)
        receipt = self._select(snapshot, payload, subject, selected_ids)
        return self._acquisition(ids, receipt["scores"]), receipt

    @staticmethod
    def _acquisition(ids, scores):
        if not scores:
            return None
        def ordering(cid):
            entry = scores[cid]
            value = entry["acquisition"]
            return round(entry["forecast_tok_s"] if value is None else value, 8)
        return {key: ordering(cid) for key, cid in ids.items()}

    def _enroll(self, subject):
        grant = self.grant
        if (not isinstance(grant, dict) or set(grant) != {"approval_id", "operator_id", "subject_sha256"}
                or not _id(grant["approval_id"]) or not _id(grant["operator_id"]) or grant["subject_sha256"] != subject):
            raise ValueError("Exact human approval of the matrix policy, option pool and campaign limits is required")
        evidence = {"adaptive": self.adaptive.qualify(), "matrix_policy": asdict(self.pin)}
        if "generated_candidate" in self.context:
            from .matrix_discovery import verify_enrollment

            evidence["isolated_screening_sha256"] = verify_enrollment(self.context)
        admissions = PredictionAdmissions(self.path, isolated=True)
        identity = (subject, digest_of(grant), grant["approval_id"])
        with _transaction(self.path) as db:
            db.execute(ENROLLMENT)
            db.execute(BOUNDARIES)
            row = db.execute(
                "SELECT approval_subject, grant_digest, grant_id FROM matrix_prediction_campaign WHERE scope = ?",
                (self.scope,),
            ).fetchone()
            if row is None:
                db.execute("INSERT INTO matrix_prediction_campaign VALUES (?, ?, ?, ?)",
                           (self.scope, *identity))
            elif row != identity:
                raise ValueError("Matrix campaign already has different approval inputs")
        previous = admissions.pin_for_boundary(self.scope, self.start - 1) if self.start else None
        if previous == self.pin:
            return
        qualification = digest_of(evidence)
        admit = HumanApproval(digest_of([self.scope, asdict(self.pin), "admit"]), grant["operator_id"],
                              "admit", self.scope, self.pin, qualification)
        admissions.qualify(self.pin, qualification)
        admissions.admit(self.scope, self.pin, admit)
        activation = activation_subject(self.scope, self.start, self.pin, previous)
        approve_activation = HumanApproval(digest_of([grant["approval_id"], "activate"]), grant["operator_id"],
                                           "activate", self.scope, self.pin, activation)
        admissions.activate(self.scope, self.start, self.pin, expected_previous=previous, approval=approve_activation)

    def _select(self, snapshot, payload, subject, selected_ids):
        if not self.path.is_file():
            raise ValueError("Matrix prediction requires prior human-approved enrollment")
        approval_subject = payload["approval_subject_sha256"]

        def check_grant(db):
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'matrix_prediction_campaign'").fetchone():
                raise ValueError("Matrix prediction requires prior human-approved enrollment")
            ready = db.execute("SELECT approval_subject FROM matrix_prediction_campaign WHERE scope = ?",
                               (self.scope,)).fetchone()
            if ready is None or ready[0] != approval_subject:
                raise ValueError("Matrix inputs differ from the bounded human-approved campaign")

        with closing(sqlite3.connect(self.path)) as db:
            check_grant(db)
        PredictionAdmissions(self.path, isolated=True).pin_for_boundary(self.scope, self.number, expected=self.pin)
        with _transaction(self.path) as db:
            check_grant(db)
            prior = db.execute(
                "SELECT subject, decision FROM matrix_prediction_boundary WHERE scope = ? AND boundary = ?",
                (self.scope, self.number),
            ).fetchone()
            if prior is not None:
                if prior[0] != subject:
                    raise ValueError("Matrix inputs differ from the frozen planning boundary")
                return json.loads(prior[1])
            prior_count, planned_count = db.execute(
                "SELECT coalesce(sum(dispatch_count), 0), count(*) FROM matrix_prediction_boundary WHERE scope = ?",
                (self.scope,),
            ).fetchone()
            if self.number != self.start + planned_count:
                raise ValueError("Matrix campaign boundaries must open in their approved order")
            if planned_count:
                last = json.loads(db.execute(
                    "SELECT decision FROM matrix_prediction_boundary WHERE scope = ? AND boundary = ?",
                    (self.scope, self.number - 1),
                ).fetchone()[0])
                before = last["boundary"]["snapshot"]["observations"]
                current = payload["snapshot"]["observations"]
                if digest_of(current[:len(before)]) != digest_of(before):
                    raise ValueError("Matrix history must retain the previous released chronology")
                if set(last["selected_candidate_ids"]) - self.attempted_ids:
                    raise ValueError("Matrix planning requires terminal releases for the previous selected jobs")
            scores, strategy = self._fit(snapshot)
            selected = selected_ids(scores)
            new_dispatches = len(set(selected) - self.attempted_ids)
            if prior_count + new_dispatches > payload["approval"]["max_new_dispatch"]:
                raise ValueError("Matrix new dispatches would exceed the human-approved campaign budget")
            receipt = self._receipt(payload, subject, scores, strategy, selected)
            serialized = json.dumps(receipt, sort_keys=True, allow_nan=False)
            db.execute("INSERT INTO matrix_prediction_boundary VALUES (?, ?, ?, ?, ?)",
                       (self.scope, self.number, subject, new_dispatches, serialized))
        return json.loads(serialized)

    def _fit(self, snapshot):
        if not snapshot.candidates:
            return {}, {"reason": "Native admission produced no eligible choices"}
        passing = tuple(row for row in snapshot.observations if row.status == "measured" and row.parity)
        fold_start = max(MIN_TRAINING, len(passing) - MAX_FOLDS)
        targets = passing[fold_start:]
        requests = tuple(ModelInput(
            tuple(row.candidate.features for row in passing[:index]),
            tuple(row.speed for row in passing[:index]),
            (target.candidate.features,), snapshot.seed,
        ) for index, target in enumerate(targets, start=fold_start))
        errors, unavailable = {}, dict(self.adaptive.unavailable)
        timeout = min(METHOD_TIMEOUT_S, WORKER_TIMEOUT)
        if len(targets) >= MIN_FOLDS:
            for method, pin in self.adaptive.policies.items():
                if method != "stock" and method not in unavailable:
                    try:
                        errors[method] = _forecast_errors(self.registry.model(pin).adapter, requests, targets, timeout)
                    except AdapterUnavailable as exc:
                        unavailable[method] = str(exc)

        methods = tuple(method for method in self.adaptive.policies if method not in unavailable)
        incumbent = self.adaptive.incumbent
        if incumbent not in methods:
            incumbent = next((method for method in methods if method != "stock"), None)
        if len(passing) < MIN_TRAINING and "stock" in methods:
            order = ("stock", *(method for method in methods if method != "stock"))
        elif errors:
            order = _rank_methods(methods, incumbent, errors)
        else:
            order = (*((incumbent,) if incumbent is not None else ()), *(m for m in methods if m != incumbent))

        if "rsi_generated" in order and self.adaptive.incumbent != "rsi_generated":
            declared = self.adaptive.incumbent
            if declared not in errors or order.index("rsi_generated") > order.index(declared):
                # Without a successful comparison against the declared incumbent, the
                # generated candidate is not a fallback for a missing or failed fit.
                order = tuple(method for method in order if method != "rsi_generated")

        scores = {}
        for method in order:
            if method == "stock":
                reason = ("Approved Stock policy uses native matrix ranking" if incumbent == "stock"
                          else "Approved Stock fallback retains native matrix ranking")
                break
            try:
                scores = self._forecast_matrix(snapshot, method, passing, timeout)
            except AdapterUnavailable as exc:
                unavailable[method] = str(exc)
            else:
                reason = "Fitted the highest-ranked available approved method on released passing observations"
                break
        else:
            raise AdapterUnavailable("No campaign-approved matrix predictor is available: " + str(unavailable))

        return scores, {
            "schema": "factory.matrix-prediction-strategy/1",
            "controller": asdict(self.pin), "policy": asdict(self.adaptive.policies[method]),
            "approved_policies": [asdict(pin) for pin in self.adaptive.policies.values()],
            "requested_incumbent": self.adaptive.incumbent, "incumbent": incumbent,
            "rule": self.adaptive.rule, "reason": reason, "passing_count": len(passing),
            "prior_receipts": [row.receipt_digest for row in snapshot.observations],
            "folds": [
                {"report_sha256": target.receipt_digest, "training_count": index}
                for index, target in enumerate(targets, start=fold_start)
            ] if errors else [],
            "policy_errors": {name: {"fold_errors": values, "mean_error": round(sum(values) / len(values), 12)}
                              for name, values in errors.items()},
            "unavailable": unavailable,
            "ranking_objective": "log_expected_improvement" if method == "botorch"
            else "parity_passing_decode_tok_s" if scores else "native",
        }

    def _forecast_matrix(self, snapshot, method, training, timeout):
        from functools import partial

        if len(training) < MIN_TRAINING:
            raise AdapterUnavailable("Matrix forecast requires two released parity-passing observations")
        features = tuple(candidate.features for candidate in snapshot.candidates)
        request = ModelInput(
            tuple(row.candidate.features for row in training), tuple(row.speed for row in training),
            features, snapshot.seed,
        )
        adapter = self.registry.model(self.adaptive.policies[method]).adapter
        score = partial(batch.score_matrix, method, method_adapter=adapter)
        answer = _bounded(score, request, timeout)
        if (not isinstance(answer, batch.ModelScores) or len(answer.forecasts) != len(features)
                or not all(_number(value) for value in answer.forecasts)
                or answer.acquisition is not None and (
                    len(answer.acquisition) != len(features) or not all(map(_number, answer.acquisition))
                )):
            raise AdapterUnavailable("Pinned method did not supply finite forecasts for the full matrix")
        return {
            candidate.id: {
                "forecast_tok_s": answer.forecasts[i],
                "acquisition": None if answer.acquisition is None else answer.acquisition[i],
            }
            for i, candidate in enumerate(snapshot.candidates)
        }

    @staticmethod
    def _receipt(payload, subject, scores, strategy, selected):
        receipt = {
            "schema": "factory.matrix-prediction/1", "boundary": payload, "subject_sha256": subject,
            "scores": scores, "strategy": strategy, "selected_candidate_ids": selected,
        }
        return {**receipt, "decision_digest": digest_of(receipt)}


def _dispatch(request, ranker):
    from . import scheduler_direct, taskgraph
    from .scheduler import matrix_wave_options
    from .store import Store, NotFound

    factory = request["factory"]
    selection = request["selection"]
    home = Path(factory["home"])
    task_id, node_id = factory["task_id"], factory["node_id"]
    if not home.is_absolute() or node_id != "combine_cdr":
        raise ValueError("Matrix dispatch requires an absolute Factory home and the combine_cdr node")
    target = selection.get("target_profile") or "bluezone-sm89"
    budget = selection.get("max_combos")
    constraints = {**matrix_wave_options(selection), "deliveries_per_run": 32 if budget is None else budget}
    if type(constraints["deliveries_per_run"]) is not int or constraints["deliveries_per_run"] < 1:
        raise ValueError("Matrix dispatch requires a positive delivery budget")
    slots = selection["slots"]
    with Store(home) as host:
        try:
            task = host.get_task(task_id)
        except NotFound:
            task = host.create_task({
                "task_id": task_id, "objective": "Plan sealed matrix deliveries", "target": target,
                "constraints": constraints,
            })
        if task["target"] != target or any(task["constraints"].get(k) != v for k, v in constraints.items()):
            raise ValueError("Matrix dispatch target or constraints differ from the Factory task")
        graph = taskgraph.plan_get(host, task_id)
        if graph["rev"] == 0:
            # The external operations planner supplied this one-node matrix plan.
            patch = {"add": [{"node_id": node_id, "kind": "integrate", "title": "Select sealed CDR wave",
                              "capability": "scheduler.select_cdr_wave.select_wave"}]}
            with host._transaction():
                graph = taskgraph._apply_patch(host, task_id, patch, 0, 0, seed=True, planner="operations.matrix")
        taskgraph.dispatch_precondition(host, task_id, node_id)
        node = next(node for node in graph["nodes"] if node["node_id"] == node_id)
        if (node["kind"] != "integrate"
                or node["capability"] != "scheduler.select_cdr_wave.select_wave"):
            raise ValueError("Factory task does not bind combine_cdr to the native CDR selector")
        scheduler_direct.bind_direct_matrix_prediction(
            host, task_id, node_id, context=ranker.context if ranker is not None else None,
            slots=slots, selection={key: value for key, value in selection.items() if key != "slots"},
        )
        result = scheduler_direct.execute_direct_node(host, task_id, node)
        report = json.loads(Path(result["report_path"]).read_text(encoding="utf-8"))
        heatmap = json.loads(Path(result["heatmap_path"]).read_text(encoding="utf-8"))
    return {
        "direct": result, "cdr_report": report, "heatmap": heatmap, "telemetry": report["funnel"],
        "selected": [{"choices": row["choices"]} for row in report["matrix"]],
        "verification": {"done": True, "checks": result["checks"]},
    }


def handle(request):
    from .ccs.cdr_wave_selector.run import select_wave, verify

    action = request["action"]
    context = request.get("prediction_context")
    if action not in ("prepare", "enroll", "select", "dispatch") or context is None and action in ("prepare", "enroll"):
        raise ValueError("Matrix prediction action must be prepare, enroll, select or dispatch")
    ranker_action = "select" if action == "dispatch" else action
    ranker = MatrixPrediction(context, action=ranker_action, grant=request.get("grant")) if context is not None else None
    if action == "dispatch":
        return _dispatch(request, ranker)
    selection = request["selection"]
    result = select_wave(selection, matrix_prediction=ranker)
    verification = verify({
        "selected": result["selected"], "max_combos": selection.get("max_combos"),
        "expected_anchor": selection.get("expected_anchor"),
    })
    if not verification["done"]:
        raise ValueError(f"Matrix selection failed the native checker: {verification['checks']}")
    if ranker is not None and ranker.preparation is None:
        raise ValueError("Matrix prediction requires a positive native planning budget")
    return {
        **result, "verification": verification,
        **(ranker.preparation if ranker is not None else {}),
    }


def main():
    try:
        print(json.dumps(handle(json.load(sys.stdin)), allow_nan=False))
    except (AdapterUnavailable, KeyError, TypeError, ValueError, OSError, sqlite3.Error) as exc:
        print(json.dumps({"error": str(exc)}))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace

import pytest

from jiuwenswarm.factory.prediction import (
    AdapterUnavailable,
    CampaignContext,
    Candidate,
    ModelChoice,
    Observation,
    Snapshot,
    default_registry,
    digest_of,
    snapshot_from_dict,
)
from jiuwenswarm.factory.prediction_admission import HumanApproval, PredictionAdmissions, activation_subject
from jiuwenswarm.factory.scheduler import open_prediction_campaign, select_prediction


def candidate(index):
    return Candidate(f"variant-{index}", (index,), digest_of({"can_build": index}))


def observation(row, speed=100, parity=True):
    return Observation(row, "measured", digest_of({"measured": row.id}), speed, parity)


def campaign(registry, *, method="stock", budget=5, history=(), fallback=None):
    return Snapshot("case-1", budget, registry.pin(method),
                    tuple(candidate(n) for n in range(5)), history, 17,
                    ("variant-3", "variant-2", "variant-1", "variant-0", "variant-4"), fallback,
                    CampaignContext("fixture-case", digest_of("fixture-plan"), digest_of("one integer column")))


def slow(_):
    import time

    time.sleep(3)
    return ModelChoice(0)


def activate(admissions, pin, boundary, previous=None):
    evidence = digest_of({"tested": pin.method})
    admissions.qualify(pin, evidence)
    admissions.admit("synthetic", pin, HumanApproval("admit-" + pin.method, "fixture-owner",
                                                   "admit", "synthetic", pin, evidence))
    subject = activation_subject("synthetic", boundary, pin, previous)
    admissions.activate("synthetic", boundary, pin, expected_previous=previous,
                        approval=HumanApproval("activate-" + pin.method, "fixture-owner",
                                               "activate", "synthetic", pin, subject))


def test_stock_preserves_queue_and_additive_refits_without_leaking_candidate_records():
    registry = default_registry()
    history = (observation(candidate(0), 90), observation(candidate(1), 100))
    snapshot = campaign(registry, history=history)
    assert select_prediction(snapshot, registry).candidate == candidate(3)
    additive = replace(snapshot, policy=registry.pin("additive"))
    choice = select_prediction(additive, registry)
    assert choice.candidate == candidate(4)
    assert choice.forecast == pytest.approx(106.66666667)
    assert choice == select_prediction(snapshot_from_dict(asdict(additive)), registry)

    inspected = []

    def custom(model_input):
        inspected.append(model_input)
        return ModelChoice(1, 101.0, 0.9, "Challenger deployed through registry")

    pin = registry.add("custom", digest_of("custom-v1"), custom)
    failed = observation(candidate(2), 1_000_000, parity=False)
    sealed = replace(snapshot, policy=pin, observations=(*history, failed))
    result = select_prediction(sealed, registry)
    assert result.candidate == candidate(4)
    assert result.pin == pin
    assert inspected[0].x == ((0,), (1,))
    assert inspected[0].y == (90, 100)
    assert inspected[0].candidates == ((3,), (4,))


@pytest.mark.parametrize("value", (ModelChoice(-1), ModelChoice(99), ModelChoice(False), ModelChoice(0, float("nan"))))
def test_invalid_worker_replies_use_an_explicit_stock_fallback(value):
    registry = default_registry()
    pin = registry.add("invalid", digest_of("invalid"), lambda request: value)
    snapshot = campaign(registry, method="invalid")
    with pytest.raises(AdapterUnavailable, match="invalid prediction output"):
        select_prediction(snapshot, registry)
    assert snapshot.policy == pin
    fallback = select_prediction(replace(snapshot, fallback=registry.pin("stock")), registry)
    assert fallback.candidate == candidate(3)
    assert fallback.pin == registry.pin("stock")
    assert "invalid prediction output" in fallback.fallback_reason


def test_scheduler_rejects_exhausted_budget_and_mismatched_candidate_pin():
    registry = default_registry()
    snapshot = campaign(registry, history=(observation(candidate(0)),), budget=1)
    with pytest.raises(ValueError, match="budget exhausted"):
        select_prediction(snapshot, registry)
    counterfeit = replace(candidate(0), features=(99,))
    snapshot = replace(snapshot, observations=(observation(counterfeit),), budget=5)
    with pytest.raises(ValueError, match="conflicts"):
        select_prediction(snapshot, registry)


def test_adapter_checkpoint_failure_and_worker_timeout_are_explicit(tmp_path):
    checkpoint = tmp_path / "test.ckpt"
    checkpoint.write_bytes(b"tampered")
    registry = default_registry(checkpoint=checkpoint, checkpoint_sha256=digest_of("original"))
    snapshot = campaign(registry, method="tabpfn", fallback=registry.pin("stock"))
    choice = select_prediction(snapshot, registry)
    assert choice.pin.method == "stock"
    assert "checkpoint digest mismatch" in choice.fallback_reason
    pin = registry.add("slow", digest_of("slow"), slow)
    choice = select_prediction(replace(snapshot, policy=pin), registry, timeout_s=0.75)
    assert choice.pin.method == "stock"
    assert "timed out" in choice.fallback_reason


def test_scheduler_reservation_fences_budget_and_reconstructs_after_restart(tmp_path):
    registry = default_registry()
    snapshot = campaign(registry, method="additive", budget=4,
                        history=(observation(candidate(0), 90), observation(candidate(1), 100)),
                        fallback=registry.pin("stock"))
    path = tmp_path / "prediction.sqlite"
    admissions = PredictionAdmissions(path, isolated=True)
    activate(admissions, registry.pin("additive"), 4)

    def reopen():
        return open_prediction_campaign(path, snapshot, registry, admissions=admissions,
                                        scope="synthetic", boundary_number=4, timeout_s=15)

    controller = reopen()
    with ThreadPoolExecutor(2) as executors:
        first, second = tuple(executors.map(controller.reserve, ("wave-3", "wave-3")))
    assert first == second
    assert first.decision.pin == registry.pin("additive")
    assert first.decision.candidate == candidate(4)
    assert select_prediction(controller.decision_snapshot("wave-3"), registry) == first.decision
    assert controller.decision_snapshot("wave-3").decision_id == "wave-3"
    with pytest.raises(ValueError, match="awaits its Lab receipt"):
        controller.reserve("wave-4")

    activate(admissions, registry.pin("stock"), 5, previous=registry.pin("additive"))
    controller = reopen()
    assert controller.reserve("wave-3") == first
    result = observation(first.decision.candidate, 178)
    with pytest.raises(ValueError, match="disagrees"):
        controller.record("wave-3", digest_of("wrong decision"), result)
    with pytest.raises(ValueError, match="disagrees"):
        controller.record("wave-3", first.decision_digest, observation(candidate(2)))
    saved = controller.record("wave-3", first.decision_digest, result)
    assert controller.record("wave-3", first.decision_digest, result) == saved
    assert reopen().reserve("wave-3").observation == result
    next_wave = reopen().reserve("wave-4")
    assert next_wave.decision.pin == registry.pin("additive")
    assert reopen().decision_snapshot("wave-4").observations == (*snapshot.observations, result)
    failure = Observation(next_wave.decision.candidate, "missing_measurement", digest_of("missing receipt"))
    controller.record("wave-4", next_wave.decision_digest, failure)
    with pytest.raises(ValueError, match="budget exhausted"):
        reopen().reserve("wave-5")
    with pytest.raises(ValueError, match="active planning pin"):
        open_prediction_campaign(tmp_path / "next.sqlite", replace(snapshot, campaign_id="case-2"),
                                 registry, admissions=admissions, scope="synthetic", boundary_number=5, timeout_s=15)

    next_snapshot = replace(snapshot, campaign_id="case-2", policy=registry.pin("stock"), fallback=None)
    future = open_prediction_campaign(path, next_snapshot, registry, admissions=admissions,
                                      scope="synthetic", boundary_number=5, timeout_s=15)
    assert future.reserve("case-2-wave-3").decision.pin == registry.pin("stock")

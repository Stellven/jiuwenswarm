"""Regression checks for independent replay and protected policy activation."""

from dataclasses import asdict, replace

import pytest

from jiuwenswarm.factory.prediction import Candidate, Observation, default_registry, digest_of
from jiuwenswarm.factory.prediction_admission import HumanApproval, PredictionAdmissions, activation_subject
from jiuwenswarm.factory.prediction_replay import Campaign, Checkpoints, EvaluationRule, compare, run
from jiuwenswarm.factory.prediction_ridge import register

SCOPE = "granite"


def _campaign():
    candidates = tuple(Candidate(str(n), (float(n),), digest_of(n)) for n in range(8))
    outcomes = {
        candidate.id: Observation(candidate, "measured", digest_of({"outcome": candidate.id}),
                                  float(candidate.id) + 1, candidate.id != "6")
        for candidate in candidates
    }

    def release(candidate_id):
        return outcomes[candidate_id]

    campaign = Campaign("development", digest_of("local-development"), ("width",), 6, candidates,
                        tuple(outcomes), ("0", "1"), 7, 8.0, release)
    return campaign, outcomes


def test_unreleased_results_cannot_affect_choice_and_failures_do_not_raise_curve():
    campaign, outcomes = _campaign()
    registry = default_registry()
    challenger, _ = register(registry)
    stock = registry.pin("stock")
    first = run(campaign, registry, challenger, stock=stock)
    third = first["events"][2]["decision"]["candidate"]["id"]
    assert {obs["candidate"]["id"] for obs in first["events"][2]["snapshot"]["observations"]} == {"0", "1"}
    outcomes[third] = replace(outcomes[third], speed=1000.0, parity=False)
    changed = run(campaign, registry, challenger, stock=stock)
    assert first["events"][2]["decision"] == changed["events"][2]["decision"]
    assert changed["events"][2]["best_passing_tok_s"] == 2.0
    assert changed["failures"]["parity_failure"] >= 1


def test_rotated_checkpoints_use_released_rows_and_keep_exact_ties():
    campaign, _ = _campaign()
    campaign = replace(campaign, stock_order=tuple(reversed(campaign.stock_order)))
    registry = default_registry()
    stock = registry.pin("stock")
    second_stock = registry.add("second_stock", digest_of("second-stock"), registry.model(stock).adapter)
    replay = run(campaign, registry, stock, stock=stock, review_policies=(second_stock,),
                 checkpoints=Checkpoints((4,), 2))
    review = replay["reviews"][0]
    assert review["action"] == "keep"
    assert review["selected"] == asdict(stock)
    assert review["scores"][stock.revision] == review["scores"][second_stock.revision]
    released = {e["observation"]["candidate"]["id"] for e in replay["events"][:4]}
    assert len(review["folds"]) == 8
    for fold in review["folds"]:
        train, test = set(fold["train"]), set(fold["held_out"])
        assert not train.intersection(test)
        assert train.union(test) == released
        for choice in fold["choices"].values():
            assert len(set(choice["picks"])) == 2
            assert set(choice["picks"]) <= test


def test_fixed_policy_comparison_keeps_incumbent_on_development_archive():
    campaign, _ = _campaign()
    registry = default_registry()
    challenger, _ = register(registry)
    stock = registry.pin("stock")
    evidence = compare(
        (campaign,), registry, stock, challenger, stock=stock,
        rule=EvaluationRule(4, 0.0, 1, 30.0),
    )
    comparison = evidence["comparisons"][0]
    assert evidence["action"] == "keep"
    assert evidence["reasons"] == ["insufficient independent held-out campaigns"]
    assert comparison["incumbent"]["warmup"] == comparison["challenger"]["warmup"]
    assert comparison["incumbent"]["budget"] == comparison["challenger"]["budget"] == campaign.budget
    assert comparison["incumbent"]["target_status"] == "miss_at_budget"
    warm_hit = run(replace(campaign, target=2), registry, stock, stock=stock)
    assert warm_hit["first_target_pick"] == 2
    assert warm_hit["target_status"] == "warmup_hit"


def test_admission_requires_human_approval_and_activation_applies_forward(tmp_path):
    registry = default_registry()
    stock = registry.pin("stock")
    challenger, _ = register(registry)
    path = tmp_path / "factory.sqlite"
    admissions = PredictionAdmissions(path, isolated=True)
    assert admissions.pin_for_boundary(SCOPE, 0) is None

    def admit(pin):
        qualification = digest_of({"qualified_revision": pin.revision})
        admissions.qualify(pin, qualification)
        approval = HumanApproval(f"admission-{pin.method}", "operator-test-fixture", "admit", SCOPE, pin, qualification)
        with pytest.raises(ValueError, match="human"):
            admissions.admit(SCOPE, pin, replace(approval, operator_id=""))
        admissions.admit(SCOPE, pin, approval)

    def activate(pin, boundary, previous):
        approval = HumanApproval(
            f"activation-{boundary}", "operator-test-fixture", "activate", SCOPE, pin,
            activation_subject(SCOPE, boundary, pin, previous),
        )
        admissions.activate(SCOPE, boundary, pin, expected_previous=previous, approval=approval)

    for pin in (stock, challenger):
        admit(pin)
    assert admissions.pin_for_boundary(SCOPE, 1) is None
    with pytest.raises(ValueError, match="future"):
        activate(stock, 1, None)
    activate(stock, 2, None)
    activate(stock, 2, None)
    assert admissions.pin_for_boundary(SCOPE, 2) == stock

    activate(challenger, 3, stock)
    activate(stock, 4, challenger)
    recovered = PredictionAdmissions(path, isolated=True)
    assert recovered.pin_for_boundary(SCOPE, 4) == stock
    assert recovered.pin_for_boundary(SCOPE, 3) == challenger
    assert recovered.pin_for_boundary(SCOPE, 2) == stock
    with pytest.raises(ValueError, match="store mode"):
        PredictionAdmissions(path)

    development_only = PredictionAdmissions(tmp_path / "production.sqlite")
    qualification = digest_of("interface-validated")
    development_only.qualify(challenger, qualification)
    approval = HumanApproval("new-approval", "operator-test-fixture", "admit", SCOPE, challenger, qualification)
    with pytest.raises(ValueError, match="held-out"):
        development_only.admit(SCOPE, challenger, approval)

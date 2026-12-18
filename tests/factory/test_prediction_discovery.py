"""Check the release boundary of autonomously generated prediction CCs."""

from copy import deepcopy
from dataclasses import asdict, replace

import pytest

from jiuwenswarm.factory.prediction import Candidate, Observation, default_registry, digest_of
from jiuwenswarm.factory.prediction_discovery import discover
from jiuwenswarm.factory.prediction_evaluate import qualify_proposal
from jiuwenswarm.factory.prediction_replay import Campaign, EvaluationRule, run
from jiuwenswarm.factory.prediction_tree import register


def _campaign():
    settings = tuple(Candidate(str(i), (i % 2, i % 3), digest_of(i)) for i in range(12))
    speeds = (100.0, 350.0, 130.0, 101.0, 400.0, 125.0, 420.0, 110.0, 300.0, 480.0, 450.0, 280.0)
    outcomes = {candidate.id: Observation(candidate, "measured", digest_of({"outcome": candidate.id}), speed,
                                          candidate.id != "5")
                for candidate, speed in zip(settings, speeds, strict=True)}
    ids = tuple(outcomes)
    campaign = Campaign("tree-fixture", digest_of("archive"), ("width", "runtime"), 8, settings, ids,
                        ids[:8], 10, 480.0, outcomes.__getitem__)
    return campaign, outcomes


def _propose(campaign):
    return discover(tuple(campaign.release(cid) for cid in campaign.warmup), feature_schema=campaign.feature_schema,
                    campaign_id=campaign.id, source_sha256=campaign.source_sha256, seed=campaign.seed)


def test_changed_unreleased_outcome_cannot_modify_proposal_or_first_choice():
    campaign, outcomes = _campaign()
    proposal = _propose(campaign)
    assert proposal["action"] == "propose"
    assert proposal["diagnosis"]["largest_miss"]["incumbent_relative_error"] >= 0.05
    fixture_only = replace(campaign, release={cid: outcomes[cid] for cid in campaign.warmup}.__getitem__)
    assert _propose(fixture_only) == proposal
    registry = default_registry()
    existing = {method: registry.pin(method) for method in ("stock", "additive", "tabpfn", "botorch")}
    challenger = register(registry, proposal["registration"])
    assert {method: registry.pin(method) for method in existing} == existing

    first = run(campaign, registry, challenger, stock=existing["stock"])
    decision = first["events"][8]["decision"]
    chosen = decision["candidate"]["id"]
    outcomes[chosen] = replace(outcomes[chosen], speed=4000.0, parity=False)
    assert _propose(campaign) == proposal
    second = run(campaign, registry, challenger, stock=existing["stock"])
    assert second["events"][8]["decision"] == decision
    assert second["events"][8]["best_passing_tok_s"] == first["events"][7]["best_passing_tok_s"]


def test_sealed_tree_qualifies_only_for_evaluation_and_rejects_changed_definitions():
    campaign, _ = _campaign()
    proposal = _propose(campaign)
    fingerprint = proposal["proposal_sha256"]
    rule = EvaluationRule(9, 0, 1, 30)
    report = qualify_proposal(campaign, proposal, fingerprint, rule)
    assert report["technical_qualification"]["status"] == "qualified_for_evaluation"
    assert report["technical_qualification"]["cold"]["candidate"]["id"] == "0"
    assert report["action"] == "keep"
    assert report["independent_campaign_count"] == 0
    assert not report["development_receipts_reused_after_warmup"]
    arms = report["comparisons"][0]
    assert arms["incumbent"]["warmup"] == arms["challenger"]["warmup"] == campaign.warmup
    assert arms["incumbent"]["budget"] == arms["challenger"]["budget"] == campaign.budget
    assert arms["challenger"]["initial_policy"] == proposal["registration"]["pin"]
    assert asdict(default_registry().pin("additive")) == arms["incumbent"]["initial_policy"]

    altered = deepcopy(proposal)
    altered["registration"]["manifest"]["definition"]["max_depth"] = 5000
    with pytest.raises(ValueError, match="digest"):
        qualify_proposal(campaign, altered, fingerprint, rule)
    with pytest.raises(ValueError, match="bounded tree ensemble"):
        register(default_registry(), altered["registration"])
    with pytest.raises(ValueError, match="separately governed"):
        qualify_proposal(campaign, proposal, fingerprint, replace(rule, independent_source_sha256s=(campaign.source_sha256,)))

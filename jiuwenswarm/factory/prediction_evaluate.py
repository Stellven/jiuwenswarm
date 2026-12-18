"""Local CLI for archived prediction evidence and clean-process choice reproduction."""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict
from pathlib import Path

from .prediction import Snapshot, default_registry, digest_of, snapshot_from_dict
from .prediction_archives import q2, run6
from .prediction_discovery import SCHEMA as PROPOSAL_SCHEMA
from .prediction_replay import Checkpoints, EvaluationRule, compare, run
from .prediction_ridge import register
from .prediction_tree import register as register_tree
from .scheduler import select_prediction

TECHNICAL_TIMEOUT_S = 5


def _qualify_interface(campaign, registry, challenger) -> dict:
    """Check cold start and fit in separate workers using only declared warm-up rows."""
    observations = tuple(campaign.release(cid) for cid in campaign.warmup)
    if len(observations) < 4 or sum(row.parity is True for row in observations[:-2]) < 2:
        raise ValueError("Qualification needs two passing warm-up rows and two separate fixture choices")
    candidates = tuple(row.candidate for row in reversed(observations))
    cold = Snapshot(campaign.id, campaign.budget, challenger, candidates, (), campaign.seed, campaign.stock_order)
    fit = Snapshot(campaign.id, campaign.budget, challenger, candidates[:2], observations[:-2],
                   campaign.seed, campaign.stock_order)
    cold_decision = select_prediction(cold, registry, timeout_s=TECHNICAL_TIMEOUT_S)
    first_fit = select_prediction(fit, registry, timeout_s=TECHNICAL_TIMEOUT_S)
    repeated_fit = select_prediction(fit, registry, timeout_s=TECHNICAL_TIMEOUT_S)
    if (cold_decision.candidate.id != campaign.warmup[0] or cold_decision.forecast is not None
            or first_fit.candidate not in fit.candidates or first_fit.forecast is None or first_fit != repeated_fit):
        raise ValueError("Tree ensemble failed the bounded interface fixture")
    return {"status": "qualified_for_evaluation", "scope": "archived warm-up fixture",
            "worker_timeout_seconds": TECHNICAL_TIMEOUT_S, "cold": asdict(cold_decision), "fit": asdict(first_fit)}


def qualify_proposal(campaign, proposal: dict, expected_sha256: str, rule: EvaluationRule) -> dict:
    """Evaluate a frozen release through Scheduler without granting admission or activation."""
    if (not isinstance(proposal, dict) or proposal.get("schema") != PROPOSAL_SCHEMA
            or proposal.get("action") != "propose" or proposal.get("proposal_sha256") != expected_sha256
            or digest_of({key: value for key, value in proposal.items() if key != "proposal_sha256"}) != expected_sha256):
        raise ValueError("Prediction proposal digest or schema mismatch")
    if rule.independent_source_sha256s:
        raise ValueError("Proposal qualification requires separately governed evidence to claim an independent campaign")
    warmup_count = len(campaign.warmup)
    if rule.pick <= warmup_count:
        raise ValueError("Prediction qualification requires a post-warmup scoring pick")
    registry = default_registry()
    incumbent = registry.pin("additive")
    if proposal.get("diagnosis", {}).get("incumbent") != asdict(incumbent):
        raise ValueError("Prediction proposal incumbent differs from the qualification environment")
    challenger = register_tree(registry, proposal.get("registration"))
    technical = _qualify_interface(campaign, registry, challenger)
    result = compare((campaign,), registry, incumbent, challenger, stock=registry.pin("stock"), rule=rule)
    incumbent_arm, challenger_arm = (result["comparisons"][0][name] for name in ("incumbent", "challenger"))
    if any(before["observation"] != after["observation"]
            for before, after in zip(incumbent_arm["events"][:warmup_count], challenger_arm["events"][:warmup_count],
                                     strict=True)):
        raise ValueError("Prediction qualification requires matched warm-up receipts")

    development_receipts = {row["receipt_sha256"] for row in proposal["development"]["released"]}
    reused_after_warmup = sorted({
        event["observation"]["receipt_digest"]
        for arm in (incumbent_arm, challenger_arm) for event in arm["events"][warmup_count:]
        if event["observation"]["receipt_digest"] in development_receipts
    })
    result.update({"evidence_class": "developmental_archived_replay", "proposal_sha256": expected_sha256,
                   "candidate_registration": proposal["registration"], "technical_qualification": technical,
                   "development_receipts_reused_after_warmup": reused_after_warmup})
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkpoint", type=Path)
    parser.add_argument("--checkpoint-sha256")
    subparsers = parser.add_subparsers(dest="command", required=True)
    replay = subparsers.add_parser("archive", help="Replay one immutable measured archive")
    replay.add_argument("fixture", choices=("run6", "q2"))
    replay.add_argument("source", type=Path)
    replay.add_argument("sha256")
    replay.add_argument("--seed", type=int, default=6)
    replay.add_argument("--warmup", type=int, default=8)
    replay.add_argument("--warmup-order", choices=("archive", "seeded"), default="seeded")
    replay.add_argument("--method", default="stock")
    modes = replay.add_mutually_exclusive_group()
    modes.add_argument("--compare", metavar="CHALLENGER")
    modes.add_argument("--review", nargs="+", metavar="METHOD")
    replay.add_argument("--checkpoints", type=int, nargs="+", default=(8, 22))
    replay.add_argument("--horizon", type=int, default=1)
    replay.add_argument("--compare-at", type=int)
    replay.add_argument("--overhead-limit", type=float)
    qualification = subparsers.add_parser("qualify", help="Replay one sealed RSI challenger for evaluation")
    qualification.add_argument("fixture", choices=("run6", "q2"))
    qualification.add_argument("source", type=Path)
    qualification.add_argument("sha256")
    qualification.add_argument("proposal", type=Path)
    qualification.add_argument("proposal_sha256")
    qualification.add_argument("--seed", type=int, default=6)
    qualification.add_argument("--warmup", type=int, default=8)
    qualification.add_argument("--warmup-order", choices=("archive", "seeded"), default="seeded")
    qualification.add_argument("--compare-at", type=int, required=True)
    qualification.add_argument("--overhead-limit", type=float, required=True)
    reproduce = subparsers.add_parser("reproduce", help="Reconstruct one choice from a saved snapshot alone")
    reproduce.add_argument("report", type=Path)
    reproduce.add_argument("pick", type=int)
    reproduce.add_argument("--arm", choices=("incumbent", "challenger"))
    args = parser.parse_args()

    if args.command == "reproduce":
        report = json.loads(args.report.read_bytes())
        registration = report.get("candidate_registration")
        registry = default_registry(
            archive_fit=registration is None, checkpoint=args.checkpoint, checkpoint_sha256=args.checkpoint_sha256,
        )
        if registration is None:
            register(registry)
        else:
            register_tree(registry, registration)
        if args.arm:
            report = report["comparisons"][0][args.arm]
        if not 1 <= args.pick <= len(report["events"]):
            parser.error("Pick is outside the saved trajectory")
        event = report["events"][args.pick - 1]
        decision = asdict(select_prediction(snapshot_from_dict(event["snapshot"]), registry))
        if json.loads(json.dumps(decision)) != event["decision"]:
            raise SystemExit("Reconstructed decision differs from the recorded decision")
        print(json.dumps(decision, sort_keys=True, allow_nan=False))
        return

    if args.fixture == "run6":
        campaign = run6(args.source, args.sha256, seed=args.seed, warmup=args.warmup)
    else:
        campaign = q2(args.source, args.sha256, seed=args.seed, warmup_order=args.warmup_order, warmup=args.warmup)

    if args.command == "qualify":
        proposal = json.loads(args.proposal.read_bytes())
        result = qualify_proposal(
            campaign, proposal, args.proposal_sha256, EvaluationRule(args.compare_at, 0, 1, args.overhead_limit),
        )
        print(json.dumps(result, allow_nan=False, separators=(",", ":")))
        return

    registry = default_registry(
        archive_fit=True, checkpoint=args.checkpoint, checkpoint_sha256=args.checkpoint_sha256,
    )
    challenger, manifest = register(registry)
    initial = registry.pin(args.method)
    stock = registry.pin("stock")
    if args.compare:
        if args.compare_at is None or args.overhead_limit is None:
            parser.error("--compare requires --compare-at and --overhead-limit")
        result = compare(
            (campaign,), registry, initial, registry.pin(args.compare), stock=stock,
            rule=EvaluationRule(args.compare_at, 0, 1, args.overhead_limit),
        )
    else:
        result = run(
            campaign, registry, initial, stock=stock,
            review_policies=tuple(registry.pin(name) for name in (args.review or ())),
            checkpoints=Checkpoints(tuple(args.checkpoints), args.horizon),
        )
    result["challenger_registration"] = {"pin": asdict(challenger), "manifest": manifest}
    print(json.dumps(result, allow_nan=False, separators=(",", ":")))


if __name__ == "__main__":
    main()

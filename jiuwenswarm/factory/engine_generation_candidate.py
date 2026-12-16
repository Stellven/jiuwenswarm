"""Rebuild a private Factory runtime candidate from a verified campaign.

This is an export for another sandbox evaluation. A digest identifies the
candidate. It grants neither shared activation nor an experiment budget.
"""
from __future__ import annotations

from jiuwenswarm.factory.engine_generation import DOMAINS, SCHEMA, TUNING, mutate
from jiuwenswarm.factory.release import digest_of
from jiuwenswarm.factory.scheduler import engine_recipe_choices


def scope(config, executable):
    return {**{k: config[k] for k in ("factory_id", "model_sha256", "head_tree", "workloads_sha256",
                                      "bundle_sha256", "reference_sha256", "switches")},
            "executable_sha256": executable}


def settings(recipe):
    spec = recipe["speculation"]
    return {"lookup": spec["lookup"], "batch": spec["batch"],
            **{k: spec.get("tuning", {}).get(k, DOMAINS[k][0]) for k in TUNING}}


def reconstruct(document, expected_digest, config, executable):
    if (digest_of(document) != expected_digest or document["schema"] != "factory.runtime-candidate/1"
            or document["standing"] != "sandbox_candidate" or document["scope"] != scope(config, executable)):
        raise ValueError("Runtime candidate identity or evaluation scope changed")
    recipe = document["seed"]
    engine_recipe_choices(recipe)
    parent = document["seed_report_sha256"]
    if not document["steps"] or document["seed"]["speculation"]["mode"] != "ngram-mod":
        raise ValueError("Empty candidate chain")
    for step in document["steps"]:
        edit = step["set"]
        if (step["parent"] != parent or not 1 <= len(edit) <= 2
                or any(k not in DOMAINS or type(v) is not int or v not in DOMAINS[k] for k, v in edit.items())):
            raise ValueError("Invalid generation step")
        recipe = mutate(recipe, edit)
        engine_recipe_choices(recipe)
        if digest_of(recipe) != step["recipe_sha256"]:
            raise ValueError("Runtime candidate replay diverged")
        parent = step["report"]
    return recipe


def from_verified(replay, config, *, objective="standard"):
    """Consume the result of verify_campaign, never a model-authored winner."""
    waves = replay["waves"]
    if (replay["status"] != "verified" or not replay.get("unattended")
            or replay["uc6_passes"] != len(waves) or replay["managed_waves"] != len(waves)
            or replay["case_id"] != config["case_id"]):
        raise ValueError("A complete verified case is required")
    passing = [w for w in waves if w["parity"]]
    if not passing:
        raise ValueError("No passing measurement")
    if objective == "first_seen":
        if not all(w.get("first_seen", {}).get("tok_s", 0) > 0
                   and w["first_seen"].get("parity_by_workload")
                   and all(w["first_seen"]["parity_by_workload"].values()) for w in passing):
            raise ValueError("Missing verified first-seen coverage")
        winner = max(passing, key=lambda w: w["first_seen"]["tok_s"])
    elif objective == "standard":
        winner = max(passing, key=lambda w: w["tok_s"])
    else:
        raise ValueError("Unknown candidate objective")
    chain = []
    by_report = {}
    for wave in waves:
        rule = wave["generator"]
        base = rule["input"]
        before, after = settings(base), settings(wave["recipe"])
        axes = {k: v for k, v in after.items() if before[k] != v}
        revision = digest_of({k: rule[k] for k in
                              ("schema", "parent_report_sha256", "requested", "vary", "exclude", "fallback", "input",
                               *(("selection",) if "selection" in rule else ()))})
        if (rule["schema"] != SCHEMA or revision != rule["revision"]
                or rule["parent_report_sha256"] != wave["parent_report_sha256"]
                or wave["source_tree"] != config["head_tree"]
                or wave["executable_sha256"] != winner["executable_sha256"]
                or (rule["vary"] and set(rule["vary"]) != axes.keys())
                or mutate(base, axes) != wave["recipe"] or not 1 <= len(axes) <= 2):
            raise ValueError("Inconsistent Factory generation evidence")
        if wave["parent_report_sha256"] in by_report:
            previous = by_report[wave["parent_report_sha256"]][0]
            if not previous["parity"] or previous["recipe"] != base or previous["tok_s"] != rule["parent_tok_s"]:
                raise ValueError("Measured parent differs from the generation seed")
        by_report[wave["manager_report_sha256"]] = wave, axes
    current = winner
    while current:
        row, axes = by_report.pop(current["manager_report_sha256"])
        chain.append({"parent": row["parent_report_sha256"], "report": row["manager_report_sha256"],
                      "proposal": row["generator"]["proposal_sha256"], "revision": row["generator"]["revision"],
                      "set": axes, "recipe_sha256": digest_of(row["recipe"]), "job_id": row["job_id"],
                      "uc6": row["junit_sha256"], "tok_s": row["tok_s"],
                      **({"first_seen_tok_s": row["first_seen"]["tok_s"]} if objective == "first_seen" else {})})
        current = by_report.get(row["parent_report_sha256"], (None,))[0]
    document = {"schema": "factory.runtime-candidate/1", "standing": "sandbox_candidate",
                "scope": scope(config, winner["executable_sha256"]), "case_id": replay["case_id"],
                "campaign_pin": replay["unattended"]["pin"], "seed": row["generator"]["input"],
                "seed_report_sha256": row["parent_report_sha256"], "seed_tok_s": row["generator"]["parent_tok_s"],
                "steps": chain[::-1],
                **({"objective": objective} if objective == "first_seen" else {})}
    if reconstruct(document, digest_of(document), config, winner["executable_sha256"]) != winner["recipe"]:
        raise ValueError("Recipe differs after regenerating the winner")
    return document

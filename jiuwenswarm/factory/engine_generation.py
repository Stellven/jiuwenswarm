"""Compile an RSI runtime generation rule against a measured Factory parent.

The agent selects the axes. The compiler owns the vocabulary, capability
bounds, evidence exclusions and ordering. It cannot edit a build or add flags.
"""
from __future__ import annotations

from itertools import combinations, product
import json
import sys

SCHEMA = "factory.runtime-generator/1"
SWITCHES = {
    "graph_opt": ("GGML_CUDA_GRAPH_OPT",),
    "hybrid": ("LLAMA_HYBRID_MEM_OPT",),
    "residual": ("LLAMA_KERNEL_FUSE",),
    "ssm_conv": ("LLAMA_CUDA_SSM_OPT",),
    "ssm_scan": ("LLAMA_CUDA_SSM_SCAN_OPT",),
    "rms": ("LLAMA_CUDA_RMS_OPT",),
    "route_norm": ("LLAMA_CUDA_NORM_OPT",),
    "moe_block": ("LLAMA_MOE_BLOCK_FUSE",),
    "rms_epilogue": ("LLAMA_BLUEZONE_CUDA_DECODE", "LLAMA_BLUEZONE_CUDA_DECODE_RMSNORM"),
}
DOMAINS = {
    **{axis: (0, 1) for axis in SWITCHES},
    "threads": (0, 1, 2, 4, 6, 8),
    "threads_batch": (0, 1, 2, 4, 8),
    "graph_chunk": (512, 1024, 2048, 4096, 256),
    "draft_min": (1, 2, 3, 4),
    "poll": (50, 0, 100),
    "batch": (8, 7, 6, 5, 4, 3, 2),
    "lookup": tuple(range(1, 33)),
}
TUNING = tuple(k for k in DOMAINS if k not in ("batch", "lookup"))


def check(spec):
    if "tuning" not in spec:
        return
    tuning = spec["tuning"]
    if (spec["mode"] != "ngram-mod" or not isinstance(tuning, dict) or not tuning
            or any(k not in TUNING or type(v) is not int or v not in DOMAINS[k][1:]
                   for k, v in tuning.items())
            or tuning.get("draft_min", 1) >= spec["batch"]):
        raise ValueError("Invalid Factory runtime tuning")


def launch(spec, settings, pinned):
    """Lower the bounded recipe to the Factory's normal argument and environment lists."""
    check(spec)
    argv, env = list(settings["argv"]), dict(settings["env"])
    for axis, value in sorted(spec.get("tuning", {}).items()):
        if axis in SWITCHES:
            for key in SWITCHES[axis]:
                if key in pinned:
                    raise ValueError("Generator cannot override a pinned build switch")
                env[key] = "1"
        elif axis == "draft_min":
            argv[argv.index("--spec-ngram-mod-n-min") + 1] = str(value)
        elif axis == "graph_chunk":
            if "GGML_CUDA_GRAPH_CHUNK_SIZE" in pinned:
                raise ValueError("Generator cannot override a pinned graph size")
            env["GGML_CUDA_GRAPH_CHUNK_SIZE"] = str(value)
        elif axis in ("poll", "threads", "threads_batch"):
            argv += ["--" + axis.replace("_", "-"), str(value)]
    return argv, env


def key(recipe):
    return json.dumps(recipe, sort_keys=True, separators=(",", ":"))


def mutate(parent, changes):
    spec = dict(parent["speculation"])
    tuning = dict(spec.pop("tuning", {}))
    for axis, value in changes.items():
        if axis in ("batch", "lookup"):
            spec[axis] = value
        elif value == DOMAINS[axis][0]:
            tuning.pop(axis, None)
        else:
            tuning[axis] = value
    if tuning:
        spec["tuning"] = tuning
    if tuning.get("draft_min", 1) >= spec["batch"]:
        return None
    check(spec)
    return {**parent, "speculation": spec}


def objective_menu(history, parent, axes, requested, exploration, preference):
    """Explore missing short contexts when repeated-prompt winners have no fresh drafts.

    The selected family is a constraint on the menu, never a model-selected value.
    Quarantine a failed recipe only in its exact context. Use only comparable observations
    to count coverage. The Scheduler chooses among the remaining eligible recipes.
    """
    if (not isinstance(exploration, dict) or set(exploration) != {"lookup_limit", "coverage"}
            or type(exploration["lookup_limit"]) is not int or type(exploration["coverage"]) is not int
            or not 1 <= exploration["coverage"] <= exploration["lookup_limit"] <= 32
            or preference not in ("standard", "first_seen")
            or not {"lookup", "draft_min"}.issubset(axes)):
        raise ValueError("Invalid first-seen exploration policy")
    panel = [r for r in history if r.get("first_seen_tok_s", 0) > 0]
    passing = [r for r in panel if r["correct"]]
    if not passing:
        raise ValueError("First-seen exploration needs measured passing evidence")
    limit = exploration["lookup_limit"]
    base = parent["recipe"]
    spec = base["speculation"]
    def context(recipe):
        s = recipe["speculation"] or {}
        return (recipe["flash_attention"], s.get("mode"), s.get("exact"), s.get("batch"),
                {k: v for k, v in s.get("tuning", {}).items() if k != "draft_min"})
    comparable = [r for r in panel if context(r["recipe"]) == context(base)]
    short = [r for r in comparable if r["recipe"]["speculation"]["lookup"] <= limit]
    tried = {r["recipe"]["speculation"]["lookup"] for r in short}
    failures = [r for r in short if not r["correct"]]
    covered = len(tried) >= exploration["coverage"] or len(failures) >= 2
    seen = {key(r["recipe"]) for r in history}
    pool = []
    if not covered:
        # A lookup can be exhausted by standard runs without any first-seen evidence.
        available = []
        for lookup in range(1, limit + 1):
            if lookup in tried or lookup == spec["lookup"]:
                continue
            group = []
            for floor in DOMAINS["draft_min"]:
                recipe = mutate(base, {"lookup": lookup, "draft_min": floor})
                if recipe and key(recipe) not in seen:
                    group.append(recipe)
            if group:
                available.append(group)
        remaining = exploration["coverage"] - len(tried)
        width = (len(available) + remaining - 1) // remaining
        choices = available[:width] if len(tried) % 2 == 0 else available[-width:]
        pool = [recipe for group in choices for recipe in group]
    if pool:
        answer = result(parent, requested, (), [], pool)
        answer["program"]["fallback"] = False
        objective, reason = "first_seen", "insufficient-short-match-coverage"
    else:
        answer = generate(history, parent, axes, requested)
        objective, reason = preference, "proposal-after-coverage"
    leader = max(passing, key=lambda r: r["first_seen_tok_s"])
    frontier = [r for r in passing if not any(
        a["tok_s"] >= r["tok_s"] and a["first_seen_tok_s"] >= r["first_seen_tok_s"]
        and (a["tok_s"] > r["tok_s"] or a["first_seen_tok_s"] > r["first_seen_tok_s"]) for a in passing)]
    answer["program"]["selection"] = {
        "objective": objective, "reason": reason, "preference": preference,
        "first_seen_leader": leader["report_sha256"], "lookup_coverage": sorted(tried),
        "first_seen_best": leader["first_seen_tok_s"],
        "pareto_reports": [r["report_sha256"] for r in frontier],
        "failed_reports": [r["report_sha256"] for r in failures],
        "active_reports": [r["report_sha256"] for r in short if r["correct"] and r.get("first_seen_drafted", 0)],
    }
    return answer


def standard_menu(history, parent, axes, requested, policy):
    """Broaden a stalled search to two-axis combinations on the locked executable."""
    if (set(policy) != {"objective", "lookup_limit", "max_candidates"}
            or type(policy["lookup_limit"]) is not int or not 1 <= policy["lookup_limit"] <= 32
            or type(policy["max_candidates"]) is not int or not 2 <= policy["max_candidates"] <= 128):
        raise ValueError("Invalid standard exploration policy")
    past = [r for r in history[:-2] if r["correct"] and r.get("promotion", {}).get("eligible", True)
            and (not parent.get("gpu_profiled") or r.get("gpu_profiled"))]
    saturated = bool(past and parent["tok_s"] < 1.02 * max(r["tok_s"] for r in past))
    limit = policy["lookup_limit"]
    answer = _proposal_menu(history, parent, axes, requested, limit)
    base = parent["recipe"]
    cap = policy["max_candidates"] if saturated else min(policy["max_candidates"], 16)
    if saturated:
        # Interleave families. Large integer domains must not crowd out binary fusions.
        from itertools import zip_longest
        priority = list(dict.fromkeys([*requested, *axes]))
        groups = []
        seen = {key(r["recipe"]) for r in history}
        failed = answer["program"]["exclude"]
        for family in combinations(priority, 2):
            group = _family_recipes(base, family, seen, failed, limit)
            if group:
                groups.append(group)
        pool = [r for bucket in zip_longest(*groups) for r in bucket if r is not None]
        front = answer["recipes"][:max(1, cap // 8)]
        merged = {key(r): r for r in [*front, *pool, *answer["recipes"]]}
        answer["recipes"] = list(merged.values())
        answer["program"]["vary"] = []
    answer["recipes"] = answer["recipes"][:cap]
    answer["program"]["selection"] = {
        "mode": "standard", "objective": "standard", "saturated": saturated,
        "reason": "broaden-interactions" if saturated else "test-proposal", "limit": cap,
        "recent": [r["promotion"] for r in history[-2:] if "promotion" in r],
    }
    return answer


def apply_priors(answer, history, parent, exploration, priors):
    """Recheck imported lessons against this case's comparable reports.

    Defer a short-lookup family only after distinct losses on all enrolled clocks.
    An equal or better result on any enrolled clock retracts the inference.
    """
    from .release import digest_of
    from .scheduler import engine_recipe_choices

    if priors.get("schema") != "rsi.runtime-priors/1" or not priors.get("receipts"):
        raise ValueError("Invalid runtime tactics")
    index = {r["report_sha256"]: r for r in history}
    pack = priors["pack_id"]
    baseline = parent["recipe"]

    def family(recipe):
        spec = recipe["speculation"] or {}
        other = {k: v for k, v in spec.items() if k != "lookup"}
        return key([recipe["flash_attention"], other])

    def short(recipe):
        spec = recipe["speculation"] or {}
        return spec.get("mode") == "ngram-mod" and spec["lookup"] <= exploration["lookup_limit"]

    losses = {}
    for tactic in priors["receipts"]:
        report, _, seed = tactic["evidence_ids"][:3]
        row, reference = index.get(report), index.get(seed)
        if (not row or not reference or not reference["correct"]
                or tactic["pack_id"] != pack or tactic["tactic_id"] != digest_of([pack, row["recipe"]])
                or tactic["measured_decode_tok_s"] != row["tok_s"]
                or tactic["matrix_options"] != engine_recipe_choices(row["recipe"])):
            raise ValueError("Tactic does not match comparable Factory history")
        if tactic["outcome"] != "regressed":
            continue
        if (not row["correct"] or row["tok_s"] >= reference["tok_s"]
                or (exploration.get("objective") != "standard"
                    and row["first_seen_tok_s"] >= reference["first_seen_tok_s"])):
            raise ValueError("Unsubstantiated regression")
        if short(row["recipe"]) and reference["recipe"] == baseline:
            group = losses.setdefault(family(row["recipe"]), {})
            group[row["recipe"]["speculation"]["lookup"]] = report
    for row in history:
        if (row["correct"] and short(row["recipe"])
                and (row["tok_s"] >= parent["tok_s"] or (exploration.get("objective") != "standard"
                     and row.get("first_seen_tok_s", 0) >= parent.get("first_seen_tok_s", float("inf"))))):
            losses.pop(family(row["recipe"]), None)
    rules = {k: v for k, v in losses.items() if len(v) >= 2}
    kept = [r for r in answer["recipes"] if not short(r) or family(r) not in rules]
    # A statistical warning must never deadlock the campaign. Retain the menu if
    # no alternative exists and mark this as a deliberate recheck.
    answer["program"]["selection"]["tactics"] = {
        "digest": digest_of(priors), "witnesses": [list(r.values()) for r in rules.values()],
        "deferred": len(answer["recipes"]) - len(kept) if kept else 0, "recheck": not kept,
        "nsys": priors["nsys"], "ncu": priors["ncu"], "build_failures": len(priors["build_failed"]),
    }
    if kept:
        answer["recipes"] = kept
    return answer


def generate(history, parent, axes, requested, exploration=None, preference="first_seen", priors=None):
    """Apply a composed mutation to the best eligible parent, retaining unrelated traits."""
    if (not isinstance(axes, list) or not axes or not all(isinstance(k, str) and k in DOMAINS for k in axes)
            or len(axes) != len(set(axes)) or parent not in history or not parent["correct"]
            or parent["recipe"]["speculation"]["mode"] != "ngram-mod"):
        raise ValueError("Invalid runtime generation scope")
    base = parent["recipe"]
    check(base["speculation"])
    if not (isinstance(requested, list) and len(requested) <= 2
            and all(k in axes for k in requested) and len(set(requested)) == len(requested)):
        raise ValueError("Invalid runtime generation rule")
    if exploration is not None:
        if isinstance(exploration, dict) and exploration.get("objective") == "standard":
            answer = standard_menu(history, parent, axes, requested, exploration)
        else:
            answer = objective_menu(history, parent, axes, requested, exploration, preference)
        return answer if priors is None else apply_priors(answer, history, parent, exploration, priors)
    if priors is not None:
        raise ValueError("Runtime priors require an exploration policy")
    return _proposal_menu(history, parent, axes, requested, DOMAINS["lookup"][-1])


def _settings(spec):
    return {"batch": spec["batch"], "lookup": spec["lookup"], **spec.get("tuning", {})}


def _family_recipes(base, family, seen, failures, lookup_limit):
    """Apply the same bounds and evidence before ranking proposals, fallbacks or interactions."""
    current = _settings(base["speculation"])
    pool = []
    for values in product(*(DOMAINS[axis] for axis in family)):
        changes = dict(zip(family, values))
        if changes.get("lookup", current["lookup"]) > lookup_limit:
            continue
        if any(current.get(k, DOMAINS[k][0]) == v for k, v in changes.items()):
            continue
        recipe = mutate(base, changes)
        if recipe is None or key(recipe) in seen:
            continue
        settings = _settings(recipe["speculation"])
        if any(rule["when"].items() <= settings.items() for rule in failures):
            continue
        seen.add(key(recipe))
        pool.append(recipe)
    return pool


def _proposal_menu(history, parent, axes, requested, lookup_limit):
    base = parent["recipe"]
    seen = {key(row["recipe"]) for row in history}
    # Flash, mode and exact are fixed. Bind each failed tuning conjunction to
    # its measured batch and lookup, which may vary within this menu.
    failures = []
    for row in history:
        spec = row["recipe"]["speculation"] or {}
        if (not row["correct"] and spec.get("tuning")
                and row["recipe"]["flash_attention"] == base["flash_attention"]
                and spec["mode"] == base["speculation"]["mode"]
                and spec["exact"] == base["speculation"]["exact"]):
            failures.append({"when": _settings(spec), "report_sha256": row["report_sha256"]})
    # A reply can ask for a composed change. Exhaustion releases the scope
    # to the remaining single-axis neighbors and then to their interactions.
    families = ([tuple(requested)] if requested else []) + [(k,) for k in axes] + list(combinations(axes, 2))
    fallback = []
    for family in dict.fromkeys(families):
        pool = _family_recipes(base, family, seen, failures, lookup_limit)
        if pool and tuple(requested) == family:
            return result(parent, requested, family, failures, pool)
        fallback.extend(pool)
        if len(fallback) >= 32:
            break
    if not fallback:
        raise ValueError("No unseen safe runtime candidates remain in this generation scope")
    return result(parent, requested, (), failures, fallback[:32])


def result(parent, requested, family, failures, pool):
    return {"program": {"schema": SCHEMA, "parent_report_sha256": parent["report_sha256"],
                        "requested": requested, "vary": list(family), "exclude": failures,
                        "fallback": not family, "input": parent["recipe"]}, "recipes": pool}


if __name__ == "__main__":
    print(json.dumps(generate(**json.load(sys.stdin)), allow_nan=False))

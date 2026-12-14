#!/usr/bin/env python3
"""Generate Granite speculative settings and qualify actual rollback evidence."""
from __future__ import annotations

import json
import math
import statistics
import sys

MODES = ("ngram-cache", "ngram-simple", "ngram-mod", "ngram-map-k", "draft-model")


def configuration(mode, batch, *, draft_model=None, lookup=4, exact=False, draft_max=None):
    if mode not in MODES or type(batch) is not int or not 2 <= batch <= 8:
        raise ValueError("Use a supported mode and verification batch 2..8")
    if type(exact) is not bool:
        raise ValueError("exact must be a boolean")
    if type(lookup) is not int or not 1 <= lookup <= 32:
        raise ValueError("lookup must be 1..32")
    proposals = batch - 1
    args = ["--spec-type", mode]
    if mode in ("ngram-simple", "ngram-map-k"):
        prefix = f"--spec-{mode}"
        args += [prefix + "-size-n", str(lookup), prefix + "-size-m", str(proposals)]
    elif mode == "ngram-mod":
        args += ["--spec-ngram-mod-n-match", str(lookup), "--spec-ngram-mod-n-min", "1",
                 "--spec-ngram-mod-n-max", str(proposals)]
    elif mode == "draft-model":
        if not isinstance(draft_model, str) or not draft_model:
            raise ValueError("A compatible GGUF draft model is required")
        n_max = draft_max if draft_max is not None else max(4, proposals)
        if type(n_max) is not int or not 4 <= n_max <= 8:
            raise ValueError("draft_max must be 4..8")
        args = ["--spec-type", "draft-simple", "-md", str(draft_model), "-ngld", "99",
                "--spec-draft-n-max", str(n_max)]
    return {
        "id": f"{mode}-b{batch}-n{lookup}" + ("-exact" if exact else ""),
        "argv": args,
        "env": {"LLAMA_M6_MAMBA_SPEC": "1", "LLAMA_M6_MAMBA_SPEC_BATCH": str(batch),
                "LLAMA_M6_MAMBA_SPEC_EXACT": "1" if exact else "0"},
        "batch": batch,
        "mode": mode,
        "checkpoint_reference": exact,
    }


def verify(reference, candidate):
    """Consume per-workload repeated token streams and actual draft counters."""
    if not isinstance(reference, dict) or not isinstance(candidate, dict) or not reference or reference.keys() != candidate.keys():
        return {"parity": False, "engaged": False, "rollback_observed": False, "drafted": 0, "accepted": 0}
    matches = {}
    drafted = accepted = 0
    for workload, expected in reference.items():
        samples = candidate[workload]
        for sample in [*expected, *samples]:
            tokens = sample["tokens"]
            if (not isinstance(tokens, list) or not tokens or any(type(token) is not int for token in tokens)
                    or not isinstance(sample["text"], str) or not isinstance(sample["stop_type"], str)):
                raise ValueError("Provide complete token, text and stop evidence")
        matches[workload] = bool(expected and samples) and all(
            all(sample[key] == expected[0][key] for key in ("tokens", "text", "stop_type"))
            for sample in [*expected, *samples]
        )
        for sample in samples:
            timings = sample.get("server_timings", {})
            n_draft = timings.get("draft_n", 0)
            n_accept = timings.get("draft_n_accepted", 0)
            if type(n_accept) is not int or type(n_draft) is not int or not 0 <= n_accept <= n_draft:
                raise ValueError("Invalid speculative counters")
            drafted += n_draft
            accepted += n_accept
    return {"parity": all(matches.values()), "engaged": drafted > 0,
            "rollback_observed": drafted > accepted, "drafted": drafted,
            "accepted": accepted, "by_workload": matches}


def tune(rows):
    """Rank engaged, rollback-exercised, paired parity candidates by decode throughput."""
    ranked = []
    for row in rows:
        results = row["verification"]
        speeds = row["tok_s"]
        gpus = row["gpu_ids"]
        if (len(gpus) != 2 or any(not isinstance(gpu, str) or not gpu for gpu in gpus)
                or len(set(gpus)) != 2 or len(results) != 2 or len(speeds) != 2):
            raise ValueError("Provide two distinct GPUs with matching verification and throughput samples")
        if not all(
            result["parity"] is True and result["engaged"] is True and result["rollback_observed"] is True
            and type(result["accepted"]) is int and type(result["drafted"]) is int
            and 0 <= result["accepted"] < result["drafted"] for result in results
        ):
            continue
        if any(type(speed) not in (int, float) or not math.isfinite(speed) or speed <= 0 for speed in speeds):
            raise ValueError("Provide finite positive throughput on both GPUs")
        drafted = sum(result["drafted"] for result in results)
        accepted = sum(result["accepted"] for result in results)
        ranked.append({"id": row["id"], "tok_s": statistics.mean(speeds),
                       "acceptance": accepted / drafted})
    return sorted(ranked, key=lambda row: (-row["tok_s"], -row["acceptance"], row["id"]))


def debug_batch_parity(reference, candidates, atol=0):
    """Compare matched-prefix probes in the reference's execution order."""
    if type(atol) not in (int, float) or not 0 <= atol <= 1e-3:
        raise ValueError("atol must be between 0 and 1e-3")

    def events(capture):
        rows = {}
        for event in capture["events"]:
            phase = event.get("phase", "forward")
            if phase not in ("forward", "post_rollback"):
                raise ValueError("Probe phase must be forward or post_rollback")
            key = (phase, *(event[field] for field in ("workload", "position", "layer", "op", "probe")))
            values = event["values"]
            if key in rows or not values or any(
                type(v) not in (int, float) or not math.isfinite(v) for v in values
            ):
                raise ValueError("Probe keys must be unique and tensors must contain finite values")
            if not event.get("prefix_sha256"):
                raise ValueError("Each event must identify the exact input token prefix")
            rows[key] = event
        if not rows:
            raise ValueError("Capture contains no layer probes")
        return rows

    if reference["batch"] != 1 or not candidates:
        raise ValueError("Provide a B=1 reference and at least one verification capture")
    expected = events(reference)
    results = []
    seen = set()
    for capture in candidates:
        batch, mode = capture["batch"], capture["mode"]
        if (type(batch) is not int or not 2 <= batch <= 8 or mode not in MODES
                or str(capture.get("env", {}).get("LLAMA_M6_MAMBA_SPEC")) != "1"
                or type(capture.get("observed_batch")) is not int or capture["observed_batch"] != batch
                or (mode, batch) in seen):
            raise ValueError("Use unique speculative captures with observed verification batch B=2..8")
        seen.add((mode, batch))
        actual = events(capture)
        extra = actual.keys() - expected.keys()
        first = None
        for (phase, *probe), row in expected.items():
            key = tuple(probe)
            other = actual.get((phase, *key))
            if other is None:
                first = {"probe": key, "reason": "missing_probe"}
            elif row["prefix_sha256"] != other["prefix_sha256"]:
                first = {"probe": key, "reason": "different_token_prefix"}
            elif len(row["values"]) != len(other["values"]):
                first = {"probe": key, "reason": "tensor_size_mismatch"}
            else:
                error = max(abs(a - b) for a, b in zip(row["values"], other["values"], strict=True))
                if error > atol:
                    first = {"probe": key, "reason": "numerical_delta", "max_abs_error": error}
                elif atol == 0 and any(
                    a == b == 0 and math.copysign(1, a) != math.copysign(1, b)
                    for a, b in zip(row["values"], other["values"], strict=True)
                ):
                    first = {"probe": key, "reason": "different_zero_sign", "max_abs_error": 0}
            if first is not None:
                first["phase"] = phase
                if other is not None and row.get("dispatch") and other.get("dispatch"):
                    first["dispatch"] = {"reference": row["dispatch"], "candidate": other["dispatch"]}
                break
        token_parity = bool(reference["tokens"]) and reference["tokens"] == capture["tokens"]
        results.append({"batch": batch, "mode": mode, "first_divergence": first,
                        "token_parity": token_parity, "missing_probes": len(expected.keys() - actual.keys()),
                        "extra_probes": len(extra), "passed": token_parity and not (first or extra)})
    return {"passed": all(row["passed"] for row in results), "batches": results}


def dispatch(capability, values):
    if capability == "generate_configs":
        settings = values["settings"]
        if not isinstance(settings, list) or not 1 <= len(settings) <= 16:
            raise ValueError("Request 1..16 explicit speculative configurations per call")
        return {"configs": [configuration(**setting) for setting in settings]}
    if capability == "verify_rollback":
        return {"verification": verify(values["reference"], values["candidate"])}
    if capability == "debug_batch_parity":
        return {"diagnosis": debug_batch_parity(**values)}
    if capability == "tune_acceptance":
        return {"ranked": tune(values["rows"])[:16]}
    raise ValueError(f"Unknown capability {capability}")


def main():
    try:
        req = json.load(sys.stdin)
        result = {"outcome": "ok", "outputs": dispatch(req["capability"], req["inputs"])}
        if len(json.dumps(result).encode()) > 8192:
            raise ValueError("Select fewer configurations or captures per call")
    except (AttributeError, IndexError, KeyError, OverflowError, TypeError, ValueError) as exc:
        result = {"outcome": "error", "error": {"code": "invalid_spec_evidence", "message": str(exc)[:600]}}
    print(json.dumps(result))


if __name__ == "__main__":
    main()

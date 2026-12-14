#!/usr/bin/env python3
"""Locate MoE routing hooks and verify ordered routing equivalence."""
import math

from jiuwenswarm.factory.capability_capsules.profile_tools import dispatch_delta, locate_anchors, serve

HOOKS = ["ggml_cuda_op_topk_moe", "topk_moe", "ggml_cuda_mul_mat",
         "ggml_cuda_op_soft_max", "ggml_cuda_op_argsort", "GGML_OP_GET_ROWS"]


def verify_router_equivalence(reference, candidate, atol=1e-6):
    """Compare maps keyed by workload, layer and decode position."""
    if type(atol) not in (float, int) or not 0 <= atol <= 1e-4:
        raise ValueError("atol must be between 0 and 1e-4")
    if not reference or reference.keys() != candidate.keys():
        raise ValueError("Reference and candidate must contain the same router sample IDs")
    worst = 0.0
    first_failure = None
    failed = 0
    for sample_id, expected in reference.items():
        actual = candidate[sample_id]
        for row in (expected, actual):
            indices, weights = row["indices"], row["weights"]
            if (len(indices) != 6 or any(type(i) is not int or not 0 <= i < 64 for i in indices)
                    or len(set(indices)) != 6 or len(weights) != 6
                    or any(type(w) not in (int, float) or not math.isfinite(w) or not 0 <= w <= 1
                           for w in weights) or not 0 < sum(weights) <= 1 + 6 * atol):
                raise ValueError(f"Invalid 64-expert top-6 router receipt: {sample_id}")
        error = max(abs(a - b) for a, b in zip(expected["weights"], actual["weights"], strict=True))
        worst = max(worst, error)
        indices_match = expected["indices"] == actual["indices"]
        # The unfused clamp can legitimately leave the selected sum below one.
        mass_match = abs(sum(expected["weights"]) - sum(actual["weights"])) <= 6 * atol
        if not indices_match or error > atol or not mass_match:
            failed += 1
            if first_failure is None:
                first_failure = {"sample": sample_id, "indices_match": indices_match, "max_weight_error": error}
    return {"passed": not failed, "samples": len(reference), "failed": failed,
            "first_failure": first_failure, "max_weight_error": worst}


def dispatch(capability, values):
    if capability == "locate_router_hooks":
        return {"hooks": locate_anchors(values["repository"], values.get("anchors", HOOKS))}
    if capability == "verify_router_equivalence":
        return {"verification": verify_router_equivalence(**values)}
    if capability == "verify_op_delta":
        return dispatch_delta(values)
    raise ValueError(f"Unknown capability {capability}")


if __name__ == "__main__":
    serve(dispatch)

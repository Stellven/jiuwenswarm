#!/usr/bin/env python3
"""Audit remaining norm/projection boundaries and measure candidate fusions."""
from jiuwenswarm.factory.capability_capsules.profile_tools import dispatch_delta, locate_anchors, read_profile, serve

HOOKS = ["rms_norm_mul_quantize_mamba_q8_1", "ggml_cuda_op_rms_norm",
         "ggml_cuda_mul_mat", "ggml_cuda_op_argmax", "GGML_OP_ADD", "GGML_OP_RMS_NORM"]


def audit_unfused_norms(profile):
    profile = read_profile(profile)
    steps = profile["decode_steps"]
    if type(steps) is not int or steps <= 0:
        raise ValueError("Expected a positive decode step count")
    by_width = {}
    for row in profile.get("operations", profile.get("top_ops", [])):
        if row["op"] != "RMS_NORM+MUL":
            continue
        width, calls = row["shape"][0], row["calls"]
        if type(width) is not int or width <= 0 or type(calls) is not int or calls <= 0:
            raise ValueError("Expected positive norm width and call count")
        result = by_width.setdefault(width, {"calls": 0, "gpu_us_per_token": 0})
        result["calls"] += calls
        result["gpu_us_per_token"] += row["gpu_us_per_token"]
    return {"counts": [{"width": width, **row, "calls_per_token": row["calls"] / steps}
                       for width, row in sorted(by_width.items())],
            "calls_per_token": sum(row["calls"] for row in by_width.values()) / steps,
            "complete_capture": "operations" in profile}


def dispatch(capability, values):
    if capability == "audit_unfused_norms":
        return {"audit": audit_unfused_norms(values["profile"])}
    if capability == "locate_fusion_hooks":
        return {"hooks": locate_anchors(values["repository"], values.get("anchors", HOOKS))}
    if capability == "verify_op_delta":
        return dispatch_delta(values)
    raise ValueError(f"Unknown capability {capability}")


if __name__ == "__main__":
    serve(dispatch)

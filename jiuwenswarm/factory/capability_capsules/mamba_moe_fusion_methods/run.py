#!/usr/bin/env python3
"""Discover implemented Granite fusion paths and qualify measured changes."""
from jiuwenswarm.factory.capability_capsules.profile_tools import dispatch_delta, locate_anchors, serve

HOOKS = [
    "rms_norm_mul_quantize_mamba_q8_1", "ggml_cuda_op_topk_moe",
    "granite_moe_down", "ggml_cuda_graph_chunk_size",
]


def dispatch(capability, values):
    if capability == "locate_hooks":
        return {"hooks": locate_anchors(values["repository"], values.get("anchors", HOOKS))}
    if capability == "verify_op_delta":
        return dispatch_delta(values)
    raise ValueError(f"Unknown capability {capability}")


if __name__ == "__main__":
    serve(dispatch)

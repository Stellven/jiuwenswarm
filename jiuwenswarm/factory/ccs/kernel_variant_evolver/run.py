#!/usr/bin/env python3
"""Profiler-guided kernel co-design and op-delta verification."""
from jiuwenswarm.factory.capability_capsules.profile_tools import (
    analyze_profile, dispatch_delta, locate_anchors, serve,
)


def dispatch(capability, values):
    if capability == "analyze_profile":
        return {"ranking": analyze_profile(values["profile"])}
    if capability == "locate_anchors":
        return {"hooks": locate_anchors(**values)}
    if capability == "verify_op_delta":
        return dispatch_delta(values)
    raise ValueError(f"Unknown capability {capability}")


if __name__ == "__main__":
    serve(dispatch)

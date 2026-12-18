"""Admit standard client-rate parents from comparable recorded workload panels."""
import json
import math
import sys
from statistics import fmean

from .lab_stats import paired_bootstrap_ci, pareto_frontier


def assess(parent, row):
    names = sorted(parent["rates"])
    if (len(names) < 2 or set(names) != set(row["rates"])
            or not all(math.isclose(fmean(r["rates"].values()), r["tok_s"], rel_tol=1e-10)
                       for r in (parent, row))):
        raise ValueError("Mismatched workload panel for the parent decision")
    # Compare retained workload means, without commissioning a new control job.
    ci = paired_bootstrap_ci([parent["rates"][n] for n in names], [row["rates"][n] for n in names])
    metrics = (("tok_s", "max"), ("peak_vram_mib", "min"))
    frontier = pareto_frontier([parent, row], metrics=metrics)
    qualified = (row["correct"] and row in frontier and row["tok_s"] > parent["tok_s"]
                 and ci.passes_speedup_gate(1.0))
    gate = dict(parent=parent["report_sha256"], eligible=bool(qualified), point=ci["point_ratio"],
                low=ci["ci_low"], high=ci["ci_high"], workloads=len(names))
    if any(parent.get(k) and not row.get(k) for k in ("gpu_profiled", "instrumented")):
        gate.update(eligible=False, reason="incomplete-profile")
    return gate


def assess_reports(parent, report, parent_digest):
    """Use the same gate for the final receipt, even if there is no next pick."""
    def summary(data):
        sampled = data.get("cpu_profile", {}).get("status") == "measured"
        gpu = data.get("cuda_op_probe") or {}
        return dict(correct=data["stable"] and data["parity"], tok_s=data["tok_s"],
                    peak_vram_mib=data["peak_vram_mib"], instrumented=sampled,
                    gpu_profiled=sampled and gpu.get("status") == "measured" and bool(gpu.get("top_ops")),
                    rates={k: v["tok_s"] for k, v in data["workloads"].items()})

    prior, candidate = summary(parent), summary(report)
    return assess(dict(prior, report_sha256=parent_digest), candidate)


def qualify(history, policy, panels):
    """Reconstruct eligibility strictly in receipt order, before each new pick."""
    boundary = policy["after_wave"]
    if type(boundary) is not int or boundary < 1:
        raise ValueError("Missing wave boundary")
    previous = [r for r in history if r["wave"] <= boundary and r["correct"]]
    rank = lambda r: (r.get("gpu_profiled", False), r.get("instrumented", False), r["tok_s"], -r["peak_vram_mib"])
    if not previous:
        raise ValueError("Missing previously measured passing parent")
    parent = max(previous, key=rank)
    if parent["report_sha256"] != policy["anchor"]:
        raise ValueError("Standard learning requires the recorded eligible parent")
    out = []
    last = boundary
    for row in history:
        if row["wave"] <= boundary:
            out.append(row)
            continue
        if row["wave"] <= last:
            raise ValueError("Disordered comparable wave")
        last = row["wave"]
        if not row["correct"]:
            gate = dict(parent=parent["report_sha256"], eligible=False, reason="quality")
        else:
            gate = assess(dict(parent, rates=panels[parent["report_sha256"]]),
                          dict(row, rates=panels[row["report_sha256"]]))
        item = dict(row, promotion=gate)
        out.append(item)
        if gate["eligible"]:
            parent = item
    return out


if __name__ == "__main__":
    print(json.dumps(qualify(**json.load(sys.stdin)), allow_nan=False))

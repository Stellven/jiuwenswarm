"""Generate boundary cases around a vector-to-tile switch and compare kernel output with a reference."""
import argparse
import json
import math
from pathlib import Path

MMVQ_MAX_BATCH_SIZE = 8       # ggml/src/ggml-cuda/mmvq.cuh
NMSE_LIMIT = 5e-4             # the default matmul tolerance used by tests/test-backend-ops.cpp


def groupings(n_experts, n_tokens, n_used):
    """Token-to-expert assignments that stress expert-ID grouping: even, all-in-one, and a group left empty."""
    if not 1 <= n_used <= n_experts or n_tokens < 1:
        raise ValueError("routing requires tokens and distinct valid experts per token")
    even = [[(t + k) % n_experts for k in range(n_used)] for t in range(n_tokens)]
    single = [[0] for _ in range(n_tokens)]
    pool = max(n_used, n_experts - 1)
    skewed = [[(k + (t if t % 4 == 0 else 0)) % pool for k in range(n_used)] for t in range(n_tokens)]
    return {"even": even, "single_expert": single, "skewed": skewed}


def boundary_cases(block_elems=256, threshold=MMVQ_MAX_BATCH_SIZE, n_experts=8, n_used=2, rows=64):
    """Cases at the block edge, the vector-to-tile switch and the tile edge. Returns a list of dicts."""
    if not 1 <= threshold <= MMVQ_MAX_BATCH_SIZE:
        raise ValueError("threshold exceeds the compiled switch range")
    batches = sorted({1, max(1, threshold - 1), threshold, threshold + 1, MMVQ_MAX_BATCH_SIZE,
                      MMVQ_MAX_BATCH_SIZE + 1, 16, 33})
    cases = []
    for k in (block_elems, 2 * block_elems, 5 * block_elems):
        for batch in batches:
            for name, assignment in groupings(n_experts, batch, n_used).items():
                path = "vector" if batch <= threshold else "tile"
                cases.append({"k": k, "rows": rows, "batch": batch, "n_experts": n_experts, "n_used": len(assignment[0]),
                              "grouping": name, "assignment": assignment, "expected_path": path})
    return cases


def nmse(reference, candidate):
    """Normalized mean squared error, the metric of the backend op tests."""
    if not reference or len(reference) != len(candidate):
        raise ValueError("empty tensor or length mismatch")
    if any(type(value) not in (int, float) or not math.isfinite(value)
           for tensor in (reference, candidate) for value in tensor):
        raise ValueError("expected finite tensor elements")
    energy = sum(x * x for x in reference)
    error = sum((a - b) ** 2 for a, b in zip(reference, candidate))
    if energy == 0:
        return 0.0 if error == 0 else float("inf")
    return error / energy


def compare(reference, candidate, limit=NMSE_LIMIT):
    """reference and candidate map a case id to a flat list of floats. Returns failing ids with their error."""
    if not reference or not math.isfinite(limit) or limit < 0:
        raise ValueError("expected nonempty reference coverage and a finite, nonnegative NMSE limit")
    failures = {case_id: "unexpected" for case_id in candidate.keys() - reference.keys()}
    for case_id, expected in reference.items():
        if case_id not in candidate:
            failures[case_id] = "missing"
            continue
        try:
            error = nmse(expected, candidate[case_id])
        except (OverflowError, TypeError, ValueError) as exc:
            failures[case_id] = str(exc)
            continue
        if not error <= limit:
            failures[case_id] = error if math.isfinite(error) else "non-finite NMSE"
    return failures


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    cases = sub.add_parser("cases", help="Print boundary cases as JSON")
    cases.add_argument("--block", type=int, default=256)
    cases.add_argument("--threshold", type=int, default=MMVQ_MAX_BATCH_SIZE)
    cases.add_argument("--experts", type=int, default=8)
    cmp_ = sub.add_parser("compare", help="Compare two JSON files mapping case id to output")
    cmp_.add_argument("reference", type=Path)
    cmp_.add_argument("candidate", type=Path)
    cmp_.add_argument("--limit", type=float, default=NMSE_LIMIT)
    args = parser.parse_args()
    if args.command == "cases":
        print(json.dumps(boundary_cases(args.block, args.threshold, args.experts), indent=1))
        return 0
    failures = compare(json.loads(args.reference.read_text()), json.loads(args.candidate.read_text()), args.limit)
    print(json.dumps({"failures": failures}, indent=2))
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())

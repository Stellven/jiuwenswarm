"""Read compute buffer sizes from a load log and choose a micro-batch size that fits a workspace budget."""
import argparse
import json
from decimal import Decimal
from pathlib import Path
import re

MIB = 1024 * 1024
NAMED = re.compile(r"(\w[\w:-]*)\s+compute buffer size\s*=\s*([\d.]+)\s*MiB")


def parse_compute_buffers(text):
    """Return {buffer type name: bytes} from lines such as `sched_reserve:  CUDA0 compute buffer size = 512.00 MiB`."""
    sizes = {}
    for name, mib in NAMED.findall(text):
        if name in sizes:
            raise ValueError(f"repeated {name} size: isolate one reservation before comparing bytes")
        sizes[name] = round(Decimal(mib) * MIB)
    return sizes


def fit_linear(low, high):
    """Two (n_ubatch, bytes) measurements to (fixed, per_token). Compute buffers grow about linearly with n_ubatch."""
    (u1, b1), (u2, b2) = low, high
    if u1 == u2:
        raise ValueError("need two different n_ubatch values")
    per_token = (b2 - b1) / (u2 - u1)
    return b1 - per_token * u1, per_token


def predict(model, n_ubatch):
    fixed, per_token = model
    return fixed + per_token * n_ubatch


def admit_ubatch(model, budget_bytes, n_ubatch, n_batch, floor=32):
    """Largest divisor of n_batch that is at most n_ubatch, at least floor, and whose predicted size fits the budget.

    Returns (n_ubatch, predicted_bytes), or (0, predicted_bytes_at_floor) when nothing fits.
    """
    candidates = [u for u in range(min(n_ubatch, n_batch), floor - 1, -1) if n_batch % u == 0]
    for u in candidates:
        if predict(model, u) <= budget_bytes:
            return u, round(predict(model, u))
    return 0, round(predict(model, floor))


def check_budget(sizes, budget_bytes):
    if not sizes:
        raise ValueError("no stock compute buffer measurements in the log")
    total = sum(sizes.values())
    # Stock prints hundredths of a MiB. Integer rounding can add up to half a byte.
    uncertainty = len(sizes) * ((MIB + 199) // 200)
    upper = total + uncertainty
    lower = max(0, total - uncertainty)
    if lower <= budget_bytes < upper:
        raise ValueError(f"budget {budget_bytes} overlaps rounded range [{lower}, {upper}]; use exact scheduler bytes")
    return {"total_bytes": total, "upper_bytes": upper, "lower_bytes": lower,
            "budget_bytes": budget_bytes, "within_budget": upper <= budget_bytes}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path, help="A load log at -lv 4 that contains compute buffer size lines")
    parser.add_argument("--budget-bytes", type=int, required=True)
    args = parser.parse_args()
    try:
        report = check_budget(parse_compute_buffers(args.log.read_text(errors="replace")), args.budget_bytes)
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps(report, indent=2))
    return int(not report["within_budget"])


if __name__ == "__main__":
    raise SystemExit(main())

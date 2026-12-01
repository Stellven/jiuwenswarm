"""Reference draft-depth controller and a replay of its decisions on an acceptance trace."""
import argparse
import json
from pathlib import Path


class DepthController:
    """Choose the draft depth that maximizes expected accepted tokens per unit of verification cost.

    Expected committed tokens include one guaranteed target token plus a + a^2 + ... + a^d. One verify
    batch of d drafted tokens costs 1 + marginal_cost * d relative to a single decode step. The acceptance estimate is
    a heuristic exponential average of the observed accepted / drafted fraction.
    """

    def __init__(self, d_min=1, d_max=8, marginal_cost=0.25, alpha=0.3, initial_acceptance=0.6):
        if not 1 <= d_min <= d_max:
            raise ValueError("need 1 <= d_min <= d_max")
        if not 0 <= alpha <= 1 or marginal_cost < 0:
            raise ValueError("alpha must be in [0, 1] and marginal_cost non-negative")
        self.d_min, self.d_max, self.cost, self.alpha = d_min, d_max, marginal_cost, alpha
        self.acceptance = min(0.99, max(0.01, initial_acceptance))

    def expected(self, depth):
        a = self.acceptance
        return 1 + sum(a ** i for i in range(1, depth + 1))

    def depth(self):
        best, best_value = self.d_min, -1.0
        for d in range(self.d_min, self.d_max + 1):
            value = self.expected(d) / (1.0 + self.cost * d)
            if value > best_value + 1e-12:         # ties keep the smaller depth
                best, best_value = d, value
        return best

    def observe(self, drafted, accepted):
        if drafted <= 0:
            return
        if not 0 <= accepted <= drafted:
            raise ValueError("accepted must be between 0 and drafted")
        observed = accepted / drafted
        self.acceptance = min(0.99, max(0.01, (1 - self.alpha) * self.acceptance + self.alpha * observed))


def replay(trace, **options):
    """trace: iterable of (accepted_fraction); each step drafts the controller's depth and accepts that fraction."""
    controller = DepthController(**options)
    drafts = drafted = accepted = changes = 0
    last = controller.depth()
    depths = []
    for fraction in trace:
        depth = controller.depth()
        if depth != last:
            changes += 1
            last = depth
        take = int(round(depth * fraction))
        controller.observe(depth, take)
        drafts += 1
        drafted += depth
        accepted += take
        depths.append(depth)
    return {"drafts": drafts, "tokens_drafted": drafted, "tokens_accepted": accepted, "depth_changes": changes,
            "depth_last": depths[-1] if depths else controller.depth(), "depth_max": controller.d_max}, depths


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", type=Path, help="JSON lines: {\"accepted_fraction\": 0.0 to 1.0}")
    parser.add_argument("--d-max", type=int, default=8)
    parser.add_argument("--marginal-cost", type=float, default=0.25)
    args = parser.parse_args()
    trace = [json.loads(line)["accepted_fraction"] for line in args.trace.read_text().splitlines() if line.strip()]
    stats, depths = replay(trace, d_max=args.d_max, marginal_cost=args.marginal_cost)
    print(json.dumps({"stats": stats, "depths": depths}))
    return int(stats["tokens_accepted"] > stats["tokens_drafted"])


if __name__ == "__main__":
    raise SystemExit(main())

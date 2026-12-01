"""Replay a routing trace against the host expert store's admission policy under a byte budget."""
import argparse
from collections import OrderedDict
import json
from pathlib import Path


class Store:
    """Budgeted set of resident whole experts. Policies: lru, lfu, lfulru (frequency, then recency)."""

    def __init__(self, budget_bytes, expert_bytes, policy="lfulru", pinned=()):
        if policy not in ("lru", "lfu", "lfulru"):
            raise ValueError(f"unknown policy {policy}")
        self.budget, self.expert_bytes, self.policy = budget_bytes, expert_bytes, policy
        self.sizes = {}
        self.pinned = set(map(tuple, pinned))
        self.resident = OrderedDict()   # key -> access count, oldest first
        self.hits = self.misses = self.evictions = self.advised = self.peak = 0
        self.pinned_evicted = 0

    def bytes(self):
        return sum(self.sizes.values())

    def _victim(self):
        candidates = [k for k in self.resident if k not in self.pinned]
        if not candidates:
            return None
        if self.policy == "lru":
            return candidates[0]
        low = min(self.resident[k] for k in candidates)
        return next(k for k in candidates if self.resident[k] == low)

    def touch(self, layer, expert, size=None):
        size = self.expert_bytes if size is None else size
        if size <= 0:
            raise ValueError("expert extent must be positive")
        key = (layer, expert)
        if key in self.resident:
            if self.sizes[key] != size:
                raise ValueError("resident expert extent changed")
            self.hits += 1
            self.resident[key] += 1
            self.resident.move_to_end(key)
            return "hit"
        self.misses += 1
        if size > self.budget:
            return "oversize"
        if size + sum(self.sizes[k] for k in self.resident if k in self.pinned) > self.budget:
            return "pinned-full"
        while self.bytes() + size > self.budget:
            victim = self._victim()
            if victim is None:
                raise RuntimeError("victim unavailable after admission")
            del self.resident[victim]
            del self.sizes[victim]
            self.evictions += 1
            self.pinned_evicted += victim in self.pinned
        self.resident[key] = 1
        self.sizes[key] = size
        self.advised += size
        self.peak = max(self.peak, self.bytes())
        return "admitted"

    def stats(self):
        return {"hits": self.hits, "misses": self.misses, "evictions": self.evictions,
                "advised_bytes": self.advised, "peak_bytes": self.peak}


def replay(trace, budget_bytes, expert_bytes, policy="lfulru", pinned=()):
    """trace: iterable of (layer, [experts]) in demand order."""
    store = Store(budget_bytes, expert_bytes, policy, pinned)
    for layer, experts in trace:
        for expert in experts:
            store.touch(layer, expert)
    return store


def read_trace(path):
    rows = []
    for line in Path(path).read_text().splitlines():
        if line.strip():
            row = json.loads(line)
            rows.append((int(row["layer"]), [int(e) for e in row["experts"]]))
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", type=Path, help="JSON lines with integer layer and a list of expert ids")
    parser.add_argument("--budget-bytes", type=int, required=True)
    parser.add_argument("--expert-bytes", type=int, required=True)
    parser.add_argument("--policy", choices=("lru", "lfu", "lfulru"), default="lfulru")
    parser.add_argument("--pin", action="append", default=[], metavar="LAYER:EXPERT")
    args = parser.parse_args()
    pinned = [tuple(map(int, item.split(":"))) for item in args.pin]
    store = replay(read_trace(args.trace), args.budget_bytes, args.expert_bytes, args.policy, pinned)
    report = {"policy": args.policy, **store.stats(), "pinned_evicted": store.pinned_evicted}
    print(json.dumps(report, indent=2))
    ok = store.pinned_evicted == 0 and store.peak <= args.budget_bytes
    return int(not ok)


if __name__ == "__main__":
    raise SystemExit(main())

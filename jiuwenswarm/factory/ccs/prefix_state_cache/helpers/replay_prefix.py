"""Replay prompts through a budgeted prefix state cache and compare eviction policies."""
import argparse
import json
from pathlib import Path


def common_prefix(a, b):
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n


class PrefixCache:
    """Model of the server prompt cache: tokens plus an identity key, a byte limit and an eviction policy.

    Both policies model retained snapshots. "fifo" evicts the oldest insertion. The reuse policy evicts the entry
    whose last hit or insertion is oldest.
    """

    def __init__(self, limit_bytes, bytes_per_token, policy="reuse"):
        if policy not in ("fifo", "reuse"):
            raise ValueError(f"unknown policy {policy}")
        if limit_bytes < 0 or bytes_per_token <= 0:
            raise ValueError("replay requires a finite nonnegative limit and positive bytes per token")
        self.limit, self.bpt, self.policy = limit_bytes, bytes_per_token, policy
        self.entries, self.clock = [], 0
        self.active = limit_bytes > 0
        self.saves = self.hits = self.misses = self.evictions = self.tokens_reused = self.peak = 0

    def bytes(self):
        return sum(len(e["tokens"]) * self.bpt for e in self.entries)

    def save(self, tokens, identity="m0"):
        if not self.active:
            return False
        tokens = tuple(tokens)
        self.clock += 1
        for e in self.entries:                       # already contained: skip, as the stock cache does
            if e["identity"] == identity and common_prefix(e["tokens"], tokens) == len(tokens):
                return False
        size = len(tokens) * self.bpt
        if size > self.limit:         # over-limit entries are skipped
            return False
        self.entries = [e for e in self.entries      # obsolete: fully contained in the new prompt
                        if not (e["identity"] == identity and common_prefix(e["tokens"], tokens) == len(e["tokens"]))]
        while self.entries and self.bytes() + size > self.limit:
            key = (lambda e: e["inserted"]) if self.policy == "fifo" else (lambda e: e["used"])
            self.entries.remove(min(self.entries, key=key))
            self.evictions += 1
        self.entries.append({"tokens": tokens, "identity": identity, "inserted": self.clock, "used": self.clock})
        self.saves += 1
        self.peak = max(self.peak, self.bytes())
        return True

    def invalidate(self):
        """Retire every identity before stock lookup resumes after a component failure."""
        self.entries.clear()
        self.active = False

    def load(self, tokens, identity="m0", resumed=None):
        """Return the reused prefix length (0 on a miss). Entries kept below 25 percent are not trashed."""
        if not self.active:
            return 0
        tokens = tuple(tokens)
        self.clock += 1
        best, best_len = None, 0
        for e in self.entries:
            if e["identity"] != identity:
                continue
            lcp = common_prefix(e["tokens"], tokens)
            if lcp > best_len and lcp / len(e["tokens"]) >= 0.25:
                best, best_len = e, lcp
        if best is None:
            self.misses += 1
            return 0
        if resumed is not None:
            if not 0 <= resumed <= best_len:
                raise ValueError("final resumed length exceeds the matched prefix")
            if resumed == 0:
                self.misses += 1
                return 0
            best_len = resumed
        best["used"] = self.clock
        self.hits += 1
        self.tokens_reused += best_len
        return best_len

    def stats(self):
        return {"saves": self.saves, "hits": self.hits, "misses": self.misses, "evictions": self.evictions,
                "tokens_reused": self.tokens_reused, "peak_bytes": self.peak}


def replay(events, limit_bytes, bytes_per_token, policy):
    cache = PrefixCache(limit_bytes, bytes_per_token, policy)
    for kind, tokens, *rest in events:
        identity = rest[0] if rest else "m0"
        if kind == "save":
            cache.save(tokens, identity)
        elif kind == "failure":
            cache.invalidate()
        elif kind == "load":
            cache.load(tokens, identity, rest[1] if len(rest) > 1 else None)
        else:
            raise ValueError(f"unknown prefix event {kind}")
    return cache


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", type=Path, help='JSON lines: {"op": "save"|"load", "tokens": [...], "identity": "m0"}')
    parser.add_argument("--limit-bytes", type=int, required=True)
    parser.add_argument("--bytes-per-token", type=int, required=True)
    parser.add_argument("--policy", choices=("fifo", "reuse"), default="reuse")
    args = parser.parse_args()
    events = []
    for line in args.trace.read_text().splitlines():
        if line.strip():
            row = json.loads(line)
            if row["op"] == "failure":
                events.append(("failure", ()))
            else:
                events.append((row["op"], row["tokens"], row.get("identity", "m0"), row.get("resumed")))
    cache = replay(events, args.limit_bytes, args.bytes_per_token, args.policy)
    print(json.dumps({"policy": args.policy, **cache.stats()}, indent=2))
    return int(cache.limit > 0 and cache.peak > cache.limit)


if __name__ == "__main__":
    raise SystemExit(main())

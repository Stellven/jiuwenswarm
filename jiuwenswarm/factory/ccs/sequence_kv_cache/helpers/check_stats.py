"""Check the stats line sequence_kv_cache prints at teardown."""
import argparse
import json
from pathlib import Path
import re

from check_markers import read_signals

FIELDS = ('kv_bytes', 'n_ctx_requested', 'n_ctx_admitted', 'pos_peak', 'seq_releases', 'slot_failures')
# Each rule is (left, operator, right). A right side naming a field compares fields; a number is a literal.
RULES = (('n_ctx_admitted', '<=', 'n_ctx_requested'), ('pos_peak', '<=', 'n_ctx_admitted'))
# Fields that must be positive when the component engaged and zero when it was idle.
ENGAGE = ('kv_bytes', 'pos_peak')
# Field bounded by the admitted budget, or None when the component holds no admitted bytes.
BUDGET_FIELD = 'kv_bytes'


def read_stats(log, name):
    line = re.compile(rf"(?<![\w.]){re.escape(name)}: stats\b(.*)")
    found = [dict(re.findall(r"(\w+)=(-?\d+)", match[1])) for match in line.finditer(log)]
    return [{key: int(value) for key, value in row.items()} for row in found]


def problems(row, expect, admitted):
    issues = [f"missing field {field}" for field in FIELDS if field not in row]
    if issues:
        return issues
    negative = [field for field in FIELDS if row[field] < 0]
    issues += [f"negative field {field}" for field in negative]
    for left, operator, right in RULES:
        other = row[right] if right in row else int(right)
        holds = row[left] <= other if operator == "<=" else row[left] == other
        if not holds:
            issues.append(f"rule failed: {left} {operator} {right} ({row[left]} vs {other})")
    if expect == "engaged":
        issues += [f"{field} is zero, so the component did not engage" for field in ENGAGE if row[field] <= 0]
    if expect == "idle":
        if row["n_ctx_admitted"] != row["n_ctx_requested"]:
            issues.append("inactive fallback must restore the stock request")
        if admitted is not None:
            issues.append("an inactive stock fallback has no admitted budget")
        if row["pos_peak"] != 0:
            issues.append("inactive admission recorded a position")
    if admitted is not None and BUDGET_FIELD:
        if row[BUDGET_FIELD] > admitted:
            issues.append(f"{BUDGET_FIELD} {row[BUDGET_FIELD]} exceeds admitted {admitted}")
    return issues


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path)
    parser.add_argument("--name", default="sequence_kv_cache")
    parser.add_argument("--expect", choices=("any", "engaged", "idle"), default="any")
    parser.add_argument("--admitted-bytes", type=int, default=None,
                        help="Budget the component was admitted; bounds the budget field")
    args = parser.parse_args()
    try:
        log = args.log.read_text(errors="replace")
        rows = read_stats(log, args.name)
    except OSError as exc:
        parser.error(str(exc))
    if len(rows) != 1:
        print(json.dumps({"problems": [f"expected one stats line, found {len(rows)}"]}))
        return 1
    issues = problems(rows[0], args.expect, args.admitted_bytes)
    if args.expect == "idle":
        markers = read_signals(log, args.name)
        if len(markers["inactive"]) != 1 or markers["active"]:
            issues.append("expected one inactive decision and no active decision")
    print(json.dumps({"stats": rows[0], "problems": issues}, indent=2))
    return int(bool(issues))


if __name__ == "__main__":
    raise SystemExit(main())

"""Check the stats line quantized_matmul_kernel prints at teardown."""
import argparse
import json
from pathlib import Path
import re

FIELDS = ('calls', 'vector_path', 'tile_path', 'fallback_path', 'switch_changed')
# Each rule is (left, operator, right). A right side naming a field compares fields; a number is a literal.
RULES = (('vector_path', '<=', 'calls'), ('tile_path', '<=', 'calls'), ('fallback_path', '<=', 'calls'), ('switch_changed', '<=', 'calls'))
# Fields that must be positive when the component engaged and zero when it was idle.
ENGAGE = ('calls', 'switch_changed')
# Field bounded by the admitted budget, or None when the component holds no admitted bytes.
BUDGET_FIELD = None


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
    if sum(row[k] for k in ("vector_path", "tile_path", "fallback_path")) != row["calls"]:
        issues.append("path totals differ from calls")
    if expect == "unchanged" and (row["calls"] <= 0 or row["switch_changed"] != 0):
        issues.append("no-change control requires submissions and zero changed decisions")
    if expect == "engaged":
        issues += [f"{field} is zero, so the component did not engage" for field in ENGAGE if row[field] <= 0]
    if expect == "idle":
        issues += [f"{field} is positive in an idle run" for field in ENGAGE if row[field] > 0]
    if admitted is not None and BUDGET_FIELD:
        if row[BUDGET_FIELD] > admitted:
            issues.append(f"{BUDGET_FIELD} {row[BUDGET_FIELD]} exceeds admitted {admitted}")
    return issues


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path)
    parser.add_argument("--name", default="quantized_matmul_kernel")
    parser.add_argument("--expect", choices=("any", "engaged", "idle", "unchanged"), default="any")
    parser.add_argument("--admitted-bytes", type=int, default=None,
                        help="Budget the component was admitted; bounds the budget field")
    args = parser.parse_args()
    try:
        rows = read_stats(args.log.read_text(errors="replace"), args.name)
    except OSError as exc:
        parser.error(str(exc))
    if len(rows) != 1:
        print(json.dumps({"problems": [f"expected one stats line, found {len(rows)}"]}))
        return 1
    issues = problems(rows[0], args.expect, args.admitted_bytes)
    print(json.dumps({"stats": rows[0], "problems": issues}, indent=2))
    return int(bool(issues))


if __name__ == "__main__":
    raise SystemExit(main())

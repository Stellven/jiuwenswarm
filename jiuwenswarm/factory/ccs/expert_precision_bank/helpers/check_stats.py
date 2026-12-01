"""Check the stats line expert_precision_bank prints at teardown."""
import argparse
import json
from pathlib import Path
import re

FIELDS = ('layers', 'banked_layers', 'experts', 'hot_experts', 'cold_experts', 'hot_nodes', 'cold_nodes')
# Each rule is (left, operator, right). A right side naming a field compares fields; a number is a literal.
RULES = (('banked_layers', '<=', 'layers'), ('hot_experts', '<=', 'experts'), ('cold_experts', '<=', 'experts'))
# Fields that must be positive when the component engaged and zero when it was idle.
ENGAGE = ('banked_layers', 'hot_experts', 'hot_nodes')
# Field bounded by the admitted budget, or None when the component holds no admitted bytes.
BUDGET_FIELD = None


def read_stats(log, name):
    line = re.compile(rf"(?<![\w.]){re.escape(name)}: stats\b(.*)")
    rows = []
    for match in line.finditer(log):
        pairs = re.findall(r"\b(\w+)=(\S+)", match[1])
        row = dict(pairs)
        if len(pairs) != len(row):
            raise ValueError("bank_stats_fields: duplicate counter")
        if any(not re.fullmatch(r"-?[0-9]+", row[field]) for field in FIELDS if field in row):
            raise ValueError("bank_stats_fields: malformed counter")
        rows.append({field: int(value) for field, value in row.items() if re.fullmatch(r"-?[0-9]+", value)})
    return rows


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
        issues += [f"{field} is positive in an idle run" for field in ENGAGE if row[field] > 0]
    if admitted is not None and BUDGET_FIELD:
        if row[BUDGET_FIELD] > admitted:
            issues.append(f"{BUDGET_FIELD} {row[BUDGET_FIELD]} exceeds admitted {admitted}")
    return issues


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path)
    parser.add_argument("--name", default="expert_precision_bank")
    parser.add_argument("--expect", choices=("any", "engaged", "idle"), default="any")
    parser.add_argument("--admitted-bytes", type=int, default=None,
                        help="Budget the component was admitted; bounds the budget field")
    args = parser.parse_args()
    try:
        rows = read_stats(args.log.read_text(errors="replace"), args.name)
    except OSError as exc:
        parser.error(str(exc))
    except ValueError as exc:
        print(json.dumps({"problems": [str(exc)]}))
        return 1
    if len(rows) != 1:
        print(json.dumps({"problems": [f"expected one stats line, found {len(rows)}"]}))
        return 1
    issues = problems(rows[0], args.expect, args.admitted_bytes)
    print(json.dumps({"stats": rows[0], "problems": issues}, indent=2))
    return int(bool(issues))


if __name__ == "__main__":
    raise SystemExit(main())

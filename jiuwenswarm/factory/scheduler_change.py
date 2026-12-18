"""Scheduler-owned, non-activating verification of a truncated finalization list.

Only the installed Scheduler is read. The request supplies evidence and a pin,
never executable bytes, module names, local paths or commands.
"""
from __future__ import annotations

import ast
import difflib
import hashlib
import importlib.util
import json
import re
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from . import scheduler, taskgraph
from .store import Store


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def propose(source):
    """Only undo a slice of the already eligibility-checked list at the return boundary."""
    tree = ast.parse(source)
    owners = [item for item in tree.body if isinstance(item, ast.FunctionDef) and item.name == "next_work"]
    if len(owners) != 1:
        return None
    edits = []
    for statement in owners[0].body:
        if not isinstance(statement, ast.Return) or not isinstance(statement.value, ast.Call):
            continue
        for arg in statement.value.keywords:
            value = arg.value
            if (arg.arg == "to_finalize" and isinstance(value, ast.Subscript)
                    and isinstance(value.slice, ast.Slice) and isinstance(value.value, ast.Name)
                    and value.value.id == "to_finalize" and value.lineno == value.end_lineno):
                edits.append(value)
    if len(edits) != 1:
        return None
    expr = edits[0]
    lines = source.splitlines(keepends=True)
    line = lines[expr.lineno - 1].encode()
    lines[expr.lineno - 1] = (line[:expr.col_offset] + b"to_finalize" + line[expr.end_col_offset:]).decode()
    return "".join(lines)


def probe(module, ids):
    """Replay an independent frontier using the real Factory task graph and guards."""
    blocked = "held_control"
    while blocked in ids:
        blocked += "_x"
    child = "dependent_control"
    while child in ids:
        child += "_x"
    with TemporaryDirectory() as temp, Store(Path(temp)) as store:
        task_id = "frontier"
        store.create_task(dict(task_id=task_id, objective="Verify the finalization boundary",
                               constraints={}, budget={"max_turns": 20, "wall_clock_s": 600}, allowed_effects=[]))
        check = dict(outputs=[dict(name="result", kind="evidence", criteria=["The node produced its result."])],
                     ccs=[], verifier=dict(review=True))
        nodes = [taskgraph._node(dict(node_id=key, kind="integrate", title=key,
                                      depends_on=[ids[0]] if key == child else [], check=check), 0)
                 for key in [*ids, blocked, child]]
        nodes[-2]["hold"] = "Pending operator review"
        with store._transaction():
            taskgraph._apply_patch(store, task_id, {"add": nodes}, 0, 0, seed=True, planner="scheduler-trial")
        work = module.next_work(store, task_id)
        return [entry["node_id"] for entry in work["to_finalize"]]


def verify(request):
    path = Path(scheduler.__file__).resolve()
    raw = path.read_bytes()
    result = dict(schema="factory.scheduler-trial/1", source_sha256=_sha(raw), run_id=request["run_id"],
                  status="rejected", activation=False)
    if (request.get("schema") != "rsi.scheduler-change/1" or request.get("target") != "scheduler.next_work"
            or result["source_sha256"] != request.get("source_sha256")):
        return dict(result, reason="Scheduler source or target differs from the diagnosis")
    replay = request["replay"]
    ids = replay["expected"]
    if (not isinstance(ids, list) or not 1 <= len(ids) <= 256
            or any(not isinstance(n, str) or not n or len(n) > 128 for n in ids)
            or len(set(ids)) != len(ids) or not replay["missing"]
            or replay["missing"] != [k for k in ids if k not in replay["observed"]]):
        return dict(result, reason="Invalid finalization evidence")
    parent = probe(scheduler, ids)
    if parent != replay["observed"]:
        return dict(result, reason="Did not reproduce the original missing IDs", observed=parent)
    original = raw.decode()
    candidate = propose(original)
    if candidate is None:
        return dict(result, status="unsupported", reason="No isolated return-list slice found")
    patch = "".join(difflib.unified_diff(original.splitlines(True), candidate.splitlines(True),
                                        "a/jiuwenswarm/factory/scheduler.py", "b/jiuwenswarm/factory/scheduler.py"))
    tail = re.fullmatch(r"(.*?)([0-9]+)", ids[-1])
    extra = tail[1] + str(int(tail[2]) + 1) if tail else "extra_" + str(len(ids))
    while extra in ids:
        extra += "_x"
    larger = [*ids, extra]
    checks = []
    with TemporaryDirectory() as stage:
        trial = Path(stage) / "scheduler.py"
        trial.write_bytes(candidate.encode())
        spec = importlib.util.spec_from_file_location("jiuwenswarm.factory._scheduler_trial", trial)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        try:
            spec.loader.exec_module(module)
            for expected in (ids, larger, list(reversed(ids))):
                actual = probe(module, expected)
                checks.append(dict(expected=expected, observed=actual))
        finally:
            sys.modules.pop(spec.name, None)
    passed = all(test["expected"] == test["observed"] for test in checks)
    return dict(result, status="verified" if passed else "rejected", parent=parent, tests=checks, patch=patch,
                candidate_sha256=_sha(candidate.encode()), patch_sha256=_sha(patch.encode()))


if __name__ == "__main__":
    print(json.dumps(verify(json.load(sys.stdin))))

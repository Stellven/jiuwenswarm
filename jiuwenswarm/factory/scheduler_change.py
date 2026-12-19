"""Scheduler-owned, non-activating verification of a truncated finalization list.

Resolve the enrolled plan, Scheduler revision and frontier at the Factory
boundary. Run the pinned source and proposed change only in isolated workers.
"""
from __future__ import annotations

import ast
import difflib
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import sysconfig
from tempfile import TemporaryDirectory, TemporaryFile


SOURCE = Path(__file__).resolve().with_name("scheduler.py")
AUTHORITY = SOURCE.parents[2] / "packages/software-factory-rsi/integrations/m2/scheduler-proposal.mjs"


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
    from . import taskgraph
    from .store import Store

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


_WORKER = """
import json, sys
sys.path[:0] = ['/trial', '/site']
from jiuwenswarm.factory import scheduler
from jiuwenswarm.factory.scheduler_change import probe
print(json.dumps([probe(scheduler, ids) for ids in json.load(sys.stdin)]))
"""


def _isolated_probe(source, cases):
    """Run module initialization and next_work in a disposable Linux namespace."""
    launcher = shutil.which("bwrap")
    if not launcher or sys.platform != "linux":
        raise ValueError("Scheduler trials require Linux bubblewrap")
    python = Path(sys.executable).resolve()
    with TemporaryDirectory(prefix="scheduler-trial-") as temp, TemporaryFile() as output:
        # No checkout, operations state, run store or credentials in the child.
        # Only package sources, the selected bytes and runtime libraries are
        # mounted read-only. Each probe creates a new Store in bounded tmpfs.
        stage = Path(temp)
        (stage / "jiuwenswarm").mkdir()
        # Force the staged package to win over any installed distribution.
        (stage / "jiuwenswarm/__init__.py").touch()
        for package in ("factory", "ccv2"):
            target = stage / "jiuwenswarm" / package
            target.mkdir()
            for path in (SOURCE.parents[1] / package).glob("*.py"):
                if path != SOURCE and not path.is_symlink():
                    shutil.copyfile(path, target / path.name)
        schemas = stage / "jiuwenswarm/factory/schemas"
        schemas.mkdir()
        for path in (SOURCE.parent / "schemas").glob("*.schema.json"):
            if not path.is_symlink():
                shutil.copyfile(path, schemas / path.name)
        (stage / "jiuwenswarm/factory/scheduler.py").write_bytes(source)
        (stage / "tmp").mkdir()
        command = [launcher, "--unshare-all", "--unshare-user", "--disable-userns",
                   "--die-with-parent", "--new-session", "--cap-drop", "ALL", "--clearenv"]
        for lib in ("/lib", "/lib64", "/usr/lib", "/usr/bin/prlimit", str(python)):
            if Path(lib).exists():
                command.extend(["--ro-bind", lib, lib])
        if not python.is_relative_to("/usr/bin"):
            lib = str(Path(sys.base_prefix) / "lib")
            command.extend(["--ro-bind", lib, lib])
        command.extend(["--ro-bind", sysconfig.get_path("purelib"), "/site",
                        "--ro-bind", str(stage), "/trial", "--chdir", "/trial",
                        "--size", "33554432", "--tmpfs", "/trial/tmp", "--setenv", "TMPDIR", "/trial/tmp",
                        "--remount-ro", "/",
                        "/usr/bin/prlimit", "--cpu=10", "--as=536870912", "--fsize=8388608",
                        "--nofile=64", "--nproc=1", "--core=0", "--", str(python), "-ISB", "-c", _WORKER])
        subprocess.run(command, input=json.dumps(cases).encode(), cwd=stage, env={}, stdout=output,
                       stderr=subprocess.DEVNULL, check=True, timeout=20)
        output.seek(0)
        data = output.read(1024 * 1024 + 1)
        if len(data) > 1024 * 1024:
            raise ValueError("Oversized Scheduler trial response")
        observed = json.loads(data)
    if (not isinstance(observed, list) or len(observed) != len(cases)
            or any(not isinstance(ids, list) or len(ids) > len(case) + 2
                   or any(not isinstance(key, str) or len(key) > 256 for key in ids)
                   for ids, case in zip(observed, cases))):
        raise ValueError("Invalid Scheduler trial response")
    return observed


def _recorded_request(request):
    """Resolve only the enrolled scope, immutable request and authenticated M2 history."""
    result = subprocess.run(["node", str(AUTHORITY)], input=json.dumps(request).encode(),
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=30)
    return json.loads(result.stdout)


def verify(request):
    raw = SOURCE.read_bytes()
    result = dict(schema="factory.scheduler-trial/1", source_sha256=_sha(raw), status="rejected", activation=False)
    if (not isinstance(request, dict) or request.get("schema") != "rsi.scheduler-change/1"
            or request.get("target") != "scheduler.next_work" or request.get("source_sha256") != result["source_sha256"]):
        return dict(result, reason="Scheduler source or target differs from the diagnosis")
    try:
        recorded = _recorded_request(request)
    except (OSError, ValueError, subprocess.SubprocessError):
        return dict(result, reason="No matching enrolled Scheduler request and recorded run")
    if recorded != request:
        return dict(result, reason="Scheduler source or request differs from the recorded diagnosis")
    result.update(run_id=recorded["run_id"], revision=recorded["revision"],
                  plan_record_sha256=recorded["plan_record_sha256"], replay=recorded["replay"])
    replay = recorded["replay"]
    ids = replay["expected"]
    if (not isinstance(ids, list) or not 1 <= len(ids) <= 256
            or any(not isinstance(n, str) or not n or len(n) > 128 for n in ids)
            or len(set(ids)) != len(ids) or not replay["missing"]
            or replay["missing"] != [k for k in ids if k not in replay["observed"]]):
        return dict(result, reason="Invalid finalization evidence")
    try:
        parent, = _isolated_probe(raw, [ids])
    except (OSError, ValueError, subprocess.SubprocessError):
        return dict(result, reason="Isolated Scheduler reproduction failed")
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
    cases = [ids, larger, list(reversed(ids))]
    try:
        observations = _isolated_probe(candidate.encode(), cases)
    except (OSError, ValueError, subprocess.SubprocessError):
        return dict(result, reason="Isolated Scheduler candidate failed")
    checks = [dict(expected=expected, observed=actual) for expected, actual in zip(cases, observations)]
    if SOURCE.read_bytes() != raw:
        return dict(result, reason="Scheduler source changed during the trial")
    passed = all(test["expected"] == test["observed"] for test in checks)
    return dict(result, status="verified" if passed else "rejected", parent=parent, tests=checks, patch=patch,
                candidate_sha256=_sha(candidate.encode()), patch_sha256=_sha(patch.encode()))


if __name__ == "__main__":
    print(json.dumps(verify(json.load(sys.stdin))))

"""Run a real Scheduler -> Actor -> LabManager handoff in an isolated Factory.

The input task/contract is operator-authored qualification input, not a claimed
Planner output. This utility never substitutes a model runner or sends an HTTP
experiment itself. ``dispatch`` invokes the actual Scheduler and Actor; only the
Actor's scoped lab_manager.send publishes the request, which may start the Lab.

Input JSON: contract (object or JSON path), subjects, arm_subjects, optional
release_inputs (normal lab_manager.release arguments) and provenance (descriptive
source artifact identities). Paths in release_inputs must already be staged
inside HOME/agent-workspace, as required by the existing Actor boundary.

Examples::
    python -m deploy.lab_agent.scheduler_live prepare --home NEW_HOME --task TASK --spec INPUT.json
    python -m deploy.lab_agent.scheduler_live dispatch --home NEW_HOME --task TASK

Use the same isolated Factory home for the Manager's observed-report collector.
Configure its authenticated mailbox and real model endpoints through the normal
FACTORY_* environment. Credentials never belong in INPUT.json or the contract.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

NODE = "deliver"
GRANTS = ["process.exec", "workspace.read"]
SCHEMA = "factory.scheduler-lab-qualification/1"


def _read(path):
    value = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("Expected a JSON object")
    return value


def _write(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _inputs_path(home, task):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", task):
        raise ValueError("task must contain 1-80 letters, digits, underscore or hyphen")
    return home / "scheduler-live" / (task + ".inputs.json")


def prepare(home, task_id, spec_path):
    """Create one preliminary delivery task; never invoke a model or publish."""
    from jiuwenswarm.factory import contract_v2, node_contract, taskgraph
    from jiuwenswarm.factory.store import Store

    home, spec_path = Path(home).resolve(), Path(spec_path).resolve()
    inputs_path = _inputs_path(home, task_id)
    if (home / "factory.sqlite").exists() or inputs_path.exists():
        raise ValueError("prepare requires a fresh isolated Factory home; existing Factory state is never replaced")
    spec = _read(spec_path)
    unknown = set(spec) - {"contract", "subjects", "arm_subjects", "release_inputs", "provenance", "purpose"}
    if unknown:
        raise ValueError("Unknown qualification input fields: " + ", ".join(sorted(unknown)))
    contract = spec.get("contract")
    if isinstance(contract, str):
        contract = _read(spec_path.parent / contract)
    if not isinstance(contract, dict):
        raise ValueError("contract must be an object or JSON path")
    contract = copy.deepcopy(contract)
    extensions = contract.setdefault("extensions", {})
    if node_contract.EXTENSION in extensions:
        raise ValueError("Provide the Lab measurement contract without another task's node graph")
    subjects, arm_subjects = spec.get("subjects"), spec.get("arm_subjects")
    if not isinstance(subjects, dict) or not subjects or not isinstance(arm_subjects, dict) or not arm_subjects:
        raise ValueError("subjects and arm_subjects must be non-empty objects")
    arms = {a["id"] for a in contract.get("arms", [])}
    if set(arm_subjects) - arms or set(arm_subjects.values()) - set(subjects):
        raise ValueError("arm_subjects must bind declared contract arms to supplied subjects")
    release_inputs = spec.get("release_inputs")
    if release_inputs is not None and not isinstance(release_inputs, dict):
        raise ValueError("release_inputs must be an object")
    preliminary = {
        "node_id": NODE, "kind": "deliver", "stage": "preliminary",
        "objective": "Publish the exact operator-pinned qualification contract and engine subject through LabManager; do not invent or run measurements.",
        "hands_to": "lab_manager",
        "authority_ceiling": {"effects": GRANTS, "workspace": "read"},
        "outputs": [{"name": "receipt", "kind": "lab_request", "criteria": [
            "The sealed contract, supplied engine subject and every requested benchmark/profiling/SOL test are retained in the published Lab package.",
            "Only a real LabManager publication receipt establishes handoff; runtime results remain pending until the Lab reports.",
        ]}],
        "ccs": [], "work": {"helpful_ccs": ["factory.lab_manager"], "eligible_ccs": ["factory.lab_manager"]},
        "slots": [{"id": "bind", "at": "ccs", "kind": "ccs", "from": "catalog"}],
        "verifier": {"review": True},
    }
    extensions[node_contract.EXTENSION] = {"format": node_contract.FORMAT, "nodes": [preliminary]}
    contract_v2.validate(contract)
    home.mkdir(parents=True, exist_ok=True)
    (home / "agent-workspace").mkdir(exist_ok=True)
    contract_path = home / "scheduler-live" / (task_id + ".contract.json")
    _write(contract_path, contract)
    purpose = spec.get("purpose") or "Real Scheduler/Actor handoff for bounded combined Lab qualification."
    inputs = {
        "schema": SCHEMA, "task_id": task_id, "node_id": NODE,
        "origin": "operator-authored qualification task; real Scheduler/Actor dispatch",
        "contract_path": str(contract_path), "contract_sha256": hashlib.sha256(contract_path.read_bytes()).hexdigest(),
        "subjects": subjects, "arm_subjects": arm_subjects, "purpose": purpose,
        "release_inputs": release_inputs, "provenance": spec.get("provenance") or {},
    }
    _write(inputs_path, inputs)
    with Store(home) as store:
        task = store.create_task({
            "task_id": task_id, "objective": purpose, "contract_id": str(contract_path),
            "allowed_effects": GRANTS, "target": contract["target"],
            "budget": {"max_turns": 4, "wall_clock_s": 1800},
            "constraints": {"contract_sha256": inputs["contract_sha256"]},
            "operator_labels": {"qualification_origin": inputs["origin"]},
        })
        task["plan"] = {"format": "factory.plan/1", "planner": "operator qualification bootstrap",
                        "nodes": [{"node_id": NODE, "node_contract": NODE, "depends_on": []}]}
        taskgraph.seed_plan(store, task)
        store.put_artifact(task_id, "scheduler-live:inputs", json.dumps(inputs).encode("utf-8"), "application/json", None)
    return {"schema": SCHEMA, "state": "prepared", "home": str(home), "task_id": task_id,
            "contract_sha256": inputs["contract_sha256"], "published": False}


def _calls(path):
    calls = []
    if not path.is_file():
        return calls
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("event_type", event.get("event")) != "chat.tool_call":
            continue
        arguments = (event.get("tool_call") or {}).get("arguments") or {}
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except ValueError:
                continue
        if isinstance(arguments, dict) and arguments.get("capability"):
            calls.append({"cc": arguments.get("cc"), "capability": arguments["capability"]})
    return calls


def audit(home, task_id):
    """Verify actual model-tool events, sealed Store artifact and remote publication."""
    from jiuwenswarm.factory import scheduler
    from jiuwenswarm.factory.lab_mailbox import canonical
    from jiuwenswarm.factory.lab_manager import LabManager
    from jiuwenswarm.factory.store import Store

    home = Path(home).resolve()
    inputs = _read(_inputs_path(home, task_id))
    scheduler_calls = _calls(home / "sessions" / (task_id + ".scheduler.jsonl"))
    actor_calls = _calls(home / "sessions" / (task_id + ".jsonl"))
    if not any(c["cc"] == "factory.scheduler" and c["capability"] == "propose" for c in scheduler_calls):
        raise ValueError("No actual Scheduler propose tool event was recorded")
    required = {"draft_task", "compose", "send"}
    if inputs.get("release_inputs") is not None:
        required.add("release")
    seen = {c["capability"] for c in actor_calls if c["cc"] == "factory.lab_manager"}
    if required - seen:
        raise ValueError("Actor did not invoke required LabManager tools: " + ", ".join(sorted(required - seen)))
    with Store(home) as store:
        finals = [r for r in scheduler.recorded_finals(store, task_id) if r["node_id"] == NODE]
        if not finals or finals[-1].get("by") != "scheduler-agent":
            raise ValueError("Delivery has no final admitted from the actual Scheduler agent")
        rows = store._db.execute('SELECT "values" FROM observations WHERE task_id=? AND kind=? ORDER BY rowid', (task_id, "lab_request"))
        requests = [json.loads(row[0]) for row in rows]
        if len(requests) != 1:
            raise ValueError("Qualification must produce exactly one retained Lab request")
        request = requests[0]
        rid, pid = request["request_id"], request["package_id"]
        raw = store.artifact_bytes(task_id, "lab-package:" + pid)
        package = json.loads(raw)
        expected = _read(inputs["contract_path"])
        if package["contract"]["document"] != expected:
            raise ValueError("Published contract differs from the operator-pinned qualification contract")
        manager = LabManager(store)
        expected_draft = manager.draft_task(
            task_id, arm_subjects=inputs["arm_subjects"], subjects=inputs["subjects"],
            lab_task_id=task_id + "-lab", purpose=inputs["purpose"],
        )
        if expected_draft["problems"]:
            raise ValueError("Pinned draft no longer validates")
        for key in ("tests", "arms"):
            if package["lab_task"][key] != expected_draft["lab_task"][key]:
                raise ValueError("Actor changed the requested " + key)
        if canonical(manager.mailbox.package(rid)) != canonical(package):
            raise ValueError("Remote mailbox package differs from the stored Actor-composed package")
        thread = manager.mailbox.thread(rid)
        messages = [m for m in thread["messages"] if m.get("sender") == "factory" and m.get("type") == "request"]
        if len(messages) != 1 or messages[0]["body"].get("package_id") != pid:
            raise ValueError("Remote mailbox has no unique matching published request")
        subject_names = set(inputs["subjects"])
        if set(package["lab_task"]["subjects"]) != subject_names:
            raise ValueError("Actor changed the supplied subjects")
        for name in subject_names:
            if package["lab_task"]["subjects"][name] != inputs["subjects"][name]:
                raise ValueError("Actor changed a supplied engine subject")
        receipt = {
            "schema": SCHEMA, "state": "published", "origin": inputs["origin"],
            "task_id": task_id, "node_id": NODE, "request_id": rid, "package_id": pid,
            "package_sha256": hashlib.sha256(raw).hexdigest(), "contract_sha256": package["contract"]["sha256"],
            "release_digest": (package.get("release") or {}).get("digest"),
            "request_message_id": messages[0]["id"], "scheduler_calls": scheduler_calls, "actor_calls": actor_calls,
            "scheduler_model": os.environ.get("FACTORY_SCHEDULER_MODEL"), "actor_model": os.environ.get("FACTORY_ACTOR_MODEL"),
            "tests": package["lab_task"]["tests"], "provenance": inputs["provenance"],
            "runtime_result": "not assessed by this handoff check",
        }
    _write(home / "scheduler-live" / (task_id + ".handoff.json"), receipt)
    return receipt


def dispatch(home, task_id, timeout):
    """Invoke actual model roles. The Actor alone composes and sends the request."""
    from jiuwenswarm.factory import scheduler, scheduler_handoff, taskgraph
    from jiuwenswarm.factory.store import Store

    home = Path(home).resolve()
    inputs = _read(_inputs_path(home, task_id))
    if hashlib.sha256(Path(inputs["contract_path"]).read_bytes()).hexdigest() != inputs["contract_sha256"]:
        raise ValueError("Prepared qualification contract changed")
    with Store(home) as store:
        finals = [r for r in scheduler.recorded_finals(store, task_id) if r["node_id"] == NODE]
    if not finals:
        final = scheduler_handoff.finalize_node(home, task_id, node_id=NODE)
        _write(home / "scheduler-live" / (task_id + ".scheduler-outcome.json"), final)
        if not final.get("admitted") or final.get("mode") != "scheduler-agent":
            raise ValueError("Real Scheduler did not admit the delivery node; see retained scheduler outcome")
    with Store(home) as store:
        node = next(n for n in taskgraph.plan_get(store, task_id)["nodes"] if n["node_id"] == NODE)
        scheduler.bind_dispatch(store, task_id, node)
        existing = store._db.execute('SELECT 1 FROM observations WHERE task_id=? AND kind=? LIMIT 1', (task_id, "lab_request")).fetchone()
    if existing:
        return audit(home, task_id)
    workflow = [
        "Use factory.lab_manager tools only for the handoff. Runtime evaluation belongs to the Lab, not you.",
        "If release_inputs is present, call release with exactly those inputs first and retain its release_digest.",
        "Call draft_task with the supplied arm_subjects, subjects, purpose and lab_task_id. Preserve every returned test unchanged; fail if problems are non-empty.",
        "Call compose with that returned lab_task and node_id=deliver, plus the release input set to the returned release_digest if created.",
        "Call send with the resulting package_id, idem_key=" + task_id + "-delivery and wait_for_report=false.",
        "Stop after a published request receipt. Do not load a model, run benchmarks, fabricate checks, modify inputs, or claim runtime success.",
    ]
    query = {"node_id": NODE, "qualification_workflow": workflow,
             "delivery_inputs": {"arm_subjects": inputs["arm_subjects"], "subjects": inputs["subjects"],
                                 "purpose": inputs["purpose"], "lab_task_id": task_id + "-lab",
                                 "release_inputs": inputs.get("release_inputs")}}
    actor_request = {"home": str(home), "task_id": task_id, "node_id": NODE, "turn": 1,
                     "session_id": task_id + "-delivery-" + str(int(time.time())),
                     "query": json.dumps(query), "grants": GRANTS}
    log = home / "scheduler-live" / (task_id + ".actor-process.log")
    with log.open("w", encoding="utf-8") as output:
        completed = subprocess.run([sys.executable, "-m", "jiuwenswarm.factory.node_worker"],
                                   input=json.dumps(actor_request), text=True, stdout=output, stderr=subprocess.STDOUT,
                                   timeout=timeout, check=False)
    if completed.returncode:
        raise ValueError("Actor process failed; inspect retained process/session logs")
    return audit(home, task_id)



def collect(home, task_id, timeout, interval=3):
    """Use the ordinary report collector; notification remains the Manager's job."""
    from jiuwenswarm.factory.lab_manager import LabManager
    from jiuwenswarm.factory.store import Store

    home = Path(home).resolve()
    handoff = _read(home / "scheduler-live" / (task_id + ".handoff.json"))
    deadline = time.monotonic() + timeout
    with Store(home) as store:
        manager = LabManager(store)
        while True:
            report = manager.report(task_id, handoff["request_id"])
            if report.get("state") == "reported":
                _write(home / "scheduler-live" / (task_id + ".collected.json"), report)
                if not report.get("valid"):
                    raise ValueError("Lab report was retained but rejected; inspect collected.json")
                return report
            if report.get("state") in {"failed", "rejected", "cancelled"}:
                _write(home / "scheduler-live" / (task_id + ".collected.json"), report)
                raise ValueError("Lab ended without a report: " + str(report["state"]))
            if time.monotonic() >= deadline:
                _write(home / "scheduler-live" / (task_id + ".collected.json"), report)
                raise TimeoutError("Lab report remains pending; re-run collect to resume")
            time.sleep(min(interval, max(0, deadline - time.monotonic())))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("prepare", "dispatch", "audit", "collect"):
        sub = commands.add_parser(name)
        sub.add_argument("--home", required=True)
        sub.add_argument("--task", required=True)
        if name == "prepare":
            sub.add_argument("--spec", required=True)
        if name in ("dispatch", "collect"):
            sub.add_argument("--timeout", type=float, default=900)
    args = parser.parse_args(argv)
    if args.command == "prepare":
        result = prepare(args.home, args.task, args.spec)
    elif args.command in ("dispatch", "collect"):
        if not 1 <= args.timeout <= 1800:
            parser.error("timeout must be between 1 and 1800 seconds")
        action = dispatch if args.command == "dispatch" else collect
        result = action(args.home, args.task, args.timeout)
    else:
        result = audit(args.home, args.task)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

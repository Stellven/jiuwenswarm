"""Projection of the registered Spark CPU probe into the v0.4 Manager evidence contract."""

import json

from .assets import digest as native_digest, require, sha
from .journal import canonical
from .probe_contract import ADAPTER, probe_case

EXTENSION = "factory.lab-control"
FILENAME = "control-evidence.json"
SAMPLE = "resources.jsonl"
MAX_SIZE = 64 << 10


def plan_of(package):
    return package["lab_task"].get("extensions", {}).get(EXTENSION)


def make_evidence(package, request, report, sample_bytes):
    from jiuwenswarm.factory.lab_control.verification import evidence_plan_digest

    plan = plan_of(package)
    context = plan["context"]
    require(
        plan["purpose"] == "fast_screening"
        and context["target_id"] == request["target"]
        and request["cases"] == [probe_case(request["arms"][0]["id"])]
        and len(request["arms"]) == 1
        and len(plan["passes"]) == 1
        and plan["passes"][0] == dict(id="smoke", test_ids=[ADAPTER], profiled=False)
        and plan["plan_sha256"] == evidence_plan_digest(plan)
        and report["request_id"] == request["request_id"]
        and report["attempt_id"] == request["attempt_id"],
        "Unsupported or unbound Spark control run",
    )
    values = {}
    if sample_bytes is not None:
        require(0 < len(sample_bytes) <= MAX_SIZE, "Invalid control telemetry size")
        sample = json.loads(sample_bytes)
        require(
            sample["schema"] == "spark-agent.telemetry/1"
            and sample["phase"] == "infrastructure-probe"
            and sample["request_id"] == request["request_id"]
            and sample["attempt_id"] == request["attempt_id"]
            and sha(sample.get("container_id"))
            and any(
                row["kind"] == "container" and row["object_id"] == sample["container_id"]
                for row in report["cleanup"]["journaled_resources"]
            ),
            "Telemetry sample belongs to a different probe attempt or container",
        )
        values = {
            "agent_rss_bytes": sample["agent"]["rss_bytes"],
            "host_mem_available_bytes": sample["system_mem_available_bytes"],
        }
    telemetry = {}
    for name, expected in plan["expected_telemetry"].items():
        value = values.get(name)
        if expected["status"] == "unavailable":
            row = dict(
                status="unavailable", value=None, reason="Required hooks unavailable in the sealed plan"
            )
        elif type(value) is int and value >= 0:
            row = dict(status="ok", value=value)
        else:
            row = dict(
                status="unavailable",
                value=None,
                reason="No verified value for this metric in the Spark sample",
            )
        telemetry[name] = row
    clean = (report["cleanup_status"], report["machine_readiness"]) == ("clean", "ready")
    failure = (
        "none"
        if report["execution_outcome"] == "cancelled"
        or (report["execution_outcome"] == "completed" and report["check_outcome"] == "passed")
        else "smoke_failed"
    )
    result = dict(
        schema="factory.lab-control-evidence/1",
        **{key: context[key] for key in ("version_id", "run_id", "target_id", "proposal_id")},
        plan_sha256=plan["plan_sha256"],
        telemetry=telemetry,
        failure_class=failure if clean else "infra_failed",
        readiness="ready" if clean else "degraded",
        paired_samples=[],
    )
    data = canonical(result)
    require(len(data) <= MAX_SIZE, "Control evidence exceeds metadata limit")
    return data


def _validate_teardown(package, directive):
    from jiuwenswarm.factory.lab_control.history import digest
    from jiuwenswarm.factory.lab_control.lifecycle import validate_directive

    validate_directive(directive)
    context = plan_of(package)["context"]
    require(
        directive["action"] == "teardown_container"
        and directive["idem_key"]
        == "directive-" + digest({k: v for k, v in directive.items() if k != "idem_key"})
        and all(directive[k] == context[k] for k in ("target_id", "run_id", "version_id")),
        "Directive does not bind this sealed run",
    )


def teardown_proof(package, directive, job, rows):
    _validate_teardown(package, directive)
    require(
        job["target"] == directive["target_id"]
        and job["request"]["package_sha256"] == native_digest(package)
        and sha(job["manifest_sha256"])
        and job["report_validity"] == "valid"
        and (job["cleanup_status"], job["machine_readiness"]) == ("clean", "ready"),
        "Teardown requires the exact sealed run and verified native cleanup",
    )
    require(
        all(
            r["attempt_id"] == job["attempt_id"]
            and r["generation"] == job["generation"]
            and r["kind"] in ("scratch", "container")
            and r["state"] == "removed"
            and r["object_id"]
            for r in rows
        ),
        "Owned resources have not been reconciled",
    )
    ids = [row["object_id"] for row in rows if row["kind"] == "container"]
    require(
        all(sha(i) for i in ids) and (job["execution_outcome"] != "completed" or len(ids) == 1),
        "Missing or invalid container identity for completed probe",
    )
    return dict(
        ack=True,
        attempt_id=job["attempt_id"],
        manifest_sha256=job["manifest_sha256"],
        removed_container_ids=ids,
    )


def handle_teardown(lab, rid, package, job, rows, thread, *, attempt_id=None, confirm_unstarted=None):
    """Confirm already completed teardown from the journal. Never stop work from a mailbox question."""
    from jiuwenswarm.factory.lab_control.lifecycle import DIRECTIVE_SCHEMA

    answers = {
        m["body"].get("question"): m["body"].get("data")
        for m in thread["messages"]
        if m["sender"] == "lab" and m["type"] == "answer"
    }
    finished = False
    for m in thread["messages"]:
        if m["sender"] != "factory" or m["type"] != "question":
            continue
        try:
            directive = json.loads(m["body"].get("text", ""))
        except (TypeError, ValueError):
            continue
        if not isinstance(directive, dict) or directive.get("schema") != DIRECTIVE_SCHEMA:
            continue
        try:
            _validate_teardown(package, directive)
        except (KeyError, TypeError, ValueError) as exc:
            if m["id"] in thread["open_questions"]:
                lab.answer(rid, m["id"], f"Spark declined lifecycle directive: {exc}", data={"ack": False})
            continue
        identity = dict(request_id=rid, attempt_id=attempt_id or job["attempt_id"], package_id=package.get("package_id"))
        uncertain = dict(ack=False, cleanup_status="uncertain", **identity)
        never_started = dict(ack=True, cleanup_status="not_started", removed_container_ids=[], **identity)
        opened = m["id"] in thread["open_questions"]
        previous = answers.get(m["id"])
        result = uncertain
        if job is None:
            # The signed-in lab already published its point-in-time readiness check if the
            # reply was committed before a transport error. Do not reclassify it on replay.
            if opened and confirm_unstarted is not None:
                try:
                    if confirm_unstarted():
                        result = never_started
                except (OSError, ValueError, RuntimeError):
                    pass  # Unavailable live inventory cannot certify a clean host.
            elif not opened and isinstance(previous, dict) and previous.get("result") == never_started:
                result = never_started
        elif thread.get("state", "reported") == "reported":
            try:
                result = teardown_proof(package, directive, job, rows)
            except (KeyError, TypeError, ValueError):
                pass  # A bound directive gets an explicit uncertain outcome when cleanup lacks proof.
        data = dict(ack=result["ack"], idem_key=directive["idem_key"], action=directive["action"], result=result)
        if not opened:
            # Older workers left a bare negative reply on a failed cleanup. Recognize
            # it only with the matching sealed, quarantined report for this question.
            legacy_quarantine = (
                isinstance(previous, dict) and set(previous) == {"ack"} and previous["ack"] is False
                and thread.get("state") == "reported" and job is not None
                and job["report_validity"] == "valid" and job["machine_readiness"] == "quarantined"
                and sha(job["manifest_sha256"]) and job["request"]["package_sha256"] == native_digest(package)
                and job["target"] == directive["target_id"] and job["request"]["request_id"] == rid
            )
            finished |= previous == data or legacy_quarantine
            continue
        if result == never_started:
            note = "No native attempt was submitted. Spark verified its idle inventory."
        elif result["ack"]:
            note = "The Spark journal confirms this attempt's owned resources were removed."
        else:
            note = "Spark cannot certify cleanup and readiness for this attempt."
        lab.answer(rid, m["id"], note, data=data)
        finished = True
    return finished

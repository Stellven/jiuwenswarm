"""Run a fresh Manager-to-Spark mailbox exchange using synthetic model execution on CPU."""

from __future__ import annotations

import argparse
import json
import uuid
from pathlib import Path

from .mailbox_fixture import dispatch_smoke, mailbox_peers, smoke_worker
from .offline_demo import FixtureBackend, setup


def run_demo(directory: Path, emit):
    """Create a fresh private workspace and notify the observer after each committed operation.

    The observer receives (stage, JSON detail). Local store, mailbox and native
    journal data remain in the workspace after the private HTTP server stops.
    """
    from jiuwenswarm.lab_agent.muk_receiver import receive_spark_report

    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    run_id = uuid.uuid4().hex[:12]
    task_id = "mailbox-demo-" + run_id
    idem = "dispatch-" + run_id
    backend = FixtureBackend()
    native, cfg, spark = setup(directory / "spark", backend)
    native["attempt_id"] = "smoke-" + run_id
    spark.reconcile()

    def on_lab_post(message):
        # The RemoteMailbox already received the server's successful commit response.
        if message["type"] == "accepted":
            admission = worker.lab.admission(message["request_id"])
            emit("accepted", {"message": message, "admission": admission})
        elif message["type"] == "progress":
            emit("progress", {"message": message, **message["body"]["data"]})

    with mailbox_peers(directory, on_lab_post=on_lab_post) as (manager, lab_box):
        request, contract_bytes = dispatch_smoke(directory, manager, native, cfg, task_id, idem)
        rid, attempt = request["request_id"], request["attempt_id"]
        case = request["cases"][0]
        mailbox = manager.mailbox
        package = mailbox.package(rid)
        requested = mailbox.latest(rid, "request")
        emit(
            "request",
            {
                "task_id": task_id,
                "request_id": rid,
                "attempt_id": attempt,
                "target": request["target"],
                "case_id": case["id"],
                "prompt": case["config"]["prompt"],
                "expected": case["config"]["expected"],
                "max_tokens": case["config"]["max_tokens"],
                "package_id": package["package_id"],
                "contract_sha256": request["contract_sha256"],
                "release_digest": requested["body"]["release_digest"],
                "message": requested,
                "task": package["lab_task"],
            },
        )

        worker = smoke_worker(directory, lab_box, spark, request, contract_bytes)
        if worker.step(rid) != "running":
            raise RuntimeError("Spark did not admit the dispatched fixture request")
        if not spark.once() or backend.launches != 1:
            raise RuntimeError("Expected a single fixture execution")

        job = spark.journal.get(attempt)
        with spark.evidence.open_artifact(attempt, "report.json") as stream:
            native_report = json.load(stream)
        raw_name = f"{case['arm']}/{case['id']}/response.json"
        with spark.evidence.open_artifact(attempt, raw_name) as stream:
            response = json.load(stream)
        emit(
            "execution",
            {
                "attempt_id": attempt,
                "execution_outcome": job["execution_outcome"],
                "response": response,
                "checks": native_report["checks"],
                "observations": native_report["observations"],
                "manifest_sha256": job["manifest_sha256"],
                "manifest": spark.evidence.manifest(attempt),
                "journal_events": spark.journal.events(attempt),
            },
        )

        if worker.step(rid) != "reported":
            raise RuntimeError("Spark did not publish the sealed report")
        report = mailbox.latest(rid, "report")
        emit(
            "report",
            {
                "message_id": report["id"],
                "outcome": report["body"]["outcome"],
                "checks": report["body"]["checks"],
                "results": report["body"]["results"],
                "attachments": report["files"],
                "message": report,
            },
        )

        ack = receive_spark_report(manager, task_id, rid, request)
        custody = json.loads(manager.store.artifact_bytes(task_id, rid + ":spark-custody.json"))
        if custody["ack"] != ack:
            raise RuntimeError("The Manager's committed receipt disagrees with its outgoing acknowledgement")
        receipt = custody["receipt"]
        result = manager.store.read(task_id, receipt["evidence_id"])["values"]
        emit(
            "receipt",
            {
                "receipt": receipt,
                "ack": ack,
                "verdict": result["verdict"],
                "valid": result["valid"],
                "message": mailbox.latest(rid, "question"),
            },
        )

        if worker.step(rid) != "acknowledged":
            raise RuntimeError("Spark did not record the Manager's acknowledgement")
        job = spark.journal.get(attempt)
        answer = mailbox.latest(rid, "answer")
        if job["receipt_sha256"] != ack["receipt_sha256"] or answer["body"].get("data") != ack:
            raise RuntimeError("The Spark journal or mailbox answer disagrees with the Manager's receipt")
        final = {
            "attempt_id": attempt,
            "receipt_sha256": job["receipt_sha256"],
            "transfer_state": job["transfer_state"],
            "message": answer,
        }
        emit("acknowledged", final)
        return final


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("new_directory", type=Path, help="new local directory for this one demo's evidence")
    args = parser.parse_args()

    def print_event(stage, detail):
        print(json.dumps({"stage": stage, "detail": detail}, ensure_ascii=False), flush=True)

    run_demo(args.new_directory, print_event)


if __name__ == "__main__":
    main()

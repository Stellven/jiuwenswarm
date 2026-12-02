"""Exercise the v0.4 LabControl and host Spark Agent together through the factory HTTP mailbox."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys

from jiuwenswarm.factory.lab_control.history import SQLiteHistoryStore
from jiuwenswarm.factory.lab_control.planning import PlanBuilder
from jiuwenswarm.factory.lab_control.service import LabControl
from jiuwenswarm.factory.lab_control.targets import Target, TargetRegistry
from jiuwenswarm.lab_agent.assets import digest
from jiuwenswarm.lab_agent.docker_probe import PROBE_ARGS
from jiuwenswarm.lab_agent.probe_contract import ADAPTER, INPUT_FILE, OUTPUT_BYTES
from .docker_probe_roundtrip import (
    DEFAULT_HOST_LOCK,
    attempt_roundtrip,
    authorize_dispatch,
    check_live_probe,
    probe_release_options,
    probe_spec,
    provision,
    verify_success,
    write_private,
)
from .mailbox_fixture import mailbox_peers

TASK = "spark-control-probe"
TEAM = "probe-team"
BASELINE = "first-observed-probe"


def accepted(response):
    if response.get("ack") is not True:
        raise ValueError(
            f"LabControl {response.get('error_code')}: {response.get('detail')}"
        )
    return response


def frozen_probe(directory):
    """The source sent by code_ready is exactly the registered, build-free probe program."""
    directory.mkdir(mode=0o700)
    (directory / "probe.py").write_bytes(PROBE_ARGS[-1].encode())

    def git(*args):
        return subprocess.run(
            [
                "git",
                "-C",
                str(directory),
                "-c",
                "user.name=Infrastructure fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "commit.gpgSign=false",
                *args,
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=15,
        ).stdout.strip()

    git("init", "--quiet", "--object-format=sha1")
    git("add", "probe.py")
    git("commit", "--quiet", "-m", "Register the CPU infrastructure probe")
    return git("rev-parse", "HEAD")


def setup_control(root, manager, cfg, input_id):
    target = cfg["target"]
    native, contract = probe_spec(cfg, input_id, 1, role="candidate")
    contract["contract_id"] = TASK
    contract["limits"]["wall_clock_s"] = native["budgets"]["total_s"]
    path = Path(write_private(root / "control-contract.json", contract))
    manager.store.create_task(
        dict(task_id=TASK, objective=contract["purpose"], contract_id=str(path))
    )
    caps = dict(admit_build_s=48, smoke_s=12, benchmark_s=0, profile_s=0)
    case = native["cases"][0]
    catalog = {
        ADAPTER: dict(
            phase="smoke",
            test=dict(
                id=ADAPTER,
                arms=["probe"],
                check=case["checks"][0],
                measure=case["metrics"],
            ),
        )
    }
    agreed = dict(
        plan_version="probe-v1",
        required_tests=[ADAPTER],
        smoke_tests=[ADAPTER],
        thresholds={},
        phase_caps=caps,
    )
    history = SQLiteHistoryStore(root / "control-history.sqlite")
    control = LabControl(
        {target: manager},
        TargetRegistry([Target(target, TEAM)]),
        PlanBuilder(catalog, agreed, {"agent_rss_bytes": {"tier": "T1"}}),
        history,
        shared_roots=[root / "source"],
    )
    commit = frozen_probe(root / "source")
    signal = dict(
        task_id=TASK,
        node_id="deliver",
        team_id=TEAM,
        idem_key="probe-code",
        source_ref=dict(
            checkout=str(root / "source"), commit=commit, recipe="llama-cpu-smoke"
        ),
        contract_ref=dict(
            id=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest()
        ),
    )
    ready = accepted(
        control.code_ready(signal, release_options=probe_release_options(cfg))
    )
    # LabControl's lineage schema also serves model runs. Here the model assets and template are empty.
    lineage = dict(
        test_graph_rev="probe-v1",
        knowledge_rev="registered-probe-v1",
        model=dict(
            checkpoint_revision="no-model",
            effective_compute_dtype="not-applicable",
            chat_template_sha256=hashlib.sha256(b"").hexdigest(),
            pack_members_sha256=digest([]),
        ),
        runtime=dict(
            target_profile=target, cache_state="cold", driver_cuda_os="no-cuda"
        ),
        workload=dict(digest=input_id),
        tool_versions={ADAPTER: case["version"]},
    )
    write_private(root / "code-ready.json", ready)
    return control, ready["code_id"], path, lineage


def dispatch_control(
    root,
    manager,
    control,
    code_id,
    contract_path,
    cfg,
    input_id,
    lineage,
    number,
    baseline=None,
):
    native, _ = probe_spec(cfg, input_id, number, role="candidate")
    extension = {k: v for k, v in native.items() if k != "schema"}
    request = dict(
        proposal_id=f"probe-{number}",
        team_id=TEAM,
        target_affinity=cfg["target"],
        purpose="fast_screening",
        hypothesis_id="cpu-probe",
        changed_components=["probe"],
        requested_tests=[ADAPTER],
        requested_telemetry=["agent_rss_bytes"],
        baseline_ref=baseline,
        t3_policy="degrade_to_unavailable",
        time_budget_s=native["budgets"]["total_s"],
        idem_key=f"probe-schedule-{number}",
    )
    queued = accepted(
        control.submit(
            code_id,
            request,
            lineage=lineage,
            arm_subjects={"probe": "candidate"},
            spark_plan=extension,
        )
    )
    sent = accepted(control.dispatch_next())
    if sent["run_id"] != queued["run_id"] or sent["state"] != "dispatched":
        raise ValueError("Manager dispatched a different run")
    authorized = authorize_dispatch(
        root,
        manager,
        cfg,
        native,
        TASK,
        contract_path,
        sent["request_id"],
        request["idem_key"],
        number,
    )
    return authorized, sent


def verified_receipt(manager, exchange, feedback):
    """Read the Manager's committed files and project only sharable receipt fields."""
    request_id = exchange["request_id"]
    custody = json.loads(manager.store.artifact_bytes(TASK, request_id + ":spark-custody.json"))
    report = json.loads(manager.store.artifact_bytes(TASK, request_id + ":report.json"))
    ack = exchange["ack"]
    if custody["ack"] != ack or digest(custody["receipt"]) != ack["receipt_sha256"]:
        raise ValueError("Stored Manager receipt differs from the acknowledged receipt")
    attachments = []
    for ref in feedback["artifact_refs"]:
        data = manager.store.artifact_bytes(TASK, ref["artifact_id"])
        if len(data) != ref["size"] or hashlib.sha256(data).hexdigest() != ref["sha256"]:
            raise ValueError("Stored Manager attachment size or digest differs from the report")
        attachments.append({key: ref[key] for key in ("name", "sha256", "size")})
    files = {r["name"]: (r["sha256"], r["size"]) for r in attachments}
    if (
        len(files) != len(attachments)
        or len(files) != exchange["attachment_count"]
        or files != {r["name"]: (r["sha256"], r["size"]) for r in report["files"]}
        or files["spark-manifest.json"][0] != ack["manifest_sha256"]
        or custody["receipt"]["manifest_sha256"] != ack["manifest_sha256"]
    ):
        raise ValueError("Manager attachment inventory differs from the acknowledged manifest")
    return dict(
        manager_verdict=exchange["manager_verdict"],
        attachment_count=len(attachments),
        receipt_sha256=ack["receipt_sha256"],
        manifest_sha256=ack["manifest_sha256"],
        acceptance_verdict=feedback["acceptance_verdict"],
        comparison_mode=feedback["comparison_mode"],
        baseline_deltas=feedback["baseline_deltas"],
        attachments=attachments,
    )


def run(root, image, command, *, docker_boundary, on_event=None, host_lock_path=None):
    """Qualify the registered one-case infrastructure flow. Returns both independent control results."""
    if host_lock_path is None and docker_boundary != "simulated Docker CLI":
        host_lock_path = DEFAULT_HOST_LOCK
    cfg, input_id = provision(root, image, command, host_lock_path=host_lock_path)
    results = []
    with mailbox_peers(root) as (manager, lab):
        control, code_id, path, lineage = setup_control(root, manager, cfg, input_id)
        for number in (1, 2):
            prepared, sent = dispatch_control(
                root,
                manager,
                control,
                code_id,
                path,
                cfg,
                input_id,
                lineage,
                number,
                BASELINE if number == 2 else None,
            )
            if on_event is not None:
                native = prepared[0]
                source = Path(cfg["paths"]["source"]) / INPUT_FILE["name"]
                on_event("dispatch", {
                    "number": number,
                    "request_id": sent["request_id"],
                    "run_id": sent["run_id"],
                    "target_id": sent["target_id"],
                    "package_id": sent["package_id"],
                    "attempt_id": native["attempt_id"],
                    "adapter": native["cases"][0]["adapter"],
                    "input": source.read_bytes().decode("utf-8"),
                })
            collected = {}

            def collect():
                collected.update(accepted(control.collect(sent["run_id"])))

            exchange = attempt_roundtrip(
                root,
                manager,
                lab,
                cfg,
                input_id,
                number,
                command,
                prepared=prepared,
                on_report=collect,
                max_release_bytes=256 * 1024,
            )
            verify_success(exchange, cfg)
            receipt = verified_receipt(manager, exchange, collected["feedback"])
            if on_event is not None:
                output = Path(exchange["output"]["path"]).read_bytes()
                if hashlib.sha256(output).hexdigest() != exchange["output"]["sha256"]:
                    raise ValueError("Preserved Agent output changed after verification")
                on_event("agent_report", {
                    "number": number,
                    "attempt_id": exchange["attempt_id"],
                    "execution_outcome": exchange["execution_outcome"],
                    "output": output.decode("utf-8"),
                    "cleanup_status": exchange["cleanup_status"],
                    "resources": [
                        {key: row[key] for key in ("kind", "name", "state")}
                        for row in exchange["resources"]
                    ],
                })
                on_event("manager_receipt", {"number": number, **receipt})
            cleanup = accepted(control.complete_cleanup(sent["run_id"]))
            if cleanup["state"] != "completed" or cleanup["target"]["state"] != "ready":
                raise ValueError(
                    "Manager has not released the physical target after matching teardown"
                )
            feedback = collected["feedback"]
            if (
                collected["problems"]
                or feedback["report_validity"] != "valid"
                or feedback["failure_class"] != "none"
            ):
                raise ValueError(
                    f"Control rejected the run evidence: {collected['problems']}"
                )
            if number == 1:
                if (
                    feedback["acceptance_verdict"] != "inconclusive"
                    or feedback["comparison_mode"] != "none"
                ):
                    raise ValueError("First observation has no historical baseline")
                control.history.pin_baseline(BASELINE, sent["version_id"])
            else:
                delta = feedback["baseline_deltas"].get(
                    "output_bytes/all/docker-probe/probe", {}
                )
                if (
                    feedback["acceptance_verdict"] != "screening_pass"
                    or feedback["comparison_mode"] != "historical"
                    or delta
                    != {
                        "base": len(OUTPUT_BYTES),
                        "candidate": len(OUTPUT_BYTES),
                        "delta": 0,
                    }
                ):
                    raise ValueError(
                        "Screening comparison differs from the two measured outputs"
                    )
            result = dict(
                docker_boundary=docker_boundary,
                dispatch=sent,
                exchange=exchange,
                feedback=feedback,
                cleanup=cleanup,
                teardown_question=collected["cleanup_question"],
            )
            write_private(root / f"control-result-{number}.json", result)
            results.append(result)
            if on_event is not None:
                on_event("cleanup", {
                    "number": number,
                    "state": cleanup["state"],
                    "target_state": cleanup["target"]["state"],
                })
    return results


def prepare_destination(destination):
    if not destination.is_absolute() or destination != destination.resolve():
        raise ValueError("Use a new absolute evidence directory without symlinks")
    destination.mkdir(mode=0o700)


def fixture(destination, *, on_event=None):
    """Keep simulated Docker outside the product path. Everything above the Docker CLI runs normally."""
    prepare_destination(destination)
    helper = runpy.run_path(
        str(
            Path(__file__).resolve().parents[2]
            / "tests/unit_tests/lab_agent/fake_docker_cli.py"
        )
    )
    state = destination / "simulated-docker"
    image = helper["initialize"](state)
    results = run(destination / "exchange", image, helper["agent_command"](state),
                  docker_boundary="simulated Docker CLI", on_event=on_event)
    return save_summary(destination, results)


def live_probe(destination, image, host_lock_path):
    check_live_probe(image, host_lock_path)
    prepare_destination(destination)
    results = run(destination / "exchange", image, [sys.executable, "-m", "jiuwenswarm.lab_agent"],
                  docker_boundary="local Docker daemon", host_lock_path=host_lock_path)
    return save_summary(destination, results)


def save_summary(destination, results):
    summary = {
        "docker_boundary": results[0]["docker_boundary"],
        "transport": "authenticated loopback HTTP",
        "control": "LabControl v0.4",
        "attempts": [
            dict(
                request_id=r["dispatch"]["request_id"],
                run_id=r["dispatch"]["run_id"],
                verdict=r["feedback"]["acceptance_verdict"],
                target_state=r["cleanup"]["target"]["state"],
                result=str(destination / "exchange" / f"control-result-{i}.json"),
            )
            for i, r in enumerate(results, 1)
        ],
    }
    write_private(destination / "summary.json", summary)
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--fixture", type=Path, metavar="NEW_ABSOLUTE_DIRECTORY")
    mode.add_argument("--real-docker", type=Path, metavar="NEW_ABSOLUTE_DIRECTORY",
                      help="execute two authorized CPU probes against the local ARM64 Docker daemon")
    parser.add_argument("--image", help="approved local image ID or repository digest for --real-docker")
    parser.add_argument("--host-lock", type=Path, help="shared lock from the Spark operator profile for --real-docker")
    args = parser.parse_args()
    if args.fixture and (args.image or args.host_lock):
        parser.error("--image and --host-lock apply only to --real-docker")
    if args.real_docker and not args.image:
        parser.error("--real-docker requires --image with an approved immutable pin")
    os.umask(0o077)
    try:
        summary = (fixture(args.fixture) if args.fixture else
                   live_probe(args.real_docker, args.image, args.host_lock or DEFAULT_HOST_LOCK))
    except (OSError, ValueError) as exc:
        parser.exit(1, f"Qualification failed: {exc}\n")
    print(json.dumps(summary, indent=2))

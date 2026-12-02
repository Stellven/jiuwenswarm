"""Run two fixed CPU infrastructure attempts through an isolated Muk HTTP Manager and Spark service."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
import platform
from pathlib import Path
import secrets
import subprocess
import sys
import time

from deploy.lab_agent.mailbox_fixture import mailbox_peers, task_for
from jiuwenswarm.lab_agent.assets import digest
from jiuwenswarm.lab_agent.docker_probe import PROBE_ENTRYPOINT
from jiuwenswarm.lab_agent.journal import Journal
from jiuwenswarm.lab_agent.muk_receiver import receive_spark_report
from jiuwenswarm.lab_agent.policy import Policy, pinned_image
from jiuwenswarm.lab_agent.probe_contract import (
    INPUT_BYTES,
    INPUT_FILE,
    OUTPUT_BYTES,
    local_image_id,
    probe_case,
    probe_launch,
)


DEFAULT_HOST_LOCK = Path("/var/lib/jiuwenswarm-lab/locks/spark-gb10.lock")


def check_live_probe(image, host_lock_path):
    from jiuwenswarm.lab_agent.docker_access import inspect_access

    if platform.system() != "Linux" or platform.machine() not in ("aarch64", "arm64"):
        raise ValueError("Live Spark qualification requires native Linux ARM64")
    if os.geteuid() == 0:
        raise ValueError("Run as the authorized unprivileged Spark service account")
    if not host_lock_path.is_absolute() or host_lock_path != host_lock_path.resolve():
        raise ValueError("Supply the absolute shared lock path from the Spark operator profile")
    access = inspect_access(image=image)
    if not access["daemon_access"] or not access["image"]:
        raise ValueError("Cannot inspect the approved pin on the local Docker daemon: " + "; ".join(access["errors"]))
    metadata = access["image"]
    if (metadata["os"], metadata["architecture"], metadata["declares_volumes"]) != ("linux", "arm64", False):
        raise ValueError("The approved probe image must be Linux/ARM64 with no declared Docker volumes")


def write_private(path, value):
    data = value if isinstance(value, str) else json.dumps(value, indent=2) + "\n"
    with os.fdopen(
        os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w"
    ) as stream:
        stream.write(data)
    return str(path)


def input_manifest():
    stamp = "2026-01-01T00:00:00Z"
    return {
        "schema": "spark.lab-asset/1",
        "asset_id": "docker-probe-input",
        "kind": "dataset",
        "revision": "1",
        "format": "utf8-text/1",
        "creator": "jiuwenswarm Lab Agent",
        "created_at": stamp,
        "source": {
            "kind": "fixture",
            "snapshot": "docker-probe/1",
            "retrieved_at": stamp,
        },
        "parents": [],
        "transform": None,
        "license": "Apache-2.0",
        "sensitivity": "public",
        "retention": "infrastructure fixture",
        "metadata": {},
        "selection": {
            "split": "test",
            "ordered_ids": ["input"],
            "rule": "fixed input",
            "membership_sha256": digest(["input"]),
            "exclusions": [],
        },
        "files": [dict(INPUT_FILE)],
    }


def provision(root, image, agent_command, *, architecture=None, host_lock_path=None):
    """Explicitly initialize a private instance; every mutating CLI call uses the isolated operator config."""
    if architecture is None:
        architecture = {"aarch64": "arm64", "x86_64": "amd64"}.get(
            platform.machine(), platform.machine()
        )
    if architecture not in ("arm64", "amd64"):
        raise ValueError("CPU probe requires a supported native Linux architecture")
    if not (pinned_image(image) or local_image_id(image)):
        raise ValueError(
            "Supply a locally available ARM64 Python image pinned by repository digest or exact local sha256 ID or local image ID"
        )
    if not root.is_absolute() or root != root.resolve():
        raise ValueError("Use a new absolute directory reached without symlinks")
    root.mkdir(mode=0o700, exist_ok=False)
    spark = root / "spark"
    source = spark / "inputs"
    source.mkdir(mode=0o700, parents=True)
    source.joinpath("input.txt").write_bytes(INPUT_BYTES)
    manifest = input_manifest()
    manifest_path = write_private(root / "input-manifest.json", manifest)
    cfg = {
        "schema": "spark-agent.operator/1",
        "target": "spark-cpu-probe",
        "policy_id": "docker-probe-v1",
        "port": 0,
        "reserve_bytes": 16 << 20,
        "paths": {
            "journal": str(spark / "journal/agent.sqlite3"),
            "source": str(source),
            **{
                name: str(spark / name)
                for name in ("scratch", "spool", "cache")
            },
            "lock": str(host_lock_path if host_lock_path is not None else spark / "lock"),
        },
        "credential_files": {
            role: write_private(root / (role + ".key"), secrets.token_hex(24))
            for role in ("control", "reader", "receipt")
        },
        "limits": dict(
            queue_s=30,
            staging_s=20,
            startup_s=15,
            case_s=12,
            diagnostic_s=1,
            total_s=60,
            cleanup_s=15,
            transfer_s=30,
            mem_available_floor_bytes=256 << 20,
            evidence_bytes=2 << 20,
            scratch_bytes=8 << 20,
        ),
        "images": [image],
        "adapters": {"docker-probe": "1"},
        "grants": {},
        "docker": {
            "mode": "infrastructure-probe",
            "architecture": architecture,
            "engine_image": image,
            # Independent live invocations must see any unresolved object from a previous qualification.
            "owner": "spark-cpu-qualification" if host_lock_path is not None else "probe-" + secrets.token_hex(6),
            "cpus": 1,
            "memory_bytes": 64 << 20,
            "pids": 16,
            "log_bytes": 65536,
            "stop_grace_s": 1,
        },
    }
    path = write_private(root / "operator-init.json", cfg)
    agent_call = [*agent_command, "--config", path]
    subprocess.run([*agent_call, "init", "--confirm-empty"], check=True, timeout=30)
    subprocess.run(
        [
            *agent_call,
            "stage",
            manifest_path,
            "--max-bytes",
            "4096",
            "--timeout-seconds",
            "10",
        ],
        check=True,
        timeout=30,
    )
    return cfg, digest(manifest)


def probe_spec(cfg, input_id, number, *, role="baseline"):
    target = cfg["target"]
    image = cfg["docker"]["engine_image"]
    case = probe_case("probe")
    attempt = f"probe-attempt-{number}"
    native = {
        "schema": "spark.lab-request/1",
        "attempt_id": attempt,
        "target": target,
        "policy_id": cfg["policy_id"],
        "policy_sha256": Policy(cfg, None).security_digest(),
        "authorization": f"probe-grant-{number}",
        "required_features": ["receipt-ack/1", "owned-docker/1"],
        "arms": [{"id": "probe", "engine_image": image, "input": input_id}],
        "cases": [case],
        "budgets": dict(cfg["limits"]),
    }
    contract = {
        "schema": "factory.contract/2",
        "contract_id": f"container-probe-{number}",
        "version": 1,
        "title": "Disposable CPU container infrastructure probe",
        "purpose": "Verify the container output, owned cleanup and evidence custody.",
        "scope": {
            "covers": ["CPU Docker lifecycle"],
            "excludes": ["GPU and model benchmarking"],
        },
        "target": {"profile": target},
        "subject": {"engine": {"name": "probe", "revision": image}},
        "workload": {
            "tool": "docker-probe",
            "argv": [],
            "requests": [{"id": case["id"], "params": {}}],
        },
        "arms": [{"id": "probe", "role": role, "summary": "Fixed CPU workload"}],
        "correctness": {
            "equivalence": "not_required",
            "checks": [
                {
                    "id": "output_matches",
                    "does": "Match the complete output bytes.",
                    "applies_to": ["probe"],
                }
            ],
        },
        "measurement": {
            "primary": "output_bytes",
            "protocol": {"repeats": 1, "order": "sequential"},
            "metrics": {
                "output_bytes": {
                    "unit": "bytes",
                    "better": "none",
                    "how": "Count output file bytes.",
                }
            },
        },
        "limits": {"gpu_launches": 0},
        "execution": {"by": "lab_agent"},
    }
    return native, contract


def probe_release_options(cfg):
    image = cfg["docker"]["engine_image"]
    engine = {
        "platform": "linux/" + cfg["docker"]["architecture"],
        "entrypoint": [PROBE_ENTRYPOINT],
    }
    if local_image_id(image):
        engine["config_digest"] = image
    else:
        repository, image_digest = image.split("@")
        engine.update(repository=repository, manifest_digest=image_digest)
    return dict(
        workload=[str(Path(cfg["paths"]["source"]) / "input.txt")],
        engine=engine,
        launch={"probe": probe_launch(cfg["docker"])},
    )


def dispatch(root, manager, cfg, input_id, number):
    native, contract = probe_spec(cfg, input_id, number)
    task_id = contract["contract_id"]
    contract_path = Path(write_private(root / f"contract-{number}.json", contract))
    manager.store.create_task(
        {
            "task_id": task_id,
            "objective": contract["purpose"],
            "contract_id": str(contract_path),
        }
    )
    release = manager.release(task_id, **probe_release_options(cfg))
    task = task_for(native, contract)
    task["lab_task_id"] = task_id
    task["tests"][0]["check"] = "output_matches"
    task["constraints"] = {
        "max_gpu_launches": 0,
        "wall_clock_s": native["budgets"]["total_s"],
    }
    package_id = manager.compose(task_id, task, release=release["release_digest"])[
        "package_id"
    ]
    idem = f"probe-dispatch-{number}"
    rid = manager.send(task_id, package_id, idem)["request_id"]
    return authorize_dispatch(
        root, manager, cfg, native, task_id, contract_path, rid, idem, number
    )


def authorize_dispatch(
    root, manager, cfg, native, task_id, contract_path, rid, idem, number
):
    native.update(
        request_id=rid,
        idempotency_key=idem,
        contract_sha256=hashlib.sha256(contract_path.read_bytes()).hexdigest(),
        package_sha256=digest(manager.mailbox.package(rid)),
    )
    now = datetime.now(timezone.utc)
    grant = {
        "request_sha256": digest(native),
        "not_before": now.isoformat(),
        "expires_at": (now + timedelta(minutes=5)).isoformat(),
    }
    cfg_path = write_private(
        root / f"operator-{number}.json",
        dict(cfg, grants={native["authorization"]: grant}),
    )
    write_private(root / f"request-{number}.json", native)
    return native, task_id, cfg_path, contract_path


@contextmanager
def serving(command, cfg_path, binding_path, log):
    with log.open("ab") as output:
        process = subprocess.Popen(
            [
                *command,
                "--config",
                cfg_path,
                "serve",
                "--mailbox-binding",
                binding_path,
            ],
            stdout=output,
            stderr=subprocess.STDOUT,
            env={**os.environ, "FACTORY_LAB_CACHE": str(log.parent / "downloads")},
        )
        try:
            yield process
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=25)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                raise RuntimeError(
                    f"Agent did not stop gracefully. Inspect {log}"
                ) from None


def await_state(predicate, process, log, timeout=75):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        if process.poll() is not None:
            raise RuntimeError(
                f"Agent exited with code {process.returncode}. Inspect {log}"
            )
        time.sleep(0.1)
    raise TimeoutError(f"Agent/Manager exchange timed out. Inspect {log}")


def attempt_roundtrip(
    root,
    manager,
    lab,
    cfg,
    input_id,
    number,
    command,
    *,
    on_poll=None,
    prepared=None,
    on_report=None,
    max_release_bytes=4096,
):
    native, task_id, cfg_path, contract_path = prepared or dispatch(
        root, manager, cfg, input_id, number
    )
    rid, attempt = native["request_id"], native["attempt_id"]
    journal = Journal(cfg["paths"]["journal"], cfg["target"])
    binding_path = write_private(
        root / f"binding-{number}.json",
        {
            "mailbox": lab.url,
            "token_file": write_private(root / f"lab-{number}.key", lab.token),
            "contract_file": str(contract_path),
            "request_id": rid,
            "idempotency_key": native["idempotency_key"],
            "state_dir": str(root / "mailbox-worker-state"),
            "max_release_bytes": max_release_bytes,
        },
    )
    log = root / f"agent-{number}.log"
    with serving(command, cfg_path, binding_path, log) as service:

        def reported():
            thread = manager.mailbox.thread(rid)
            if thread["state"] in ("rejected", "failed", "cancelled"):
                raise RuntimeError(
                    f"Mailbox {thread['state']}: {thread['messages'][-1]['body']}"
                )
            if on_poll:
                on_poll(manager, task_id, rid, journal, attempt, service)
            return thread["state"] == "reported"

        await_state(reported, service, log)
        if on_report is not None:
            on_report()
        ack = receive_spark_report(manager, task_id, rid, native)
        await_state(
            lambda: (
                journal.get(attempt)["receipt_sha256"] == ack["receipt_sha256"]
                and not manager.mailbox.thread(rid)["open_questions"]
            ),
            service,
            log,
        )
    if service.returncode:
        raise RuntimeError(
            f"Agent shutdown failed ({service.returncode}). Inspect {log}"
        )
    accepted = manager.report(task_id, rid)
    if not accepted["valid"]:
        raise ValueError(f"Manager rejected the report: {accepted['problems']}")
    stored = accepted["report"]
    inventory = {r["name"]: r for r in stored["files"]}
    manifest = json.loads(
        manager.store.artifact_bytes(
            task_id, inventory["spark-manifest.json"]["artifact_id"]
        )
    )
    report = json.loads(
        manager.store.artifact_bytes(
            task_id, inventory["spark-report.json"]["artifact_id"]
        )
    )
    output_name = f"probe/{native['cases'][0]['id']}/output.txt"
    proof = None
    for index, row in enumerate(manifest["artifacts"]):
        if row["name"] != output_name:
            continue
        attachment = inventory[f"artifact-{index:04d}"]
        manager_bytes = manager.store.artifact_bytes(task_id, attachment["artifact_id"])
        output_path = Path(cfg["paths"]["spool"]) / attempt / output_name
        if (
            manager_bytes != output_path.read_bytes()
            or hashlib.sha256(manager_bytes).hexdigest() != row["sha256"]
        ):
            raise ValueError("Persistent Agent and Manager output bytes differ")
        runtime_file = Path(cfg["paths"]["spool"]) / attempt / "probe-runtime.json"
        raw_path = (
            Path(json.loads(runtime_file.read_bytes())["raw_output_directory"])
            / "output.txt"
        )
        if raw_path != raw_path.resolve(strict=True) or not raw_path.is_relative_to(
            root
        ):
            raise ValueError("Recorded Docker output path outside qualification root")
        if raw_path.read_bytes() != manager_bytes:
            raise ValueError("Mounted output changed after container removal")
        manager_output = (
            manager.store.home
            / manager.store.read_artifact(task_id, attachment["artifact_id"])[
                "location"
            ]
        )
        proof = {
            "path": str(output_path),
            "mounted_path": str(raw_path),
            "manager_path": str(manager_output),
            "sha256": row["sha256"],
            "matches_known_bytes": manager_bytes == OUTPUT_BYTES,
        }
    result = {
        "classification": "CPU infrastructure test",
        "request_id": rid,
        "attempt_id": attempt,
        "execution_outcome": report["execution_outcome"],
        "manager_verdict": stored["verdict"],
        "cleanup_status": report["cleanup_status"],
        "machine_readiness": report["machine_readiness"],
        "resources": journal.resources(attempt),
        "output": proof,
        "ack": ack,
        "report": str(Path(cfg["paths"]["spool"]) / attempt / "report.json"),
        "attachment_count": len(inventory),
        "manager_report": str(
            manager.store.home
            / manager.store.read_artifact(task_id, rid + ":report.json")["location"]
        ),
        "manager_custody": str(
            manager.store.home
            / manager.store.read_artifact(task_id, rid + ":spark-custody.json")[
                "location"
            ]
        ),
        "service_uid": os.getuid(),
    }
    return result


def verify_success(result, cfg):
    if (
        result["execution_outcome"],
        result["cleanup_status"],
        result["machine_readiness"],
        result["manager_verdict"],
    ) != ("completed", "clean", "ready", "pass") or not (
        result["output"] and result["output"]["matches_known_bytes"]
    ):
        raise ValueError(f"Probe did not pass. Inspect {result['report']}")
    rows = result["resources"]
    if sorted(row["kind"] for row in rows) != ["container", "scratch"] or any(
        row["state"] != "removed" or not row["object_id"] for row in rows
    ):
        raise ValueError(
            "Journal does not confirm removal of the exact workspace and container"
        )
    scratch = next(row for row in rows if row["kind"] == "scratch")
    if (Path(cfg["paths"]["scratch"]) / scratch["name"]).exists():
        raise ValueError("Recorded scratch directory survived cleanup")


def run(root, image, command, *, docker_evidence="local Docker daemon", host_lock_path=None):
    """Execute two fixed Manager contracts and keep custody evidence on both sides."""
    if host_lock_path is None and docker_evidence != "simulated Docker CLI":
        host_lock_path = DEFAULT_HOST_LOCK
    cfg, input_id = provision(root, image, command, host_lock_path=host_lock_path)
    attempts = []
    with mailbox_peers(root) as (manager, lab):
        for number in (1, 2):
            result = attempt_roundtrip(
                root, manager, lab, cfg, input_id, number, command
            )
            result["docker_boundary"] = docker_evidence
            verify_success(result, cfg)
            write_private(root / f"result-{number}.json", result)
            attempts.append(result)
    first, second = attempts
    for kind, field in (("scratch", "name"), ("container", "object_id")):
        ids = [
            next(row[field] for row in entry["resources"] if row["kind"] == kind)
            for entry in attempts
        ]
        if ids[0] == ids[1]:
            raise ValueError(f"Expected two independent {kind} identities")
    if first["output"]["sha256"] != second["output"]["sha256"]:
        raise ValueError("The repeated fixed operation produced different bytes")
    return attempts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument(
        "image",
        help="Already-installed Linux ARM64 image with python3, by repository digest or exact local sha256 ID",
    )
    parser.add_argument("--host-lock", type=Path, default=DEFAULT_HOST_LOCK,
                        help="shared physical lock from the Spark operator profile")
    args = parser.parse_args()
    try:
        check_live_probe(args.image, args.host_lock)
    except ValueError as exc:
        parser.error(str(exc))
    print(
        json.dumps(
            run(
                args.directory,
                args.image,
                [sys.executable, "-m", "jiuwenswarm.lab_agent"],
                host_lock_path=args.host_lock,
            ),
            indent=2,
        )
    )

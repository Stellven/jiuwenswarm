"""Fixed CPU infrastructure workload. No model, GPU, arbitrary arguments or scoring thresholds."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .assets import require, sha, valid_id


MODE = "infrastructure-probe"
ADAPTER = "docker-probe"
VERSION = "1"
INPUT_BYTES = b"spark lab docker probe\n"
OUTPUT_BYTES = b"SPARK LAB DOCKER PROBE\n"
INPUT_FILE = {
    "name": "input.txt",
    "size": len(INPUT_BYTES),
    "sha256": hashlib.sha256(INPUT_BYTES).hexdigest(),
}


def local_image_id(value):
    return isinstance(value, str) and value.startswith("sha256:") and sha(value[7:])


def probe_architecture(docker):
    arch = docker.get("architecture", "arm64")
    require(arch in ("arm64", "amd64"), "Unsupported infrastructure image architecture")
    return arch


def probe_case(arm_id):
    return {
        "id": ADAPTER,
        "arm": arm_id,
        "adapter": ADAPTER,
        "version": VERSION,
        "required": True,
        "metrics": ["output_bytes"],
        "checks": ["output_matches"],
        "artifacts": ["output.txt"],
        "scorer_revision": VERSION,
        "config": {},
    }


def probe_catalog():
    case = probe_case("probe")
    return {
        ADAPTER: {
            **{key: case[key] for key in ("version", "metrics", "checks", "artifacts")},
            "available": False,
            "reason": "Requires a locally verified infrastructure probe image",
            "inputs": ["input"],
            "ranges": {},
        }
    }


def validate_probe_case(case):
    require(
        valid_id(case.get("arm")) and case == probe_case(case["arm"]) and case["required"] is True,
        "Unsupported infrastructure probe case",
    )


def probe_launch(docker):
    from .docker_probe import PROBE_ARGS

    return {
        "argv": list(PROBE_ARGS),
        "env": {},
        "mounts": [
            {"role": "workload", "target": "/input/input.txt", "readonly": True},
            {"role": "scratch", "target": "/scratch", "readonly": False},
            {"role": "output", "target": "/output", "readonly": False},
        ],
        "limits": {
            "memory_bytes": docker["memory_bytes"],
            "swap_bytes": 0,
            "cpus": docker["cpus"],
            "gpus": 0,
        },
    }


def score_probe(request, case, evidence_dir, started_utc, finished_utc):
    """Agent and Manager independently score the exact preserved output bytes."""
    validate_probe_case(case)
    rel = Path(case["arm"], case["id"], "output.txt")
    with (evidence_dir / rel).open("rb") as stream:
        # Only a single equality comparison is needed, irrespective of the output length.
        matches = stream.read(len(OUTPUT_BYTES) + 1) == OUTPUT_BYTES
        size = stream.seek(0, 2)
    base = {
        "request_id": request["request_id"],
        "attempt_id": request["attempt_id"],
        "arm": case["arm"],
        "case": case["id"],
        "source": ADAPTER,
        "phase": "case",
        "scope": "CPU container infrastructure probe output",
        "raw_artifact": str(rel),
        "definition_version": VERSION,
        "aggregation": "single",
        "sample_count": 1,
        "comparability": "infrastructure_only",
        "sampling_window": {"started_utc": started_utc, "finished_utc": finished_utc},
    }
    return (
        [{**base, "metric": "output_bytes", "value": size, "unit": "bytes", "status": "available"}],
        [{**base, "check": "output_matches", "status": "pass" if matches else "fail"}],
    )


def verify_clean_completion(request, report, inventory, objects):
    """Cross-check a completed, cleaned attempt against its returned host-side records."""
    case = request["cases"][0]
    output = f"{case['arm']}/{case['id']}/output.txt"
    records = ("probe-runtime.json", "container-exit.json", "resources.jsonl")
    for name in (*records, "stdout.log", "stderr.log", output):
        require(name in inventory, f"Missing completed probe evidence: {name}")
    documents = []
    for name in records:
        ref = inventory[name]
        require(0 < ref["size"] <= 65536, f"Invalid probe metadata size: {name}")
        doc = json.loads((objects / ref["sha256"]).read_bytes())
        require(isinstance(doc, dict), f"Invalid probe metadata: {name}")
        documents.append(doc)
    runtime, exited, sample = documents
    oid = runtime.get("container_id")
    cleanup = report["cleanup"]
    require(
        sha(oid)
        and runtime == report["runtime"]
        and runtime.get("fresh_scratch") is True
        and runtime.get("output_sha256") == inventory[output]["sha256"] == exited.get("output_sha256")
        and exited.get("id") == oid
        and exited.get("status") == "exited"
        and exited.get("removed") is True
        and type(exited.get("exit_code")) is int
        and exited["exit_code"] == 0
        and exited.get("oom_killed") is False
        and exited.get("logs_preserved") is True
        and cleanup.get("containers") == [exited]
        and (cleanup.get("cleanup_status"), cleanup.get("machine_readiness")) == ("clean", "ready")
        and sample.get("schema") == "spark-agent.telemetry/1"
        and sample.get("container_id") == oid
        and all(sample.get(field) == request[field] for field in ("request_id", "attempt_id")),
        "Probe completion, telemetry or output digest differs from preserved container evidence",
    )
    rows = cleanup.get("journaled_resources", [])
    require(
        len(rows) == 2
        and {r.get("kind") for r in rows} == {"scratch", "container"}
        and all(
            r.get("attempt_id") == request["attempt_id"]
            and r.get("generation") == report["generation"]
            and r.get("state") == "removed"
            and r.get("object_id")
            for r in rows
        )
        and any(
            r["kind"] == "container" and r["object_id"] == oid and r["name"] == exited.get("name")
            for r in rows
        ),
        "Probe cleanup differs from the attempt's journaled resource identities",
    )

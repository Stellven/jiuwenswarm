"""Admit v0.4 fast screening only for the registered, single-arm CPU probe."""

import hashlib
import re

from . import probe_contract
from .assets import require, sha, valid_id

CONTROL = "factory.lab-control"
REPORT_FILE = "control-evidence.json"
REPORT_SECTIONS = {"setup", "results", "deviations"}


def probe_source_tree():
    """Git SHA-1 tree ID for the exact executable source accepted by this adapter."""
    from .docker_probe import PROBE_ARGS

    def object_id(kind, contents):
        header = f"{kind} {len(contents)}\0".encode("ascii")
        return hashlib.sha1(header + contents, usedforsecurity=False).digest()

    blob = object_id("blob", PROBE_ARGS[-1].encode("utf-8"))
    return object_id("tree", b"100644 probe.py\0" + blob).hex()


def _bind_source(package, message, task):
    """The attached source, release blob and admitted source must name the same bytes."""
    from jiuwenswarm.factory.lab_build import MEDIA_TYPE

    source = package["release"]["document"]["source"]
    bundle = source["bundle"]
    subjects = package["subjects"]
    require(set(subjects) == set(task["subjects"]) == {"candidate"}, "One sealed source candidate required")
    candidate = subjects["candidate"]
    subject = task["subjects"]["candidate"]
    identity = subject["identity"]
    payload = candidate["payload"]
    require(
        set(subject) == {"kind", "transfer", "identity"}
        and subject["kind"] == "source"
        and subject["transfer"] == "attach"
        and all(candidate[key] == value for key, value in subject.items())
        and identity["artifact_id"] == payload["artifact_id"] == "lab-source:" + bundle["sha256"][:32]
        and identity["head_tree"] == source["head_tree"] == payload["head_tree"] == probe_source_tree()
        and identity["base_commit"] == source["base_commit"] == payload["base_commit"]
        and identity.get("repository") == source.get("repository")
        and payload["format"] == "source-bundle"
        and payload["recipe"] == source["recipe"]["name"]
        and not source.get("deps")
        and not source.get("flags")
        and sha(bundle["sha256"])
        and bundle["sha256"] == payload["sha256"]
        and bundle["size"] == payload["size"]
        and bundle["media_type"] == payload["media_type"] == MEDIA_TYPE
        and payload["name"] == "candidate.src.tar"
        and message["files"] == [{key: payload[key] for key in ("name", "size", "sha256", "media_type")}],
        "v0.4 candidate must seal the exact registered probe.py tree and matching release/attachment",
    )


def validate_probe_control(package, message, ext):
    from jiuwenswarm.factory.lab_control.verification import evidence_plan_digest

    task, contract = package["lab_task"], package["contract"]["document"]
    plan = task["extensions"][CONTROL]
    require(
        "release" in package and isinstance(plan, dict), "v0.4 requires a sealed release and control plan"
    )
    case_id = probe_contract.ADAPTER
    require(
        len(ext["arms"]) == 1
        and ext["cases"] == [probe_contract.probe_case(ext["arms"][0]["id"])]
        and {arm["id"]: arm["role"] for arm in contract["arms"]} == {ext["arms"][0]["id"]: "candidate"}
        and task["arms"] == {ext["arms"][0]["id"]: {"subject": "candidate"}}
        and task["purpose"] == plan["purpose"] == "fast_screening"
        and plan["schema"] == "factory.lab-control-plan/1"
        and set(plan)
        == {
            "schema",
            "plan_version",
            "purpose",
            "thresholds",
            "phase_caps",
            "smoke_gate",
            "passes",
            "expected_telemetry",
            "context",
            "plan_sha256",
        }
        and valid_id(plan["plan_version"])
        and plan["plan_sha256"] == evidence_plan_digest(plan)
        and plan["smoke_gate"] == {"tests": [case_id], "early_abort": True}
        and plan["passes"] == [{"id": "smoke", "test_ids": [case_id], "profiled": False}]
        and plan["thresholds"] == contract.get("extensions", {}).get(CONTROL, {}).get("thresholds", {}),
        "Only the pinned, unprofiled, one-case v0.4 infrastructure screening plan is supported",
    )
    context = plan["context"]
    ids = {"run_id", "version_id", "proposal_id", "target_id"}
    require(
        set(context) in (ids, ids | {"baseline_version_id", "baseline_release_digest"})
        and re.fullmatch(r"labrun-[0-9a-f]{32}", context["run_id"])
        and re.fullmatch(r"ver-[0-9a-f]{64}", context["version_id"])
        and valid_id(context["proposal_id"])
        and context["target_id"] == ext["target"]
        and (
            "baseline_version_id" not in context
            or (
                re.fullmatch(r"ver-[0-9a-f]{64}", context["baseline_version_id"])
                and sha(context["baseline_release_digest"])
            )
        ),
        "Inconsistent v0.4 run, physical target or baseline identity",
    )
    caps, budgets = plan["phase_caps"], ext["budgets"]
    require(
        set(caps) == {"admit_build_s", "smoke_s", "benchmark_s", "profile_s"}
        and all(type(cap) is int and cap >= 0 for cap in caps.values())
        and caps["admit_build_s"] >= budgets["staging_s"] + budgets["startup_s"]
        and caps["smoke_s"] >= budgets["case_s"]
        and caps["benchmark_s"] == caps["profile_s"] == 0
        and sum(caps.values()) == task["constraints"]["wall_clock_s"],
        "Native probe bounds exceed the sealed v0.4 phase caps",
    )
    expected = plan["expected_telemetry"]
    require(
        isinstance(expected, dict)
        and all(
            valid_id(name)
            and isinstance(row, dict)
            and set(row) == {"status", "required_hooks"}
            and row["status"] in {"ok", "unavailable"}
            and isinstance(row["required_hooks"], list)
            and bool(row["required_hooks"]) == (row["status"] == "unavailable")
            and all(isinstance(hook, str) and hook for hook in row["required_hooks"])
            for name, row in expected.items()
        ),
        "Unrecognized v0.4 telemetry contract",
    )
    _bind_source(package, message, task)

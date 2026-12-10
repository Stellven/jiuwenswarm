"""Bind optional submitted SOL kernels to the existing Lab package and report.

This is an independent kernel measurement, never an inference-engine speedup
or the official B200 leaderboard score. Inputs travel in the sealed contract.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
import zipfile

EXTENSION = "factory.sol-execbench"
METRIC = "sol_kernel_latency_ms"
CHECK = "sol_correctness"


def normalize_submission(value):
    from deploy.lab_agent.sol_execbench import normalize_request
    return normalize_request(value)


def add_contract_tests(contract, submission):
    """Add a separate workload and metric without changing inference requests."""
    spec = normalize_submission(submission)
    arms = [arm["id"] for arm in contract.get("arms", [])]
    if len(arms) != 1:
        raise ValueError("SOL-ExecBench requires exactly one submitted arm")
    contract["extensions"][EXTENSION] = spec
    contract["measurement"]["metrics"][METRIC] = {
        "unit": "ms", "better": "lower",
        "how": "Official SOL evaluator latency of the submitted standalone kernel on local hardware; not an engine latency or official SOL score.",
    }
    contract["correctness"]["checks"].append({
        "id": CHECK, "does": "Every submitted SOL workload passes the official evaluator correctness checks.",
        "applies_to": arms,
    })
    for index, workload in enumerate(spec["workloads"]):
        contract["workload"]["requests"].append({
            "id": f"sol-{index}",
            "params": {"benchmark": "sol_execbench", "workload_uuid": workload["uuid"]},
        })
    return spec


def add_lab_tests(lab_task, spec):
    """Idempotently split inference and submitted-kernel tests for one arm."""
    arms = list(lab_task.get("arms") or {})
    if len(arms) != 1:
        raise ValueError("SOL-ExecBench requires exactly one submitted arm")
    request_ids = {f"sol-{index}" for index in range(len(spec["workloads"]))}
    tests, correctness = [], None
    for original in lab_task.get("tests", []):
        test = dict(original)
        if test.get("check") == CHECK:
            if correctness is None:
                correctness = {key: value for key, value in test.items() if key not in {"measure", "requests"}}
                correctness["arms"] = arms
            continue
        if "measure" in test:
            test["measure"] = [metric for metric in test["measure"] if metric != METRIC]
            if not test["measure"]:
                test.pop("measure")
        if "requests" in test:
            test["requests"] = [request for request in test["requests"] if request not in request_ids]
        if test.get("measure") or test.get("check"):
            tests.append(test)
    tests.append(correctness or {"id": "sol-correctness", "arms": arms, "check": CHECK,
                                 "does": "Verify the submitted standalone kernel on every selected workload."})
    for index in range(len(spec["workloads"])):
        tid = f"sol-execbench-{index}"
        if any(test["id"] == tid for test in tests):
            raise ValueError("SOL test identity conflicts with another test")
        tests.append({
            "id": tid,
            "does": "Measure the submitted standalone kernel after numerical correctness checks.",
            "arms": arms, "measure": [METRIC], "requests": [f"sol-{index}"],
        })
    lab_task["tests"] = tests


def is_sol_test(test):
    return test.get("check") == CHECK or METRIC in test.get("measure", [])


def execute(spec, output_dir, files_dir, lab_task):
    """Run the host-configured evaluator and translate its evidence to Lab rows."""
    from deploy.lab_agent.sol_execbench import run

    output_dir, files_dir = Path(output_dir), Path(files_dir)
    try:
        result = run(spec, output_dir)
    except Exception as exc:
        # A requested optional benchmark must remain visible if its runner fails.
        result = {"schema": "factory.sol-execbench-result/1", "status": "failed", "passed": False,
                  "reason": f"SOL evaluator failed: {type(exc).__name__}: {exc}", "results": [],
                  "official_score": None, "score_scope": "local_hardware_only", "artifacts": []}
    expected = [str(workload["uuid"]) for workload in spec["workloads"]]
    rows = result.get("results") or []
    row_map = {str(row.get("workload_uuid")): row for row in rows if isinstance(row, dict)}
    successful = result.get("status") == "completed" and result.get("passed") is True
    complete = (len(rows) == len(expected) and set(row_map) == set(expected))
    if successful and not complete:
        result.update(status="failed", passed=False, reason="SOL result does not cover the submitted workloads")
        successful = False
    if successful:
        for row in rows:
            latency = row.get("latency_ms")
            if isinstance(latency, bool) or not isinstance(latency, (int, float)) or not math.isfinite(latency) or latency <= 0:
                result.update(status="failed", passed=False, reason="SOL result has no finite positive kernel latency")
                successful = False
                break
    # This integration intentionally never publishes the B200 scoring fields.
    result["official_score"] = None
    result["score_scope"] = "local_hardware_only"
    files_dir.mkdir(parents=True, exist_ok=True)
    archive = files_dir / "sol-execbench-evidence.zip"
    artifacts = result.get("artifacts") or []
    archive_names = []
    if artifacts:
        try:
            root = output_dir.resolve()
            with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
                for relative in artifacts:
                    path = output_dir / str(relative)
                    resolved = path.resolve()
                    if not resolved.is_relative_to(root) or path.is_symlink() or not path.is_file():
                        raise ValueError("SOL artifact is missing or escapes its output directory")
                    bundle.write(path, arcname=resolved.relative_to(root).as_posix())
                    archive_names.append(resolved.relative_to(root).as_posix())
        except (OSError, ValueError) as exc:
            archive.unlink(missing_ok=True)
            result.update(status="failed", passed=False, reason=str(exc))
            successful = False
    result["evidence_archive"] = archive.name if archive.is_file() else None
    result["evidence_members"] = archive_names
    (files_dir / "sol-execbench.json").write_text(json.dumps(result, indent=2, allow_nan=False) + "\n", encoding="utf-8")

    status = result.get("status")
    reason = result.get("reason") or f"SOL evaluation {status}"
    verdict = "pass" if successful else ("not_run" if status == "unavailable" else "fail")
    checks, values, not_run, measurements = [], [], [], []
    for test in lab_task["tests"]:
        if not is_sol_test(test):
            continue
        for arm in test.get("arms") or ["candidate"]:
            if test.get("check") == CHECK:
                checks.append({"test_id": test["id"], "check": CHECK, "arm": arm, "verdict": verdict,
                               "detail": "Independent submitted kernel; local hardware only. " + ("All workloads passed." if successful else reason)})
            if METRIC not in test.get("measure", []):
                continue
            for request in test.get("requests") or []:
                index = int(request.removeprefix("sol-"))
                row = row_map.get(expected[index], {})
                result_index = next((i for i, item in enumerate(rows) if item is row), index)
                value = row.get("latency_ms") if successful else None
                if value is not None:
                    values.append({"test_id": test["id"], "arm": arm, "request": request,
                                   "metric": METRIC, "unit": "ms", "value": value,
                                   "statistic": "single", "samples": [value]})
                else:
                    not_run.append({"test_id": test["id"], "reason": reason})
                measurements.append({
                    "test_id": test["id"], "arm": arm, "workload": f"sol_execbench:{expected[index]}",
                    "original_metric": METRIC, "unified_metric": "kernel_latency", "value": value,
                    "unit": "ms", "timing_source": "sol_execbench_official", "boundary": "standalone_submitted_kernel",
                    "memory_pool": None, "aggregation": "single" if value is not None else None,
                    "sample_count": 1 if value is not None else 0, "samples": [value] if value is not None else None,
                    "measurement_status": "measured" if value is not None else "missing",
                    "report_pointer": f"/files/sol-execbench.json#/results/{result_index}",
                })
    return {"result": result, "checks": checks, "results": values, "not_run": not_run,
            "measurements": measurements, "failed": verdict == "fail",
            "summary": f"SOL-ExecBench={status}, correctness={verdict}, workloads={len(expected)}, local hardware only",
            "limits": ["SOL-ExecBench tests the submitted standalone kernel, not its integration into the engine; no official B200 SOL score."]}

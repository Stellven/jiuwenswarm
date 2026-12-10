"""Small, privacy-conscious context shared by Lab reports and notifications.

Callers supply the sealed package and already authenticated attachment bytes.
This module reads no files and makes no claim beyond the named evidence source.
"""
from __future__ import annotations

import json
import math
import re
import unicodedata

UNKNOWN = "unknown (not recorded)"
_PARAMS = ("n_predict", "max_tokens", "prompt_tokens", "rendered_prompt_tokens", "output_tokens", "questions",
           "repeats", "runs", "prompts", "context", "context_length", "seq_len",
           "batch_size", "num_samples", "sample_count", "sample_len", "max_seq_len", "positions", "top_k")


def _obj(value):
    return value if isinstance(value, dict) else {}


def _rows(value):
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _text(value, *, filename=False):
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return UNKNOWN
    value = str(value)
    # Arbitrary paths, links and credential-like values are never copied to chat.
    if re.search(r"(?:[a-z][a-z0-9+.-]*://|www\.|(?:bearer|password|secret|token)\s*[:=]|\bsk-[A-Za-z0-9])", value, re.I):
        return "[redacted]"
    if filename:
        value = value.replace("\\", "/").rsplit("/", 1)[-1]
    elif re.search(r"(?:^|[\s='\"])(?:/|~[/\\]|[A-Za-z]:[/\\]|\\\\)", value):
        return "[redacted]"
    value = " ".join("".join(" " if unicodedata.category(c).startswith("C") else c for c in value).split())
    value = re.sub(r"[`*~<>\[\]#\\|]", "", value).replace("@", "＠")
    return (value[:137] + "...") if len(value) > 140 else (value or UNKNOWN)


def _attachment(files, name):
    value = _obj(files).get(name)
    if isinstance(value, dict):
        return value
    if isinstance(value, (str, bytes)) and len(value) <= 2 * 1024 * 1024:
        try:
            return _obj(json.loads(value))
        except (ValueError, UnicodeError, RecursionError):
            pass
    return {}


def _params(value):
    value = _obj(value)
    fields = []
    for key in _PARAMS:
        item = value.get(key)
        if isinstance(item, (int, float)) and not isinstance(item, bool) and math.isfinite(item):
            fields.append(f"{key}={item:g}")
    tasks = value.get("tasks")
    if isinstance(tasks, list):
        fields.append("tasks=" + ",".join(_text(v) for v in tasks[:4]))
    return ", ".join(fields)


def _family(request_id, test, case, tool):
    values = " ".join(str(v).lower().replace("_", "-") for v in
                      (request_id, test.get("id", ""), test.get("check", ""), case.get("adapter", "")))
    for markers, label in [(("gsm8k",), "GSM8K"), (("ruler",), "RULER"),
                           (("infer-check", "determinism", "identical-outputs"), "infer-check"),
                           (("token-prob", "token-probs", "token-probability"), "token probabilities"), (("nsys",), "Nsight Systems profiling"),
                           (("ncu",), "Nsight Compute profiling"), (("arc",), "ARC"),
                           (("mmlu",), "MMLU"), (("llama-benchy", "pp512", "performance"), "inference performance"),
                           (("smoke", "tokens-present", "version-memory"), "smoke")]:
        if any(re.search(r"(?:^|[\s-])" + re.escape(marker) + r"(?:$|[\s-]|\d)", values) for marker in markers):
            return label
    if re.search(r"\bpp\d+[-_]tg\d+", str(request_id)):
        return "inference performance"
    return "inference" if tool in ("lab_command_adapter", "llama-server") else "benchmark"


def _execution_plan(package, files):
    plan = _attachment(files, "evaluation-plan.json")
    if (plan.get("schema") != "factory.lab-execution/1"
            or not package.get("package_id")
            or plan.get("package_id") != package.get("package_id")
            or not _obj(package.get("contract")).get("sha256")
            or plan.get("contract_sha256") != _obj(package.get("contract")).get("sha256")):
        return {}
    return plan


def _execution_lines(package, files, *, compact=False):
    plan = _execution_plan(package, files)
    lines = []
    for row in _rows(plan.get("benchmarks"))[:64]:
        tool = _text(row.get("tool") or row.get("benchmark"))
        name = _text(row.get("benchmark") or row.get("tool"))
        status = row.get("status")
        # ifbench uses fail/incomplete for nonzero exits and timed-out tool runs.
        if status == "fail":
            status = "failed"
        if status not in ("ok", "completed", "passed", "failed", "incomplete", "error", "not_run", "unavailable", "blocked", "skipped"):
            status = "unknown"
        count = row.get("sample_count", row.get("workload_count"))
        samples = f"; samples={count}" if type(count) is int and count >= 0 else ""
        mode = "imported evidence" if plan.get("evidence_mode") == "imported" else "runner-reported"
        independent = "; separate profiling pass" if row.get("diagnostic_only") is True else ""
        label = name if name == tool else f"{name} ({tool})"
        detail = f"{label}: {status}{samples}{independent}"
        if not compact:
            params = _params(row.get("requested_parameters"))
            detail = (f"{name}; tool={tool}; {mode} tool status={status}{samples}{independent}"
                      + (f"; settings: {params}" if params else "")
                      + f"; evidence={_text(row.get('evidence'), filename=True)}")
        elif mode == "imported evidence":
            detail += "; imported evidence"
        if detail not in lines:
            lines.append(detail)
    return lines


def _subject(report, package, contract, files):
    lines, observed = [], set()
    def add(kind, source, value, *, filename=False):
        if value is not None and value != "":
            line = f"{kind} ({source}): {_text(value, filename=filename)}"
            if line not in lines:
                lines.append(line)
            if source.startswith("runner-reported"):
                observed.add(kind.split()[0])

    subject = _obj(contract.get("subject"))
    engine, model = _obj(subject.get("engine")), _obj(subject.get("model"))
    ext = _obj(_obj(contract.get("extensions")).get("factory.lab-loop"))
    release = _obj(_obj(package.get("release")).get("document"))
    add("Model ID", "requested", ext.get("model_id") or ext.get("model_ref") or model.get("name") or model.get("id"))
    members = _rows(_obj(release.get("pack")).get("members")) or _rows(model.get("files"))
    for member in members[:4]:
        add("Model file", "requested", member.get("name"), filename=True)
    add("Engine", "requested", engine.get("name"))
    add("Engine revision", "requested", engine.get("revision"))
    add("Hardware profile", "requested", _obj(contract.get("target")).get("profile") or _obj(report.get("setup")).get("profile"))

    telemetry = _attachment(files, "spark-telemetry.json")
    execution = _obj(telemetry.get("execution"))
    mode = execution.get("execution_mode")
    add("Execution mode", "runner-reported", mode)
    add("Model ID", "runner-reported", execution.get("resolved_model"))
    actual_model = execution.get("model") or telemetry.get("model")
    # The OCI adapter historically put a mount directory in telemetry.model.
    if not execution.get("pack_dir_mounted"):
        add("Model file", "runner-reported", actual_model, filename=True)
    add("Engine image", "runner-reported", execution.get("image_id"))
    add("Engine executable SHA-256", "runner-reported", execution.get("executable_sha256"))
    if mode in ("local_llama_server", "spark_native_source_build"):
        add("Engine", "runner-reported", "llama-server")
    add("Hardware device", "runner-reported", telemetry.get("physical_device_id") or telemetry.get("hardware"))
    for name in ("pre_gpu", "post_gpu"):
        gpu = _obj(telemetry.get(name))
        if gpu.get("status") == "ok" and isinstance(gpu.get("raw"), str):
            for row in gpu["raw"].splitlines()[:4]:
                columns = row.split(",")
                add("Hardware GPU", "runner-reported", columns[0].strip())
                if len(columns) > 1:
                    add("Driver", "runner-reported", columns[1].strip())
            break

    for name in ("runtime-observation.json", "runtime.json"):
        runtime = _attachment(files, name)
        got_model = _obj(runtime.get("model"))
        add("Model file", "runner-reported", got_model.get("name"), filename=True)
        add("Engine", "runner-reported", runtime.get("tool"))
        add("Engine executable SHA-256", "runner-reported", runtime.get("executable_sha256"))
        add("Engine image", "runner-reported", runtime.get("manifest_digest"))
        add("Evidence mode", "runner-reported", runtime.get("evidence_mode"))
        environment = _obj(runtime.get("environment"))
        for kind, key in (("Hardware GPU", "gpu"), ("Hardware architecture", "architecture"), ("Driver", "driver")):
            add(kind, "runner-reported", environment.get(key))
    plan = _execution_plan(package, files)
    add("Execution mode", "runner-reported", plan.get("execution_mode"))
    add("Evidence mode", "runner-reported", plan.get("evidence_mode"))
    for item in _rows(plan.get("subjects"))[:8]:
        for model_file in _rows(item.get("model_files"))[:4]:
            add("Model file", "runner-reported", model_file.get("name"), filename=True)
        actual_engine, hardware = _obj(item.get("engine")), _obj(item.get("hardware"))
        add("Engine", "runner-reported", actual_engine.get("name"))
        add("Engine image", "runner-reported", actual_engine.get("image"))
        add("Engine executable SHA-256", "runner-reported", actual_engine.get("executable_sha256"))
        for kind, key in (("Hardware GPU", "gpu"), ("Driver", "driver"), ("Hardware architecture", "arch")):
            add(kind, "runner-reported", hardware.get(key))
    native = _attachment(files, "spark-report.json")
    runtime = _obj(native.get("runtime"))
    for kind, key in (("Hardware GPU", "gpu_name"), ("Driver", "driver_version"),
                      ("Engine image", "engine_image"), ("Engine revision", "engine_commit")):
        add(kind, "runner-reported", runtime.get(key))
    for arm in _rows(native.get("arms"))[:4]:
        add("Model ID", "requested (native arm)", arm.get("model"))
    for kind in ("Model", "Engine", "Hardware"):
        if kind not in observed:
            lines.append(f"{kind} (runner-reported): {UNKNOWN}")
    # Keep the human-readable identities ahead of long revisions/digests in chat.
    def priority(line):
        if line.startswith(("Model ID (requested)", "Model file (runner-reported)", "Model ID (runner-reported)")):
            return 0
        if line.startswith(("Engine (", "Engine image (", "Hardware GPU (", "Hardware (runner-reported)")):
            return 1
        if line.startswith(("Model (runner-reported)", "Model file (requested)", "Hardware profile (")):
            return 2
        return 3
    return sorted(lines, key=priority)


def _sol(contract, files):
    spec = _obj(_obj(contract.get("extensions")).get("factory.sol-execbench"))
    result = _attachment(files, "sol-execbench.json")
    if not spec and not result:
        return []
    workloads = _rows(spec.get("workloads"))
    digest = spec.get("bundle_sha256")
    got_digest = result.get("bundle_sha256") or _obj(result.get("provenance")).get("bundle_sha256")
    bound = bool(digest and digest == got_digest)
    status = result.get("status") if bound else None
    if status not in ("completed", "failed", "unavailable"):
        status = "unknown (result binding unavailable)" if result else "unknown (not recorded)"
    definition = _text(_obj(spec.get("definition")).get("name"))
    solution = _text(_obj(spec.get("solution")).get("name"))
    lines = [f"SOL-ExecBench standalone kernel (requested): definition={definition}; solution={solution}; "
             f"workloads={len(workloads) if spec else UNKNOWN}; runner-reported status={status}; local hardware only, no official B200 score"]
    got_rows = {str(row.get("workload_uuid")): row for row in _rows(result.get("results"))} if bound else {}
    for workload in workloads[:2]:
        axes = _obj(workload.get("axes"))
        shape = ", ".join(f"{_text(key)}={value:g}" for key, value in list(axes.items())[:12]
                          if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value))
        got = got_rows.get(str(workload.get("uuid")), {})
        outcome = got.get("status")
        outcome = outcome if outcome in ("PASSED", "FAILED", "TIMEOUT", "ERROR", "passed", "failed") else UNKNOWN
        lines.append(f"SOL workload {_text(workload.get('uuid'))} (requested): {shape or UNKNOWN}; runner-reported result={outcome}")
    return lines


def _has_measurement(row):
    if row.get("measurement_status") not in (None, "measured"):
        return False

    def finite_number(value):
        return (isinstance(value, int) and not isinstance(value, bool)
                or isinstance(value, float) and math.isfinite(value))

    if finite_number(row.get("value")):
        return True
    samples = row.get("samples")
    return isinstance(samples, list) and bool(samples) and all(finite_number(value) for value in samples)


def _benchmarks(report, package, contract, files):
    task = _obj(package.get("lab_task"))
    tests = _rows(task.get("tests"))
    requests = {str(r.get("id")): r for r in _rows(_obj(contract.get("workload")).get("requests"))}
    cases = {str(c.get("id")): c for c in _rows(_obj(_obj(task.get("extensions")).get("spark.agent-v1")).get("cases"))}
    results, checks, not_run = (_rows(report.get(key)) for key in ("results", "checks", "not_run"))
    # Older reports can retain result identities even without their sealed package.
    known = {str(t.get("id")) for t in tests}
    for row in [*results, *checks, *not_run]:
        tid = str(row.get("test_id", "unknown"))
        if tid not in known:
            tests.append({"id": tid})
            known.add(tid)
    lines = _execution_lines(package, files) + _sol(contract, files)
    tool = _obj(contract.get("workload")).get("tool")
    for test in tests:
        tid = str(test.get("id", "unknown"))
        if (test.get("check") == "sol_correctness" or "sol_kernel_latency_ms" in (test.get("measure") or [])
                or tid.startswith("sol-execbench")) and lines:
            continue
        case = cases.get(tid, {})
        row_results = [r for r in results if str(r.get("test_id")) == tid]
        row_checks = [r for r in checks if str(r.get("test_id")) == tid]
        request_ids = test.get("requests") if isinstance(test.get("requests"), list) else []
        request_ids = list(dict.fromkeys(str(r) for r in request_ids))
        if not request_ids:
            request_ids = list(dict.fromkeys(str(r["request"]) for r in row_results if r.get("request"))) or [None]
        # An unscoped check for the sealed multi-workload test is an aggregate
        # result. Name that scope explicitly; it is not a per-workload verdict.
        aggregate_checks = [r for r in row_checks if not r.get("request")
                            and len(request_ids) > 1 and r.get("check") == test.get("check")]
        for rid in request_ids:
            req = requests.get(rid, {})
            if _obj(req.get("params")).get("benchmark") == "sol_execbench" and lines:
                continue
            params = _params(req.get("params") or case.get("config"))
            family = _family(rid or "", test, case, tool)
            details = f"{family}: test={_text(tid)}"
            if rid is not None:
                details += f"; workload={_text(rid)}"
            details += f"; requested settings: {params or UNKNOWN}"
            measured = [r for r in row_results if _has_measurement(r) and
                        (r.get("request") == rid or (not r.get("request") and len(request_ids) == 1))]
            status = []
            if measured:
                metrics = list(dict.fromkeys(_text(r.get("metric")) for r in measured))
                status.append("measurements recorded (" + ", ".join(metrics[:8]) + ")")
            applicable = [r for r in row_checks if r.get("request") == rid or (not r.get("request") and len(request_ids) == 1)]
            for check in applicable[:4]:
                verdict = check.get("verdict")
                verdict = verdict if verdict in ("pass", "fail", "not_run", "not_applicable") else "unknown"
                status.append(f"check {_text(check.get('check'))}={verdict}")
            for check in aggregate_checks[:4]:
                verdict = check.get("verdict")
                verdict = verdict if verdict in ("pass", "fail", "not_run", "not_applicable") else "unknown"
                status.append(f"covered by aggregate check {_text(check.get('check'))}={verdict}")
            if any(str(row.get("test_id")) == tid for row in not_run):
                status.append("not_run recorded (test has unavailable coverage)")
            details += "; runner-reported: " + (", ".join(status) if status else "unknown; requested only")
            lines.append(details)
        if len(request_ids) > 1:
            for check in [r for r in row_checks if not r.get("request") and r not in aggregate_checks][:4]:
                verdict = check.get("verdict")
                verdict = verdict if verdict in ("pass", "fail", "not_run", "not_applicable") else "unknown"
                lines.append(f"Test {_text(tid)}; runner-reported check {_text(check.get('check'))}={verdict}; workload scope not recorded")
    return lines or [f"Benchmark/test cases: {UNKNOWN}"]


def build_context(report, package=None, files=None):
    """Return bounded plain display lines; optional inputs preserve old reports."""
    report, package = _obj(report), _obj(package)
    contract = _obj(_obj(package.get("contract")).get("document"))
    subject = _subject(report, package, contract, files)
    benchmarks = _benchmarks(report, package, contract, files)
    def bounded(lines, count):
        lines = list(dict.fromkeys(lines))
        return lines[:count] + ([f"{len(lines) - count} additional entries omitted from this summary"] if len(lines) > count else [])
    return {"subject": bounded(subject, 24), "benchmarks": bounded(benchmarks, 64),
            "benchmark_summary": bounded(_execution_lines(package, files, compact=True), 24)}


def markdown_context(context):
    """Render the same context used by concise notifications as Markdown."""
    sections = []
    for heading, key in (("Test target", "subject"), ("Benchmarks and test cases", "benchmarks")):
        lines = _obj(context).get(key)
        lines = lines if isinstance(lines, list) and lines else [UNKNOWN]
        sections.append(f"## {heading}\n\n" + "\n".join(f"- {line}" for line in lines))
    return "\n\n".join(sections) + "\n"

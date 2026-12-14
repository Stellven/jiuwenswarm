"""Opt-in, bounded invocation of the official SOL-ExecBench evaluator.

This module is the Lab Agent's local-kernel adapter, not a replacement evaluator.
It does not install packages, acquire a GPU slot, change clocks, or calculate a
B200 leaderboard score. The host must configure an isolated evaluator Python
and opt in after reserving a GPU slot. Submitted Python is executable code;
this subprocess boundary is not a sandbox for hostile submissions.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import signal
import subprocess
import sys
import threading
import time


REQUEST_SCHEMA = "factory.sol-execbench/1"
RESULT_SCHEMA = "factory.sol-execbench-result/1"
MAX_BUNDLE_BYTES = 1024 * 1024
MAX_TRACE_BYTES = 8 * 1024 * 1024
_STATUSES = frozenset({
    "PASSED", "INCORRECT_SHAPE", "INCORRECT_NUMERICAL", "INCORRECT_DTYPE",
    "RUNTIME_ERROR", "COMPILE_ERROR", "TIMEOUT", "REWARD_HACK", "INVALID_REFERENCE",
})


def _json_bytes(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")


def _integer(value, label, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{label} must be an integer in {minimum}..{maximum}")
    return value


def _text(value, label, maximum=256):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ValueError(f"{label} must be a nonempty string of at most {maximum} characters")
    return value


def normalize_request(spec):
    """Validate the small inline request and bind its canonical content digest.

    The initial adapter supports PyTorch/Triton with random or scalar inputs,
    one or two workloads, simple tensor shapes, and at most 8M tensor elements
    across all inputs/outputs per workload. No host path or command is accepted.
    """
    if not isinstance(spec, dict):
        raise ValueError("SOL request must be an object")
    allowed = {"schema", "bundle_sha256", "definition", "workloads", "solution",
               "config", "timeout_s", "provenance"}
    if set(spec) - allowed:
        raise ValueError("Unknown SOL request fields: " + ", ".join(sorted(set(spec) - allowed)))
    if spec.get("schema", REQUEST_SCHEMA) != REQUEST_SCHEMA:
        raise ValueError("Unsupported SOL request schema")
    raw = _json_bytes(spec)
    if len(raw) > MAX_BUNDLE_BYTES:
        raise ValueError("SOL request exceeds 1 MiB")
    spec = json.loads(raw)
    definition, solution, workloads = (spec.get(k) for k in ("definition", "solution", "workloads"))
    if not isinstance(definition, dict) or not isinstance(solution, dict):
        raise ValueError("SOL definition and solution must be inline objects")
    name = _text(definition.get("name"), "definition.name")
    _text(definition.get("reference"), "definition.reference", MAX_BUNDLE_BYTES)
    if definition.get("custom_inputs_entrypoint") is not None:
        raise ValueError("Custom input entrypoints are not supported by the small SOL adapter")
    _text(solution.get("name"), "solution.name")
    if solution.get("definition") != name:
        raise ValueError("SOL solution.definition must match definition.name")
    build = solution.get("spec")
    if not isinstance(build, dict):
        raise ValueError("SOL solution.spec must be an object")
    langs = build.get("languages")
    if not isinstance(langs, list) or not langs or any(x not in ("pytorch", "triton") for x in langs):
        raise ValueError("The small SOL adapter supports only pytorch and triton solutions")
    sources = solution.get("sources")
    if not isinstance(sources, list) or not 1 <= len(sources) <= 16:
        raise ValueError("SOL solution needs 1..16 inline source files")
    source_paths = set()
    for source in sources:
        if not isinstance(source, dict) or set(source) != {"path", "content"}:
            raise ValueError("Every SOL source must contain only path and inline content")
        path = _text(source.get("path"), "source.path")
        parts = PurePosixPath(path)
        if (parts.is_absolute() or ".." in parts.parts or "\\" in path or ":" in path
                or str(parts) != path or path in source_paths):
            raise ValueError("SOL source paths must be unique, normalized relative paths")
        if path in {"definition.json", "workload.jsonl", "solution.json", "config.json", "eval_driver.py", "build_ext.py"}:
            raise ValueError("SOL source path would overwrite an evaluator control file")
        _text(source.get("content"), "source.content", MAX_BUNDLE_BYTES)
        source_paths.add(path)
    entry = _text(build.get("entry_point"), "solution.spec.entry_point")
    if entry.count("::") != 1 or entry.split("::", 1)[0] not in source_paths:
        raise ValueError("SOL entry point must identify an inline source file")
    if not isinstance(workloads, list) or not 1 <= len(workloads) <= 2:
        raise ValueError("SOL smoke evaluation requires 1..2 workloads")
    axes = definition.get("axes") or {}
    if not isinstance(axes, dict):
        raise ValueError("definition.axes must be an object")
    fixed, varying = {}, set()
    for axis, desc in axes.items():
        if not isinstance(desc, dict) or desc.get("type") not in {"const", "var"}:
            raise ValueError("Invalid SOL axis definition")
        if desc["type"] == "const":
            fixed[axis] = _integer(desc.get("value"), "constant axis", 1, 16384)
        else:
            varying.add(axis)
    seen = set()
    for workload in workloads:
        if not isinstance(workload, dict):
            raise ValueError("SOL workload must be an object")
        uid = _text(workload.get("uuid"), "workload.uuid")
        if uid in seen:
            raise ValueError("SOL workload UUIDs must be unique")
        seen.add(uid)
        values = workload.get("axes") or {}
        if not isinstance(values, dict) or set(values) != varying:
            raise ValueError("SOL workload axes must match definition variable axes")
        resolved = dict(fixed)
        for axis, value in values.items():
            resolved[axis] = _integer(value, "workload axis", 1, 16384)
        descriptors = workload.get("inputs")
        if not isinstance(descriptors, dict):
            raise ValueError("SOL workload inputs must be inline descriptors")
        for descriptor in descriptors.values():
            if (not isinstance(descriptor, dict)
                    or descriptor.get("type") not in {"random", "scalar"}
                    or set(descriptor) - {"type", "value"}):
                raise ValueError("Only random or scalar SOL inputs are supported; no external paths")
        elements = 0
        for group in ("inputs", "outputs"):
            tensors = definition.get(group)
            if not isinstance(tensors, dict) or not 1 <= len(tensors) <= 32:
                raise ValueError(f"definition.{group} needs 1..32 tensor definitions")
            for tensor in tensors.values():
                if not isinstance(tensor, dict) or not isinstance(tensor.get("shape"), list):
                    raise ValueError("SOL tensor shapes must be lists")
                count = 1
                for dim in tensor["shape"]:
                    value = resolved.get(dim) if isinstance(dim, str) else dim
                    count *= _integer(value, "resolved tensor dimension", 1, 16384)
                elements += count
        if elements > 8 * 1024 * 1024:
            raise ValueError("SOL smoke workload exceeds 8M input/output tensor elements")
    config = spec.get("config") or {}
    if not isinstance(config, dict) or set(config) - {"warmup_runs", "iterations", "benchmark_reference", "seed", "lock_clocks"}:
        raise ValueError("Unsupported SOL configuration fields")
    if config.get("lock_clocks", False) is not False:
        raise ValueError("SOL smoke evaluation does not change GPU clocks")
    reference = config.get("benchmark_reference", True)
    if type(reference) is not bool:
        raise ValueError("benchmark_reference must be boolean")
    normalized = {
        "schema": REQUEST_SCHEMA, "definition": definition, "workloads": workloads,
        "solution": solution, "config": {
            "warmup_runs": _integer(config.get("warmup_runs", 3), "warmup_runs", 0, 20),
            "iterations": _integer(config.get("iterations", 10), "iterations", 1, 100),
            "benchmark_reference": reference, "lock_clocks": False,
            "seed": _integer(config.get("seed", 200), "seed", 0, 2**31 - 1),
        },
        "timeout_s": _integer(spec.get("timeout_s", 120), "timeout_s", 1, 300),
    }
    provenance = spec.get("provenance", {})
    if not isinstance(provenance, dict) or len(provenance) > 16:
        raise ValueError("SOL provenance must be a small object")
    normalized["provenance"] = {
        _text(k, "provenance key", 80): _text(v, "provenance value", 1024)
        for k, v in provenance.items()
    }
    digest = hashlib.sha256(_json_bytes(normalized)).hexdigest()
    if "bundle_sha256" in spec and spec["bundle_sha256"] != digest:
        raise ValueError("SOL bundle SHA-256 mismatch")
    normalized["bundle_sha256"] = digest
    if len(_json_bytes(normalized)) > MAX_BUNDLE_BYTES:
        raise ValueError("Normalized SOL request exceeds 1 MiB")
    return normalized


def _environment(out_dir):
    # Do not pass Factory tokens or the Discord webhook to submitted code.
    allowed = {"PATH", "LD_LIBRARY_PATH", "CUDA_HOME", "CUDA_PATH", "CUDA_VISIBLE_DEVICES",
               "NVIDIA_VISIBLE_DEVICES", "NVIDIA_DRIVER_CAPABILITIES", "SYSTEMROOT", "WINDIR",
               "LANG", "LC_ALL", "CPATH", "C_INCLUDE_PATH", "CPLUS_INCLUDE_PATH"}
    env = {key: value for key, value in os.environ.items() if key in allowed}
    scratch = out_dir / "runtime"
    scratch.mkdir(exist_ok=True)
    env.update({"HOME": str(scratch), "TMPDIR": str(scratch), "TMP": str(scratch),
                "TEMP": str(scratch), "PYTHONUNBUFFERED": "1", "PYTHONNOUSERSITE": "1",
                "SOLEXECBENCH_CACHE_PATH": str(scratch / "sol-cache"),
                "TRITON_CACHE_DIR": str(scratch / "triton-cache"), "OMP_NUM_THREADS": "2"})
    return env


def _terminate_tree(proc):
    """Stop an evaluator tree without leaving the Lab command's process group."""
    if sys.platform.startswith("linux"):
        # Freeze each parent before discovering its children, so no new child
        # can escape between traversal and termination. Include all parent threads.
        pending, stopped, seen = [proc.pid], [], set()
        while pending:
            pid = pending.pop()
            if pid in seen:
                continue
            seen.add(pid)
            try:
                os.kill(pid, signal.SIGSTOP)
            except ProcessLookupError:
                continue
            stopped.append(pid)
            try:
                threads = list((Path("/proc") / str(pid) / "task").iterdir())
            except FileNotFoundError:
                continue
            for thread in threads:
                try:
                    pending.extend(int(child) for child in (thread / "children").read_text().split())
                except FileNotFoundError:
                    pass
        for pid in reversed(stopped):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    elif os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        if proc.poll() is None:
            proc.kill()
    else:
        proc.kill()
    proc.wait(timeout=5)


def _invoke(command, out_dir, prefix, timeout_s, env):
    """Bound logs while running; retain the outer Lab group's cleanup coverage."""
    stdout_path, stderr_path = out_dir / f"{prefix}.stdout.log", out_dir / f"{prefix}.stderr.log"
    exceeded, errors = threading.Event(), []
    with stdout_path.open("wb") as stdout, stderr_path.open("wb") as stderr:
        # Do not start a new session: CommandAdapter kills its entire group on
        # outer timeout/recovery, including the evaluator and its subprocesses.
        proc = subprocess.Popen(command, cwd=out_dir, env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE)
        def copy_bounded(source, destination):
            retained = 0
            try:
                with source:
                    while chunk := source.read1(65536):
                        remaining = MAX_TRACE_BYTES - retained
                        if remaining:
                            part = chunk[:remaining]
                            destination.write(part)
                            retained += len(part)
                        if len(chunk) > remaining:
                            exceeded.set()
                        # Drain excess bytes until the main thread kills the tree.
            except (OSError, ValueError) as exc:
                errors.append(exc)
                exceeded.set()
        readers = [threading.Thread(target=copy_bounded, args=(source, destination), daemon=True)
                   for source, destination in ((proc.stdout, stdout), (proc.stderr, stderr))]
        for reader in readers:
            reader.start()
        deadline = time.monotonic() + timeout_s
        try:
            while True:
                if exceeded.is_set():
                    raise ValueError(f"SOL {prefix} output exceeded {MAX_TRACE_BYTES} bytes or could not be retained")
                code = proc.poll()
                if code is not None and all(not reader.is_alive() for reader in readers):
                    break
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"SOL {prefix} exceeded {timeout_s} seconds")
                time.sleep(min(0.02, max(0, deadline - time.monotonic())))
            if errors:
                raise OSError("SOL evaluator log capture failed") from errors[0]
            return code
        finally:
            if proc.poll() is None:
                _terminate_tree(proc)
            for reader in readers:
                reader.join(timeout=5)


_PREFLIGHT = r'''
import importlib.metadata as md
import json, pathlib, subprocess
import torch
import sol_execbench
from sol_execbench.cli import cli
from sol_execbench.core.bench.timing import time_runnable
if not torch.cuda.is_available():
    raise RuntimeError("CUDA is unavailable in the configured SOL Python")
torch.cuda.init()
source = pathlib.Path(sol_execbench.__file__).resolve()
revision = None
for parent in source.parents:
    if (parent / ".git").exists():
        p = subprocess.run(["git", "-C", str(parent), "rev-parse", "HEAD"], capture_output=True, text=True)
        if p.returncode == 0:
            revision = p.stdout.strip()
        break
print(json.dumps({"evaluator_version": md.version("sol-execbench"),
    "evaluator_revision": revision, "python": __import__("sys").version.split()[0],
    "torch": torch.__version__, "cuda": torch.version.cuda,
    "hardware": torch.cuda.get_device_name(),
    "compute_capability": list(torch.cuda.get_device_capability())}))
'''


def _finite(value, label, *, positive=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"SOL {label} must be finite")
    if value < 0 or (positive and value <= 0):
        raise ValueError(f"SOL {label} is out of range")
    return float(value)


def parse_traces(path, spec):
    """Bind every returned trace to the submitted problem, solution and workload."""
    if not path.is_file() or path.stat().st_size > MAX_TRACE_BYTES:
        raise ValueError("SOL traces are missing or exceed 8 MiB")
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    expected = {w["uuid"]: w for w in spec["workloads"]}
    if len(rows) != len(expected):
        raise ValueError("SOL trace count does not match submitted workloads")
    results = {}
    for trace in rows:
        if not isinstance(trace, dict):
            raise ValueError("SOL trace must be an object")
        workload = trace.get("workload") or {}
        uid = workload.get("uuid")
        if uid not in expected or uid in results:
            raise ValueError("SOL trace has a missing, foreign or duplicate workload UUID")
        if (trace.get("definition") != spec["definition"]["name"]
                or trace.get("solution") != spec["solution"]["name"]
                or workload.get("axes") != expected[uid].get("axes")
                or workload.get("inputs") != expected[uid].get("inputs")):
            raise ValueError("SOL trace identity differs from the submitted bundle")
        evaluation = trace.get("evaluation") or {}
        status = evaluation.get("status")
        if status not in _STATUSES:
            raise ValueError("SOL trace has no recognized evaluation status")
        environment = evaluation.get("environment") or {}
        hardware = _text(environment.get("hardware"), "trace hardware")
        row = {"workload_uuid": uid, "status": status, "latency_ms": None,
               "reference_latency_ms": None, "speedup_factor": None,
               "max_absolute_error": None, "max_relative_error": None,
               "hardware": hardware, "environment": environment}
        correctness = evaluation.get("correctness")
        if status in {"PASSED", "INCORRECT_NUMERICAL"}:
            if not isinstance(correctness, dict):
                raise ValueError("SOL correctness evidence is missing")
            for key in ("max_absolute_error", "max_relative_error"):
                row[key] = _finite(correctness.get(key), key)
        if status == "PASSED":
            if correctness.get("has_nan", False) is not False or correctness.get("has_inf", False) is not False:
                raise ValueError("SOL PASSED trace reports nonfinite output")
            performance = evaluation.get("performance") or {}
            row["latency_ms"] = _finite(performance.get("latency_ms"), "latency_ms", positive=True)
            if spec["config"]["benchmark_reference"]:
                for key in ("reference_latency_ms", "speedup_factor"):
                    row[key] = _finite(performance.get(key), key, positive=True)
        results[uid] = row
    return [results[w["uuid"]] for w in spec["workloads"]]


def run(spec, out_dir):
    """Run an admitted small inline request; always write a truthful result.json.

    ``out_dir`` must be a fresh per-request directory. Artifacts are relative to
    it and explicitly enumerated; caches and evaluator temporary files are not
    evidence attachments. Configuration/environment errors are ``unavailable``;
    evaluator or correctness failures are ``failed``. Neither is a pass.
    """
    spec = normalize_request(spec)
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    if any(out_dir.iterdir()):
        raise ValueError("SOL output directory must be empty to prevent stale evidence reuse")
    started = time.monotonic()
    result = {
        "schema": RESULT_SCHEMA, "status": "unavailable", "passed": False,
        "definition_name": spec["definition"]["name"], "solution_name": spec["solution"]["name"],
        "workload_count": len(spec["workloads"]), "passed_count": 0, "results": [],
        "bundle_sha256": spec["bundle_sha256"], "provenance": {
            "bundle_sha256": spec["bundle_sha256"], "input": spec["provenance"],
            "evaluator_version": None, "evaluator_revision": None},
        "official_score": None, "score_scope": "local_hardware_only", "artifacts": [],
    }
    def write(name, value):
        (out_dir / name).write_bytes(_json_bytes(value) + b"\n")
    write("request.json", spec)
    write("definition.json", spec["definition"])
    write("solution.json", spec["solution"])
    write("config.json", spec["config"])
    (out_dir / "workload.jsonl").write_bytes(b"".join(_json_bytes(w) + b"\n" for w in spec["workloads"]))
    try:
        if os.environ.get("FACTORY_LAB_SOL_ENABLED") != "1":
            raise RuntimeError("SOL execution is not enabled by the Lab host")
        python = Path(os.environ.get("FACTORY_LAB_SOL_PYTHON", ""))
        if not python.is_absolute() or not python.is_file():
            raise RuntimeError("FACTORY_LAB_SOL_PYTHON must name an existing absolute evaluator Python")
        env = _environment(out_dir)
        # Official ProblemPackager launches a literal `python` child process.
        # Preserve the host-selected interpreter for that child as well.
        env["PATH"] = str(python.parent) + os.pathsep + env.get("PATH", "")
        code = _invoke([str(python), "-c", _PREFLIGHT], out_dir, "preflight", 30, env)
        if code:
            raise RuntimeError("SOL evaluator preflight failed; see preflight.stderr.log")
        observed = json.loads((out_dir / "preflight.stdout.log").read_text(encoding="utf-8"))
        if not isinstance(observed, dict) or not observed.get("hardware") or not observed.get("evaluator_version"):
            raise ValueError("SOL preflight did not identify the evaluator and CUDA hardware")
        write("environment.json", observed)
        result["environment"] = observed
        result["provenance"].update({k: observed.get(k) for k in ("evaluator_version", "evaluator_revision")})
        result["status"] = "failed"
        command = [str(python), "-m", "sol_execbench.cli.main", "--definition", str(out_dir / "definition.json"),
                   "--workload", str(out_dir / "workload.jsonl"), "--solution", str(out_dir / "solution.json"),
                   "--config", str(out_dir / "config.json"), "--timeout", str(spec["timeout_s"]),
                   "--output", str(out_dir / "traces.jsonl")]
        code = _invoke(command, out_dir, "evaluator", spec["timeout_s"] + 10, env)
        result["returncode"] = code
        result["results"] = parse_traces(out_dir / "traces.jsonl", spec)
        result["passed_count"] = sum(row["status"] == "PASSED" for row in result["results"])
        result["passed"] = code == 0 and result["passed_count"] == result["workload_count"]
        result["status"] = "completed" if result["passed"] else "failed"
        if not result["passed"]:
            result["reason"] = "Official evaluator did not pass every submitted workload"
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, TimeoutError) as exc:
        result["reason"] = str(exc)[:2000]
    result["duration_s"] = time.monotonic() - started
    result["artifacts"] = sorted(p.name for p in out_dir.iterdir() if p.is_file()) + ["result.json"]
    write("result.json", result)
    return result

"""Per-machine GPU calibration with an independent, fail-closed Linux GPU guard."""

import csv
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time

from . import telemetry


def _process_group(pid):
    """Read Linux's process-group/session identity, including reparented children."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return int(fields[2]), int(fields[3]), fields[0]
    except (OSError, ValueError, IndexError):
        return None


def _owned_gpu_process(pid, group):
    identity = _process_group(pid)
    return identity is not None and identity[:2] == (group, group)


def _live_group_members(group):
    members = []
    for entry in Path('/proc').iterdir():
        if not entry.name.isdecimal():
            continue
        identity = _process_group(int(entry.name))
        if identity is not None and identity[:2] == (group, group) and identity[2] not in {'Z', 'X'}:
            members.append(int(entry.name))
    return members


def _unreaped_returncode(process):
    # Keep the child PID reserved until all group signals have been sent. Popen.poll()
    # would reap an exited leader before its remaining children were stopped.
    result = os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    if result is None:
        return None
    return result.si_status if result.si_code == os.CLD_EXITED else -result.si_status


def _stop_owned_group(process, timeout):
    """The leader is still our unreaped child, so its process-group id is pinned."""
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    deadline = time.monotonic() + timeout
    while _live_group_members(process.pid) and time.monotonic() < deadline:
        time.sleep(min(0.05, max(0, deadline - time.monotonic())))
    if _live_group_members(process.pid):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    process.wait(timeout=max(1.0, timeout))


def guarded_attempt(run_dir, name, executable, options, *, idle_seconds=300.0,
                    poll_interval=2.0, wait_timeout=1800.0, run_timeout=3600.0,
                    stop_timeout=5.0):
    """Run a command only after continuous GPU idle, and stop on unknown/foreign use.

    Timing options are seconds. Each invocation preserves its own attempt directory;
    command output, query evidence and final status remain available on failure.
    Only the session/process group created by this call may be signalled.
    Invoke on the main thread so SIGTERM can interrupt the guard and clean up its
    group. An existing callable handler is notified, then the guard still stops;
    its previous signal disposition is restored when this call finishes.
    """
    if not isinstance(name, str) or Path(name).name != name or name in {'', '.', '..'}:
        raise ValueError('GPU calibration name must be a plain directory name')
    evidence = (Path(run_dir) / name).resolve()
    evidence.mkdir(parents=True, exist_ok=True)
    attempt = Path(tempfile.mkdtemp(prefix='attempt-', dir=evidence))
    state = {'status': 'preparing', 'folder': str(attempt), 'returncode': None,
             'started': time.time(), 'command': [str(executable), *map(str, options)],
             'idle_seconds': idle_seconds, 'poll_interval': poll_interval,
             'wait_timeout': wait_timeout, 'run_timeout': run_timeout}
    process = None
    previous_sigterm = None
    sigterm_installed = False
    launching = False
    pending_sigterm = None

    def save(status, **extra):
        state.update(status=status, updated=time.time(), **extra)
        for path in (attempt / 'gpu-state.json', evidence / 'gpu-state.json'):
            temporary = path.with_suffix('.tmp')
            temporary.write_text(json.dumps(state, indent=2) + '\n', encoding='utf-8')
            temporary.replace(path)

    with (attempt / 'command.log').open('w', encoding='utf-8') as log, \
            (attempt / 'gpu-watch.jsonl').open('w', encoding='utf-8') as watch:
        try:
            save('preparing')
            if os.name != 'posix' or not Path('/proc/self/stat').is_file() or not hasattr(os, 'WNOWAIT'):
                raise OSError('GPU calibration guard requires Linux /proc and process groups')
            if threading.current_thread() is not threading.main_thread():
                raise RuntimeError('GPU calibration guard must run on the main thread for safe SIGTERM cleanup')
            previous_sigterm = signal.getsignal(signal.SIGTERM)

            def terminate(signum, frame):
                nonlocal pending_sigterm
                # A second termination request must not interrupt owned-group cleanup.
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
                if launching:
                    # Defer until Popen returns the handle we need for group cleanup.
                    pending_sigterm = (signum, frame)
                    return
                if callable(previous_sigterm):
                    previous_sigterm(signum, frame)
                raise RuntimeError('GPU calibration interrupted by SIGTERM')

            signal.signal(signal.SIGTERM, terminate)
            sigterm_installed = True
            for key, value in {'idle_seconds': idle_seconds, 'poll_interval': poll_interval,
                               'wait_timeout': wait_timeout, 'run_timeout': run_timeout,
                               'stop_timeout': stop_timeout}.items():
                if (isinstance(value, bool) or not isinstance(value, (int, float))
                        or not math.isfinite(value) or value < 0
                        or (key not in {'idle_seconds', 'stop_timeout'} and value == 0)):
                    raise ValueError(f'{key} must be a finite {"nonnegative" if key in {"idle_seconds", "stop_timeout"} else "positive"} number')
            executable = Path(executable).expanduser().resolve(strict=True)
            command = [str(executable), *map(str, options)]
            state['command'] = command

            def snapshot(phase):
                query_error = None
                try:
                    apps = telemetry.gpu_processes()
                except Exception as exc:
                    apps, query_error = None, str(exc)
                known = isinstance(apps, list) and all(
                    isinstance(row, dict) and isinstance(row.get('pid'), int)
                    and not isinstance(row['pid'], bool) and row['pid'] > 0 for row in apps)
                other = ([row for row in apps if process is None or not _owned_gpu_process(row['pid'], process.pid)]
                         if known else None)
                record = {'time': time.time(), 'phase': phase,
                          'runner_pid': process.pid if process is not None else None,
                          'processes': apps, 'other': other, 'query_error': query_error}
                watch.write(json.dumps(record) + '\n')
                watch.flush()
                if not known:
                    raise RuntimeError('GPU process query is unknown; calibration refused')
                return other

            waiting_since, idle_since = time.monotonic(), None
            save('waiting_for_gpu')
            while True:
                other = snapshot('waiting')
                now = time.monotonic()
                if now - waiting_since >= wait_timeout:
                    raise TimeoutError('Timed out waiting for a continuously idle GPU')
                idle_since = None if other else (now if idle_since is None else idle_since)
                if idle_since is not None and now - idle_since >= idle_seconds:
                    break
                remaining = wait_timeout - (now - waiting_since)
                if idle_since is not None:
                    remaining = min(remaining, idle_seconds - (now - idle_since))
                time.sleep(min(poll_interval, remaining))

            launching = True
            try:
                process = subprocess.Popen(command, cwd=attempt, stdout=log, stderr=subprocess.STDOUT,
                                           start_new_session=True)
            finally:
                launching = False
                if pending_sigterm is not None:
                    terminate(*pending_sigterm)
            running_since = time.monotonic()
            save('running', runner_pid=process.pid)
            while True:
                other = snapshot('running')
                if other:
                    raise RuntimeError('Another GPU process appeared during calibration: '
                                       + ', '.join(str(row['pid']) for row in other))
                remaining = run_timeout - (time.monotonic() - running_since)
                if remaining <= 0:
                    raise TimeoutError('GPU calibration command exceeded its run timeout')
                returncode = _unreaped_returncode(process)
                if returncode is not None:
                    if returncode:
                        raise subprocess.CalledProcessError(returncode, command)
                    if _live_group_members(process.pid):
                        raise RuntimeError('Calibration command exited while its child processes were still running')
                    break
                time.sleep(min(poll_interval, remaining))
            _stop_owned_group(process, stop_timeout)
            save('completed', returncode=process.returncode, runner_pid=None)
            return attempt
        except BaseException as exc:
            cleanup_error = None
            if sigterm_installed:
                # Cleanup may also follow timeout/contention before any SIGTERM.
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
            if process is not None and process.returncode is None:
                try:
                    _stop_owned_group(process, stop_timeout)
                except Exception as cleanup:
                    cleanup_error = str(cleanup)
            save('failed', reason=str(exc), error_type=type(exc).__name__,
                 returncode=process.returncode if process is not None else None,
                 runner_pid=process.pid if process is not None and process.returncode is None else None,
                 cleanup_error=cleanup_error)
            raise
        finally:
            if sigterm_installed:
                signal.signal(signal.SIGTERM, previous_sigterm)


def bandwidth_result(attempt):
    lines = (attempt / "command.log").read_text().splitlines()
    if any("Validation failed" in line for line in lines):
        raise ValueError("BabelStream reported a validation failure")
    header = next((i for i, line in enumerate(lines)
                   if line.startswith("function,") and "max_mbytes_per_sec" in line), None)
    if header is None:
        raise ValueError("BabelStream's timed CSV table was absent")
    rows = {row["function"]: row for row in csv.DictReader(lines[header:]) if row.get("max_mbytes_per_sec")}
    triad = rows.get("Triad")
    if triad is None:
        raise ValueError("BabelStream's validated Triad bandwidth was absent")
    kernels = {name: round(float(row["max_mbytes_per_sec"]) / 1000, 3) for name, row in rows.items()}
    if not all(math.isfinite(rate) and rate > 0 for rate in kernels.values()):
        raise ValueError("BabelStream reported an invalid bandwidth")
    return {"GB/s": kernels["Triad"], "kernel": "Triad", "dtype": f"fp{8 * int(triad['sizeof'])}",
            "iterations": int(triad["num_times"]), "array_elements": int(triad["n_elements"]),
            "per_kernel_GB/s": kernels}


def compute_format(row):
    kernel = row["Operation"]
    if "ue4m3xe2m1_ue4m3xe2m1" in kernel:
        return "NVFP4 E2M1 with UE4M3 scales"
    if "ue8m0xe2m1_ue8m0xe2m1" in kernel:
        return "MXFP4 E2M1 with UE8M0 scales"
    if "ue8m0xe4m3_ue8m0xe4m3" in kernel:
        return "MXFP8 E4M3 with UE8M0 scales"
    if "gemm_tf32" in kernel:
        return "TF32"
    a, b = (row[key].split(":", 1)[0] for key in ("A", "B"))
    formats = {"f16": "FP16", "bf16": "BF16", "f32": "FP32", "f64": "FP64"}
    return formats.get(a, a) if a == b else f"{a} x {b}"


def compute_result(attempt):
    best = {}
    for path in sorted(attempt.glob("cutlass*.csv")):
        with path.open(newline="") as stream:
            for row in csv.DictReader(stream):
                disposition = row["Disposition"].lower().replace(" ", "_")
                if (row["Provider"].lower() != "cutlass" or row["Status"].lower() != "success"
                        or disposition not in {"passed", "not_verified"}):
                    continue
                rate = float(row["GFLOPs"]) * 1e9
                if not math.isfinite(rate) or rate <= 0:
                    continue
                name = compute_format(row)
                kernel = row["Operation"]
                accumulator = None
                if kernel.startswith("cutlass_simt_dgemm_"):
                    accumulator = "f64"
                elif (kernel.startswith(("cutlass_simt_sgemm_", "cutlass_tensorop_s"))
                      or "_f32_void_f32_" in kernel):
                    accumulator = "f32"
                item = {"FLOP/s": rate, "kernel": kernel, "operation": row["OperationKind"],
                        "A": row["A"], "B": row["B"], "D": row.get("D") or row.get("C"),
                        "accumulator": accumulator, "verification": disposition,
                        "M": int(row["m"]), "N": int(row["n"]), "K": int(row["k"]),
                        "runtime_ms": float(row["Runtime"])}
                previous = best.get(name)
                if previous is None or (disposition == "passed", rate) > (
                        previous["verification"] == "passed", previous["FLOP/s"]):
                    best[name] = item
    if not best:
        raise ValueError("CUTLASS produced no successful floating-point GEMM measurements")
    return {"by_format": best, "flop_convention": "GEMM multiply-add counts as two FLOPs"}


def calibrate_gpu(run_dir, rec, babelstream, cutlass_profiler, **guard_options):
    run_dir = Path(run_dir)
    jobs = [
        (babelstream, "babelstream", "L6.cal.memory_bandwidth", "BabelStream CUDA Triad",
         ["--csv", "--arraysize", str(2**26), "--numtimes", "30"], bandwidth_result),
        (cutlass_profiler, "cutlass", "L6.cal.compute", "NVIDIA CUTLASS Profiler GEMM",
         ["--m=4096", "--n=4096", "--k=4096", "--warmup-iterations=5", "--profiling-iterations=20",
          "--output=cutlass.csv"], compute_result),
    ]
    for executable, name, metric, source, options, parse in jobs:
        if executable is None:
            continue
        try:
            attempt = guarded_attempt(run_dir, name, executable, options, **guard_options)
            result = parse(attempt)
        except (OSError, ValueError, KeyError, TypeError, OverflowError, RuntimeError, subprocess.SubprocessError) as exc:
            rec.add(metric, None, status='unavailable', source=source, note=f"{exc}; see {name}/")
            print(f"{metric} unavailable: {exc}", file=sys.stderr)
            raise
        rec.add(metric, result, source=source, note=f"raw output in {attempt.relative_to(run_dir.resolve())}")
        print(json.dumps({metric: result}), flush=True)

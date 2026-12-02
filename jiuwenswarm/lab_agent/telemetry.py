"""Linux host and cgroup-v2 observations. All fields represent one sampling tick."""

import os
from pathlib import Path
import time
from datetime import datetime, timezone


def available_memory():
    return (
        int(
            next(
                line.split()[1]
                for line in Path("/proc/meminfo").read_text().splitlines()
                if line.startswith("MemAvailable:")
            )
        )
        * 1024
    )


def _proc(pid):
    # stat can contain spaces/parentheses in comm. Linux clock ticks and pages
    # are converted to seconds and bytes using the collector host's configuration.
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    return {
        "rss_bytes": int(fields[21]) * os.sysconf("SC_PAGESIZE"),
        "cpu_s": (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK"),
    }


def _group(identity):
    pid, object_id = identity
    cg = next(
        line[3:] for line in Path(f"/proc/{pid}/cgroup").read_text().splitlines() if line.startswith("0::")
    )
    root = Path("/sys/fs/cgroup").resolve()
    directory = (root / cg.lstrip("/")).resolve()
    if root not in directory.parents or object_id not in str(directory):
        raise ValueError("cgroup no longer matches the inspected Docker container")
    memory = int((directory / "memory.current").read_text())
    pids = (directory / "cgroup.procs").read_text().split()
    members = [_proc(p) for p in pids]
    counters = dict(line.split() for line in (directory / "cpu.stat").read_text().splitlines())
    return {
        "cgroup_memory_bytes": memory,
        "cpu_s": int(counters["usage_usec"]) / 1e6,
        "rss_bytes": sum(p["rss_bytes"] for p in members),
        "sampled_pids": len(pids),
    }


def sample(pids, request, phase):
    containers = {}
    for role, pid in pids.items():
        try:
            containers[role] = _group(pid)
        except (OSError, ValueError, StopIteration, KeyError):
            containers[role] = {
                "rss_bytes": None,
                "cpu_s": None,
                "cgroup_memory_bytes": None,
                "reason": "container cgroup unavailable or process exited during sample",
            }
    own = _proc("self")
    rss = [r["rss_bytes"] for r in containers.values()]
    return {
        "schema": "spark-agent.telemetry/1",
        "request_id": request["request_id"],
        "attempt_id": request["attempt_id"],
        "phase": phase,
        "utc": datetime.now(timezone.utc).isoformat(),
        "monotonic_s": time.monotonic(),
        "agent": own,
        "containers": containers,
        "system_mem_available_bytes": available_memory(),
        "same_tick_rss_sum_bytes": None if None in rss else own["rss_bytes"] + sum(rss),
        "engine_cuda_allocation_bytes": None,
        "process_pss_bytes": None,
        "gpu_utilization_pct": None,
        "gpu_utilization_reason": "no device sample on this tick",
        "unavailable_reason": "PSS and CUDA allocations are not reported by the cgroup/RSS sampler",
    }

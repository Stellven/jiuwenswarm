"""Report machine and RSI slice usage without publishing command lines or environment."""
import csv
import os
from pathlib import Path
import subprocess
import time

from ops_state import stamp


def capped_slice(proc, cgroups):
    for entry in (proc / "self/cgroup").read_text().splitlines():
        hierarchy, controllers, group = entry.split(":", 2)
        parts = Path(group).parts
        if hierarchy == "0" and not controllers and "rsidemo.slice" in parts and ".." not in parts:
            return cgroups.joinpath(*parts[1:parts.index("rsidemo.slice") + 1])
    return None


def numeric_limit(value):
    return None if value == "max" else int(value)


def agent_role(args):
    names = [Path(arg).name for arg in args[:5]]
    if not names:
        return None
    if "orchestrator.mjs" in names and "control" not in args:
        return "orchestrator"
    if "observer_triage.mjs" in names:
        return "diagnosis intake"
    if "local_observer.py" in names:
        return "local observer"
    if "codex" in names and "exec" in args:
        return "Codex"
    if any(arg.endswith("/rsi/cli/index.js") for arg in args[:5]):
        return next((role for role in ("observe", "iterate", "reproduce", "assess", "run") if role in args), None)
    return None


def live_workers(proc, group):
    if group is None:
        return None
    seen = {}
    for members in group.rglob("cgroup.procs"):
        try:
            for pid in members.read_text().split():
                if not pid.isdecimal() or pid in seen:
                    continue
                try:
                    args = (proc / pid / "cmdline").read_bytes().decode(errors="replace").split("\0")
                    role = agent_role(args)
                    if role:
                        seen[pid] = {"pid": int(pid), "role": role}
                except (OSError, ValueError):
                    continue  # A process may exit between the two reads.
        except OSError:
            continue
    return sorted(seen.values(), key=lambda item: item["pid"])


def gpu_sample():
    result = {"at": stamp(), "devices": None}
    try:
        raw = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=index,name,utilization.gpu,memory.used,memory.total",
             "--format=csv,noheader,nounits"], text=True, timeout=3, stderr=subprocess.DEVNULL)
        result["devices"] = [
            dict(index=int(index), name=name, utilization=int(usage), used_mib=int(used), total_mib=int(total))
            for index, name, usage, used, total in csv.reader(raw.splitlines(), skipinitialspace=True)
        ]
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return result


class Sampler:
    def __init__(self, proc=Path("/proc"), cgroups=Path("/sys/fs/cgroup"), clock=time.monotonic):
        self.proc = proc
        self.cgroups = cgroups
        self.clock = clock
        self.previous_host = self.previous_slice = self.last_gpu = self.gpu = None

    def sample(self):
        now = self.clock()
        usage = dict(cpu=None, cpu_limit=None, memory=None, memory_limit=None, host_cpu=None,
                     host_memory=None, host_total=None, cores=os.cpu_count())
        group = None
        try:
            ticks = list(map(int, (self.proc / "stat").read_text().splitlines()[0].split()[1:9]))
            total, idle = sum(ticks), ticks[3] + ticks[4]
            if self.previous_host:
                elapsed, idle_delta = total - self.previous_host[0], idle - self.previous_host[1]
                if 0 <= idle_delta <= elapsed and elapsed > 0:
                    usage["host_cpu"] = 100 * (elapsed - idle_delta) / elapsed
            self.previous_host = total, idle
            mem = {line.split(":")[0]: int(line.split()[1]) * 1024
                   for line in (self.proc / "meminfo").read_text().splitlines() if ":" in line}
            usage.update(host_total=mem["MemTotal"], host_memory=mem["MemTotal"] - mem["MemAvailable"])
        except (OSError, ValueError, IndexError, KeyError):
            pass
        try:
            group = capped_slice(self.proc, self.cgroups)
            if group is not None:
                stats = dict(line.split() for line in (group / "cpu.stat").read_text().splitlines())
                counter = int(stats["usage_usec"])
                if self.previous_slice:
                    seconds, delta = now - self.previous_slice[0], counter - self.previous_slice[1]
                    if seconds > 0 and delta >= 0:
                        usage["cpu"] = delta / (seconds * 1_000_000)
                self.previous_slice = now, counter
                quota, period = (group / "cpu.max").read_text().split()
                usage.update(cpu_limit=int(quota) / int(period) if quota != "max" else None,
                             memory=int((group / "memory.current").read_text()),
                             memory_limit=numeric_limit((group / "memory.max").read_text().strip()))
        except (OSError, ValueError, KeyError, ZeroDivisionError):
            self.previous_slice = None
        if self.last_gpu is None or now - self.last_gpu >= 30:
            self.gpu = gpu_sample()
            self.last_gpu = now
        return usage, self.gpu, live_workers(self.proc, group)


pc_telemetry = Sampler().sample

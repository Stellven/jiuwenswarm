"""CPU infrastructure qualification through the native Spark supervisor and local Docker daemon."""

from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import platform
import re
import stat
import tempfile
import time

from . import docker_backend as docker
from . import probe_contract as contract
from . import telemetry
from .assets import valid_id


PROBE_ENTRYPOINT = "python3"
PROBE_ARGS = (
    "-I",
    "-c",
    """import json, os, resource, sys, time
from pathlib import Path
os.umask(0o077)
with Path('/scratch/probe.marker').open('xb') as marker:
    marker.write(b'fresh\\n')
with Path('/input/input.txt').open('rb') as source:
    data = source.read(64)
with Path('/output/output.txt').open('xb') as output:
    output.write(data.upper())
print('probe stdout: completed', flush=True)
print('probe stderr: diagnostic', file=sys.stderr, flush=True)
# Give the host a short opportunity to sample this otherwise very short-lived cgroup.
until = time.monotonic() + 1
while not Path('/scratch/observed').exists() and time.monotonic() < until:
    time.sleep(0.02)
usage = resource.getrusage(resource.RUSAGE_SELF)
with Path('/scratch/usage.json').open('x') as sink:
    json.dump({'peak_rss_bytes': usage.ru_maxrss * 1024,
               'cpu_s': usage.ru_utime + usage.ru_stime}, sink)
""",
)
FILE_CAP = 65536
ARCH = {"amd64": "amd64", "x86_64": "amd64", "arm64": "arm64", "aarch64": "arm64"}


def _regular(path, limit):
    if path != path.resolve(strict=True):
        raise ValueError("unexpected symlink in probe file")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or info.st_size > limit
        ):
            raise ValueError("unsafe or oversized probe file")
        data = stream.read(limit + 1)
        if len(data) != info.st_size:
            raise ValueError("probe file changed during collection")
        return data


def _private_dir(path):
    info = path.lstat()
    if (
        path.resolve(strict=True) != path
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
        or any(char in str(path) for char in (",", "\n", "\r"))
    ):
        raise ValueError(
            "probe requires a private, owned directory without symlinks or Docker mount separators"
        )
    return path


def _publish(path, data):
    """Replace atomically; observation of an absent container after restart can complete publication."""
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temp, path)
            dir_fd = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        finally:
            temp.unlink(missing_ok=True)


def _api_version(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]+\.[0-9]+", value):
        raise ValueError("Docker did not report a valid API version")
    return tuple(map(int, value.split(".")))


class DockerProbeBackend(docker.DockerBackend):
    def __init__(self, profile):
        super().__init__(profile)
        self.paths = {key: Path(value) for key, value in profile["paths"].items()}
        spool = self.paths["spool"]
        self.output_root = spool.with_name(spool.name + "-docker-output")
        protected = list(self.paths.values()) + [
            Path(value) for value in profile.get("credential_files", {}).values()
        ]
        if self.output_root != self.output_root.resolve() or any(
            self.output_root.is_relative_to(p.resolve()) or p.resolve().is_relative_to(self.output_root)
            for p in protected
        ):
            raise ValueError("probe output root overlaps protected host paths")

    def _configured(self):
        c = self.conf
        if c.get("mode") != contract.MODE or not re.fullmatch(r"[a-z][a-z0-9-]{0,39}", c.get("owner", "")):
            raise ValueError("infrastructure probe requires an operator-owned Docker profile")
        pin = c.get("engine_image", "")
        if not (docker.IMAGE.fullmatch(pin) or contract.local_image_id(pin)):
            raise ValueError("probe requires an allowlisted local image ID or repository digest")
        for key, low, high in (
            ("cpus", 1, 2),
            ("memory_bytes", 8 << 20, 512 << 20),
            ("pids", 2, 128),
            ("log_bytes", 128, 1 << 20),
            ("stop_grace_s", 1, 10),
        ):
            if type(c.get(key)) is not int or not low <= c[key] <= high:
                raise ValueError(f"infrastructure probe {key} must be in [{low}, {high}]")

    def doctor(self, *, deadline=None):
        info = {
            "schema": "spark-agent.docker-doctor/1",
            "ready": False,
            "reasons": [],
            "actual_arch": platform.machine(),
            "gpu_probed": False,
            "adapter_versions": {},
            "endpoint": "unix:///var/run/docker.sock",
            "service_process_uid": os.getuid(),
        }
        try:
            self._configured()
            version = json.loads(
                docker._docker("version", "--format", "{{json .}}", timeout=docker._timeout(deadline))
            )
            client, server = version["Client"], version["Server"]
            client_api = client.get("ApiVersion") or client.get("APIVersion")
            server_api = server.get("ApiVersion") or server.get("APIVersion")
            negotiated = min(_api_version(client_api), _api_version(server_api))
            if negotiated < _api_version(server.get("MinAPIVersion") or server.get("MinApiVersion") or "0.0"):
                raise ValueError("incompatible Docker client and daemon API versions")
            arch = ARCH.get(platform.machine())
            if (
                platform.system() != "Linux"
                or contract.probe_architecture(self.conf) != arch
                or server["Os"] != "linux"
                or ARCH.get(server["Arch"]) != arch
            ):
                raise ValueError("requires a native Linux image and matching local Linux Docker daemon")
            pin = self.conf["engine_image"]
            image = json.loads(docker._docker("image", "inspect", pin, timeout=docker._timeout(deadline)))[0]
            image_id = image["Id"]
            if (
                not contract.local_image_id(image_id)
                or (
                    pin != image_id
                    if contract.local_image_id(pin)
                    else pin not in (image.get("RepoDigests") or [])
                )
                or image["Os"] != "linux"
                or ARCH.get(image["Architecture"]) != arch
                or image["Config"].get("Volumes")
            ):
                raise ValueError("image identity, architecture or implicit volume check failed")
            info.update(
                ready=True,
                image_id=image_id,
                client_api=client_api,
                server_api=server_api,
                adapter_versions={contract.ADAPTER: contract.VERSION},
            )
        except (OSError, ValueError, RuntimeError, KeyError, IndexError, TypeError) as exc:
            info["reasons"].append(str(exc)[:512])
        return info

    def catalog(self, *, deadline=None):
        result = contract.probe_catalog()
        host = self.doctor(deadline=deadline)
        result[contract.ADAPTER].update(available=host["ready"], reason="; ".join(host["reasons"]) or None)
        return result

    def _labels(self, request, generation, name):
        return {
            **docker._labels(self.conf["owner"], request["attempt_id"], generation, name),
            f"{docker.LABEL}.run": request["request_id"],
            f"{docker.LABEL}.target": request["target"],
        }

    def _create_args(self, name, labels, mounts, budget):
        c = self.conf
        args = [
            "container",
            "create",
            "--name",
            name,
            "--pull",
            "never",
            "--runtime",
            "runc",
            "--network",
            "none",
            "--read-only",
            "--no-healthcheck",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "--cpus",
            str(c["cpus"]),
            "--memory",
            str(c["memory_bytes"]),
            "--memory-swap",
            str(c["memory_bytes"]),
            "--pids-limit",
            str(c["pids"]),
            "--shm-size",
            str(min(budget["scratch_bytes"], 65536)),
            "--ulimit",
            f"fsize={FILE_CAP}:{FILE_CAP}",
            "--log-driver",
            "local",
            "--log-opt",
            "max-size=" + str(c["log_bytes"]),
            "--log-opt",
            "max-file=1",
        ]
        for key, value in labels.items():
            args.extend(["--label", f"{key}={value}"])
        for src, dst, readonly in mounts:
            args.extend(["--mount", f"type=bind,src={src},dst={dst}" + (",readonly" if readonly else "")])
        return [*args, "--entrypoint", PROBE_ENTRYPOINT, c["engine_image"], *PROBE_ARGS]

    def _limits(self, obj, mounts, budget, image_id):
        c, h, config = self.conf, obj["HostConfig"], obj["Config"]
        expected = {
            "Memory": c["memory_bytes"],
            "MemorySwap": c["memory_bytes"],
            "NanoCpus": c["cpus"] * 10**9,
            "PidsLimit": c["pids"],
            "ShmSize": min(budget["scratch_bytes"], 65536),
            "ReadonlyRootfs": True,
            "Privileged": False,
            "NetworkMode": "none",
            "Runtime": "runc",
        }
        log = {"Type": "local", "Config": {"max-file": "1", "max-size": str(c["log_bytes"])}}
        seen = [
            (m.get("Source"), m.get("Destination"), m.get("RW"))
            for m in obj["Mounts"]
            if m.get("Type") == "bind"
        ]
        if (
            any(h.get(k) != v for k, v in expected.items())
            or h.get("LogConfig") != log
            or any(
                h.get(k)
                for k in (
                    "CapAdd",
                    "GroupAdd",
                    "Devices",
                    "DeviceRequests",
                    "DeviceCgroupRules",
                    "PortBindings",
                    "VolumesFrom",
                    "Binds",
                    "Tmpfs",
                    "PublishAllPorts",
                    "AutoRemove",
                )
            )
            or set(h.get("CapDrop") or []) != {"ALL"}
            or h.get("SecurityOpt") not in (["no-new-privileges"], ["no-new-privileges:true"])
            or (h.get("RestartPolicy") or {}).get("Name") not in (None, "", "no")
            or h.get("PidMode") not in (None, "")
            or h.get("IpcMode") not in (None, "", "private")
            or h.get("Ulimits") != [{"Name": "fsize", "Soft": FILE_CAP, "Hard": FILE_CAP}]
            or len(seen) != len(obj["Mounts"])
            or sorted(seen) != sorted((str(src), dst, not ro) for src, dst, ro in mounts)
            or config.get("User") != f"{os.getuid()}:{os.getgid()}"
            or obj["Image"] != image_id
            or config.get("Image") != c["engine_image"]
            or config.get("Entrypoint") != [PROBE_ENTRYPOINT]
            or config.get("Cmd") != list(PROBE_ARGS)
            or config.get("Tty")
            or config.get("Volumes")
            or (config.get("Healthcheck") and config["Healthcheck"].get("Test") != ["NONE"])
        ):
            raise ValueError("effective probe image, command, mounts, privileges or resource limits differ")
        return {
            **{k: h[k] for k in expected},
            "log": h["LogConfig"],
            "ulimits": h["Ulimits"],
            "user": config["User"],
            "cap_drop": h["CapDrop"],
            "security_options": h["SecurityOpt"],
            "device_requests": h.get("DeviceRequests") or [],
            "port_bindings": h.get("PortBindings") or {},
            "mounts": [{"destination": dst, "readonly": ro} for _, dst, ro in mounts],
            "case_limit_s": budget["case_s"],
            "evidence_limit_bytes": budget["evidence_bytes"],
        }

    def _directories(self, request, generation, assets, evidence_dir, scratch_dir):
        attempt, arm = request["attempt_id"], request["arms"][0]
        if (
            not all(valid_id(x) for x in (attempt, arm["id"]))
            or type(generation) is not int
            or generation < 1
        ):
            raise ValueError("invalid probe generation or identity")
        expected_scratch = self.paths["scratch"] / f"g{generation}-{attempt}"
        if scratch_dir != expected_scratch or evidence_dir != self.paths["spool"] / attempt:
            raise ValueError("probe workspace does not match the journaled attempt")
        for key in ("spool", "scratch"):
            _private_dir(self.paths[key])
        _private_dir(scratch_dir)
        _private_dir(evidence_dir)
        if any(scratch_dir.iterdir()):
            raise ValueError("probe scratch must be fresh")
        key = arm["input"]
        directory = Path(assets[key])
        if directory != self.paths["cache"] / "objects" / key:
            raise ValueError("probe asset is outside the registered immutable cache")
        src = docker.single_asset(directory)
        if (
            src.name != contract.INPUT_FILE["name"]
            or src.lstat().st_mode & 0o222
            or any(char in str(src) for char in (",", "\n", "\r"))
            or _regular(src, 64) != contract.INPUT_BYTES
        ):
            raise ValueError("probe input name, ownership, mode or bytes differ")
        self.output_root.mkdir(mode=0o700, exist_ok=True)
        output = _private_dir(self.output_root) / expected_scratch.name
        output.mkdir(mode=0o700)
        return [
            (src, "/input/input.txt", True),
            (_private_dir(output), "/output", False),
            (scratch_dir, "/scratch", False),
        ]

    def _capture_output(self, request, generation, evidence_dir):
        case = request["cases"][0]
        source = _private_dir(self.output_root / f"g{generation}-{request['attempt_id']}") / "output.txt"
        data = _regular(source, FILE_CAP)
        arm_dir = evidence_dir / case["arm"]
        arm_dir.mkdir(mode=0o700, exist_ok=True)
        case_dir = _private_dir(arm_dir) / case["id"]
        case_dir.mkdir(mode=0o700, exist_ok=True)
        _publish(_private_dir(case_dir) / "output.txt", data)
        return hashlib.sha256(data).hexdigest()

    def execute(self, request, assets, evidence_dir, **callbacks):
        try:
            return self._execute_probe(request, assets, evidence_dir, **callbacks)
        except (OSError, RuntimeError, ValueError, KeyError, IndexError, TypeError) as exc:
            try:
                runtime = json.loads(_regular(Path(evidence_dir) / "probe-runtime.json", FILE_CAP))
            except FileNotFoundError:
                runtime = {}
            outcome = (
                "cancelled"
                if callbacks["cancelled"]()
                else "timed_out"
                if isinstance(exc, TimeoutError)
                else "failed"
            )
            return {
                "execution_outcome": outcome,
                "reason": str(exc)[:1024],
                "runtime": runtime,
                "observations": [],
                "checks": [],
            }

    def _execute_probe(
        self,
        request,
        assets,
        evidence_dir,
        *,
        generation,
        intent,
        obtained,
        start_intent,
        started,
        cancelled,
        phase,
        deadline,
        scratch_dir,
        observation=None,
    ):
        budget = request["budgets"]
        phase("startup")
        until = min(deadline, time.monotonic() + budget["startup_s"])
        host = self.doctor(deadline=until)
        if not host["ready"] or self.ownership_inventory(deadline=until):
            raise ValueError(
                "probe Docker preflight or target ownership check failed: " + "; ".join(host["reasons"])
            )
        arm, case = request["arms"][0], request["cases"][0]
        contract.validate_probe_case(case)
        if (
            len(request["arms"]) != 1
            or len(request["cases"]) != 1
            or case["arm"] != arm["id"]
            or arm["engine_image"] != self.conf["engine_image"]
        ):
            raise ValueError("unexpected infrastructure probe workload")
        if budget["evidence_bytes"] < 4 * FILE_CAP or budget["scratch_bytes"] < 4096:
            raise ValueError("insufficient infrastructure probe output/scratch budget")
        evidence_dir, scratch = Path(evidence_dir), Path(scratch_dir)
        mounts = self._directories(request, generation, assets, evidence_dir, scratch)
        name = (
            f"lab-{self.conf['owner']}-g{generation}-"
            + hashlib.sha256(request["attempt_id"].encode()).hexdigest()[:16]
        )
        labels = self._labels(request, generation, name)

        def guard():
            if cancelled():
                raise InterruptedError("infrastructure probe cancelled")
            if time.monotonic() >= until:
                raise TimeoutError("infrastructure probe deadline elapsed")
            docker._mem_floor(request)

        guard()
        intent("container", name)
        args = self._create_args(name, labels, mounts, budget)
        oid = docker._docker(*args, timeout=docker._timeout(until), guard=guard).decode().strip()
        if not docker.IDENTITY.fullmatch(oid):
            raise ValueError("Docker did not return the full container ID")
        obtained("container", name, oid)
        obj = docker._owned("container", oid, labels, timeout=docker._timeout(until))
        if not obj:
            raise ValueError("created probe container disappeared")
        controls = self._limits(obj, mounts, budget, host["image_id"])
        runtime = {
            "workload": "CPU infrastructure probe",
            "image_id": host["image_id"],
            "container_id": oid,
            "controls": controls,
            "raw_output_directory": str(mounts[1][0]),
        }
        _publish(evidence_dir / "probe-runtime.json", json.dumps(runtime).encode())
        phase("case:" + arm["id"] + ":" + case["id"])
        until = min(deadline, time.monotonic() + budget["case_s"])
        start = docker.utc()
        guard()
        start_intent("container", name)
        docker._docker("container", "start", oid, timeout=docker._timeout(until), guard=guard)
        started("container", name)
        sampled = False
        while True:
            guard()
            obj = docker._owned("container", oid, labels, timeout=docker._timeout(until))
            if not obj:
                raise ValueError("running probe container disappeared")
            state = obj["State"]
            if not sampled:
                pid = state.get("Pid") if state["Running"] else 0
                sample = telemetry.sample({"probe": (pid, oid)}, request, "infrastructure-probe")
                sample["container_id"] = oid
                _publish(evidence_dir / "resources.jsonl", (json.dumps(sample) + "\n").encode())
                # Only a verified, owned scratch directory is mounted here.
                with (scratch / "observed").open("xb") as ack:
                    ack.write(b"sampled\n")
                sampled = True
            if not state["Running"]:
                break
            time.sleep(min(0.1, max(0, until - time.monotonic())))
        if state.get("Status") != "exited" or state["ExitCode"] != 0 or state.get("OOMKilled"):
            raise ValueError(
                f"probe failed: container status {state.get('Status')}, exit {state.get('ExitCode')}"
            )
        if _regular(scratch / "probe.marker", 16) != b"fresh\n":
            raise ValueError("probe scratch freshness marker missing or invalid")
        stats = json.loads(_regular(scratch / "usage.json", 1024))
        if (
            type(stats.get("peak_rss_bytes")) is not int
            or stats["peak_rss_bytes"] <= 0
            or type(stats.get("cpu_s")) not in (int, float)
            or not 0 <= stats["cpu_s"] < float("inf")
        ):
            raise ValueError("missing probe process resource observation")
        runtime.update(
            process_usage={**stats, "source": "getrusage in inspected probe container"},
            fresh_scratch=True,
            output_sha256=self._capture_output(request, generation, evidence_dir),
        )
        _publish(evidence_dir / "probe-runtime.json", json.dumps(runtime).encode())
        observations, checks = contract.score_probe(request, case, evidence_dir, start, docker.utc())
        if observation:
            for row in observations + checks:
                observation(row)
        return {
            "execution_outcome": "completed",
            "runtime": runtime,
            "observations": observations,
            "checks": checks,
        }

    def cleanup(self, request, resource_rows, evidence_dir, *, obtained=None):
        until = time.monotonic() + request["budgets"]["cleanup_s"]
        evidence_dir = _private_dir(Path(evidence_dir))
        details = []
        for row in resource_rows:
            if row["kind"] != "container":
                raise ValueError("unrecognized probe resource; inspect journal before reuse")
            name, oid = row["name"], row["object_id"]
            if oid is not None and not docker.IDENTITY.fullmatch(oid):
                raise ValueError("invalid journaled container ID")
            labels = self._labels(request, row["generation"], name)
            obj = docker._owned("container", oid or name, labels, timeout=docker._timeout(until))
            record = evidence_dir / "container-exit.json"
            if obj is None:
                if not oid:
                    raise ValueError("unresolved probe create intent; ownership uncertain")
                # A crash after removal may replay this step. A disappearance without a
                # durable exit/log snapshot is not a successful custody or cleanup result.
                saved = json.loads(_regular(record, FILE_CAP))
                if saved["id"] != oid or saved["labels"] != labels or saved.get("logs_preserved") is not True:
                    raise ValueError("missing matching preserved exit record for removed probe")
            else:
                if oid is None:
                    if obtained is None or row["state"] != "create_intent":
                        raise ValueError("cannot adopt a probe container without its journaled create intent")
                    # The create RPC can complete before its ID is committed. Persist the
                    # inspected, fully owned identity before any destructive action.
                    obtained("container", name, obj["Id"])
                oid = obj["Id"]
                if obj["State"]["Running"]:
                    # Docker stop asks the daemon to send TERM and then KILL after the grace.
                    # If its response fails, recheck identity and state before direct escalation.
                    grace = min(self.conf["stop_grace_s"], max(1, int((until - time.monotonic()) / 3)))
                    try:
                        docker._docker(
                            "container",
                            "stop",
                            "--time",
                            str(grace),
                            oid,
                            timeout=min(grace + 2, until - time.monotonic()),
                        )
                    except (docker.CommandError, TimeoutError):
                        stopped = docker._owned("container", oid, labels, timeout=docker._timeout(until))
                        if not stopped:
                            raise ValueError("owned probe disappeared during stop")
                        if stopped["State"]["Running"]:
                            docker._docker("container", "kill", oid, timeout=docker._timeout(until))
                obj = docker._owned("container", oid, labels, timeout=docker._timeout(until))
                if not obj or obj["State"]["Running"]:
                    raise ValueError("cannot verify owned probe stopped")
                state = obj["State"]
                saved = {
                    "id": oid,
                    "name": name,
                    "labels": labels,
                    "exit_code": state.get("ExitCode"),
                    "oom_killed": state.get("OOMKilled"),
                    "status": state.get("Status"),
                    "started_at": state.get("StartedAt"),
                    "finished_at": state.get("FinishedAt"),
                    "removed": False,
                    "logs_preserved": False,
                }
                _publish(record, json.dumps(saved).encode())
                stdout, stderr = io.BytesIO(), io.BytesIO()
                try:
                    docker._docker(
                        "container",
                        "logs",
                        oid,
                        out=stdout,
                        err_out=stderr,
                        limit=min(self.conf["log_bytes"], request["budgets"]["evidence_bytes"] // 8),
                        timeout=docker._timeout(until),
                    )
                    saved["logs_preserved"] = True
                finally:
                    for filename, stream in (("stdout.log", stdout), ("stderr.log", stderr)):
                        _publish(evidence_dir / filename, stream.getvalue())
                try:
                    saved["output_sha256"] = self._capture_output(request, row["generation"], evidence_dir)
                except FileNotFoundError:
                    saved["output_sha256"] = None  # Missing output remains explicit on failed runs.
                except ValueError as exc:
                    # Preserve the raw directory. Invalid workload data cannot enter the sealed copy.
                    saved.update(output_sha256=None, output_error=str(exc)[:512])
                _publish(record, json.dumps(saved).encode())
                docker._docker("container", "rm", oid, timeout=docker._timeout(until))
                if docker._inspect("container", oid, timeout=docker._timeout(until)) is not None:
                    raise ValueError("owned probe still exists after removal")
            saved["removed"] = True
            _publish(record, json.dumps(saved).encode())
            details.append(saved)
        if self.ownership_inventory(deadline=until):
            raise ValueError("worker-owned Docker resources remain; readiness unknown")
        docker._mem_floor(request)
        return {
            "cleanup_status": "clean",
            "machine_readiness": "ready",
            "containers": details,
            "published_ports": [],
        }

"""Digest-pinned, local-only Docker execution. All destructive operations use inspected IDs."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import selectors
import signal
import subprocess
import tempfile
import time

from . import adapters, telemetry
from .evidence import model_report_reserve

MIB = 1024**2
IMAGE = re.compile(r"[a-z0-9][a-z0-9.:/_-]*@sha256:[0-9a-f]{64}")
IDENTITY = re.compile(r"[0-9a-f]{64}")
LABEL = "org.jiuwenswarm.lab"
DOCKER = ["docker", "--host", "unix:///var/run/docker.sock"]
SCRATCH = ContextVar("spark_docker_scratch", default=None)


def utc():
    return datetime.now(timezone.utc).isoformat()


def engine_command(model_file):
    """Exact inference server command for the standard Spark engine role."""
    return [
        "llama-server",
        "--host",
        "0.0.0.0",
        "--port",
        "8080",
        "-m",
        "/model/" + model_file,
        "--alias",
        "lab-engine",
        "--chat-template-file",
        "/template.jinja",
        "-c",
        "8192",
        "-np",
        "1",
    ]


# Executed by the pinned diagnostic image. /proc/self is read by the shell builtins,
# so the start time and PID belong to the process that exec replaces with llama-server.
_PROFILE_TARGET = """\
read -r stat < /proc/self/stat
stat=${stat##*) }
start=$(printf '%s\\n' "$stat" | cut -d' ' -f20)
printf '%s %s\\n' "$$" "$start" > "$1"
shift
exec "$@"
"""

_READ_PROFILE_TARGET = """\
import hashlib, json, os, sys
from pathlib import Path
pid_text, start_text = Path(sys.argv[1]).read_text().split()
pid = int(pid_text)
if pid <= 1 or not start_text.isdecimal():
    raise SystemExit("invalid profiled target PID")
proc = Path("/proc", str(pid))
expected = [os.fsencode(arg) for arg in sys.argv[2:]]
def check_target():
    start = (proc / "stat").read_text().rsplit(") ", 1)[1].split()[19]
    args = (proc / "cmdline").read_bytes().rstrip(b"\\0").split(b"\\0")
    if start != start_text or args != expected:
        raise SystemExit("profile target no longer matches the launched engine")
check_target()
with (proc / "exe").open("rb") as stream:
    digest = hashlib.sha256()
    for block in iter(lambda: stream.read(1 << 20), b""):
        digest.update(block)
    check_target()
    if not os.path.samestat(os.fstat(stream.fileno()), (proc / "exe").stat()):
        raise SystemExit("profiled process changed its executable")
print(json.dumps(dict(profiled_engine_pid=pid, engine_executable_sha256=digest.hexdigest())))
"""


class CommandError(RuntimeError):
    def __init__(self, message, *, returncode=None):
        super().__init__(message)
        self.returncode = returncode


# Execute the pinned client in its existing image. Only explicit bad request/data
# errors return this reserved code. Network, disk, dependency and daemon failures
# retain their ordinary status and must end the attempt.
_CLIENT_ENTRY = """\
import json, runpy, sys
from urllib.error import HTTPError
sys.argv = sys.argv[1:]
try:
    runpy.run_path(sys.argv[0], run_name='__main__')
except (json.JSONDecodeError, UnicodeDecodeError):
    print('lab-case: invalid JSON', file=sys.stderr)
    sys.exit(65)
except HTTPError as exc:
    if exc.code not in (400, 413, 422):
        raise
    print(f'lab-case: HTTP {exc.code}', file=sys.stderr)
    sys.exit(65)
"""


_EXPORT_CLIENT_FILE = """\
import shutil, sys
try:
    stream = open(sys.argv[1], 'rb')
except FileNotFoundError:
    print('lab-case: missing file', file=sys.stderr)
    sys.exit(66)
with stream:
    shutil.copyfileobj(stream, sys.stdout.buffer)
"""


class CaseClientError(ValueError):
    """The pinned client or exporter positively identified an unusable case input/output."""


def _command(args, *, timeout=8, data=b"", out=None, err_out=None, limit=MIB, guard=None):
    """Limit combined stdout/stderr. A callable limit tracks other evidence written during capture."""
    if timeout <= 0:
        raise TimeoutError("phase deadline elapsed")
    deadline = time.monotonic() + timeout
    stdout, stderr = bytearray(), bytearray()
    total = 0
    with tempfile.TemporaryFile(dir=SCRATCH.get()) as inp:
        inp.write(data)
        inp.seek(0)
        with (
            subprocess.Popen(
                args,
                stdin=inp,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
                env={"PATH": os.defpath + ":/usr/local/bin", "LC_ALL": "C"},
            ) as proc,
            selectors.DefaultSelector() as sel,
        ):
            try:
                for stream in (proc.stdout, proc.stderr):
                    sel.register(stream, selectors.EVENT_READ)
                while sel.get_map() or proc.poll() is None:
                    if guard:
                        guard()
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("control/workload deadline exceeded")
                    if not sel.get_map():
                        # A command can close its pipes before it exits. Keep checking cancellation.
                        try:
                            proc.wait(timeout=min(0.25, remaining) if guard else remaining)
                        except subprocess.TimeoutExpired:
                            pass
                        continue
                    for key, _ in sel.select(min(0.25, remaining)):
                        chunk = os.read(key.fd, 65536)
                        if not chunk:
                            sel.unregister(key.fileobj)
                        else:
                            ceiling = limit() if callable(limit) else limit
                            kept = chunk[:max(0, ceiling - total)]
                            if key.fileobj is proc.stderr:
                                stderr.extend(kept[:max(0, 8192 - len(stderr))])
                                if err_out is not None:
                                    err_out.write(kept)
                            elif out is None:
                                stdout.extend(kept)
                            else:
                                out.write(kept)
                            total += len(chunk)
                            if total > ceiling:
                                raise ValueError("command output exceeds byte budget")
                if proc.returncode:
                    raise CommandError(
                        stderr.decode(errors="replace")[:2048] or "command exited nonzero",
                        returncode=proc.returncode,
                    )
            finally:
                if proc.poll() is None:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()
                proc.stdout.close()
                proc.stderr.close()
    return bytes(stdout)


def _docker(*args, **kwargs):
    return _command(DOCKER + list(args), **kwargs)


def _timeout(deadline):
    return 8 if deadline is None else min(8, deadline - time.monotonic())


def _inspect(kind, ref, *, timeout=8, platform=None):
    try:
        options = ["--platform", platform] if platform else []
        return json.loads(_docker(kind, "inspect", *options, ref, timeout=timeout))[0]
    except CommandError as exc:
        if re.search(r"(No such (container|network|object|image)|network \S+ not found)", str(exc), re.I):
            return None
        raise


def _labels(owner, attempt, generation, name):
    return {
        f"{LABEL}.owner": owner,
        f"{LABEL}.attempt": attempt,
        f"{LABEL}.generation": str(generation),
        f"{LABEL}.name": name,
    }


def _owned(kind, ref, labels, *, timeout=8):
    obj = _inspect(kind, ref, timeout=timeout)
    if obj is None:
        return None
    metadata = obj["Config"] if kind == "container" else obj
    actual = metadata.get("Labels") or {}
    if (
        not IDENTITY.fullmatch(obj.get("Id", ""))
        or (IDENTITY.fullmatch(ref) and obj["Id"] != ref)
        or obj.get("Name", "").lstrip("/") != labels[f"{LABEL}.name"]
        or any(actual.get(k) != v for k, v in labels.items())
    ):
        raise ValueError("resource identity/ownership mismatch")
    return obj


def _mem_floor(request):
    if telemetry.available_memory() < request["budgets"]["mem_available_floor_bytes"]:
        raise ValueError("host MemAvailable guard tripped")


def _remaining(path, cap):
    # This directory is host-only and contains a bounded number of files per admitted case.
    used = sum(p.stat().st_size for p in path.rglob("*") if p.is_file())
    return max(0, cap - used)


@contextmanager
def _capture(path):
    """Keep interrupted output, but publish the promised artifact only after success."""
    if path.exists():
        raise FileExistsError(path)
    partial = path.with_name(path.name + ".partial")
    with partial.open("xb", buffering=0) as stream:
        yield stream
    partial.rename(path)


class DockerBackend:
    def __init__(self, profile):
        self.conf = dict(profile.get("docker", {}))
        self._probe_attempt = None

    def _configured(self):
        c = self.conf
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,39}", c.get("owner", "")):
            raise ValueError("missing stable operator Docker owner ID")
        for key in ["engine_image", "client_image"] + (["profile_image"] if c.get("profile_image") else []):
            if not IMAGE.fullmatch(c.get(key, "")):
                raise ValueError(f"missing approved digest-pinned {key}")
        if not re.fullmatch(r"[0-9a-f]{40}", c.get("engine_commit", "")):
            raise ValueError("full llama.cpp build revision required")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+\.gguf", c.get("model_file", "")):
            raise ValueError("require operator-pinned GGUF entry filename")
        for k in ("cpus", "memory_bytes", "pids", "log_bytes", "stop_grace_s"):
            if type(c.get(k)) is not int or c[k] < 1:
                raise ValueError(f"positive operator {k} required")
        if type(c.get("device")) is not int or c["device"] < 0:
            raise ValueError("one explicit GPU index required")
        if (
            not re.fullmatch(r"\d+(?:\.\d+){1,4}", c.get("driver_version", ""))
            or c.get("gpu_name") != "NVIDIA GB10"
        ):
            raise ValueError("require GB10 and exact operator driver version")

    def _image(self, image, profile=False, engine=False, deadline=None):
        doc = json.loads(_docker("image", "inspect", image, timeout=_timeout(deadline)))[0]
        if (
            image not in (doc.get("RepoDigests") or [])
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", doc.get("Id") or "")
            or doc["Architecture"] != "arm64"
            or doc["Os"] != "linux"
            or doc["Config"].get("Volumes")
        ):
            raise ValueError("image architecture, digest or implicit volume restriction failed")
        labels = doc["Config"].get("Labels") or {}
        if engine and labels.get(f"{LABEL}.engine-revision") != self.conf["engine_commit"]:
            raise ValueError("unverified llama.cpp build revision")
        if not engine and labels.get(f"{LABEL}.client-version") != "1":
            raise ValueError("unverified client helper version")
        if profile and (
            not self.conf.get("nsight_version")
            or labels.get(f"{LABEL}.nsys-version") != self.conf["nsight_version"]
        ):
            raise ValueError("unverified profiler version")
        return doc["Id"], labels

    def doctor(self, *, deadline=None):
        info = {
            "schema": "spark-agent.docker-doctor/1",
            "ready": False,
            "reasons": [],
            "actual_arch": platform.machine(),
            "gpu_probed": False,
            "adapter_versions": {},
        }
        try:
            self._configured()
            if info["actual_arch"] != "aarch64" or platform.system() != "Linux":
                raise ValueError("requires Linux ARM64")
            driver = Path("/proc/driver/nvidia/version").read_text().splitlines()[0]
            if self.conf["driver_version"] not in driver.split():
                raise ValueError("installed driver differs from operator pin")
            runtime = json.loads(
                _docker("info", "--format", "{{json .Runtimes}}", timeout=_timeout(deadline))
            )
            if "nvidia" not in runtime:
                raise ValueError("NVIDIA Docker runtime unavailable")
            engine_id, _ = self._image(self.conf["engine_image"], engine=True, deadline=deadline)
            client_id, client_labels = self._image(self.conf["client_image"], deadline=deadline)
            image_ids = {"client": client_id, "engine": engine_id}
            if client_labels.get(f"{LABEL}.infer-check-version") == adapters.VERSIONS["infer-check"]:
                info["adapter_versions"]["infer-check"] = adapters.VERSIONS["infer-check"]
            if client_labels.get(f"{LABEL}.gsm8k-version") == "openai-exact-0shot-1":
                info["adapter_versions"]["gsm8k"] = "openai-exact-0shot-1"
            info["adapter_versions"].update({k: adapters.VERSIONS[k] for k in ("smoke", "llama-benchy")})
            if self.conf.get("profile_image"):
                image_ids["profile"], _ = self._image(
                    self.conf["profile_image"], profile=True, engine=True, deadline=deadline
                )
                info["adapter_versions"]["nsys"] = adapters.VERSIONS["nsys"]
            info["image_ids"] = image_ids
            info["ready"] = True
        except (OSError, RuntimeError, ValueError, IndexError, KeyError, TimeoutError) as exc:
            info["reasons"].append(str(exc)[:512])
        return info

    def catalog(self, *, deadline=None):
        result = adapters.catalog()
        host = self.doctor(deadline=deadline)
        for key, spec in result.items():
            spec["available"] = host["ready"] and key in host["adapter_versions"]
            if spec["available"]:
                spec["reason"] = None
            else:
                spec["reason"] = "; ".join(host["reasons"]) or (
                    "no pinned profiler image" if key == "nsys" else f"no verified client image for {key}"
                )
        return result

    def ownership_inventory(self, *, deadline=None):
        # An unconfigured fixture can expose its doctor; it is never execution-ready.
        if not self.conf.get("owner"):
            return []
        result = []
        for kind in ("network", "container"):
            args = ["--all"] if kind == "container" else []
            result.extend(
                _docker(
                    kind,
                    "ls",
                    *args,
                    "--no-trunc",
                    "--quiet",
                    "--filter",
                    f"label={LABEL}.owner={self.conf['owner']}",
                    timeout=_timeout(deadline),
                )
                .decode()
                .splitlines()
            )
        return result

    def verify_resources_absent(self, rows):
        """Verify the journal's Docker IDs and names even if the owner label has changed."""
        for row in rows:
            kind = row["kind"]
            if kind not in {"container", "network"}:
                raise ValueError("Unrecognized Docker resource in recovery journal")
            for ref in (row["object_id"], row["name"]):
                if ref is not None and _inspect(kind, ref) is not None:
                    raise ValueError(f"Recorded {kind} {ref} still exists")

    def _gpu(self, require_idle, *, deadline=None):
        idx = str(self.conf["device"])
        args = ["nvidia-smi", "-i", idx, "--format=csv,noheader,nounits"]

        def call(argv):
            return _command(args + argv, timeout=_timeout(deadline))

        name = call(["--query-gpu=name,driver_version"]).decode().strip().split(", ")
        if name != [self.conf["gpu_name"], self.conf["driver_version"]]:
            raise ValueError("GPU/driver identity mismatch")
        if require_idle:
            current = call(["--query-compute-apps=pid"]).decode().strip()
            busy = call(["--query-gpu=utilization.gpu"]).decode().strip()
            if current or busy != "0":
                raise ValueError("GPU occupancy is non-idle or unavailable")

    def _container_args(self, budget, network, image, mounts, gpu=False):
        c = self.conf
        part = budget["scratch_bytes"] // 6
        if part < MIB:
            raise ValueError("scratch limit cannot cover two sets of three tmpfs mounts")
        args = [
            "--pull=never",
            "--network",
            network,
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
            "--log-driver",
            "local",
            "--log-opt",
            f"max-size={c['log_bytes']}",
            "--log-opt",
            "max-file=1",
            "--shm-size",
            str(part),
            "--tmpfs",
            f"/tmp:rw,nosuid,nodev,size={part},mode=1777",
            "--tmpfs",
            f"/work:rw,nosuid,nodev,size={part},mode=1777",
            "--env",
            "HOME=/work",
            "--env",
            "HF_HUB_OFFLINE=1",
            "--env",
            "HF_DATASETS_OFFLINE=1",
            "--env",
            "TRANSFORMERS_OFFLINE=1",
        ]
        if gpu:
            args += ["--runtime", "nvidia", "--gpus", f"device={c['device']}"]
        else:
            args += ["--runtime", "runc", "--env", "NVIDIA_VISIBLE_DEVICES=void"]
        for source, target in mounts:
            if (
                "," in str(source)
                or not source.is_absolute()
                or source.resolve() != source
                or not source.exists()
            ):
                raise ValueError("unsafe or missing cache bind")
            args.extend(["--mount", f"type=bind,src={source},dst={target},readonly,bind-recursive=readonly"])
        return args + ["--entrypoint", "/bin/sleep", image, "infinity"]

    def _effective_limits(self, obj, role, network, budget, expected_mounts, image_id):
        c = self.conf
        h = obj["HostConfig"]
        part = budget["scratch_bytes"] // 6
        expected = {
            "Memory": c["memory_bytes"],
            "MemorySwap": c["memory_bytes"],
            "NanoCpus": c["cpus"] * 10**9,
            "PidsLimit": c["pids"],
            "ShmSize": part,
            "ReadonlyRootfs": True,
            "Privileged": False,
            "NetworkMode": network,
            "Runtime": "runc" if role == "client" else "nvidia",
        }
        actual = {key: h.get(key) for key in expected}
        if (
            actual != expected
            or h.get("PortBindings")
            or h.get("Devices")
            or h.get("CapAdd")
            or set(h.get("CapDrop") or []) != {"ALL"}
            or not any(
                s in ("no-new-privileges", "no-new-privileges:true") for s in (h.get("SecurityOpt") or [])
            )
        ):
            raise ValueError("effective Docker limits or privileges differ from approved setup")
        config = obj["Config"]
        if (
            obj.get("Image") != image_id
            or config.get("Image") != c[role + "_image"]
            or config.get("Entrypoint") != ["/bin/sleep"]
            or config.get("Cmd") != ["infinity"]
        ):
            raise ValueError("effective workload image or startup command differs from approved setup")
        if config["User"] != f"{os.getuid()}:{os.getgid()}":
            raise ValueError("unexpected workload user")
        healthcheck = obj["Config"].get("Healthcheck")
        if healthcheck and healthcheck.get("Test") != ["NONE"]:
            raise ValueError("unexpected image healthcheck workload")
        observed = []
        for mount in obj.get("Mounts") or []:
            if mount.get("Type") == "tmpfs" and mount.get("Destination") in ("/work", "/tmp"):
                continue  # Their exact limits are checked in HostConfig below.
            if mount.get("Type") != "bind" or mount.get("RW") is not False:
                raise ValueError("unexpected writable or unmanaged mount")
            observed.append((mount.get("Source"), mount.get("Destination")))
        if sorted(observed) != sorted((str(src), dest) for src, dest in expected_mounts):
            raise ValueError("effective bind mounts differ from the exact admitted assets")
        devices = h.get("DeviceRequests") or []
        if role == "client":
            if devices:
                raise ValueError("client must be CPU only")
        elif (
            len(devices) != 1
            or devices[0].get("DeviceIDs") != [str(c["device"])]
            or devices[0].get("Capabilities") != [["gpu"]]
        ):
            raise ValueError("unexpected GPU device selection")
        logs = h.get("LogConfig", {})
        if (
            logs.get("Type") != "local"
            or logs.get("Config", {}).get("max-size") != str(c["log_bytes"])
            or logs.get("Config", {}).get("max-file") != "1"
        ):
            raise ValueError("unexpected Docker log driver or limits")
        tmpfs = h.get("Tmpfs") or {}
        if set(tmpfs) != {"/work", "/tmp"} or not all(
            {f"size={part}", "nosuid", "nodev"}.issubset(set(opts.split(","))) for opts in tmpfs.values()
        ):
            raise ValueError("unverified writable scratch limits")
        return {
            **actual,
            "image_id": image_id,
            "log": logs,
            "tmpfs": tmpfs,
            "device_requests": devices,
            "user": obj["Config"]["User"],
        }

    def cleanup(self, request, resource_rows, evidence_dir, *, obtained=None):
        until = time.monotonic() + request["budgets"]["cleanup_s"]
        details = []
        recovered = {}

        def timeout():
            return until - time.monotonic()

        def identity(row):
            return _labels(self.conf["owner"], request["attempt_id"], row["generation"], row["name"])

        def inspect_row(row, labels):
            kind, name = row["kind"], row["name"]
            oid = row["object_id"] or recovered.get((kind, name))
            obj = _owned(kind, oid or name, labels, timeout=timeout())
            if obj and not oid:
                if row["state"] != "create_intent" or obtained is None:
                    raise ValueError("cannot recover Docker object without a journaled create intent")
                oid = obj["Id"]
                # Persist the identity before stopping or removing the recovered object.
                obtained(kind, name, oid)
                recovered[kind, name] = oid
            return obj["Id"] if obj else oid, obj

        # Killing a docker exec CLI does not kill the process inside the container.
        # Quiesce clients before reading any evidence. They can resume for export
        # only after every known engine has been stopped and removed.
        for row in resource_rows:
            if row["kind"] != "container" or not row["name"].endswith("-client"):
                continue
            labels = identity(row)
            oid, obj = inspect_row(row, labels)
            if obj and obj["State"]["Running"] and not obj["State"].get("Paused"):
                try:
                    _docker("pause", oid, timeout=min(2, timeout()))
                except (CommandError, TimeoutError):
                    _docker("container", "stop", "--time", "0", oid, timeout=timeout())
                state = _owned("container", oid, labels, timeout=timeout())
                if not state or (state["State"]["Running"] and not state["State"].get("Paused")):
                    raise ValueError("could not confirm client quiescence")

        def cleanup_order(row):
            if row["kind"] == "network":
                return 2
            return int(row["name"].endswith("-client"))

        for row in sorted(resource_rows, key=cleanup_order):
            kind, name = row["kind"], row["name"]
            if kind not in ("container", "network"):
                raise ValueError("unexpected owned resource kind")
            labels = identity(row)
            oid, obj = inspect_row(row, labels)
            if not obj:
                if not oid and row["state"] != "removed":
                    raise ValueError("unresolved create intent: quarantine required")
                continue
            if kind == "container":
                if obj["State"]["Running"]:
                    if name.endswith("-client") and obj["State"].get("Paused"):
                        _docker("unpause", oid, timeout=timeout())
                    # Finalize an interrupted diagnostic before stopping its engine.
                    if name.endswith("-profile"):
                        try:
                            _docker(
                                "exec",
                                oid,
                                "nsys",
                                "stop",
                                "--session=labcapture",
                                timeout=min(3, max(0.1, timeout() / 4)),
                            )
                        except (CommandError, TimeoutError):
                            pass  # Already stopped or interrupted. Keep available bytes below.
                    if name.endswith(("-engine", "-profile")):
                        self._shutdown_engine(oid, until)
                    self._salvage(oid, name, evidence_dir, request, until)
                if obj["State"]["Running"]:
                    _docker(
                        "container", "stop", "--time", str(self.conf["stop_grace_s"]), oid, timeout=timeout()
                    )
                obj = _owned(kind, oid, labels, timeout=timeout())
                if not obj or obj["State"]["Running"]:
                    raise ValueError("cannot confirm stopped state")
                details.append(
                    {
                        "name": name,
                        "id": oid,
                        "exit_code": obj["State"].get("ExitCode"),
                        "oom_killed": obj["State"].get("OOMKilled"),
                    }
                )
            _docker(kind, "rm", oid, timeout=timeout())
            if _inspect(kind, oid, timeout=timeout()) is not None:
                raise ValueError("owned object remains after removal")
        if self.ownership_inventory(deadline=until):
            raise ValueError("unexpected resources still owned by target")
        _mem_floor(request)
        if resource_rows or self._probe_attempt == request["attempt_id"]:
            self._gpu(True, deadline=until)
            self._probe_attempt = None
        return {
            "cleanup_status": "clean",
            "machine_readiness": "ready",
            "containers": details,
            "published_ports": [],
        }

    def _shutdown_engine(self, oid, deadline):
        # Signal only the native process within the inspected, dedicated container.
        # The sleep supervisor stays up while the workload log/exit status are copied.
        script = (
            "test -f /work/server.pid || exit 0; test ! -f /work/exited || exit 0; "
            'read -r pid < /work/server.pid; case "$pid" in ""|*[!0-9]*) exit 2;; esac; '
            'kill -TERM "$pid" 2>/dev/null || :; '
            "while test ! -f /work/exited; do sleep .1; done"
        )
        try:
            _docker(
                "exec",
                oid,
                "sh",
                "-c",
                script,
                timeout=min(self.conf["stop_grace_s"], max(0, (deadline - time.monotonic()) / 4)),
            )
        except (CommandError, TimeoutError):
            pass  # docker stop applies the final bounded grace and escalates if needed.

    def _salvage(self, oid, name, evidence_dir, request, deadline):
        # Sources are fixed by our adapter; never accept paths supplied by workload output.
        root = Path(evidence_dir)
        jobs = []
        if name.endswith("-client"):
            for case in request["cases"]:
                files = (
                    adapters.BENCHY_FILES
                    if case["adapter"] == "llama-benchy"
                    else ["determinism.json", "samples.jsonl"]
                    if case["adapter"] == "infer-check"
                    else []
                )
                for filename in files:
                    if (root / case["arm"] / case["id"] / filename).exists():
                        continue
                    dest = root / "recovered" / case["arm"] / case["id"] / (filename + ".partial")
                    jobs.append(
                        (
                            "head",
                            "/work/" + case["id"] + "/" + filename,
                            dest,
                            request["budgets"]["evidence_bytes"],
                        )
                    )
        else:
            jobs = [
                ("tail", "/work/engine.log", root / (name + ".log"), self.conf["log_bytes"]),
                ("head", "/work/exited", root / (name + ".native-exit"), 32),
            ]
            if name.endswith("-profile") and not any(root.glob("*/*/trace.nsys-rep")):
                jobs.append(
                    (
                        "head",
                        "/work/trace.nsys-rep",
                        root / (name + ".partial.nsys-rep"),
                        request["budgets"]["evidence_bytes"],
                    )
                )
        reserve = model_report_reserve(request.get("cases", ()))
        for tool, source, dest, ceiling in jobs:
            remaining = _remaining(root, request["budgets"]["evidence_bytes"]) - reserve
            limit = min(ceiling, remaining)
            if limit <= 0 or deadline - time.monotonic() < 0.25:
                break
            if dest.exists():
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            try:
                with dest.open("xb") as stream:
                    _docker(
                        "exec",
                        oid,
                        tool,
                        "-c",
                        str(limit),
                        source,
                        out=stream,
                        limit=limit,
                        timeout=min(5, (deadline - time.monotonic()) / 4),
                    )
            except (CommandError, TimeoutError):
                if dest.exists() and dest.stat().st_size == 0:
                    dest.unlink()
                # A partial result remains evidence; it can never satisfy scored coverage.

    def execute(self, request, assets, evidence_dir, *, scratch_dir=None, **callbacks):
        token = SCRATCH.set(scratch_dir)
        try:
            return self._execute(request, assets, evidence_dir, **callbacks)
        finally:
            SCRATCH.reset(token)

    def _execute(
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
        deadline=None,
        observation=None,
    ):
        c, budget = self.conf, request["budgets"]
        deadline = min(
            deadline if deadline is not None else float("inf"), time.monotonic() + budget["total_s"]
        )
        current_end = min(deadline, time.monotonic() + budget["startup_s"])
        phase("startup")
        evidence_dir = Path(evidence_dir)
        self._configured()
        host = self.doctor(deadline=current_end)
        if time.monotonic() >= current_end:
            raise TimeoutError("startup deadline expired during preflight")
        if not host["ready"] or self.ownership_inventory(deadline=current_end):
            raise ValueError("target unavailable or ownership unreconciled")
        self._probe_attempt = request["attempt_id"]
        self._gpu(True, deadline=current_end)
        last_gpu_sample = 0.0
        pids, inspected_limits = {}, {}
        last_sample = 0.0
        arm = request["arms"][0]
        if (
            len(request["arms"]) != 1
            or arm["engine_image"] != c["engine_image"]
            or arm["engine_revision"] != c["engine_commit"]
        ):
            raise ValueError("engine identity differs from operator build")
        cfg_cases = request["cases"]
        report_reserve = model_report_reserve(cfg_cases)
        telemetry_bytes = 0
        for index, case in enumerate(cfg_cases):
            adapters.validate_case(case)
            if case["adapter"] == "nsys" and (not c.get("profile_image") or index != len(cfg_cases) - 1):
                raise ValueError("only one final separate Nsight engine pass supported")
        label_phase = "startup"

        def guard():
            nonlocal last_sample, last_gpu_sample, telemetry_bytes
            if cancelled():
                raise InterruptedError("attempt cancelled")
            if time.monotonic() >= current_end:
                raise TimeoutError(f"{label_phase} deadline exceeded")
            if time.monotonic() - last_sample >= 1:
                last_sample = time.monotonic()
                _mem_floor(request)
                # Leave enough headroom for reporting a failed or partial run.
                row = telemetry.sample(pids, request, label_phase)
                if last_sample - last_gpu_sample >= 5 and current_end - time.monotonic() > 1:
                    last_gpu_sample = last_sample
                    try:
                        value = _command(
                            [
                                "nvidia-smi",
                                "-i",
                                str(c["device"]),
                                "--query-gpu=utilization.gpu",
                                "--format=csv,noheader,nounits",
                            ],
                            timeout=1,
                        )
                        pct = int(value)
                        if not 0 <= pct <= 100:
                            raise ValueError("invalid utilization")
                        row.update(
                            gpu_utilization_pct=pct,
                            gpu_utilization_reason=None,
                            gpu_utilization_scope="selected device, all processes",
                        )
                    except (OSError, RuntimeError, ValueError):
                        row["gpu_utilization_reason"] = (
                            "device utilization unavailable within sampling deadline"
                        )
                sample = (json.dumps(row, separators=(",", ":")) + "\n").encode()
                if _remaining(evidence_dir, budget["evidence_bytes"]) - report_reserve < len(sample):
                    raise ValueError("evidence budget exhausted")
                with (evidence_dir / "resources.jsonl").open("ab") as f:
                    f.write(sample)
                telemetry_bytes += len(sample)

        def ctl(*args, **kwargs):
            guard()
            return _docker(*args, timeout=current_end - time.monotonic(), guard=guard, **kwargs)

        def create(kind, suffix, options, expected_mounts=()):
            name = prefix + "-" + suffix
            labels = _labels(c["owner"], request["attempt_id"], generation, name)
            flags = [value for k, v in labels.items() for value in ("--label", f"{k}={v}")]
            intent(kind, name)
            if kind == "network":
                oid = ctl("network", "create", "--internal", *flags, name).decode().strip()
            else:
                oid = ctl("container", "create", "--name", name, *flags, *options).decode().strip()
            obj = (
                _owned(kind, oid, labels, timeout=_timeout(current_end)) if IDENTITY.fullmatch(oid) else None
            )
            if obj is None:
                raise ValueError("created object identity unavailable")
            obtained(kind, name, oid)
            if kind == "network" and not obj.get("Internal"):
                raise ValueError("workload network must be internal")
            if kind == "container":
                inspected_limits[suffix] = self._effective_limits(
                    obj, suffix, network, budget, expected_mounts, host["image_ids"][suffix]
                )
                start_intent(kind, name)
                ctl("container", "start", oid)
                started(kind, name)
                obj = _owned(kind, oid, labels, timeout=_timeout(current_end))
                if not obj["State"]["Running"]:
                    raise ValueError("container failed to start")
                pids[suffix] = (obj["State"]["Pid"], oid)
            return oid

        def capture_limit(cap):
            room = _remaining(evidence_dir, budget["evidence_bytes"]) - report_reserve
            before = telemetry_bytes
            # A long-running command shares the evidence budget with the sampler.
            # Debit new samples without rescanning the spool on each output chunk.
            return lambda: min(cap, room - (telemetry_bytes - before))

        def sink(path, *args):
            with _capture(path) as f:
                ctl(*args, out=f, limit=capture_limit(budget["evidence_bytes"]))

        def invoke_client(program, argv, config, output, cap):
            try:
                with _capture(output) as stream:
                    ctl(
                        "exec",
                        "-i",
                        client,
                        "python3",
                        "-c",
                        _CLIENT_ENTRY,
                        "/opt/lab/" + program,
                        *argv,
                        data=json.dumps(config).encode(),
                        out=stream,
                        limit=capture_limit(cap),
                    )
            except CommandError as exc:
                messages = {
                    "lab-case: invalid JSON": "Client received invalid JSON",
                    **{
                        f"lab-case: HTTP {code}": f"Engine rejected case input (HTTP {code})"
                        for code in (400, 413, 422)
                    },
                }
                last = str(exc).strip().splitlines()[-1:]  # Other stderr may contain raw inputs.
                if exc.returncode == 65 and last and last[0] in messages:
                    raise CaseClientError(messages[last[0]]) from exc
                raise

        def run_client_case(case, config, output):
            if case["adapter"] == "gsm8k":
                invoke_client(
                    "gsm8k.py",
                    [hostname + ":8080", corpus_paths[case["dataset"]]],
                    case["config"],
                    output / "gsm8k.jsonl",
                    budget["evidence_bytes"],
                )
            elif case["adapter"] in ("llama-benchy", "infer-check"):
                config["case"] = case["id"]
                files = ["determinism.json"]
                if case["adapter"] == "llama-benchy":
                    config.update(corpus_path=corpus_paths[config["corpus"]], tokenizer_path="/tokenizer")
                    files = adapters.BENCHY_FILES
                invoke_client(
                    "client.py",
                    [case["adapter"], hostname],
                    config,
                    output / "client.log",
                    c["log_bytes"],
                )
                for filename in files:
                    try:
                        sink(
                            output / filename,
                            "exec",
                            client,
                            "python3",
                            "-c",
                            _EXPORT_CLIENT_FILE,
                            "/work/" + case["id"] + "/" + filename,
                        )
                    except CommandError as exc:
                        if exc.returncode == 66 and str(exc).strip() == "lab-case: missing file":
                            raise CaseClientError(f"Missing client evidence: {filename}") from exc
                        raise
            else:
                if "tokens_present" in case["checks"]:
                    config = {**config, "native_tokens": True}
                invoke_client("client.py", ["smoke", hostname], config, output / "response.json", MIB)

        prefix = (
            "lab-"
            + hashlib.sha256(f"{c['owner']}/{request['attempt_id']}/{generation}".encode()).hexdigest()[:24]
        )
        network = create("network", "net", [])
        model_dir = Path(assets[arm["model"]])
        if not (model_dir / c["model_file"]).is_file():
            raise ValueError("pinned model entry absent")
        token_dir = Path(assets[arm["tokenizer"]])
        template = single_asset(assets[arm["chat_template"]])
        engine_mounts = [(model_dir, "/model"), (template, "/template.jinja")]
        client_mounts = [(token_dir, "/tokenizer")]
        corpus_paths = {}
        for case in cfg_cases:
            if case["adapter"] not in ("llama-benchy", "gsm8k"):
                continue
            if case["adapter"] == "llama-benchy" and not (token_dir / "tokenizer.json").is_file():
                raise ValueError("pinned tokenizer.json required")
            key = case["dataset"] if case["adapter"] == "gsm8k" else case["config"]["corpus"]
            if key not in corpus_paths:
                corpus_paths[key] = f"/datasets/{key}"
                client_mounts.append((single_asset(assets[key]), corpus_paths[key]))
        client = create(
            "container",
            "client",
            self._container_args(budget, network, c["client_image"], client_mounts),
            client_mounts,
        )
        engine = None
        hostname = None
        obs, checks = [], []
        provenance = {
            "engine_image": c["engine_image"],
            "client_image": c["client_image"],
            "profile_image": c.get("profile_image"),
            "engine_commit": c["engine_commit"],
            "driver_version": c["driver_version"],
            "device": c["device"],
            "gpu_name": c["gpu_name"],
            "controls": {
                "cpu_limit_per_container": c["cpus"],
                "memory_limit_per_container_bytes": c["memory_bytes"],
                "pids_limit_per_container": c["pids"],
                "scratch_bytes_per_tmpfs": budget["scratch_bytes"] // 6,
                "gpu_memory_limit": None,
                "inspected_limits": inspected_limits,
                "live_control_qualification": "not_measured",
            },
        }
        result = {
            "execution_outcome": "completed",
            "observations": obs,
            "checks": checks,
            "runtime": provenance,
        }

        case_errors = {}

        def record_case_error(case, reason):
            # Preserve the original failure if a rejected diagnostic also captured no kernels.
            case_errors.setdefault(case["id"], reason[:1024])
            result["case_errors"] = {arm["id"]: case_errors}
            if case["required"]:
                result["execution_outcome"] = "partial"

        try:
            for case in cfg_cases:
                diag = case["adapter"] == "nsys"
                output = evidence_dir / arm["id"] / case["id"]
                output.mkdir(parents=True, exist_ok=False)
                if not engine or diag:
                    label_phase = "startup"
                    if engine:
                        current_end = min(deadline, time.monotonic() + budget["startup_s"])
                        phase(label_phase)
                        self._shutdown_engine(engine, current_end)
                        self._salvage(engine, prefix + "-engine", evidence_dir, request, current_end)
                        ctl("stop", "--time", str(c["stop_grace_s"]), engine)
                        pids.pop("engine", None)
                    role = "profile" if diag else "engine"
                    image = c["profile_image"] if diag else c["engine_image"]
                    hostname = prefix + "-" + role
                    engine = create(
                        "container",
                        role,
                        self._container_args(budget, network, image, engine_mounts, gpu=True),
                        engine_mounts,
                    )
                    cmd = engine_command(c["model_file"])
                    if diag:
                        captured_identity = {}
                        if c.get("profile_engine_sha256"):
                            version = ctl("exec", engine, "nsys", "--version").decode().strip()
                            if not re.search(r"(?<![\w.])" + re.escape(c["nsight_version"]) + r"(?![\w.])", version):
                                raise ValueError("Installed profiler differs from its pin")
                            # The shell records its PID and replaces itself with the engine in
                            # the same traced process. The external nsys launcher has a different PID.
                            cmd = ["/bin/sh", "-ec", _PROFILE_TARGET, "lab-profile-target", "/work/profile-target.pid", *cmd]
                            captured_identity.update(engine_image=image, version_output=version)
                        cmd = [
                            "nsys",
                            "profile",
                            "--trace=cuda,nvtx",
                            "--sample=none",
                            "--cpuctxsw=none",
                            "--session-new=labcapture",
                            "--kill=sigterm",
                            "-o",
                            "/work/trace",
                            *cmd,
                        ]
                    # Fixed script; all operator paths and CLI options are positional arguments.
                    ctl(
                        "exec",
                        "-d",
                        engine,
                        "/bin/sh",
                        "-c",
                        '"$@" >/work/engine.log 2>&1 & pid=$!; echo "$pid" >/work/server.pid; '
                        'wait "$pid"; echo "$?" >/work/exited',
                        "start",
                        *cmd,
                    )
                    label_phase = "readiness"
                    phase(label_phase)
                    while True:
                        try:
                            ctl("exec", client, "python3", "/opt/lab/client.py", "health", hostname)
                            break
                        except CommandError:
                            if ctl(
                                "exec", engine, "sh", "-c", "test ! -e /work/exited || echo exited"
                            ).strip():
                                raise ValueError("engine exited before readiness")
                            guard()
                            time.sleep(0.25)
                    if diag and c.get("profile_engine_sha256"):
                        target = json.loads(ctl("exec", engine, "python3", "-c", _READ_PROFILE_TARGET,
                                                "/work/profile-target.pid", *engine_command(c["model_file"])))
                        if target["engine_executable_sha256"] != c["profile_engine_sha256"]:
                            raise ValueError("Running profiled engine executable differs from its pin")
                        captured_identity.update(target)
                    label_phase = "warmup"
                    phase("warmup")  # No injected warmup workload. llama-server uses its pinned defaults.
                label_phase = ("diagnostic" if diag else "case") + ":" + arm["id"] + ":" + case["id"]
                phase(label_phase)
                current_end = min(deadline, time.monotonic() + budget["diagnostic_s" if diag else "case_s"])
                start_utc = utc()
                config = {**case["config"], "timeout": budget["diagnostic_s" if diag else "case_s"]}
                try:
                    run_client_case(case, config, output)
                except CaseClientError as exc:
                    record_case_error(case, str(exc))
                    ctl("exec", client, "python3", "/opt/lab/client.py", "health", hostname)
                if diag:
                    ctl("exec", engine, "nsys", "stop", "--session=labcapture")
                    while not ctl(
                        "exec", engine, "sh", "-c", "test ! -f /work/exited || echo exited"
                    ).strip():
                        guard()
                        time.sleep(0.2)
                    sink(output / "trace.nsys-rep", "exec", engine, "cat", "/work/trace.nsys-rep")
                    # A nonempty file alone does not prove the engine produced a CUDA trace.
                    ctl(
                        "exec",
                        engine,
                        "nsys",
                        "export",
                        "--type",
                        "sqlite",
                        "-o",
                        "/work/trace.sqlite",
                        "/work/trace.nsys-rep",
                    )
                    count = ctl(
                        "exec",
                        engine,
                        "python3",
                        "-c",
                        "import sqlite3; print(sqlite3.connect('file:/work/trace.sqlite?mode=ro',uri=True)"
                        ".execute('select count(*) from CUPTI_ACTIVITY_KIND_KERNEL').fetchone()[0])",
                    )
                    kernels = int(count)
                    (output / "capture.json").write_text(
                        json.dumps(
                            {
                                **captured_identity,
                                "command": cmd,
                                "cuda_kernels": kernels,
                                "profiler_version": c["nsight_version"],
                                "profiled_object": engine,
                            }
                        )
                    )
                    if kernels <= 0:
                        record_case_error(case, "Capture contains no CUDA kernel activity")
                if case["id"] in case_errors:
                    guard()
                    continue
                try:
                    numbers, verdicts = adapters.score_case(request, case, evidence_dir, start_utc, utc())
                except (
                    ValueError,
                    LookupError,
                    TypeError,
                    AttributeError,
                    OverflowError,
                    RecursionError,
                    FileNotFoundError,
                ) as exc:
                    guard()
                    detail = str(exc) or type(exc).__name__
                    record_case_error(case, f"Unscorable {case['adapter']} evidence: {detail}")
                    continue
                guard()
                obs.extend(numbers)
                checks.extend(verdicts)
                if observation:
                    for row in numbers + verdicts:
                        observation(row)
        except (OSError, RuntimeError, ValueError, KeyError, IndexError, TypeError) as exc:
            outcome = (
                "cancelled" if cancelled() else ("timed_out" if isinstance(exc, TimeoutError) else "failed")
            )
            result.update(execution_outcome=outcome, reason=str(exc)[:1024])
        return result


def single_asset(directory):
    files = list(Path(directory).iterdir())
    if len(files) != 1 or files[0].is_symlink() or not files[0].is_file():
        raise ValueError("one regular asset file required")
    return files[0]

"""Stateful Docker CLI test double. Executes only the registered Python probe, with translated test mounts."""

from __future__ import annotations

from datetime import datetime, timezone
import fcntl
import hashlib
import json
import platform
import re
from pathlib import Path
import subprocess
import sys
import uuid

NATIVE_ARCH = {
    "aarch64": "arm64",
    "arm64": "arm64",
    "x86_64": "amd64",
    "amd64": "amd64",
}[platform.machine()]
IMAGE_ID = "sha256:" + hashlib.sha256(b"test-double image config").hexdigest()
REPO_PIN = (
    "test.invalid/python@sha256:" + hashlib.sha256(b"test-double manifest").hexdigest()
)


def initialize(directory):
    from jiuwenswarm.lab_agent.docker_probe import PROBE_ARGS

    directory.mkdir(mode=0o700, exist_ok=False)
    (directory / "containers").mkdir(mode=0o700)
    (directory / "registered.json").write_text(json.dumps(list(PROBE_ARGS)))
    return REPO_PIN


def command_prefix(directory):
    return [
        sys.executable,
        str(Path(__file__).resolve()),
        str(directory),
        "--host",
        "unix:///var/run/docker.sock",
    ]


def agent_command(directory):
    entry = (
        "import sys; from jiuwenswarm.lab_agent import docker_backend; "
        f"docker_backend.DOCKER[:] = {command_prefix(directory)!r}; "
        "from jiuwenswarm.lab_agent.__main__ import main; main()"
    )
    return [sys.executable, "-c", entry]


def die(message):
    print(message, file=sys.stderr)
    raise SystemExit(1)


def options(args, name):
    return [args[i + 1] for i, arg in enumerate(args) if arg == name]


def option(args, name, default=None):
    found = options(args, name)
    return found[-1] if found else default


def num_bytes(value):
    value = str(value).lower()
    for unit, multiplier in (("k", 1024), ("m", 1024**2), ("g", 1024**3)):
        if value.endswith(unit):
            return int(value[:-1]) * multiplier
    return int(value)


def record(args):
    labels = dict(s.split("=", 1) for s in options(args, "--label"))
    mounts = []
    for desc in options(args, "--mount"):
        spec = dict(p.split("=", 1) for p in desc.split(",") if "=" in p)
        dst = spec.get("dst", spec.get("target"))
        mounts.append(
            dict(
                Type=spec["type"],
                Source=spec.get("src", spec.get("source")),
                Destination=dst,
                RW="readonly" not in desc.split(","),
            )
        )
    pin = next(a for a in args if a in (IMAGE_ID, REPO_PIN))
    ulimits = []
    for limit in options(args, "--ulimit"):
        name, pair = limit.split("=")
        soft, hard = map(int, pair.split(":"))
        ulimits.append(dict(Name=name, Soft=soft, Hard=hard))
    host = dict(
        NetworkMode=option(args, "--network"),
        Runtime=option(args, "--runtime"),
        Memory=num_bytes(option(args, "--memory")),
        MemorySwap=num_bytes(option(args, "--memory-swap")),
        NanoCpus=int(float(option(args, "--cpus")) * 1e9),
        PidsLimit=int(option(args, "--pids-limit")),
        ShmSize=num_bytes(option(args, "--shm-size", 64 << 20)),
        ReadonlyRootfs="--read-only" in args,
        Privileged="--privileged" in args,
        CapDrop=options(args, "--cap-drop"),
        SecurityOpt=options(args, "--security-opt"),
        LogConfig={
            "Type": option(args, "--log-driver"),
            "Config": dict(s.split("=", 1) for s in options(args, "--log-opt")),
        },
        Ulimits=ulimits,
        DeviceRequests=[],
        Devices=[],
        PortBindings={},
        Binds=[],
    )
    doc = dict(
        Id=uuid.uuid4().hex + uuid.uuid4().hex,
        Name="/" + option(args, "--name"),
        Image=IMAGE_ID,
        Config=dict(
            Image=pin,
            User=option(args, "--user"),
            Entrypoint=[option(args, "--entrypoint")],
            Labels=labels,
            Cmd=args[args.index(pin) + 1 :],
        ),
        Mounts=mounts,
        HostConfig=host,
        State=dict(
            Status="created",
            Running=False,
            Pid=0,
            ExitCode=0,
            OOMKilled=False,
            Error="",
            StartedAt="",
            FinishedAt="",
        ),
    )
    return doc


def cli(root, args):
    if args[:2] != ["--host", "unix:///var/run/docker.sock"]:
        die("unexpected Docker endpoint in test")
    args = args[2:]
    mode_file = root / "mode"
    mode = mode_file.read_text().strip() if mode_file.exists() else "ok"
    with (root / "commands.jsonl").open("a") as log:
        log.write(json.dumps(args) + "\n")
    if mode == "unavailable":
        die("permission denied connecting to test Docker daemon")
    if args[0] == "version":
        print(
            json.dumps(
                {
                    "Client": {
                        "Version": "28.0.0",
                        "APIVersion": "1.48",
                        "ApiVersion": "1.48",
                    },
                    "Server": {
                        "Version": "28.0.0",
                        "ApiVersion": "1.48",
                        "MinAPIVersion": "1.24",
                        "Os": "linux",
                        "Arch": NATIVE_ARCH,
                        "Ostype": "linux",
                    },
                }
            )
        )
        return
    if args[:2] == ["image", "inspect"]:
        if args[-1] not in (REPO_PIN, IMAGE_ID):
            die("No such image")
        print(
            json.dumps(
                [
                    dict(
                        Id=IMAGE_ID,
                        Architecture=NATIVE_ARCH,
                        Os="linux",
                        Config={"Volumes": None},
                        RepoDigests=[] if args[-1] == IMAGE_ID else [REPO_PIN],
                    )
                ]
            )
        )
        return
    if args[:2] == ["network", "ls"]:
        return
    bucket = root / "containers"
    objects = {p: json.loads(p.read_bytes()) for p in bucket.glob("*.json")}
    if args[0] == "container":
        args = args[1:]
    if args[0] in ("ls", "ps"):
        label = option(args, "--filter", "").removeprefix("label=")
        for obj in objects.values():
            if (
                "=" not in label
                or obj["Config"]["Labels"].get(label.split("=", 1)[0])
                == label.split("=", 1)[1]
            ):
                print(obj["Id"])
        return
    if args[0] == "create":
        obj = record(args)
        if obj["Name"] in [r["Name"] for r in objects.values()]:
            die("container name conflict")
        (bucket / (obj["Id"] + ".json")).write_text(json.dumps(obj))
        print(obj["Id"])
        return
    ref = args[-1]
    matches = [
        (p, obj)
        for p, obj in objects.items()
        if ref in (obj["Id"], obj["Name"].lstrip("/"))
    ]
    if not matches:
        die("No such container: " + ref)
    path, obj = matches[0]
    state = obj["State"]
    if args[0] == "inspect":
        print(json.dumps([obj]))
        return
    if args[0] == "rm":
        if mode == "cleanup-fails" or state["Running"]:
            die("container still in use")
        path.unlink()
        return
    if args[0] == "logs":
        sys.stdout.write(obj.get("stdout", ""))
        sys.stderr.write(obj.get("stderr", ""))
        return
    now = datetime.now(timezone.utc).isoformat()
    if args[0] == "start":
        state.update(StartedAt=now, Running=True, Status="running", Pid=0)
        if mode != "hang":
            cmd = obj["Config"]["Cmd"]
            if cmd != json.loads((root / "registered.json").read_bytes()):
                die("test double only executes the registered workload")
            script = cmd[-1]
            # No namespace/isolation is implied by this test double. Remap the three
            # registered mount locations only; every source must be inside the private test root.
            mounts = {}
            for mount in obj["Mounts"]:
                source = Path(mount["Source"]).resolve(strict=True)
                if not source.is_relative_to(root.parent):
                    die("test mount outside private directory")
                mounts[Path(mount["Destination"])] = source

            def remap(match):
                path = Path(match.group(1))
                for dest, src in mounts.items():
                    if path.is_relative_to(dest):
                        return "Path(" + repr(str(src / path.relative_to(dest))) + ")"
                die("unregistered path in test script")

            script = re.sub(r"Path\('(/[^']+)'\)", remap, script)
            result = subprocess.run(
                [sys.executable, *cmd[:-1], script],
                capture_output=True,
                timeout=5,
                text=True,
            )
            obj.update(stdout=result.stdout, stderr=result.stderr)
            if mode == "missing":
                for mount in obj["Mounts"]:
                    if mount["Destination"] == "/output":
                        (Path(mount["Source"]) / "output.txt").unlink(missing_ok=True)
            state.update(
                ExitCode=17 if mode == "nonzero" else result.returncode,
                Running=False,
                Status="exited",
                FinishedAt=now,
            )
    elif args[0] in ("stop", "kill"):
        state.update(
            Running=False,
            Status="exited",
            ExitCode=143 if args[0] == "stop" else 137,
            FinishedAt=now,
        )
    else:
        die("unimplemented fake Docker command " + args[0])
    path.write_text(json.dumps(obj))
    print(obj["Id"])


def demonstrate(root):
    from deploy.lab_agent.docker_probe_roundtrip import run

    if not root.is_absolute() or root != root.resolve():
        raise ValueError("Supply a new absolute directory without symlinks")
    root.mkdir(mode=0o700, exist_ok=False)
    state = root / "fake-docker"
    image = initialize(state)
    print(
        "CPU infrastructure fixture: real Agent and HTTP Manager, simulated Docker CLI.",
        flush=True,
    )
    result = run(
        root / "exchange",
        image,
        agent_command(state),
        docker_evidence="simulated Docker CLI",
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    if sys.argv[1] == "--fixture":
        demonstrate(Path(sys.argv[2]))
    else:
        root = Path(sys.argv[1])
        with (root / "cli.lock").open("a") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            cli(root, sys.argv[2:])

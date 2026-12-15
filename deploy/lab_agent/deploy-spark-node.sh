#!/usr/bin/env bash
# Provision the Lab Loop HTTP mailbox and command worker on a Lab node.
set -euo pipefail

if (( $# < 2 || $# > 5 )); then
  echo "Usage: $0 <target_id> <bind_host> [port] [repo_dir] [python_bin]" >&2
  echo "Set FACTORY_LAB_INSTANCE to provision an independent worker with an explicit mailbox port." >&2
  exit 2
fi

PYTHON_BIN=$(command -v -- "${5:-python3}")
exec "$PYTHON_BIN" - "$1" "$2" "${3:-}" "${4:-$HOME/jiuwenswarm-lab-loop}" "$PYTHON_BIN" <<'PY'
import fcntl
import grp
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit


def checked_text(value):
    value = str(value)
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise SystemExit("Unit settings cannot contain control characters")
    return value.replace("%", "%%")


def unit_arg(value):
    value = checked_text(value).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{value}"'


def unit_exec(argv):
    # The colon disables systemd's environment substitution. Pass the chosen
    # executable as an argument so paths can contain systemd's special characters.
    return "ExecStart=:/usr/bin/env -- " + " ".join(map(unit_arg, argv))


def unit_environment(**values):
    return "Environment=" + " ".join(unit_arg(f"{key}={value}") for key, value in values.items())


def write_unit(path, contents):
    if path.is_file() and path.read_text() == contents:
        return
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(contents)
            file.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def configured_mailbox_port(contents):
    prefix = "ExecStart=:/usr/bin/env -- "
    for line in contents.splitlines():
        if not line.startswith("ExecStart="):
            continue
        if line.startswith(prefix):
            args = shlex.split(line.removeprefix(prefix).replace("%%", "%"))
        else:
            # Older installations use an unwrapped ExecStart command.
            args = shlex.split(line.removeprefix("ExecStart="))
        if "jiuwenswarm.factory.lab_http" not in args:
            continue
        port = None
        for index, arg in enumerate(args):
            option, separator, value = arg.partition("=")
            if option == "--port":
                port = int(value if separator else args[index + 1])
        return port
    return None


def check_mailbox_registration(units, mailbox_unit, description, target, port):
    installed = [units / "lab-loop-mailbox.service", *units.glob("lab-loop-mailbox@*.service")]
    for unit in installed:
        if unit.name == mailbox_unit or not unit.is_file():
            continue
        contents = unit.read_text()
        if f"Description={description}" in contents.splitlines():
            raise SystemExit(f"Lab target {target} is already configured for {unit.name}")
        if configured_mailbox_port(contents) == port:
            raise SystemExit(f"Mailbox port {port} is already configured for {unit.name}")


def systemctl(*args, **options):
    return subprocess.run(["systemctl", "--user", *args], **options)


def unit_active(unit):
    status = systemctl("show", "--property=ActiveState", "--property=Job", unit,
                       check=True, capture_output=True, text=True)
    properties = dict(line.split("=", 1) for line in status.stdout.splitlines() if "=" in line)
    state = properties.get("ActiveState")
    if properties.get("Job") not in {"", "0"} or state not in {"active", "inactive", "failed"}:
        raise RuntimeError(f"{unit} has a pending job or is changing state. Wait until it is stable")
    return state == "active"


def check_port_available(address, port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((address, port))
        except OSError as exc:
            raise SystemExit(f"Cannot bind mailbox {address}:{port}: {exc.strerror}") from None


def wait_for_mailbox(unit, address, port, factory_token):
    deadline = time.monotonic() + 10
    listen_address = f"{address}:{port}"
    connect_address = "127.0.0.1" if address == "0.0.0.0" else address
    while time.monotonic() < deadline:
        pid = systemctl("show", "--property=MainPID", "--value", unit, capture_output=True, text=True).stdout.strip()
        listeners = subprocess.run(["ss", "-Hlnpt4", f"sport = :{port}"], check=True, capture_output=True,
                                   text=True).stdout.splitlines()
        if pid.isdecimal() and pid != "0":
            for line in listeners:
                fields = line.split(maxsplit=5)
                if (len(fields) == 6 and fields[3] == listen_address
                        and re.search(rf"\bpid={pid},", fields[5])):
                    connection = http.client.HTTPConnection(connect_address, port, timeout=1)
                    try:
                        connection.request("GET", "/v1/health", headers={"Authorization": f"Bearer {factory_token}"})
                        response = connection.getresponse()
                        if response.status == 200 and json.loads(response.read(4096)) == {
                            "format": "factory.lab-mailbox/1", "role": "factory",
                        }:
                            return
                    except (OSError, ValueError, http.client.HTTPException):
                        pass
                    finally:
                        connection.close()
        time.sleep(0.2)
    raise RuntimeError(f"{unit} did not serve authenticated mailbox health on {listen_address}")


def rollback_units(paths, previous, started, enable_attempted, restore_enable):
    problems = []
    for unit in reversed(started):
        if systemctl("stop", unit).returncode:
            problems.append(f"could not stop {unit}")
    if problems:
        # Leave the unit definitions and port reservation in place for recovery.
        return problems
    if enable_attempted and restore_enable and systemctl("disable", *restore_enable).returncode:
        problems.append("could not undo unit enabling")
    for unit, path in paths.items():
        try:
            if previous[unit] is None:
                path.unlink(missing_ok=True)
            else:
                write_unit(path, previous[unit])
        except OSError:
            problems.append(f"could not restore {path}")
    if systemctl("daemon-reload").returncode:
        problems.append("could not reload restored units")
    return problems


def load_or_create_token(path):
    if not path.exists():
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as file:
            temporary = Path(file.name)
            try:
                file.write(secrets.token_hex(32) + "\n")
                file.close()
                try:
                    # Publish the completed file atomically without replacing an existing token.
                    os.link(temporary, path)
                except FileExistsError:
                    pass
            finally:
                temporary.unlink(missing_ok=True)
    if not path.is_file():
        raise SystemExit(f"Expected a token file at {path}")
    try:
        token = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        raise SystemExit(f"Cannot read token file {path}") from None
    if not token or any(ord(character) < 32 or ord(character) == 127 for character in token):
        raise SystemExit(f"Expected a nonempty token on a single line in {path}")
    return token


target, bind, port_value, repo_value, python_value = sys.argv[1:]
instance = os.environ.get("FACTORY_LAB_INSTANCE", "")
profile = os.environ.get("FACTORY_LAB_PROFILE") or "spark-gb10"
group = os.environ.get("FACTORY_LAB_WORKER_GROUP", "docker")
identity = r"[A-Za-z0-9_][A-Za-z0-9_.-]*"
if not re.fullmatch(identity, target):
    raise SystemExit("Invalid Lab target ID")
if instance and (len(instance) > 128 or not re.fullmatch(identity, instance)):
    raise SystemExit("Invalid FACTORY_LAB_INSTANCE")
if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", profile):
    raise SystemExit("Invalid FACTORY_LAB_PROFILE")
if group and not re.fullmatch(identity, group):
    raise SystemExit("Invalid FACTORY_LAB_WORKER_GROUP")
if group:
    try:
        grp.getgrnam(group)
    except KeyError:
        raise SystemExit(f"The configured worker group {group!r} does not exist") from None
if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", bind):
    raise SystemExit("The local mailbox bind host must be an IPv4 address or hostname")
if "." in bind and re.fullmatch(r"[0-9.]+", bind):
    try:
        socket.inet_aton(bind)
    except OSError:
        raise SystemExit("The local mailbox bind host is an invalid IPv4 address") from None
if instance and not port_value:
    raise SystemExit("FACTORY_LAB_INSTANCE requires an explicit mailbox port")
port_value = port_value or "15175"
if not re.fullmatch(r"[0-9]{1,5}", port_value) or not 1 <= int(port_value) <= 65535:
    raise SystemExit("The mailbox port must be between 1 and 65535")
port = str(int(port_value))

home = Path.home()
config_root = home / ".config/lab-loop"
state = home / ".local/state/lab-loop"
config = config_root
if instance:
    config = config / "instances" / instance
    state = state / "instances" / instance

worker_host = "127.0.0.1" if bind == "0.0.0.0" else bind
mailbox_url = f"http://{worker_host}:{port}"
worker_mailbox = os.environ.get("FACTORY_LAB_WORKER_MAILBOX") or mailbox_url
if instance and worker_mailbox not in {mailbox_url, str(state / "mailbox")}:
    raise SystemExit("A named Lab worker must use its own provisioned mailbox")
local_mailbox = Path(worker_mailbox) if Path(worker_mailbox).is_absolute() else None
if local_mailbox is None:
    try:
        address = urlsplit(worker_mailbox)
        if (address.scheme not in {"http", "https"} or not address.hostname or address.port == 0
                or address.username is not None or address.query or address.fragment
                or any(character.isspace() for character in worker_mailbox)):
            raise ValueError
    except ValueError:
        raise SystemExit("FACTORY_LAB_WORKER_MAILBOX must be an absolute directory or an HTTP(S) URL "
                         "without credentials, a query, or a fragment") from None
elif local_mailbox.exists() and not local_mailbox.is_dir():
    raise SystemExit("FACTORY_LAB_WORKER_MAILBOX must be a directory")

repo = Path(os.path.abspath(repo_value))
python = os.path.abspath(python_value)
units = home / ".config/systemd/user"
blob_cache = local_mailbox / "blobs" if local_mailbox is not None else state / "blobs"
adapter = repo / "deploy/lab_agent/spark_command_adapter.py"
preflight = adapter.is_file()
if not preflight:
    # An old staged copy may not implement the preflight entry point.
    adapter = home / ".local/share/lab-loop/spark_command_adapter.py"
if not (repo.is_dir() and adapter.is_file()):
    raise SystemExit(f"Lab checkout or adapter is missing under {repo}")
sg = shutil.which("sg") if group else None
if not shutil.which("ss"):
    raise SystemExit("ss is required to verify the mailbox listener belongs to the provisioned service")
if group and not sg:
    raise SystemExit("sg is required for FACTORY_LAB_WORKER_GROUP. Set it empty to use the current user's groups.")
if sg:
    try:
        access = subprocess.run([sg, group, "-c", "true"], stdin=subprocess.DEVNULL, capture_output=True,
                                start_new_session=True, timeout=5)
    except subprocess.TimeoutExpired:
        raise SystemExit(f"Timed out checking access to worker group {group!r}") from None
    if access.returncode:
        raise SystemExit(f"The worker cannot use group {group!r} without an interactive login")

suffix = f"@{instance}.service" if instance else ".service"
mailbox_unit = f"lab-loop-mailbox{suffix}"
agent_unit = f"lab-loop-agent{suffix}"
mailbox_description = f"Lab Loop HTTP Mailbox Server ({target})"
roles = {role: config / f"{role}.token" for role in ("factory", "lab", "rsi")}
mailbox = [python, "-u", "-m", "jiuwenswarm.factory.lab_http", "--host", bind, "--port", port,
           "--mailbox", state / "mailbox"]
for role, token in roles.items():
    mailbox.extend((f"--{role}-token-file", token))

router = adapter.with_name("spark_benchmark_router.py")
adapter_argv = [python, str(router if router.is_file() else adapter)]
agent = [python, "-u", "-m", "jiuwenswarm.factory.lab_agent", "--mailbox", worker_mailbox,
         "--lab", target, "--profile", profile, "--state", str(state / "agent"), "serve",
         "--adapter", "command", "--interval", "3",
         "--command", shlex.join([*adapter_argv, "{package}", "{output}", "{payloads}"]),
         "--recover-command", shlex.join([*adapter_argv, "--recover", "{request_id}"])]
if preflight:
    agent.extend(("--preflight-command", shlex.join([*adapter_argv, "--preflight", "{package}"])))
if sg:
    agent = [os.path.abspath(sg), group, "-c", shlex.join(["exec", *agent])]

working_directory = checked_text(repo) + "/."
# The service and adapter inherit this working directory. Using it directly
# also keeps a literal colon in the checkout path from splitting PYTHONPATH.
mailbox_text = f"""[Unit]
Description={mailbox_description}
After=network-online.target

[Service]
Type=simple
WorkingDirectory={working_directory}
{unit_environment(PYTHONPATH=".", FACTORY_LAB_HTTP_TIMEOUT=300)}
{unit_exec(mailbox)}
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
"""
agent_text = f"""[Unit]
Description=Lab Loop Command Agent Worker ({target})
After={mailbox_unit}

[Service]
Type=simple
WorkingDirectory={working_directory}
{unit_environment(PYTHONPATH=".", FACTORY_LAB_HTTP_TIMEOUT=300, FACTORY_LAB_PROFILE=profile,
                  FACTORY_LAB_TOKEN_FILE=roles["lab"], FACTORY_LAB_BLOB_CACHE=blob_cache)}
EnvironmentFile=-{checked_text(config / "worker.env")}
{unit_exec(agent)}
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
"""

config_root.mkdir(mode=0o700, parents=True, exist_ok=True)
config_root.chmod(0o700)
with (config_root / ".provision.lock").open("a") as lock:
    # Serialize unit changes and port selection across all workers for this user.
    fcntl.flock(lock, fcntl.LOCK_EX)
    port_number = int(port)
    try:
        check_mailbox_registration(units, mailbox_unit, mailbox_description, target, port_number)
        bind_address = socket.gethostbyname(bind)
    except (OSError, ValueError, IndexError) as exc:
        raise SystemExit(f"Cannot verify mailbox configuration: {exc}") from None
    paths = {unit: units / unit for unit in (mailbox_unit, agent_unit)}
    contents = {mailbox_unit: mailbox_text, agent_unit: agent_text}
    for path in paths.values():
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise SystemExit(f"Expected a regular Lab unit file at {path}")
    previous = {unit: path.read_text() if path.is_file() else None for unit, path in paths.items()}
    try:
        active = {unit for unit in paths if unit_active(unit)}
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        raise SystemExit(str(exc)) from None
    if active and any(previous[unit] != contents[unit] for unit in paths):
        raise SystemExit(f"Stop the idle {mailbox_unit} and {agent_unit} before changing their settings")
    if mailbox_unit not in active:
        check_port_available(bind_address, port_number)
    if instance:
        config.mkdir(mode=0o700, parents=True, exist_ok=True)
        config.chmod(0o700)
    for directory in (units, state / "agent", state / "mailbox", state / "blobs"):
        directory.mkdir(parents=True, exist_ok=True)
    if active and not all(path.is_file() for path in roles.values()):
        raise SystemExit("The active Lab worker is missing a role token file. Stop it while idle before provisioning")
    tokens = {role: load_or_create_token(path) for role, path in roles.items()}
    if len(set(tokens.values())) != len(roles):
        raise SystemExit("The mailbox role token files must contain distinct tokens")

    started = []
    enable_attempted = False
    restore_enable = []
    try:
        if mailbox_unit in active:
            wait_for_mailbox(mailbox_unit, bind_address, port_number, tokens["factory"])
        for unit, path in paths.items():
            write_unit(path, contents[unit])
        systemctl("daemon-reload", check=True)
        if mailbox_unit not in active:
            started.append(mailbox_unit)
            systemctl("start", mailbox_unit, check=True)
            wait_for_mailbox(mailbox_unit, bind_address, port_number, tokens["factory"])
        if agent_unit not in active:
            started.append(agent_unit)
            systemctl("start", agent_unit, check=True)
        if not unit_active(agent_unit):
            raise RuntimeError(f"{agent_unit} did not become active")
        restore_enable = [unit for unit in paths if systemctl("is-enabled", "--quiet", unit).returncode != 0]
        if restore_enable:
            enable_attempted = True
            systemctl("enable", *restore_enable, check=True)
    except (OSError, RuntimeError, subprocess.SubprocessError, KeyboardInterrupt) as exc:
        problems = rollback_units(paths, previous, started, enable_attempted, restore_enable)
        if problems:
            print("Lab provisioning rollback incomplete. " + ". ".join(problems), file=sys.stderr)
        raise SystemExit(f"Lab provisioning failed: {exc}") from None

    print(f"Register {target} and its role token files in the Manager configuration.")
    if instance:
        print(f"Manager target profile: {profile}. Mailbox URL on this host: {mailbox_url}")
        print(f"Role token files and worker.env directory: {config}")
PY

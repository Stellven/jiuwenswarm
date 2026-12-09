#!/usr/bin/env bash
# Provision the Lab Loop HTTP mailbox and command worker on a Lab node.
set -euo pipefail

if (( $# < 2 || $# > 5 )); then
  echo "Usage: $0 <target_id> <bind_host> [port] [repo_dir] [python_bin]" >&2
  exit 2
fi

PYTHON_BIN=$(command -v -- "${5:-python3}")
exec "$PYTHON_BIN" - "$1" "$2" "${3:-15175}" "${4:-$HOME/jiuwenswarm-lab-loop}" "$PYTHON_BIN" <<'PY'
import fcntl
import grp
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
profile = os.environ.get("FACTORY_LAB_PROFILE") or "spark-gb10"
group = os.environ.get("FACTORY_LAB_WORKER_GROUP", "docker")
identity = r"[A-Za-z0-9_][A-Za-z0-9_.-]*"
if not re.fullmatch(identity, target):
    raise SystemExit("Invalid Lab target ID")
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
if not re.fullmatch(r"[0-9]{1,5}", port_value) or not 1 <= int(port_value) <= 65535:
    raise SystemExit("The mailbox port must be between 1 and 65535")
port = str(int(port_value))
worker_host = "127.0.0.1" if bind == "0.0.0.0" else bind
worker_mailbox = os.environ.get("FACTORY_LAB_WORKER_MAILBOX") or f"http://{worker_host}:{port}"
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

home = Path.home()
repo = Path(os.path.abspath(repo_value))
python = os.path.abspath(python_value)
config = home / ".config/lab-loop"
units = home / ".config/systemd/user"
state = home / ".local/state/lab-loop"
blob_cache = local_mailbox / "blobs" if local_mailbox is not None else state / "blobs"
adapter = repo / "deploy/lab_agent/spark_command_adapter.py"
preflight = adapter.is_file()
if not preflight:
    # An old staged copy may not implement the preflight entry point.
    adapter = home / ".local/share/lab-loop/spark_command_adapter.py"
if not (repo.is_dir() and adapter.is_file()):
    raise SystemExit(f"Lab checkout or adapter is missing under {repo}")
sg = shutil.which("sg") if group else None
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

mailbox_unit = "lab-loop-mailbox.service"
agent_unit = "lab-loop-agent.service"
roles = {role: config / f"{role}.token" for role in ("factory", "lab", "rsi")}
mailbox = [python, "-u", "-m", "jiuwenswarm.factory.lab_http", "--host", bind, "--port", port,
           "--mailbox", state / "mailbox"]
for role, token in roles.items():
    mailbox.extend((f"--{role}-token-file", token))

adapter_argv = [python, str(adapter)]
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
Description=Lab Loop HTTP Mailbox Server ({target})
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

config.mkdir(mode=0o700, parents=True, exist_ok=True)
config.chmod(0o700)
with (config / ".provision.lock").open("a") as lock:
    # The listener and worker form one configuration. Keep two provisioning
    # invocations from publishing one unit each with conflicting settings.
    fcntl.flock(lock, fcntl.LOCK_EX)
    for directory in (units, state / "agent", state / "mailbox", state / "blobs"):
        directory.mkdir(parents=True, exist_ok=True)
    if len({load_or_create_token(path) for path in roles.values()}) != len(roles):
        raise SystemExit("The mailbox role token files must contain distinct tokens")

    systemctl = ["systemctl", "--user"]
    active = [unit for unit in (mailbox_unit, agent_unit)
              if subprocess.run([*systemctl, "is-active", "--quiet", unit]).returncode == 0]
    write_unit(units / mailbox_unit, mailbox_text)
    write_unit(units / agent_unit, agent_text)
    subprocess.run([*systemctl, "daemon-reload"], check=True)
    subprocess.run([*systemctl, "enable", "--now", mailbox_unit, agent_unit], check=True)
    if active:
        print("These units already had running processes and need an idle restart to adopt any changed settings:")
        for unit in active:
            print(f"  {unit}")
    print(f"Register {target} and its role token files in the Manager configuration.")
PY

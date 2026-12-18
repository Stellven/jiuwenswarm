"""Discover M2 Studio schedulers and publish read-only RSI operations status."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from functools import lru_cache
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import socket
import sqlite3
import subprocess
import time
from urllib.parse import urlsplit

from ops_state import (atomic_json, controller_snapshot, database_file_stamp, database_snapshot, fresh,
                       operations_dir, read_json, stamp)
from telemetry import pc_telemetry


SCHEDULER_ENDPOINT = "/api/factory/scheduler/environment"
SHA256 = re.compile(r"[a-f0-9]{64}")
RUN_ID = re.compile(r"[a-f0-9]{24}")
UNAVAILABLE = (OSError, ValueError, TypeError, KeyError, OverflowError, sqlite3.Error, subprocess.SubprocessError)
MAX_RUNS = 500


def command(*args):
    return subprocess.check_output(args, text=True, timeout=5, stderr=subprocess.DEVNULL, encoding="utf-8")


def environment(entries):
    return {entry.split("=", 1)[0]: entry.split("=", 1)[1] for entry in entries if "=" in entry}


def scheduler_root(env):
    root = env.get("FACTORY_SCHEDULER_ROOT")
    if root:
        return root
    workspace = env.get("JIUWENSWARM_DATA_DIR")
    if not workspace:
        home = env.get("JIUWENSWARM_HOME") or env.get("HOME")
        workspace = home.rstrip("/") + "/.jiuwenswarm" if home else None
    return workspace.rstrip("/") + "/factory-scheduler" if workspace else None


def native_studios():
    if os.name != "posix" or not Path("/proc/self").exists():
        return []
    studios = []
    for transport, flags in (("tcp", "-ltpnH"), ("unix", "-lxpnH")):
        for line in command("ss", flags).splitlines():
            for pid in set(re.findall(r"pid=(\d+)", line)):
                proc = Path("/proc") / pid
                try:
                    args = (proc / "cmdline").read_bytes().decode(errors="replace")
                    env = environment((proc / "environ").read_bytes().decode(errors="replace").split("\0"))
                    if not env.get("FACTORY_SCHEDULER_ROOT") and not re.search(r"uvicorn|gunicorn|jiuwenswarm|studio", args, re.I):
                        continue
                    root = scheduler_root(env)
                    if not root:
                        continue
                    if not Path(root).is_absolute():
                        root = str((proc / "cwd").resolve() / root)
                    fields = line.split()
                    if transport == "unix":
                        address = next((v for v in fields if v.startswith("/")), None)
                        if address:
                            studios.append(dict(id=Path(address).name, socket=address, root=root, inferred=True))
                    else:
                        for field in fields:
                            address, _, port = field.rpartition(":")
                            if address in ("127.0.0.1", "0.0.0.0", "*", "[::]", "[::1]") and port.isdecimal():
                                host = "[::1]" if address.startswith("[") else "127.0.0.1"
                                studios.append(dict(id=port, url=f"http://{host}:{port}", root=root, inferred=True))
                                break
                except UNAVAILABLE:
                    continue
    return studios


def inspect_containers(names, *, discover=True):
    try:
        running = command("docker", "ps", "--filter", "label=org.jiuwenswarm.factory=1", "--quiet").split() if discover else []
    except UNAVAILABLE:
        if not names:
            return [], []
        running = []
    containers = {}
    unavailable = []
    for name in dict.fromkeys([*running, *names]):
        try:
            container = json.loads(command("docker", "inspect", "--type", "container", "--", name))[0]
            containers[container["Id"]] = container
        except (*UNAVAILABLE, IndexError):
            if name in names:
                unavailable.append(name)
    return list(containers.values()), unavailable


def mount_for(container, location):
    if not location:
        return None
    target = PurePosixPath(location)
    candidates = [
        mount for mount in container["Mounts"]
        if mount.get("Source") and target.is_relative_to(PurePosixPath(mount["Destination"]))
    ]
    return max(candidates, key=lambda m: len(PurePosixPath(m["Destination"]).parts), default=None)


def host_path(container, mount, target):
    host = Path(mount["Source"])
    if mount["Type"] == "volume":
        for supplied in container.get("HostConfig", {}).get("Mounts") or []:
            if supplied["Target"] == mount["Destination"]:
                subpath = (supplied.get("VolumeOptions") or {}).get("Subpath")
                # Engines may expose the subpath directly in Source.
                if subpath and not str(host).replace("\\", "/").endswith("/" + subpath.strip("/")):
                    host /= subpath
                break
    return host / Path(*PurePosixPath(target).relative_to(mount["Destination"]).parts)


def docker_studios(containers):
    for container in containers:
        config = container["Config"]
        labels = config.get("Labels") or {}
        if not container["State"]["Running"] or (
            labels.get("com.docker.compose.service") != "studio"
            and labels.get("org.opencontainers.image.title") != "jiuwenswarm-studio"
        ):
            continue
        env = environment(config.get("Env") or ())
        root = scheduler_root(env)
        if not root or not (mount := mount_for(container, root)):
            continue
        listen = env.get("FRONTEND_PORT") or env.get("JIUWENSWARM_FRONTEND_PORT")
        ports = container.get("NetworkSettings", {}).get("Ports") or {}
        bindings = ports.get(f"{listen}/tcp") if listen else next(
            (values for name, values in ports.items() if name.endswith("/tcp") and values), None)
        if bindings:
            published = bindings[0]
            host = "[::1]" if ":" in published.get("HostIp", "") else "127.0.0.1"
            yield dict(id=container["Name"].lstrip("/"), url=f"http://{host}:{int(published['HostPort'])}",
                       root=str(host_path(container, mount, root)), origin_root=root)


def docker_observers(containers, configured):
    for container in containers:
        name = container["Name"].lstrip("/")
        alias = next((item["id"] for item in configured if
                      item["container"].lstrip("/") == name or container["Id"].startswith(item["container"])), None)
        config = container["Config"]
        args = container.get("Args") or config.get("Cmd") or []
        if "observe" not in args or not any(arg.endswith(("rsi/cli/index.js", "/bin/rsi")) for arg in args):
            if alias:
                yield dict(id=alias, read_only=False, error="Container is not an RSI observer")
            continue
        options = dict(zip(args, args[1:]))
        target, work = options.get("--home"), options.get("--workspace")
        source, state = mount_for(container, target), mount_for(container, work)
        if not source or not state:
            yield dict(id=alias or name, read_only=False, error="Observer mounts are incomplete")
            continue
        root = host_path(container, source, target).resolve()
        def writable_alias(mount):
            destination = mount["Destination"]
            if mount.get("RW") is False:
                return False
            if PurePosixPath(destination).is_relative_to(PurePosixPath(target)):
                return True
            if mount.get("Source"):
                alias = host_path(container, mount, destination).resolve()
                return root.is_relative_to(alias) or alias.is_relative_to(root)
            return False
        yield dict(id=alias or name, root=str(root), mount=target,
                   origin_root=options.get("--origin-home") or target,
                   journal=str(host_path(container, state, work) / "observer.sqlite"),
                   read_only=source.get("RW") is False and not any(map(writable_alias, container["Mounts"])),
                   running=container["State"]["Running"])


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, address):
        super().__init__("localhost", timeout=3)
        self.address = address

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.address)


def studio_http(item):
    if "socket" in item:
        connection = UnixHTTPConnection(item["socket"])
        route = SCHEDULER_ENDPOINT
    else:
        url = urlsplit(item["url"])
        local = url.hostname == "localhost" or (url.hostname and ipaddress.ip_address(url.hostname).is_loopback)
        if not local or url.scheme not in ("http", "https") or url.username or url.query or url.fragment:
            raise ValueError("Studio endpoint must be a loopback HTTP origin")
        client = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
        connection = client(url.hostname, url.port, timeout=3)
        route = url.path.rstrip("/") + SCHEDULER_ENDPOINT
    try:
        connection.request("GET", route, headers={"Accept": "application/json"})
        response = connection.getresponse()
        body = response.read(131_073)
        if response.status != 200 or len(body) > 131_072:
            raise ValueError("Studio scheduler endpoint did not respond")
        doc = json.loads(body)
        if not isinstance(doc, dict) or not isinstance(doc.get("ready_for_rehearse"), bool):
            raise ValueError("Studio scheduler endpoint did not identify itself")
        return doc
    finally:
        connection.close()


def original_path(value):
    return PurePosixPath(value) if value.startswith("/") else PureWindowsPath(value)


def run_id(home, task):
    return hashlib.sha256((str(home) + "\0" + task).encode("utf-8")).hexdigest()[:24]


@lru_cache(maxsize=2048)
def scheduler_task(file, revision, wal_revision):
    # File and WAL revisions invalidate cached task IDs when a Factory store changes.
    with database_snapshot(file) as db:
        found = db.execute("SELECT task_id FROM tasks ORDER BY created DESC LIMIT 1").fetchone()
    return found[0] if found else None


def run_failure(home, run, task):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", task):
        return None
    file = home / "sessions" / (task + ".state.json")
    if not file.is_file() or not file.resolve().is_relative_to(home):
        return None
    state = read_json(file)
    if not isinstance(state, dict):
        raise ValueError("Factory task state is invalid")
    outcome = state.get("outcome")
    evidence = state.get("scheduler_end_record")
    if outcome == "end_run" and isinstance(evidence, str) and evidence:
        result, summary = "failed", "The scheduler ended execution after a failed node."
    elif outcome in ("reject", "abandon"):
        result, summary = "rejected", "The Factory controller closed the run without accepting its result."
    elif (outcome == "paused" and state.get("halts_seen") and
          str(state.get("stop_reason", "")).startswith(("halted for an operator:", "paused: halted for an operator:"))):
        result, summary = "paused", "The Factory halt policy paused the run after recorded failures."
    else:
        return None
    finished = state.get("finished")
    at = finished if type(finished) in (float, int) else file.stat().st_mtime
    return dict(run=run, task=task, state=result, summary=summary, record=evidence if outcome == "end_run" else None,
                at=datetime.fromtimestamp(at, timezone.utc).isoformat())


@lru_cache(maxsize=512)
def completed_planner_check(home, task, run, version, receipt, outcome, finished, stamps):
    graph_bytes = (home / "planner_handoff/graph.json").read_bytes()
    with database_snapshot(home / "factory.sqlite") as db:
        row = db.execute('SELECT "values" FROM observations WHERE task_id=? AND obs_id=? AND kind=?',
                         (task, receipt, "release_contract")).fetchone()
        handoff = json.loads(row[0]).get("planner_handoff", {}) if row else {}
        if (handoff.get("run_id") != run or handoff.get("outputs", {}).get("graph.json") != hashlib.sha256(graph_bytes).hexdigest()
                or json.loads(graph_bytes).get("compiler_version") != version):
            return None
        revisions = db.execute('''SELECT count(DISTINCT json_extract("values",'$.request_id')) FROM observations
            WHERE task_id=? AND kind='replan_result' AND json_extract("values",'$.outcome')='revised' ''', (task,)).fetchone()[0]
    return dict(run=run, version=version, outcome=outcome, finished=finished, revisions=revisions)


def later_planner_check(home, meta, run, task):
    version = meta.get("compiler_version")
    if (meta.get("mode") != "live" or meta.get("run_id") != run or not SHA256.fullmatch(str(version))
            or not re.fullmatch(r"[A-Za-z0-9_-]+", task)):
        return None
    state_file = home / "sessions" / (task + ".state.json")
    graph = home / "planner_handoff/graph.json"
    if any(not p.is_file() or not p.resolve().is_relative_to(home) for p in (state_file, graph)):
        return None
    state = read_json(state_file)
    if state.get("outcome") not in ("accept", "end_run", "reject", "abandon", "report_inconclusive") or not isinstance(state.get("finished"), (int, float)):
        return None
    stamps = tuple(database_file_stamp(p) for p in (graph, home/"factory.sqlite", home/"factory.sqlite-wal"))
    return completed_planner_check(home, task, run, version, meta.get("planner_handoff_receipt"),
                                   state["outcome"], state["finished"], stamps)


def scheduler_runs(root, origin, planner_checks=None):
    runs, failures = [], []
    # A clean scheduler may have been initialized without any run homes.
    for home in root.iterdir():
        file = home / "factory.sqlite"
        if home.is_symlink() or not home.is_dir() or not file.is_file() or file.is_symlink():
            continue
        metadata_path = home / "planner_handoff" / "metadata.json"
        meta = read_json(metadata_path) if metadata_path.is_file() and metadata_path.resolve().is_relative_to(home) else {}
        task = meta.get("task_id")
        if not task:
            task = scheduler_task(file, database_file_stamp(file),
                                  database_file_stamp(file.with_name("factory.sqlite-wal")))
        if isinstance(task, str) and task:
            run = run_id(origin / home.name, task)
            runs.append(run)
            if planner_checks is not None:
                try:
                    check = later_planner_check(home, meta, run, task)
                    if check:
                        planner_checks.append(check)
                except UNAVAILABLE:
                    pass  # An incomplete receipt cannot supply a future-run result.
            failure = run_failure(home, run, task)
            if failure:
                failures.append(failure)
        if len(runs) > MAX_RUNS:
            raise ValueError("Studio run inventory exceeded the listing limit")
    return sorted(runs), failures


def studio_status(item):
    root = Path(item["root"]).expanduser().resolve()
    origin = original_path(item.get("origin_root") or str(root))
    row = dict(listener=item["id"], transport="unix" if "socket" in item else "tcp",
               root=str(root), origin_root=str(origin), active=False, runs=None, matched=None,
               failed_runs=[], error=None)
    try:
        row["_mailbox"] = studio_http(item).get("lab_mailbox_dir")
        row["active"] = True
    except (*UNAVAILABLE, http.client.HTTPException):
        row["error"] = "Studio scheduler endpoint unavailable"
        return row
    try:
        row["planner_checks"] = []
        row["runs"], row["failed_runs"] = scheduler_runs(root, origin, row["planner_checks"])
    except UNAVAILABLE:
        row["error"] = "Studio scheduler store unreadable or incomplete"
    return row


def mailbox_identity(value):
    if not isinstance(value, str) or not value:
        return None, "No verified Lab device"
    if original_path(value).is_absolute():
        return None, "Local directory mailbox"
    try:
        url = urlsplit(value)
        host = url.hostname
        if url.scheme in ("http", "https") and host and re.fullmatch(r"[a-zA-Z0-9_.:-]+", host):
            port = url.port or (80 if url.scheme == "http" else 443)
            address = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
            return dict(id=address, hostname=None, model=None), "Configured mailbox"
    except ValueError:
        pass
    return None, "No verified Lab device"


def studio_devices(studios):
    peers = {}
    result = []
    for studio in studios:
        device, state = mailbox_identity(studio.pop("_mailbox", None))
        result.append(dict(listener=studio["listener"], root=studio["root"],
                           hostDevice=socket.gethostname() if studio["active"] else None,
                           labDevices=[device] if device else [], labState=state))
    if any(row["labDevices"] for row in result):
        try:
            inventory = json.loads(command("tailscale", "status", "--json"))
            for peer in (inventory.get("Peer") or {}).values():
                for name in [*peer.get("TailscaleIPs", []), peer.get("DNSName", "")]:
                    if name:
                        peers[name.rstrip(".").lower()] = peer
        except (AttributeError, *UNAVAILABLE):
            pass
    for row in result:
        for device in row["labDevices"]:
            peer = peers.get(urlsplit("//" + device["id"]).hostname.rstrip(".").lower())
            if peer:
                device["hostname"] = peer.get("HostName")
                if isinstance(peer.get("Online"), bool):
                    row["labState"] = "Mailbox peer online" if peer["Online"] else "Mailbox peer offline"
    return result


def mount_rows(table):
    def mount_path(value):
        return Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), value))
    return [(r[2], mount_path(r[3]), mount_path(r[4]), r[5].split(","))
            for r in (line.split() for line in table.splitlines())]


def backing_location(mounts, path):
    containing = [m for m in mounts if path.is_relative_to(m[2])]
    depth = max(len(m[2].parts) for m in containing)
    top = [m for m in containing if len(m[2].parts) == depth]
    if len(top) != 1:
        raise ValueError("Ambiguous mount identity")
    device, source, destination, _ = top[0]
    return device, source / path.relative_to(destination)


def observer_pid(item):
    if "pid_file" not in item:
        return item["pid"]
    file = Path(item["pid_file"])
    if file.resolve(strict=True) != file or not file.is_file() or file.stat().st_size > 32:
        raise ValueError("Invalid observer PID file")
    value = file.read_text().strip()
    if not re.fullmatch(r"[1-9][0-9]{0,9}", value):
        raise ValueError("Invalid observer PID")
    return int(value)


def native_observer(item, proc_root=Path("/proc")):
    root = Path(item["root"]).expanduser().resolve()
    result = {**item, "root": str(root), "read_only": False}
    target = Path(item.get("mount") or item["root"])
    try:
        pid = observer_pid(item)
        proc = proc_root / str(pid)
        start = proc.stat().st_ino
        args = (proc / "cmdline").read_bytes().decode().rstrip("\0").split("\0")
        options = dict(zip(args, args[1:]))
        if ("observe" not in args or not any(a.endswith(("/rsi/cli/index.js", "rsi/cli/index.js", "/bin/rsi")) for a in args)
            or Path(options["--home"]) != target):
            return result
        namespace = proc / "root"
        journal = Path(item["journal"])
        workspace = Path(options["--workspace"])
        if not workspace.is_absolute() or journal.name != "observer.sqlite":
            return result
        table = (proc / "mountinfo").read_text()
        mounts = mount_rows(table)
        device, source, path, flags = max((row for row in mounts if target.is_relative_to(row[2])),
                                           key=lambda row: len(row[2].parts))
        mounted_store = source / target.relative_to(path)
        writable = any("ro" not in opts and (location.is_relative_to(target) or
                       (dev == device and (mounted_store.is_relative_to(src) or src.is_relative_to(mounted_store))))
                       for dev, src, location, opts in mounts)
        if "ro" not in flags or writable:
            return result
        if "pid_file" in item:
            # The hardened collector can read mountinfo even on hosts that deny
            # /proc/PID/root and Docker socket access in user service namespaces.
            host = mount_rows((proc_root / "self/mountinfo").read_text())
            if not all(any(m[2] == p for m in mounts) for p in (workspace, target)):
                return result
            if (backing_location(mounts, target) != backing_location(host, root) or
                backing_location(mounts, workspace / journal.name) != backing_location(host, journal.resolve(strict=True))):
                return result
        elif (not (namespace / workspace.relative_to(workspace.anchor) / journal.name).samefile(journal)
              or not (namespace / target.relative_to(target.anchor)).samefile(root)):
            return result
        if start == proc.stat().st_ino and observer_pid(item) == pid and (proc / "mountinfo").read_text() == table:
            result.update(read_only=True, mount=str(target), origin_root=options.get("--origin-home") or str(target))
    except UNAVAILABLE:
        pass
    return result


def verified_report(report):
    report_id, run, request, sha, record_sha, packet = report
    if not RUN_ID.fullmatch(run) or not SHA256.fullmatch(sha) or not SHA256.fullmatch(record_sha):
        raise ValueError("Invalid observer report receipt identity")
    identity = json.dumps(dict(request_id=request, run_id=run, sha256=sha), ensure_ascii=False,
                          separators=(",", ":"), sort_keys=True)
    doc = json.loads(packet)
    if (report_id != "m2-report/" + hashlib.sha256(identity.encode()).hexdigest()
        or hashlib.sha256(packet.encode()).hexdigest() != record_sha
        or doc["schema"] != "software-factory-rsi/observed-report/1"
        or (doc["run_id"], doc["request_id"], doc["artifact"]["sha256"]) != (run, request, sha)):
        raise ValueError("Observer report receipt hash or identity mismatch")
    return dict(id=report_id, run=run, request=request, sha256=sha, record_sha256=record_sha)


def observation(item):
    row = dict(service=item["id"], root=item.get("root"), read_only=item["read_only"],
               origin_root=item.get("origin_root"), running=False, runs=[], reports=None, poll=None,
               last_report=None, error=item.get("error"))
    if not row["read_only"]:
        row["error"] = row["error"] or "Read-only Factory mount unverified"
        return row
    try:
        location = Path(item["journal"]).expanduser().absolute()
        workspace = location.parent.resolve(strict=True)
        journal = workspace / location.name
        with database_snapshot(journal) as db:
            source, row["poll"], error = db.execute(
                "SELECT source,last_poll_at,last_error FROM observer_state WHERE slot=1").fetchone()
            pinned = json.loads(source)
            if pinned["factory_home"] != item.get("mount", item["root"]):
                raise ValueError("Observer source does not match the mounted store")
            origin = original_path(pinned.get("origin_home") or pinned["factory_home"])
            if item.get("origin_root") and origin != original_path(item["origin_root"]):
                raise ValueError("Observer origin does not match its active configuration")
            row["origin_root"] = str(origin)
            root = Path(item["root"])
            if (item.get("running", True) and journal == workspace / "observer.sqlite" and not workspace.is_relative_to(root)
                and not root.is_relative_to(workspace)):
                row["_report_source"] = dict(root=str(root), origin_root=str(origin), mount=pinned["factory_home"],
                                             journal=str(journal), observerWorkspace=str(workspace))
            row["running"] = item.get("running", True) and fresh(row["poll"], 75)
            previous_error = json.loads(error) if error else None
            if previous_error:
                if not isinstance(previous_error, dict):
                    raise ValueError("Observer poll status is invalid")
                row["last_error_at"] = previous_error.get("at")
                if fresh(row["last_error_at"], 75):
                    row["error"] = "Observer recorded a recent polling error"
            if not row["running"]:
                row["error"] = "Observer poll overdue"
            for run, task, home, discovered in db.execute(
                "SELECT run_id,task_id,source_home,discovered_at FROM runs ORDER BY seq DESC LIMIT ?", (MAX_RUNS,)):
                relative = original_path(home).relative_to(origin)
                if ".." in relative.parts or len(relative.parts) > 1 or run_id(original_path(home), task) != run:
                    raise ValueError("Observer run receipt identity or scope mismatch")
                row["runs"].append(dict(id=run, task=task, discovered=discovered))
            row["reports"] = db.execute("SELECT count(*) FROM reports").fetchone()[0]
            latest = db.execute(
                "SELECT id,run_id,request_id,sha256,record_sha256,packet FROM reports ORDER BY seq DESC LIMIT 1").fetchone()
            if latest:
                row["last_report"] = verified_report(latest)
    except UNAVAILABLE:
        row.update(error="Observer journal or receipt verification failed", running=False, runs=[], reports=None)
    return row


def configuration():
    file = os.environ.get("RSI_STUDIO_INSTANCES")
    config = read_json(Path(file).expanduser()) if file else {}
    if not isinstance(config, dict):
        raise ValueError("Studio instances must be a JSON object")
    studios, observers = config.get("studios", []), config.get("observers", [])
    if not isinstance(studios, list) or not isinstance(observers, list):
        raise ValueError("Studio and observer instances must be lists")
    ids = []
    for item in [*studios, *observers]:
        ids.append(item["id"])
        if not isinstance(item["id"], str) or not item["id"]:
            raise ValueError("Instance id must be a nonempty string")
    if len(ids) != len(set(ids)):
        raise ValueError("Duplicate instance id")
    for item in studios:
        if not Path(item["root"]).is_absolute() or (("url" in item) == ("socket" in item)):
            raise ValueError("Studio requires an absolute root and one URL or socket")
        if "url" in item:
            url = urlsplit(item["url"])
            if not url.hostname or url.scheme not in ("http", "https") or url.port == 0:
                raise ValueError("Studio HTTP endpoint is invalid")
        elif not Path(item["socket"]).is_absolute():
            raise ValueError("Studio socket requires an absolute path")
    for item in observers:
        if "standalone_root" in item and not Path(item["standalone_root"]).is_absolute():
            raise ValueError("Standalone Factory home must be an absolute path")
        if "container" not in item and (
            (("pid" in item) == ("pid_file" in item)) or
            ("pid" in item and (type(item["pid"]) is not int or item["pid"] <= 0)) or
            ("pid_file" in item and not Path(item["pid_file"]).is_absolute()) or
            not all(Path(item[key]).is_absolute() for key in ("root", "journal")) or
            ("mount" in item and not Path(item["mount"]).is_absolute())
        ):
            raise ValueError("Native observer requires a PID and absolute root and journal paths")
    return studios, observers


def topology(ops, *, configured_only=False):
    failures = {}
    try:
        studios, observers = configuration()
    except UNAVAILABLE:
        failures["configuration"] = "Studio instance configuration unreadable or invalid"
        studios, observers = [], []
    standalone = {item["id"]: Path(item["standalone_root"]) for item in observers if "standalone_root" in item}
    configured = [item for item in observers if "container" in item]
    names = [item["container"] for item in configured]
    containers, unavailable = (inspect_containers(names, discover=False) if configured_only and names
                               else ([], []) if configured_only else inspect_containers(names))
    for item in configured:
        if item["container"] in unavailable:
            failures["observer/" + item["id"]] = "Configured observer container could not be inspected"
    try:
        native = [] if configured_only else native_studios()
    except UNAVAILABLE:
        native = []
        if not studios and not containers:
            failures["processes"] = "Native Studio listeners could not be inspected"
    endpoints = {}
    for item in [*native, *docker_studios(containers), *studios]:
        if item.get("url"):
            url = urlsplit(item["url"])
            # Normalize equivalent loopback spellings when process, Docker and config identify the same listener.
            address = ("tcp", url.port or (443 if url.scheme == "https" else 80), url.path.rstrip("/"))
        else:
            address = ("unix", str(Path(item["socket"]).resolve()))
        endpoints[address] = item
    observers = [*docker_observers(containers, configured),
                 *(native_observer(item) for item in observers if "container" not in item)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        host_results = list(pool.map(studio_status, endpoints.values()))
        readers = list(pool.map(observation, observers))
    hosts = [row for item, row in zip(endpoints.values(), host_results) if row["active"] or not item.get("inferred")]
    for row in [*hosts, *readers]:
        if row.get("root") and ops.is_relative_to(Path(row["root"]).resolve()):
            raise ValueError("RSI_OPERATIONS_DIR must be outside Factory scheduler stores")
    for reader in readers:
        root = standalone.get(reader["service"])
        if root is None or reader["error"]:
            continue
        try:
            if (root.resolve(strict=True) != root or str(root) != reader["root"] or
                not reader["running"] or not reader["read_only"] or not reader.get("_report_source")):
                raise ValueError("Observer does not verify the configured standalone home")
            file = root / "factory.sqlite"
            task = scheduler_task(file, database_file_stamp(file), database_file_stamp(root / "factory.sqlite-wal"))
            run = run_id(reader["origin_root"], task) if task else None
            if not any(item["id"] == run for item in reader["runs"]):
                raise ValueError("Waiting for the standalone Factory task receipt")
            reader["standalone_run"] = run
            reader["_report_source"]["standalone_observer"] = reader["service"]
        except UNAVAILABLE:
            reader["error"] = "Standalone Factory home or matching observer task receipt unavailable"
    if not any(studio["active"] for studio in hosts) and not any(row.get("standalone_run") for row in readers):
        failures["studios"] = "No active Studio schedulers discovered"
    for row in hosts:
        matching = [reader for reader in readers if reader["root"] == row["root"]
                    and reader["origin_root"] == row["origin_root"] and reader["read_only"]
                    and reader["running"] and not reader["error"]]
        if row["runs"] is not None:
            seen = {run["id"] for reader in matching for run in reader["runs"]}
            row["matched"] = sum(run in seen for run in row["runs"])
            for failed in row["failed_runs"]:
                failed.update(studio=row["listener"], observed=failed["run"] in seen)
            if not matching:
                row["error"] = "Healthy read-only observer not found for Studio store"
            elif row["matched"] != len(row["runs"]):
                row["error"] = "Studio runs are awaiting verified observer receipts"
        if row["error"]:
            failures["studio/" + row["listener"]] = row["error"]
    for row in readers:
        if row["error"]:
            failures["observer/" + row["service"]] = row["error"]
    return hosts, readers, failures


def latest_event(db, event_type):
    return db.execute("SELECT id,payload FROM events WHERE type=? ORDER BY seq DESC LIMIT 1", (event_type,)).fetchone()


def source_map(ops, db):
    row = latest_event(db, "map_published")
    if not row:
        return None
    ref = json.loads(row[1])["ref"]
    if not SHA256.fullmatch(ref["sha256"]):
        raise ValueError("Invalid Factory map reference")
    bound = db.execute("SELECT sha256 FROM records WHERE id=?", (ref["id"],)).fetchone()
    content = (ops / "controller/artifacts" / (ref["sha256"] + ".json")).read_bytes()
    record = json.loads(content)
    if (bound != (ref["sha256"],) or hashlib.sha256(content).hexdigest() != ref["sha256"]
        or record["kind"] != "factory_map_snapshot" or record["id"] != ref["id"]):
        raise ValueError("Factory map verification failed")
    mapped = record["payload"]
    hits = Counter(finding["source"]["path"] for finding in mapped["findings"])
    return dict(ref=ref, created=mapped["created_at"], factory=mapped["factory_path"], scope=mapped["scope"],
                findings=len(mapped["findings"]), gaps=mapped["gaps"], readiness=mapped["readiness"], partial=mapped["partial"],
                questions=[dict(question=q["question"], findings=len(q["finding_ids"])) for q in mapped["question_reports"]],
                files=[dict(path=s["path"], findings=hits[s["path"]], sha256=s["sha256"]) for s in mapped["sources"]])


def controller_status(ops, failures):
    discover = ops / "orchestrator/discover"
    state = mapped = epoch = None
    try:
        with controller_snapshot(ops) as db:
            start = latest_event(db, "orchestration_start")
            if start and discover.is_file() and discover.stat().st_size <= 256:
                if discover.read_text(encoding="utf-8") == start[0]:
                    epoch = start[0]
            current = latest_event(db, "controller_state")
            if current:
                data = json.loads(current[1])
                budget = data.get("budget")
                state = dict(level=data["level"], workers=[], phases=[], budgetReady=True, allowance=None)
                if budget:
                    state.update(spent=budget["spent"], expires=budget["expires_at"],
                                 allowance=dict(id=budget["id"], tokens=budget["tokens"],
                                 active_mode=budget.get("budget_unit") == "codex_tokens", starts=budget.get("starts_at"),
                                 expires=budget["expires_at"], used=budget["spent"]["tokens"]))
            mapped = source_map(ops, db)
    except FileNotFoundError:
        if (ops / "controller/journal.sqlite").is_file():
            failures["controller"] = "Controller record or artifact unavailable"
    except UNAVAILABLE:
        failures["controller"] = "Controller snapshot or Factory map could not be verified"
    return epoch, state, mapped


def optional_json(file, failures=None, key=None):
    try:
        return read_json(file)
    except FileNotFoundError:
        return None
    except UNAVAILABLE:
        if failures is not None:
            failures[key] = "Published state could not be read"
        return None


def publish_status(ops, *, configured_only=False):
    failures = {}
    epoch, controller, mapped = controller_status(ops, failures)
    hosts, observers, discovery_failures = (topology(ops, configured_only=True) if configured_only
                                            else topology(ops))
    failures.update(discovery_failures)
    at = stamp()
    public = ops / "view"
    devices = studio_devices(hosts)
    verified_stores = {(host["root"], host["origin_root"]) for host in hosts if host["active"]}
    report_sources = {}
    for reader in observers:
        source = reader.pop("_report_source", None)
        if source and (reader.get("standalone_run") or (source["root"], source["origin_root"]) in verified_stores):
            report_sources[(source["root"], source["journal"])] = source
    previous_status = optional_json(public / "status.json")
    previous = previous_status.get("discovery", {}).get("failures", {}) if isinstance(previous_status, dict) else {}
    health = {
        key: dict(message=message, first=previous[key]["first"] if key in previous else at, last=at,
                  count=previous[key]["count"] + 1 if key in previous else 1)
        for key, message in failures.items()
    }
    worker = optional_json(ops / "orchestrator/status.json")
    if isinstance(worker, dict):
        # The workstation telemetry mirror reads this file directly. The cockpit
        # gets private receipt lineage from the separate operator-side worker file.
        worker.pop("reportHandoff", None)
    status = dict(at=at, host=socket.gethostname(), topology_epoch=epoch,
                  discovery=dict(healthy=not health, failures=health), studios=hosts, observers=observers,
                  controller=controller, orchestration=worker,
                  local_observer=optional_json(ops / "observer-state/latest.json"))
    failed = {}
    for host in hosts:
        for run in host.pop("failed_runs"):
            failed.setdefault(run["run"], run)
    status["failed_runs"] = sorted(failed.values(), key=lambda run: run["at"], reverse=True)[:8]
    resources, gpu, workers = pc_telemetry()
    status.update(resources=resources, gpu=gpu, workers=workers)
    if controller:
        controller["workers"] = workers
    if mapped:
        atomic_json(public / "map.json", mapped)
    if epoch:
        atomic_json(public / "report-sources.json", dict(epoch=epoch, discovered=at,
                         sources=[report_sources[key] for key in sorted(report_sources)]))
        atomic_json(public / "warmup-topology.json", dict(epoch=epoch, discovered=at, studios=hosts,
                                                        observers=observers, discovery=status["discovery"]))
    atomic_json(public / "studio-devices.json", dict(at=at, studios=devices))
    atomic_json(public / "status.json", status)
    return status


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["discover", "warmup-discover"], nargs="?")
    parser.add_argument("--once", action="store_true", help="Publish one status snapshot and exit")
    parser.add_argument("--configured-only", action="store_true",
                        help="Verify only configured Studio and observer instances")
    args = parser.parse_args()
    ops = operations_dir()
    while True:
        publish_status(ops, configured_only=args.configured_only)
        if args.once or args.command:
            return
        time.sleep(8)


if __name__ == "__main__":
    main()

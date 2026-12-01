"""Command line for Spark Agent operations. See deploy/lab_agent/README.md."""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import signal
import stat
import sys
import threading
from pathlib import Path

from .assets import AssetCache
from .client import Client
from .docker_backend import DockerBackend
from .evidence import Evidence
from .journal import Journal, check_name
from .policy import Policy
from .receiver import FixtureReceiver
from .service import SparkAgent, host_lock, verify_received_report
from .transport import ControlServer, MAX_BODY, decode


def load(path):
    with Path(path).open("rb") as src:
        data = src.read(MAX_BODY + 1)
    if len(data) > MAX_BODY:
        raise ValueError("Configuration or request exceeds one MiB")
    return decode(data)


def secret(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
            raise PermissionError("Credentials require a private regular file (0600 or 0400)")
        token = stream.read(257).strip().decode("ascii")
    if not re.fullmatch(r"[A-Za-z0-9]{32,128}", token):
        raise ValueError("Invalid credential file")
    return token


def configuration(args):
    cfg = load(args.config)
    if cfg["schema"] != "spark-agent.operator/1":
        raise ValueError("Unsupported operator configuration")
    paths = {k: Path(v) for k, v in cfg["paths"].items()}
    required = {"journal", "cache", "source", "spool", "scratch", "lock"}
    if set(paths) != required or any(not p.is_absolute() or p != p.resolve() for p in paths.values()):
        raise ValueError("Configure six absolute host paths without symlinks")
    for a in paths:
        for b in paths:
            if a != b and paths[a].is_relative_to(paths[b]):
                raise ValueError("Journal, cache, input source, spool, scratch and lock must be separate")
    if type(cfg["reserve_bytes"]) is not int or cfg["reserve_bytes"] < 1:
        raise ValueError("Positive reserve_bytes required")
    return cfg, paths


def serve(agent, port, secrets, *, mailbox_binding=None):
    stop = agent.stopping
    mailbox_thread = None
    if mailbox_binding is not None:
        from .muk_worker import bound_worker, follow

        mailbox_worker = bound_worker(agent, mailbox_binding)
        mailbox_thread = threading.Thread(
            target=follow, args=(mailbox_worker, mailbox_binding["request_id"], stop), name="factory-mailbox"
        )
    agent.reconcile()
    with ControlServer(port, agent, secrets) as server:
        server.timeout = 0.5

        def worker():
            while not stop.is_set():
                try:
                    if not agent.once():
                        stop.wait(0.5)
                except Exception as exc:
                    agent.journal.quarantine(f"Worker stopped: {type(exc).__name__}")
                    print(f"Worker quarantined: {type(exc).__name__}", file=sys.stderr, flush=True)
                    return

        thread = threading.Thread(target=worker, name="spark-worker")
        thread.start()
        if mailbox_thread:
            mailbox_thread.start()

        def shutdown(*unused):
            stop.set()
            job = agent.journal.active()
            if job:
                agent.journal.cancel(job["attempt_id"])

        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, shutdown)
        print(f"Lab Agent listening on 127.0.0.1:{server.server_port}", file=sys.stderr, flush=True)
        try:
            while not stop.is_set():
                server.handle_request()
        finally:
            shutdown()
            thread.join()
            if mailbox_thread:
                mailbox_thread.join()


def run(args):
    op = args.operation
    if op == "docker-access":
        from .docker_access import inspect_access

        return inspect_access(args.service_user, args.image)
    if op in {
        "submit",
        "status",
        "cancel",
        "events",
        "ack-events",
        "transfers",
        "report",
        "export",
        "ack",
        "capabilities",
    }:
        client = Client(args.port, secret(args.token_file))
        if op == "submit":
            return client.json("jobs", load(args.file))
        if op == "capabilities":
            return client.json("capabilities")
        base = "jobs/" + check_name(args.attempt)
        if op == "export":
            job = client.json(base)
            manifest = client.json(base + "/manifest")
            from .evidence import manifest_digest

            if manifest_digest(manifest) != job["manifest_sha256"]:
                raise ValueError("Manifest differs from sealed journal digest")
            approved = load(args.request_file)
            if approved != job["request"] or approved["attempt_id"] != args.attempt:
                raise ValueError("Remote package differs from receiver copy")
            receiver = FixtureReceiver(args.dest, max_bytes=approved["budgets"]["evidence_bytes"])
            return receiver.receive(
                args.attempt,
                manifest,
                client.artifact,
                verify_report=lambda report: verify_received_report(
                    approved, report, manifest, receiver.objects
                ),
            )
        if op == "report":
            return client.json(base + "/files/report.json")
        if op == "transfers":
            return client.json(base + "/transfers")
        if op == "status":
            return client.json(base)
        if op == "cancel":
            return client.json(base + "/cancel", {})
        if op == "events":
            return client.json(base + f"/events?after={args.after}")
        if op == "ack-events":
            return client.json(base + "/ack-events", {"seq": args.seq})
        ack = load(args.file)
        result = client.json(base + "/ack", ack)
        if args.receiver:
            FixtureReceiver(args.receiver).mark_delivered(ack)
        return result
    cfg, paths = configuration(args)
    backend_type = DockerBackend
    if cfg.get("docker", {}).get("mode") == "infrastructure-probe":
        from .docker_probe import DockerProbeBackend

        backend_type = DockerProbeBackend
    if op == "doctor":
        backend = backend_type(cfg)
        return {
            "schema": "spark-agent.doctor/1",
            "architecture": platform.machine(),
            "backend": backend.doctor(),
            "journal_exists": paths["journal"].is_file(),
            "paths": {k: str(v) for k, v in paths.items()},
            "gpu_probe_performed": False,
        }
    if op == "init":
        if not args.confirm_empty:
            raise ValueError("Fresh provision only: confirm the target is empty and reconciled")
        for name in ("cache", "spool", "scratch"):
            if paths[name].exists() and any(paths[name].iterdir()):
                raise ValueError("Previous state found. Restore or investigate before provisioning.")
        paths["lock"].parent.mkdir(parents=True, exist_ok=True)
        with host_lock(paths["lock"]):
            if backend_type(cfg).ownership_inventory():
                raise ValueError("Existing runtime resources: reconcile them before initialization")
            Journal.initialize(paths["journal"], cfg["target"])
            for name in ("cache", "spool", "scratch"):
                paths[name].mkdir(parents=True, exist_ok=True, mode=0o700)
        return {"initialized": True}
    journal = Journal(paths["journal"], cfg["target"])
    if op == "retire":
        Evidence(paths["spool"]).retire(journal, args.attempt)
        return {"retired": args.attempt}
    if op == "record-loss":
        with host_lock(paths["lock"]):
            journal.record_loss(args.attempt, operator=args.operator, reason=args.reason)
        return {"audited_loss": args.attempt}
    if op == "backup":
        journal.backup(Path(args.dest))
        return {"backed_up": True}
    cache = AssetCache(paths["cache"], paths["source"])
    if op == "stage":
        return {
            "staged": cache.stage(
                load(args.file),
                max_bytes=args.max_bytes,
                timeout_seconds=args.timeout_seconds,
                min_free_bytes=cfg["reserve_bytes"],
            )
        }
    if op == "evict":
        cache.evict(args.digest)
        return {"evicted": args.digest}
    with host_lock(paths["lock"]):
        agent = SparkAgent(
            journal,
            cache,
            Evidence(paths["spool"]),
            Policy(cfg, cache),
            backend_type(cfg),
            paths["spool"],
            cfg["reserve_bytes"],
            paths["scratch"],
        )
        if op == "reconcile":
            agent.verify_spool_inventory()
            backend = agent.backend
            state = journal.readiness()
            if (
                not backend.doctor()["ready"]
                or backend.ownership_inventory()
                or any(paths["scratch"].iterdir())
            ):
                raise ValueError("Preflight, scratch or Docker inventory still requires reconciliation")
            if shutil.disk_usage(paths["spool"]).free < cfg["reserve_bytes"]:
                raise ValueError("Insufficient spool headroom")
            # Lost index or unknown pins require restoration before manual release.
            pins = cache.pin_owners()
            for owner in pins:
                journal.get(owner)
            if state["ready"]:
                # A declined pre-admission cleanup can quarantine only the Manager's lease.
                journal.verify_idle_generation(args.generation)
                if pins:
                    raise ValueError("Already-ready target still has attempt-owned cache pins")
                return state
            unresolved = []
            if state["attempt_id"]:
                unresolved = [r for r in journal.resources(state["attempt_id"]) if r["state"] != "removed"]
                # Scratch is already verified empty. An empty label inventory alone cannot prove
                # that each recorded Docker object is gone if the operator profile has changed.
                backend.verify_resources_absent([r for r in unresolved if r["kind"] != "scratch"])
            journal.release_quarantine(args.generation, args.reason, verified_absent=unresolved,
                                       release_pins=cache.release)
            return journal.readiness()
        serve(
            agent,
            cfg["port"],
            {k: secret(v) for k, v in cfg["credential_files"].items()},
            mailbox_binding=load(args.mailbox_binding) if args.mailbox_binding else None,
        )
    return {"stopped": True}


def main(argv=None):
    p = argparse.ArgumentParser(prog="python -m jiuwenswarm.lab_agent")
    p.add_argument("--config", default="/etc/jiuwenswarm-lab/operator.json")
    p.add_argument("--port", type=int, default=8179, help="Local or SSH-forwarded Agent control port")
    p.add_argument("--token-file", help="Private file holding the credential for this operation")
    commands = p.add_subparsers(dest="operation", required=True)
    access = commands.add_parser("docker-access", help="Read-only local socket and identity inventory")
    access.add_argument("--service-user", default="spark-lab")
    access.add_argument("--image", help="Optional approved local image ID or repository digest")
    for op in [
        "doctor",
        "init",
        "serve",
        "stage",
        "evict",
        "backup",
        "submit",
        "capabilities",
        "status",
        "cancel",
        "events",
        "ack-events",
        "transfers",
        "report",
        "export",
        "ack",
        "retire",
        "record-loss",
        "reconcile",
    ]:
        c = commands.add_parser(op)
        if op == "serve":
            c.add_argument("--mailbox-binding", help="Operator binding for one pinned Muk factory request")
        if op == "reconcile":
            c.add_argument("--generation", required=True, type=int)
            c.add_argument(
                "--reason", required=True, help="Operator record of independent physical inspection"
            )
        if op == "init":
            c.add_argument("--confirm-empty", action="store_true")
        if op in {
            "status",
            "events",
            "transfers",
            "report",
            "export",
            "ack",
            "cancel",
            "ack-events",
            "retire",
            "record-loss",
        }:
            c.add_argument("attempt")
        if op == "export":
            c.add_argument("--request-file", required=True)
        if op == "ack":
            c.add_argument(
                "--receiver", help="Mark the persisted fixture ACK as delivered in this receiver directory"
            )
        if op == "record-loss":
            c.add_argument("--operator", required=True)
            c.add_argument("--reason", required=True)
        if op in {"stage", "submit", "ack"}:
            c.add_argument("file")
        if op in {"backup", "export"}:
            c.add_argument("dest")
        if op == "stage":
            c.add_argument("--max-bytes", required=True, type=int)
            c.add_argument("--timeout-seconds", required=True, type=int)
        if op == "evict":
            c.add_argument("digest")
        if op == "events":
            c.add_argument("--after", type=int, default=0)
        if op == "ack-events":
            c.add_argument("seq", type=int)
    args = p.parse_args(argv)
    try:
        print(json.dumps(run(args), indent=2, ensure_ascii=False, allow_nan=False, default=str))
    except (ValueError, OSError, RuntimeError, KeyError, TypeError) as exc:
        p.exit(1, f"{p.prog}: {exc}\n")


if __name__ == "__main__":
    main()

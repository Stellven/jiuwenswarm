"""Offline protocol exercise. Synthetic output; no Docker, model, GPU, or live grant."""

from __future__ import annotations

import argparse
import json
import secrets
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from jiuwenswarm.lab_agent.adapters import catalog, score_case
from jiuwenswarm.lab_agent.assets import AssetCache, digest
from jiuwenswarm.lab_agent.client import Client
from jiuwenswarm.lab_agent.evidence import Evidence
from jiuwenswarm.lab_agent.journal import Journal
from jiuwenswarm.lab_agent.policy import Policy
from jiuwenswarm.lab_agent.receiver import FixtureReceiver
from jiuwenswarm.lab_agent.service import SparkAgent, verify_received_report
from jiuwenswarm.lab_agent.transport import ControlServer
from .examples.make_fixture import fixture


class FixtureBackend:
    """Exercise the production protocol and storage with deterministic fixture bytes."""

    launches = 0

    def catalog(self, *, deadline=None):
        specs = catalog()
        specs["smoke"].update(available=True, reason="offline fixture only")
        return specs

    def doctor(self, *, deadline=None):
        return {"ready": True, "backend": "offline-fixture", "gpu_probed": False}

    def ownership_inventory(self, *, deadline=None):
        return []

    def execute(self, request, assets, directory, **callbacks):
        self.launches += 1
        phase = callbacks["phase"]
        case = request["cases"][0]
        phase("case")
        rawdir = directory / case["arm"] / case["id"]
        rawdir.mkdir(parents=True)
        (rawdir / "response.json").write_text(
            json.dumps(
                {
                    "source": "synthetic offline fixture",
                    "request": {"prompt": "Return OK", "n_predict": 4},
                    "response": {
                        "content": "OK",
                        "tokens_evaluated": 2,
                        "tokens_predicted": 1,
                        "truncated": False,
                    },
                    "latency_s": 0.125,
                }
            )
        )
        sample = "2026-01-01T00:00:00+00:00"
        observed, checks = score_case(request, case, directory, sample, "2026-01-01T00:00:00.125000+00:00")
        for row in observed + checks:
            callbacks["observation"](row)
        return {
            "execution_outcome": "completed",
            "observations": observed,
            "checks": checks,
            "runtime": {"backend": "offline-fixture", "measurements": "synthetic"},
        }

    def cleanup(self, request, rows, directory, *, obtained=None):
        return {"cleanup_status": "clean", "machine_readiness": "ready", "backend": "offline-fixture"}


def setup(root, backend):
    req, cfg = fixture(root / "examples")
    cfg["grants"][req["authorization"]]["expires_at"] = (
        datetime.now(timezone.utc) + timedelta(days=1)
    ).isoformat()
    cache = AssetCache(root / "cache", root / "examples" / "inputs")
    for kind in ("model", "tokenizer", "chat_template"):
        cache.stage(json.loads((root / "examples" / f"{kind}.json").read_bytes()), max_bytes=4096)
    journal = Journal.initialize(root / "state" / "agent.sqlite3", cfg["target"])
    spool = root / "spool"
    agent = SparkAgent(
        journal, cache, Evidence(spool), Policy(cfg, cache), backend, spool, 1024, root / "scratch"
    )
    return req, cfg, agent


def run(root):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=False)
    backend = FixtureBackend()
    request, cfg, agent = setup(root, backend)
    tokens = {r: secrets.token_hex(32) for r in ("control", "reader", "receipt")}
    with ControlServer(0, agent, tokens) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        clients = {r: Client(server.server_port, t) for r, t in tokens.items()}
        try:
            agent.reconcile()
            for i in (1, 2):
                req = {
                    **request,
                    "attempt_id": f"offline-attempt-{i}",
                    "request_id": f"offline-request-{i}",
                    "idempotency_key": f"fixture-dispatch-{i}",
                    "authorization": f"fixture-grant-{i}",
                }
                cfg["grants"][req["authorization"]] = {
                    **cfg["grants"][request["authorization"]],
                    "request_sha256": digest(req),
                }
                submit = clients["control"].json("jobs", req)
                clients["control"].json("jobs", req)
                agent.once()
                base = "jobs/" + req["attempt_id"]
                manifest = clients["reader"].json(base + "/manifest")
                receiver = FixtureReceiver(root / "fixture-receiver")
                ack = receiver.receive(
                    req["attempt_id"],
                    manifest,
                    clients["reader"].artifact,
                    verify_report=lambda r: verify_received_report(req, r, manifest, receiver.objects),
                )
                job = clients["receipt"].json(base + "/ack", ack)
                receiver.mark_delivered(ack)
                assert (
                    job["receipt_sha256"] == ack["receipt_sha256"] and job["execution_outcome"] == "completed"
                )
                print(f"{submit['attempt_id']}  {job['execution_outcome']}  ACK {ack['receipt_sha256']}")
            assert backend.launches == 2
        finally:
            server.shutdown()
            thread.join()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("new_directory")
    run(parser.parse_args().new_directory)

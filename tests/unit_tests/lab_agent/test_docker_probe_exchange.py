"""Actual Spark service and pinned Muk HTTP custody, with only Docker CLI calls replaced."""

import hashlib
import importlib.util
import json
from pathlib import Path
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch

docker_spec = importlib.util.spec_from_file_location(
    "probe_fake_cli", Path(__file__).with_name("fake_docker_cli.py")
)
docker = importlib.util.module_from_spec(docker_spec)
docker_spec.loader.exec_module(docker)


@unittest.skipUnless(
    importlib.util.find_spec("jiuwenswarm.factory"),
    "run deploy/lab_agent/test_muk_integration.sh",
)
class DockerExchangeTests(unittest.TestCase):
    def setUp(self):
        from deploy.lab_agent import docker_probe_roundtrip as exchange

        self.exchange = exchange
        private = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = private / "fake-docker"
        self.image = docker.initialize(self.state)
        self.command = docker.agent_command(self.state)
        self.root = private / "roundtrip"

    def calls(self, kind):
        rows = [
            json.loads(line)
            for line in (self.state / "commands.jsonl").read_text().splitlines()
        ]
        return [row for row in rows if row[:2] == ["container", kind] or row[0] == kind]

    def test_two_fresh_workspaces_registered_workload_and_http_receipts(self):
        from jiuwenswarm.lab_agent.probe_contract import OUTPUT_BYTES

        attempts = self.exchange.run(
            self.root, self.image, self.command, docker_evidence="simulated Docker CLI"
        )
        self.assertEqual(len(self.calls("start")), 2)
        self.assertEqual(len(self.calls("create")), 2)
        self.assertEqual(len(self.calls("rm")), 2)
        self.assertEqual(list((self.state / "containers").iterdir()), [])
        self.assertEqual(list((self.root / "spark/scratch").iterdir()), [])
        for i, entry in enumerate(attempts, 1):
            self.assertEqual(Path(entry["output"]["path"]).read_bytes(), OUTPUT_BYTES)
            self.assertEqual(
                entry["output"]["sha256"], hashlib.sha256(OUTPUT_BYTES).hexdigest()
            )
            self.assertEqual(
                json.loads((self.root / f"result-{i}.json").read_bytes()), entry
            )
            self.assertEqual(len(entry["ack"]["receipt_sha256"]), 64)
            self.assertTrue(entry["attachment_count"] > 3)
            report = json.loads(Path(entry["report"]).read_bytes())
            self.assertEqual(
                [row["value"] for row in report["observations"]], [len(OUTPUT_BYTES)]
            )
            raw = Path(entry["report"]).parent
            files = [f for f in raw.rglob("*") if f.is_file()]
            self.assertTrue(
                any(
                    f.name == "stdout.log" and b"probe stdout" in f.read_bytes().lower()
                    for f in files
                )
            )
            self.assertTrue(
                any(
                    f.name == "stderr.log" and b"probe stderr" in f.read_bytes().lower()
                    for f in files
                )
            )
            self.assertTrue(
                all(
                    "--gpus" not in row and "docker.sock" not in str(row)
                    for row in self.calls("create")
                )
            )

    def test_manager_can_cancel_while_container_runs_and_receive_the_failure_evidence(
        self,
    ):
        from deploy.lab_agent.mailbox_fixture import mailbox_peers

        cfg, input_id = self.exchange.provision(self.root, self.image, self.command)
        (self.state / "mode").write_text("hang")
        sent = threading.Event()

        def cancel_after_start(manager, task_id, rid, journal, attempt, service):
            if not sent.is_set() and any(
                row["kind"] == "container" and row["state"] == "started"
                for row in journal.resources(attempt)
            ):
                manager.cancel(
                    task_id, rid, "cancel CPU lifecycle test after Docker start"
                )
                sent.set()

        with mailbox_peers(self.root) as (manager, lab):
            result = self.exchange.attempt_roundtrip(
                self.root,
                manager,
                lab,
                cfg,
                input_id,
                1,
                self.command,
                on_poll=cancel_after_start,
            )
            kinds = [
                m["type"]
                for m in manager.mailbox.thread(result["request_id"])["messages"]
            ]
        self.assertTrue(sent.is_set())
        self.assertLess(kinds.index("cancel"), kinds.index("report"))
        self.assertEqual(result["execution_outcome"], "cancelled")
        self.assertEqual(result["cleanup_status"], "clean")
        self.assertEqual(result["machine_readiness"], "ready")
        self.assertIsNone(result["output"])
        self.assertEqual(len(self.calls("start")), 1)
        self.assertEqual(len(self.calls("stop")), 1)
        self.assertEqual(len(self.calls("rm")), 1)
        self.assertTrue(Path(result["manager_custody"]).is_file())

    def test_upload_outage_and_lost_post_reply_recover_without_reexecution(self):
        from deploy.lab_agent.mailbox_fixture import mailbox_peers
        from jiuwenswarm.factory.lab_http import _Handler
        from jiuwenswarm.lab_agent.probe_contract import OUTPUT_BYTES

        # A local config digest with no RepoDigests must work through Muk's sealed release too.
        cfg, input_id = self.exchange.provision(
            self.root, docker.IMAGE_ID, self.command
        )
        blocked, checked, dropped = (
            threading.Event(),
            threading.Event(),
            threading.Event(),
        )
        route, send = _Handler._handle, _Handler._send

        def interrupt_upload(handler, method):
            if method == "PUT" and "/files/" in handler.path and not checked.is_set():
                blocked.set()
                handler._drain()
                return handler._error(503, "temporary evidence-store outage")
            return route(handler, method)

        def lose_reply(handler, status, value=None, headers=None):
            if status == 201 and value.get("type") == "report" and not dropped.is_set():
                dropped.set()
                handler.close_connection = True
                handler.connection.shutdown(socket.SHUT_RDWR)
                return
            return send(handler, status, value, headers)

        def check_local_before_receiver(
            manager, task_id, rid, journal, attempt, service
        ):
            if blocked.is_set() and not checked.is_set():
                self.assertIsNone(journal.get(attempt)["receipt_sha256"])
                self.assertNotEqual(manager.mailbox.thread(rid)["state"], "reported")
                self.assertEqual(
                    (
                        self.root
                        / "spark/spool"
                        / attempt
                        / "probe/docker-probe/output.txt"
                    ).read_bytes(),
                    OUTPUT_BYTES,
                )
                self.assertEqual(list((self.state / "containers").iterdir()), [])
                self.assertEqual(len(self.calls("start")), 1)
                checked.set()

        with (
            mailbox_peers(self.root) as (manager, lab),
            patch.object(_Handler, "_handle", interrupt_upload),
            patch.object(_Handler, "_send", lose_reply),
        ):
            result = self.exchange.attempt_roundtrip(
                self.root,
                manager,
                lab,
                cfg,
                input_id,
                1,
                self.command,
                on_poll=check_local_before_receiver,
            )
            self.exchange.verify_success(result, cfg)
            thread = manager.mailbox.thread(result["request_id"])
            kinds = [message["type"] for message in thread["messages"]]
            for kind in ("request", "accepted", "report", "question", "answer"):
                self.assertEqual(kinds.count(kind), 1, kinds)
        self.assertTrue(checked.is_set() and dropped.is_set())
        self.assertEqual(len(self.calls("start")), 1)

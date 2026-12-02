"""Exercise the v0.4 browser entry point through its loopback HTTP API."""

import hashlib
import http.client
from http.server import ThreadingHTTPServer
import importlib.util
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch


@unittest.skipUnless(
    importlib.util.find_spec("jiuwenswarm.factory")
    and importlib.util.find_spec("jiuwenswarm.factory.lab_control"),
    "requires lab-manager-v04",
)
class ControlBrowserTests(unittest.TestCase):
    def test_viewers_default_to_5175_and_honor_an_explicit_port(self):
        from deploy.lab_agent import serve_mailbox_demo as demo

        with tempfile.TemporaryDirectory() as directory:
            for arguments, expected in (([], 5175), (["--control"], 5175), (["--port", "0"], 0)):
                with (
                    self.subTest(arguments=arguments),
                    patch("sys.argv", ["serve_mailbox_demo", "--runs-dir", directory, *arguments]),
                    patch.object(demo, "ThreadingHTTPServer") as server,
                    patch.object(demo.os, "umask"),
                    patch("builtins.print"),
                ):
                    demo.main()
                    server.assert_called_once_with(("127.0.0.1", expected), demo.Handler)

    def test_start_two_probes_and_display_the_managers_verified_evidence(self):
        from deploy.lab_agent.serve_mailbox_demo import Handler, Runs

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Handler))
        server.runs = Runs(root, control=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

        def request(method):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                if method == "POST":
                    conn.request(
                        method, "/api/run", body=b"{}", headers={"Content-Type": "application/json"}
                    )
                else:
                    conn.request(method, "/api/run")
                response = conn.getresponse()
                return response.status, json.loads(response.read())
            finally:
                conn.close()

        status, initial = request("GET")
        self.assertEqual((status, initial["status"]), (200, "idle"))
        status, started = request("POST")
        self.assertEqual((status, started["status"]), (202, "running"))
        self.assertEqual(request("POST")[0], 409)

        deadline = time.monotonic() + 120
        while True:
            status, latest = request("GET")
            self.assertEqual(status, 200)
            self.assertEqual(latest["run_id"], started["run_id"])
            if latest["status"] != "running":
                break
            self.assertLess(time.monotonic(), deadline, "Browser fixture did not complete")
            time.sleep(0.2)
        self.assertEqual(latest["status"], "completed", latest["error"])
        events = latest["events"]
        self.assertEqual([e["seq"] for e in events], list(range(1, 9)))
        self.assertEqual(
            [e["stage"] for e in events],
            ["dispatch", "agent_report", "manager_receipt", "cleanup"] * 2,
        )

        directory = root / latest["run_id"]
        summary = json.loads((directory / "summary.json").read_bytes())
        self.assertEqual(summary["transport"], "authenticated loopback HTTP")
        self.assertEqual(summary["docker_boundary"], "simulated Docker CLI")
        self.assertEqual(len(summary["attempts"]), 2)
        artifact_root = directory / "exchange" / "factory" / "artifacts"
        verdicts = ["inconclusive", "screening_pass"]
        receipts = []
        for number, attempt in enumerate(summary["attempts"], start=1):
            with self.subTest(number=number):
                result = json.loads(Path(attempt["result"]).read_bytes())
                exchange = result["exchange"]
                details = [e["detail"] for e in events[(number - 1) * 4 : number * 4]]
                self.assertEqual([d["number"] for d in details], [number] * 4)
                dispatch, report, receipt, cleanup = details
                self.assertEqual(dispatch["request_id"], attempt["request_id"])
                self.assertEqual(dispatch["run_id"], attempt["run_id"])
                self.assertEqual(dispatch["package_id"], result["dispatch"]["package_id"])
                self.assertEqual(dispatch["input"], "spark lab docker probe\n")
                self.assertEqual(report["attempt_id"], exchange["attempt_id"])
                self.assertEqual(report["execution_outcome"], "completed")
                self.assertEqual(report["cleanup_status"], "clean")
                self.assertEqual(
                    {(r["kind"], r["state"]) for r in report["resources"]},
                    {("scratch", "removed"), ("container", "removed")},
                )
                manager_output = Path(exchange["output"]["manager_path"]).read_bytes()
                self.assertEqual(report["output"].encode(), manager_output)
                self.assertEqual(cleanup["target_state"], "ready")
                self.assertEqual(receipt["acceptance_verdict"], verdicts[number - 1])
                self.assertEqual(receipt["comparison_mode"], result["feedback"]["comparison_mode"])
                self.assertEqual(receipt["receipt_sha256"], exchange["ack"]["receipt_sha256"])
                self.assertEqual(receipt["manifest_sha256"], exchange["ack"]["manifest_sha256"])
                receipts.append(receipt["receipt_sha256"])
                self.assertEqual(receipt["attachment_count"], 9)
                attachments = receipt["attachments"]
                self.assertEqual(len({attachment["name"] for attachment in attachments}), 9)
                for attachment in attachments:
                    digest = attachment["sha256"]
                    contents = (artifact_root / digest[:2] / digest).read_bytes()
                    self.assertEqual(hashlib.sha256(contents).hexdigest(), digest)
                    self.assertEqual(len(contents), attachment["size"])
        self.assertEqual(len(set(receipts)), 2)
        response_json = json.dumps(latest)
        keys = list(directory.rglob("*.key"))
        self.assertTrue(keys)
        for key in keys:
            self.assertFalse(
                key.read_text().strip() in response_json, "API exposed a private service credential"
            )

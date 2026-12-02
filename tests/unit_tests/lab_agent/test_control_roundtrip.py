"""v0.4 control-plane integration with the working-tree Spark service and isolated HTTP peers."""

import copy
import hashlib
import importlib.util
import json
import runpy
import shutil
import subprocess
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


@unittest.skipUnless(
    importlib.util.find_spec("jiuwenswarm.factory")
    and importlib.util.find_spec("jiuwenswarm.factory.lab_control"),
    "requires lab-manager-v04",
)
class SparkControlRoundtripTests(unittest.TestCase):
    def test_live_qualification_requires_verified_daemon_and_image_before_provisioning(self):
        from deploy.lab_agent.control_roundtrip import live_probe

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        dest = root / "evidence"
        pin = "sha256:" + "a" * 64
        for access in (
            {"daemon_access": False, "image": None, "errors": ["socket denied"]},
            {"daemon_access": True, "image": None, "errors": ["image unavailable"]},
            {"daemon_access": True, "image": {"os": "linux", "architecture": "amd64", "declares_volumes": False}},
            {"daemon_access": True, "image": {"os": "linux", "architecture": "arm64", "declares_volumes": True}},
        ):
            with (self.subTest(access=access),
                  patch("platform.system", return_value="Linux"),
                  patch("platform.machine", return_value="aarch64"),
                  patch("os.geteuid", return_value=1000),
                  patch("jiuwenswarm.lab_agent.docker_access.inspect_access", return_value=access) as inspect,
                  self.assertRaises(ValueError)):
                live_probe(dest, pin, root / "host.lock")
            inspect.assert_called_once_with(image=pin)
            self.assertFalse(dest.exists())

    def test_qualification_cannot_provision_while_another_worker_holds_the_host_lock(self):
        from deploy.lab_agent.docker_probe_roundtrip import provision
        from jiuwenswarm.lab_agent.docker_backend import LABEL
        from jiuwenswarm.lab_agent.service import host_lock

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        helper = runpy.run_path(str(Path(__file__).with_name("fake_docker_cli.py")))
        daemon = root / "daemon"
        pin = helper["initialize"](daemon)
        shared_lock = root / "physical-target.lock"
        dest = root / "evidence"
        with host_lock(shared_lock), self.assertRaises(subprocess.CalledProcessError):
            provision(dest, pin, helper["agent_command"](daemon), host_lock_path=shared_lock)
        config = json.loads((dest / "operator-init.json").read_bytes())
        self.assertEqual(config["paths"]["lock"], str(shared_lock))
        self.assertFalse(Path(config["paths"]["journal"]).exists())
        self.assertFalse(any((daemon / "containers").iterdir()))
        # A new evidence directory must still notice a leftover from a previous qualification.
        leftover = {"Id": "a" * 64, "Config": {"Labels": {LABEL + ".owner": config["docker"]["owner"]}}}
        (daemon / "containers" / "leftover.json").write_text(json.dumps(leftover))
        next_dest = root / "later"
        with self.assertRaises(subprocess.CalledProcessError):
            provision(next_dest, pin, helper["agent_command"](daemon), host_lock_path=shared_lock)
        self.assertFalse((next_dest / "spark" / "journal" / "agent.sqlite3").exists())

    def test_two_dispatches_get_distinct_receipts_and_a_real_historical_comparison(
        self,
    ):
        from deploy.lab_agent.control_roundtrip import fixture
        from jiuwenswarm.lab_agent.probe_contract import OUTPUT_BYTES

        dest = Path(self.enterContext(tempfile.TemporaryDirectory())) / "evidence"
        summary = fixture(dest)
        self.assertEqual(summary["docker_boundary"], "simulated Docker CLI")
        first, second = [
            json.loads(Path(row["result"]).read_bytes()) for row in summary["attempts"]
        ]
        self.assertNotEqual(
            first["dispatch"]["request_id"], second["dispatch"]["request_id"]
        )
        self.assertNotEqual(first["dispatch"]["run_id"], second["dispatch"]["run_id"])
        self.assertNotEqual(
            first["exchange"]["ack"]["receipt_sha256"],
            second["exchange"]["ack"]["receipt_sha256"],
        )
        self.assertEqual(first["feedback"]["comparison_mode"], "none")
        self.assertEqual(second["feedback"]["acceptance_verdict"], "screening_pass")
        self.assertEqual(
            second["feedback"]["baseline_deltas"][
                "output_bytes/all/docker-probe/probe"
            ]["base"],
            len(OUTPUT_BYTES),
        )
        for record in (first, second):
            exchange = record["exchange"]
            self.assertEqual(
                Path(exchange["output"]["manager_path"]).read_bytes(), OUTPUT_BYTES
            )
            stored = json.loads(Path(exchange["manager_report"]).read_bytes())
            evidence = next(
                row for row in stored["files"] if row["name"] == "control-evidence.json"
            )
            self.assertIn(
                evidence["sha256"],
                [ref["sha256"] for ref in record["feedback"]["artifact_refs"]],
            )
            digest = evidence["sha256"]
            persisted = (
                dest / "exchange" / "factory" / "artifacts" / digest[:2] / digest
            )
            self.assertEqual(hashlib.sha256(persisted.read_bytes()).hexdigest(), digest)
            control_evidence = json.loads(persisted.read_bytes())
            self.assertEqual(control_evidence["run_id"], record["dispatch"]["run_id"])
            self.assertEqual(control_evidence["paired_samples"], [])
            self.assertGreater(
                record["feedback"]["telemetry"]["agent_rss_bytes"]["value"], 0
            )
            self.assertEqual(
                stored["body"]["results"][0]["samples"], [len(OUTPUT_BYTES)]
            )
            self.assertEqual(record["cleanup"]["target"]["state"], "ready")
            self.assertIsNone(record["cleanup"]["target"]["run_id"])
        self.assertFalse(list((dest / "simulated-docker" / "containers").iterdir()))
        self.assertFalse(list((dest / "exchange" / "spark" / "scratch").iterdir()))

    def test_missing_output_reaches_control_and_cannot_pass_screening(self):
        feedback = self.unsuccessful_exchange("missing")
        self.assertEqual(feedback["failure_class"], "smoke_failed")
        self.assertEqual(feedback["acceptance_verdict"], "fail")

    def test_native_telemetry_missing_from_envelope_yields_reconcilable_invalid_report(self):
        from jiuwenswarm.factory.lab_mailbox import Mailbox
        from jiuwenswarm.lab_agent.control_evidence import SAMPLE

        self.open_probe("normal")
        post = Mailbox.post

        def omit_sample(mailbox, rid, sender, kind, body=None, files=()):
            if sender == "lab" and kind == "report":
                ref = next(row for row in files if row["name"] == "spark-manifest.json")
                manifest = json.loads(mailbox.file_path(rid, ref).read_bytes())
                sample = next(row for row in manifest["artifacts"] if row["name"] == SAMPLE)
                files = [row for row in files if row["sha256"] != sample["sha256"]]
                body = dict(body, files=files)
            return post(mailbox, rid, sender, kind, body, files)

        with patch.object(Mailbox, "post", omit_sample):
            with self.assertRaisesRegex(ValueError, "Native control telemetry is missing"):
                self.run_probe()
        self.assertIn("Native control telemetry is missing", " ".join(self.collection["problems"]))
        self.assert_invalid_cleanup_recoverable()

    def test_manager_cancellation_returns_inconclusive_feedback(self):
        feedback = self.unsuccessful_exchange("hang")
        self.assertEqual(feedback["failure_class"], "none")
        self.assertEqual(feedback["acceptance_verdict"], "inconclusive")

    def test_interrupted_control_collection_keeps_the_lease_and_retries_the_same_report(self):
        from deploy.lab_agent.control_roundtrip import accepted
        from jiuwenswarm.factory.lab_http import RemoteError
        from jiuwenswarm.factory.store import NotFound

        self.open_probe("normal")
        outage_observed = []

        def interrupt_collection(manager, task_id, rid, journal, attempt, process):
            if outage_observed or manager.mailbox.thread(rid)["state"] != "reported":
                return
            with patch.object(manager.mailbox, "file_path", side_effect=RemoteError("download interrupted")):
                first = self.control.collect(self.run_id)
            self.assertFalse(first["ack"])
            self.assertIn("retry collection", first["detail"])
            self.assertEqual(self.control.registry.snapshot(self.cfg["target"])["state"], "collecting")
            with self.assertRaises(NotFound):
                manager.store.read(task_id, rid + ":report")
            self.assertIsNone(journal.get(attempt)["receipt_sha256"])
            self.assertEqual(manager.mailbox.thread(rid)["open_questions"], [])
            outage_observed.append(attempt)

        exchange = self.run_probe(on_poll=interrupt_collection)
        self.assertEqual(outage_observed, [self.request["attempt_id"]])
        self.assertEqual(self.collection["feedback"]["report_validity"], "valid")
        self.assertEqual(exchange["ack"]["receipt_sha256"], self.journal.get(outage_observed[0])["receipt_sha256"])
        self.assertEqual(accepted(self.control.complete_cleanup(self.run_id))["target"]["state"], "ready")

    def test_disagreement_between_factory_metric_and_native_output_cannot_become_a_baseline(self):
        from jiuwenswarm.factory.lab_mailbox import Mailbox

        self.open_probe("normal")
        post = Mailbox.post

        def miscount_output(mailbox, rid, sender, kind, body=None, files=()):
            if sender == "lab" and kind == "report":
                body = copy.deepcopy(body)
                body["results"][0]["value"] += 1
            return post(mailbox, rid, sender, kind, body, files)

        with patch.object(Mailbox, "post", miscount_output):
            with self.assertRaisesRegex(ValueError, "native Spark projection"):
                self.run_probe()
        feedback = self.collection["feedback"]
        self.assertEqual(feedback["report_validity"], "invalid")
        self.assertEqual(feedback["acceptance_verdict"], "inconclusive")
        self.assertEqual(feedback["artifact_refs"], [])
        self.assertIn("native Spark projection", " ".join(self.collection["problems"]))
        self.assertIsNone(self.journal.get(self.request["attempt_id"])["receipt_sha256"])
        self.assert_invalid_cleanup_recoverable()

    def test_missing_report_manifest_cannot_strand_a_target_in_collection(self):
        from jiuwenswarm.factory.lab_mailbox import Mailbox

        self.open_probe("normal")
        post = Mailbox.post

        def omit_manifest(mailbox, rid, sender, kind, body=None, files=()):
            if sender == "lab" and kind == "report":
                files = [row for row in files if row["name"] != "spark-manifest.json"]
                body = dict(body, files=files)
            return post(mailbox, rid, sender, kind, body, files)

        with patch.object(Mailbox, "post", omit_manifest):
            with self.assertRaisesRegex(ValueError, "missing or oversized Spark report or manifest"):
                self.run_probe()
        self.assertIn("missing or oversized Spark report or manifest", " ".join(self.collection["problems"]))
        diagnostic = json.loads(self.manager.store.artifact_bytes(
            self.prepared[1], self.request["request_id"] + ":report-verification-error.json"
        ))
        self.assertEqual(diagnostic["run_id"], self.run_id)
        self.assertEqual(self.collection["problems"], [diagnostic["reason"]])
        for item in self.collection["feedback"]["telemetry"].values():
            self.assertEqual(item, dict(status="unavailable", value=None, reason=diagnostic["reason"]))
        self.assert_invalid_cleanup_recoverable()

    def test_final_teardown_answer_with_wrong_manifest_requires_host_reconciliation(self):
        from jiuwenswarm.factory.lab_agent import LabAgent
        from jiuwenswarm.factory.lab_mailbox import Mailbox, MailboxError

        self.open_probe("normal")
        post = Mailbox.post

        def change_proof(mailbox, rid, sender, kind, body=None, files=()):
            if sender == "lab" and kind == "answer" and body.get("data", {}).get("action") == "teardown_container":
                body = copy.deepcopy(body)
                body["data"]["result"]["manifest_sha256"] = "f" * 64
            return post(mailbox, rid, sender, kind, body, files)

        with patch.object(Mailbox, "post", change_proof):
            exchange = self.run_probe()
        feedback = self.collection["feedback"]
        self.assertEqual(feedback["report_validity"], "valid")
        manifest = next(ref for ref in feedback["artifact_refs"] if ref["name"] == "spark-manifest.json")
        self.assertTrue(manifest["ingest_ack"])
        self.assertNotEqual(manifest["sha256"], "f" * 64)
        self.assertEqual(exchange["ack"]["manifest_sha256"], manifest["sha256"])
        question, rid = self.collection["cleanup_question"], self.request["request_id"]
        reply = self.manager.reply(self.prepared[1], rid, question)
        correct = copy.deepcopy(reply["answer"]["data"])
        correct["result"]["manifest_sha256"] = manifest["sha256"]
        with self.assertRaisesRegex(MailboxError, "already answered"):
            LabAgent(self.lab).answer(rid, question, "Corrected teardown", data=correct)

        rejected = self.control.complete_cleanup(self.run_id)
        self.assertFalse(rejected["ack"])
        self.assertEqual(rejected["error_code"], "CLEANUP_NOT_ACKNOWLEDGED")
        self.assertEqual(rejected["state"], "quarantined")
        self.assertEqual(rejected["target"]["run_id"], self.run_id)
        self.assertEqual(self.control.complete_cleanup(self.run_id), rejected)
        record = json.loads(self.manager.store.artifact_bytes(self.prepared[1], rid + ":teardown-rejection.json"))
        self.assertEqual(record["answer_evidence"], reply["evidence_id"])
        self.assertEqual(record["cleanup_question"], question)
        self.assertEqual(record["error_code"], rejected["error_code"])
        reason = "Verified readiness and inspected this attempt's resources"
        self.assertFalse(self.control.reconcile_cleanup(self.run_id, readiness_verified=False, reason=reason)["ack"])
        settled = self.control.reconcile_cleanup(self.run_id, readiness_verified=True, reason=reason)
        self.assertEqual(settled["target"]["state"], "ready")
        self.assertIsNone(settled["target"]["run_id"])
        self.assertEqual(self.control.reconcile_cleanup(self.run_id, readiness_verified=True, reason=reason), settled)
        self.assertEqual(self.control.history.get_feedback(feedback["version_id"], feedback["proposal_id"]), feedback)

    def assert_invalid_cleanup_recoverable(self):
        from jiuwenswarm.factory.lab_agent import LabAgent
        from jiuwenswarm.lab_agent.control_evidence import handle_teardown

        control, rid = self.control, self.request["request_id"]
        attempt, target = self.request["attempt_id"], self.cfg["target"]
        feedback = self.collection["feedback"]
        self.assertEqual(self.collection["state"], "quarantined")
        self.assertEqual(feedback["report_validity"], "invalid")
        self.assertEqual(feedback["acceptance_verdict"], "inconclusive")
        self.assertEqual(feedback["artifact_refs"], [])
        self.assertEqual(self.collection, control.collect(self.run_id))
        self.assertTrue(handle_teardown(LabAgent(self.lab), rid, self.lab.package(rid), self.journal.get(attempt),
                                        self.journal.resources(attempt), self.lab.thread(rid), attempt_id=attempt))
        reply = self.manager.reply(self.prepared[1], rid, self.collection["cleanup_question"])
        self.assertTrue(reply["answer"]["data"]["result"]["ack"])
        self.assertEqual(control.complete_cleanup(self.run_id)["state"], "quarantined")
        self.assertEqual(control.registry.snapshot(target)["run_id"], self.run_id)
        reason = "Inspected target readiness and confirmed run resources have been removed"
        self.assertFalse(control.reconcile_cleanup(self.run_id, readiness_verified=False, reason=reason)["ack"])
        settled = control.reconcile_cleanup(self.run_id, readiness_verified=True, reason=reason)
        self.assertEqual(settled["target"]["state"], "ready")
        self.assertIsNone(settled["target"]["run_id"])
        self.assertEqual(control.reconcile_cleanup(self.run_id, readiness_verified=True, reason=reason), settled)
        self.assertEqual(control.history.get_feedback(feedback["version_id"], feedback["proposal_id"]), feedback)
        self.assertEqual(control.history.get_measurements(feedback["version_id"]), [])
        self.assertIsNone(self.journal.get(attempt)["receipt_sha256"])

    def open_probe(self, mode):
        from deploy.lab_agent import control_roundtrip as demo
        from deploy.lab_agent.docker_probe_roundtrip import provision
        from deploy.lab_agent.mailbox_fixture import mailbox_peers
        from jiuwenswarm.lab_agent.journal import Journal

        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.daemon, self.root = base / "simulated-docker", base / "exchange"
        helper = runpy.run_path(str(Path(__file__).with_name("fake_docker_cli.py")))
        image = helper["initialize"](self.daemon)
        self.command = helper["agent_command"](self.daemon)
        self.docker = helper["command_prefix"](self.daemon)
        self.cfg, self.input_id = provision(self.root, image, self.command)
        (self.daemon / "mode").write_text(mode)
        self.manager, self.lab = self.enterContext(mailbox_peers(self.root))
        self.control, code, path, lineage = demo.setup_control(
            self.root, self.manager, self.cfg, self.input_id
        )
        self.prepared, sent = demo.dispatch_control(
            self.root, self.manager, self.control, code, path, self.cfg, self.input_id,
            lineage, 1,
        )
        self.run_id = sent["run_id"]
        self.request = self.prepared[0]
        self.journal = Journal(self.cfg["paths"]["journal"], self.cfg["target"])

    def run_probe(self, on_poll=None):
        from deploy.lab_agent.control_roundtrip import accepted
        from deploy.lab_agent.docker_probe_roundtrip import attempt_roundtrip

        def collect():
            self.collection = accepted(self.control.collect(self.run_id))

        return attempt_roundtrip(
            self.root, self.manager, self.lab, self.cfg, self.input_id, 1, self.command,
            prepared=self.prepared, on_report=collect, on_poll=on_poll,
            max_release_bytes=256 * 1024,
        )

    def unsuccessful_exchange(self, mode):
        from deploy.lab_agent.control_roundtrip import accepted

        self.open_probe(mode)
        cancelled = False

        def cancel_running(manager, task_id, rid, journal, attempt, process):
            nonlocal cancelled
            if mode == "hang" and not cancelled and any(
                row["kind"] == "container" and row["state"] == "started"
                for row in journal.resources(attempt)
            ):
                accepted(self.control.cancel(self.run_id, "Controlled cancellation"))
                cancelled = True

        exchange = self.run_probe(on_poll=cancel_running)
        cleanup = accepted(self.control.complete_cleanup(self.run_id))
        feedback = self.collection["feedback"]
        self.assertIsNone(exchange["output"])
        self.assertEqual(feedback["report_validity"], "valid")
        self.assertEqual(cancelled, mode == "hang")
        self.assertEqual(cleanup["target"]["state"], "ready")
        self.assertTrue(exchange["ack"]["receipt_sha256"])
        return feedback

    def test_cancel_before_admission_releases_exact_lease_without_native_work(self):
        self.assert_unstarted_cleanup("cancelled", "none", "inconclusive", 256 * 1024)

    def test_rejected_package_releases_lease_without_starting_the_probe(self):
        # The sealed release exceeds the request's zero-byte admission limit.
        self.assert_unstarted_cleanup("rejected", "build_failed", "fail", 0)

    def assert_unstarted_cleanup(self, terminal_state, failure_class, verdict, max_release_bytes):
        from deploy.lab_agent.control_roundtrip import accepted
        from deploy.lab_agent.docker_probe_roundtrip import await_state, serving, write_private

        self.open_probe("ok")
        rid = self.request["request_id"]
        if terminal_state == "cancelled":
            accepted(self.control.cancel(self.run_id, "Withdraw before admission"))
        _, _, cfg_path, contract_path = self.prepared
        binding = write_private(self.root / "binding.json", {
            "mailbox": self.lab.url,
            "token_file": write_private(self.root / "lab-token", self.lab.token),
            "contract_file": str(contract_path),
            "request_id": rid,
            "idempotency_key": self.request["idempotency_key"],
            "state_dir": str(self.root / "mailbox-worker-state"),
            "max_release_bytes": max_release_bytes,
        })
        log = self.root / "agent.log"
        with serving(self.command, cfg_path, binding, log) as process:
            await_state(lambda: self.manager.mailbox.thread(rid)["state"] == terminal_state,
                        process, log, timeout=20)
            final = accepted(self.control.finish_failure(self.run_id, failure_class))
            self.assertEqual(final["feedback"]["acceptance_verdict"], verdict)
            question = final["cleanup_question"]
            replay = accepted(self.control.finish_failure(self.run_id, failure_class))
            self.assertEqual(replay["cleanup_question"], question)
            await_state(lambda: not self.manager.mailbox.thread(rid)["open_questions"],
                        process, log, timeout=15)
            settled = accepted(self.control.complete_cleanup(self.run_id))
            self.assertEqual(self.control.complete_cleanup(self.run_id), settled)
        answers = [m["body"]["data"] for m in self.manager.mailbox.thread(rid)["messages"]
                   if m["type"] == "answer" and m["body"]["question"] == question]
        self.assertEqual(len(answers), 1)
        proof = answers[0]["result"]
        self.assertTrue(proof["ack"])
        self.assertEqual(proof["cleanup_status"], "not_started")
        self.assertEqual(proof["request_id"], rid)
        self.assertEqual(proof["attempt_id"], self.request["attempt_id"])
        self.assertEqual(proof["package_id"], self.manager.mailbox.package(rid)["package_id"])
        self.assertEqual(proof["removed_container_ids"], [])
        self.assertEqual(settled["target"]["state"], "ready")
        self.assertIsNone(settled["target"]["run_id"])
        self.assertTrue(self.journal.readiness()["ready"])
        with self.assertRaises(KeyError):
            self.journal.get(self.request["attempt_id"])
        with self.assertRaisesRegex(ValueError, "closed before native"):
            self.journal.submit(self.request)
        calls = (self.daemon / "commands.jsonl").read_text().splitlines()
        self.assertFalse(any("create" in json.loads(row) for row in calls))

    def test_failed_removal_quarantines_until_both_sides_reconcile(self):
        from deploy.lab_agent.control_roundtrip import accepted

        self.open_probe("cleanup-fails")
        exchange = self.run_probe()
        self.assertTrue(Path(exchange["manager_custody"]).is_file())
        self.assertEqual(exchange["cleanup_status"], "uncertain")
        self.assertEqual(exchange["machine_readiness"], "quarantined")
        self.assertEqual(self.collection["feedback"]["failure_class"], "infra_failed")
        reply = self.manager.reply(self.prepared[1], self.request["request_id"],
                                   self.collection["cleanup_question"])
        proof = reply["answer"]["data"]["result"]
        self.assertFalse(proof["ack"])
        self.assertEqual(proof["cleanup_status"], "uncertain")
        self.assertEqual(proof["request_id"], self.request["request_id"])
        self.assertEqual(proof["attempt_id"], self.request["attempt_id"])
        blocked = accepted(self.control.complete_cleanup(self.run_id))
        self.assertEqual(blocked["state"], "quarantined")
        self.assertEqual(blocked["target"]["state"], "quarantined")
        self.assertEqual(blocked["target"]["run_id"], self.run_id)
        self.assertEqual(self.control.complete_cleanup(self.run_id), blocked)
        followup_id = self.control.registry.enqueue(dict(
            team_id=blocked["target"]["team_id"], target_affinity=self.cfg["target"],
            purpose="fast_screening", idem_key="next-request", proposal_id="next-probe",
        ))
        self.assertIsNone(self.control.registry.dispatch_next())
        reason = "Verified attempt resources removed and inspected inventory"
        native_state = self.journal.readiness()
        self.assertEqual(native_state["state"], "quarantined")
        generation = native_state["generation"]
        reconcile = [*self.command, "--config", self.prepared[2], "reconcile",
                     "--generation", str(generation), "--reason", reason]
        refused = subprocess.run(reconcile, capture_output=True)
        self.assertNotEqual(refused.returncode, 0)
        self.assertFalse(self.control.reconcile_cleanup(
            self.run_id, readiness_verified=False, reason=reason
        )["ack"])
        # Model an operator removing only the two objects recorded for this attempt.
        resources = {row["kind"]: row for row in exchange["resources"]}
        container = resources["container"]["object_id"]
        scratch = Path(self.cfg["paths"]["scratch"]) / resources["scratch"]["name"]
        self.assertTrue((self.daemon / "containers" / (container + ".json")).is_file())
        self.assertTrue(scratch.is_dir())
        (self.daemon / "mode").write_text("ok")
        subprocess.run([*self.docker, "container", "rm", container], check=True, capture_output=True)
        shutil.rmtree(scratch)
        clean = subprocess.run(reconcile, check=True, capture_output=True)
        ready = json.loads(clean.stdout)["ready"]
        self.assertTrue(ready)
        settled = accepted(self.control.reconcile_cleanup(
            self.run_id, readiness_verified=ready, reason=reason
        ))
        self.assertEqual(settled["target"]["state"], "ready")
        self.assertIsNone(settled["target"]["run_id"])
        lease = self.control.registry.dispatch_next()
        self.assertEqual(lease.run_id, followup_id)
        self.control.reconcile_cleanup(self.run_id, readiness_verified=ready, reason=reason)
        self.assertEqual(self.control.registry.snapshot(self.cfg["target"])["run_id"], followup_id)
        persisted = self.control.history.get_feedback(
            self.collection["feedback"]["version_id"], self.collection["feedback"]["proposal_id"]
        )
        self.assertEqual(persisted["failure_class"], "infra_failed")

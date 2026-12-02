import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from deploy.lab_agent.offline_demo import FixtureBackend, setup, run as offline_run
from jiuwenswarm.lab_agent import docker_backend as docker
from jiuwenswarm.lab_agent.evidence import manifest_digest
from jiuwenswarm.lab_agent.service import Deferred, build_report, host_lock, verify_received_report


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.backend = FixtureBackend()
        self.req, self.cfg, self.agent = setup(self.root, self.backend)
        self.attempt = self.req["attempt_id"]
        self.j = self.agent.journal

    def test_unstarted_cleanup_checks_live_inventory_and_does_not_release_foreign_work(self):
        args = (self.req["request_id"], self.attempt, self.req["package_sha256"])
        self.assertFalse(self.agent.confirm_unstarted(*args))
        self.assertTrue(self.j.close_unstarted(*args))
        self.assertTrue(self.agent.confirm_unstarted(*args))
        with patch.object(self.backend, "ownership_inventory", return_value=["unreconciled-container"]):
            self.assertFalse(self.agent.confirm_unstarted(*args))
        other = dict(self.req, attempt_id="another-attempt", request_id="another-request", idempotency_key="second")
        self.j.submit(other)
        self.j.next_job()
        self.assertFalse(self.agent.confirm_unstarted(*args))
        self.assertEqual(self.j.readiness()["attempt_id"], other["attempt_id"])

    def test_worker_is_independent_of_connection_and_two_sequential_runs(self):
        offline_run(self.root / "demo")

    def test_hold_spool_reject_and_replay_after_expiry(self):
        with patch.object(self.agent, "_space", return_value=False), self.assertRaises(Deferred):
            self.agent.submit(self.req)
        with self.assertRaises(KeyError):
            self.j.get(self.attempt)
        initial = self.agent.submit(self.req)
        self.cfg["grants"].clear()
        self.assertEqual(self.agent.submit(self.req)["payload_sha256"], initial["payload_sha256"])
        self.agent.once()
        self.assertEqual(self.backend.launches, 0)
        self.assertEqual(self.j.get(self.attempt)["execution_outcome"], "failed")

    def test_cancelled_queue_returns_report_without_launch(self):
        self.agent.submit(self.req)
        self.j.cancel(self.attempt)
        self.agent.once()
        self.assertEqual(self.backend.launches, 0)
        report = self.agent.evidence.pending_report(self.attempt)
        self.assertEqual(report["execution_outcome"], "cancelled")
        self.assertTrue(report["missing"])

    def test_interrupted_start_recovers_without_second_launch(self):
        self.agent.submit(self.req)
        self.j.next_job()
        self.j.intent(self.attempt, "container", "engine")
        self.j.obtained(self.attempt, "container", "engine", "fake-fixture-id")
        self.j.start_intent(self.attempt, "container", "engine")
        self.agent.reconcile()
        self.assertEqual(self.j.get(self.attempt)["execution_outcome"], "interrupted")
        self.assertEqual(self.backend.launches, 0)
        self.assertEqual(self.j.resources(self.attempt)[0]["state"], "removed")

    def test_cleanup_failure_retains_ownership_and_pins(self):
        self.agent.submit(self.req)
        with patch.object(self.backend, "cleanup", side_effect=RuntimeError("uncertain identity")):
            self.agent.once()
        self.assertEqual(self.j.readiness()["state"], "quarantined")
        self.assertIsNone(self.j.next_job())
        with self.assertRaises(ValueError):
            self.agent.cache.evict(self.req["arms"][0]["model"])

    def test_missing_model_after_network_creation_is_cleaned_and_reported(self):
        backend = docker.DockerBackend(self.cfg)
        backend.conf.update(model_file="missing.gguf", driver_version="1.0", gpu_name="NVIDIA GB10")
        self.agent.backend = backend
        network_id = "a" * 64
        network = {}

        def docker_cli(kind, action, *args, **kwargs):
            if action == "ls":
                return network.get("Id", "").encode() if kind == "network" else b""
            self.assertEqual(kind, "network")
            if action == "create":
                labels = dict(val.split("=", 1) for flag, val in zip(args, args[1:]) if flag == "--label")
                network.update(Id=network_id, Name=args[-1], Internal=True, Labels=labels)
                return network_id.encode()
            self.assertEqual(args, (network_id,))
            if action == "rm":
                self.assertEqual(network.pop("Id"), network_id)
                return b""
            self.assertEqual(action, "inspect")
            if "Id" not in network:
                raise docker.CommandError("No such network")
            return json.dumps([network]).encode()

        host = {"ready": True, "adapter_versions": {"smoke": "1"}, "reasons": []}
        with (
            patch.object(backend, "doctor", return_value=host),
            patch.object(backend, "_gpu"),
            patch.object(docker, "_docker", side_effect=docker_cli),
            patch.object(docker, "_command", return_value=b"0"),
            patch.object(docker.telemetry, "available_memory", return_value=2**32),
        ):
            self.agent.submit(self.req)
            self.assertTrue(self.agent.once())

        rows = {row["kind"]: row for row in self.j.resources(self.attempt)}
        self.assertEqual(set(rows), {"network", "scratch"})
        self.assertEqual(rows["network"]["object_id"], network_id)
        self.assertTrue(all(row["state"] == "removed" for row in rows.values()))
        self.assertFalse((self.agent.scratch / rows["scratch"]["name"]).exists())
        report = self.agent.evidence.pending_report(self.attempt)
        self.assertEqual(report["execution_outcome"], "failed")
        self.assertEqual(report["reason"], "pinned model entry absent")
        self.assertEqual(report["cleanup_status"], "clean")
        self.assertEqual(report["machine_readiness"], "ready")
        self.assertTrue(verify_received_report(self.req, report, self.agent.evidence.manifest(self.attempt)))

    def test_orphan_inventory_quarantines_fresh_journal(self):
        with patch.object(self.backend, "ownership_inventory", return_value=["existing-object"]):
            self.agent.reconcile()
        self.assertEqual(self.j.readiness()["state"], "quarantined")
        with self.assertRaises(Deferred):
            self.agent.submit(self.req)

    def test_seal_to_sql_crash_reconciles_once(self):
        self.agent.submit(self.req)
        with patch.object(self.j, "seal", side_effect=OSError("injected crash")), self.assertRaises(OSError):
            self.agent.once()
        manifest = self.agent.evidence.manifest(self.attempt)
        self.agent.reconcile()
        self.assertEqual(self.backend.launches, 1)
        self.assertEqual(self.j.get(self.attempt)["manifest_sha256"], manifest_digest(manifest))

    def test_partial_fail_and_invalid_coverage(self):
        self.agent.submit(self.req)
        self.agent.once()
        report = self.agent.evidence.pending_report(self.attempt)
        manifest = self.agent.evidence.manifest(self.attempt)
        self.assertTrue(verify_received_report(self.req, report, manifest))
        dup = copy.deepcopy(report)
        dup["checks"] += dup["checks"]
        with self.assertRaises(ValueError):
            verify_received_report(self.req, dup, manifest)
        report["observations"].pop()
        with self.assertRaises(ValueError):
            verify_received_report(self.req, report, manifest)

    def test_required_case_error_with_present_artifact_still_prevents_completion(self):
        case = self.req["cases"][0]
        case.update(metrics=[], checks=[], scorer_revision=None)
        evidence = self.agent.evidence
        directory = evidence.directory(self.attempt)
        raw = directory / case["arm"] / case["id"] / "response.json"
        raw.parent.mkdir(parents=True)
        raw.write_bytes(b"{}")
        errors = {case["arm"]: {case["id"]: "Malformed model response"}}
        cleanup = {"cleanup_status": "clean", "machine_readiness": "ready"}
        report = build_report(
            self.req, 1, {"execution_outcome": "completed", "case_errors": errors}, cleanup, directory
        )
        self.assertEqual(report["execution_outcome"], "partial")
        self.assertEqual(report["missing"], [])
        self.assertEqual(report["case_errors"], errors)
        manifest = evidence.seal(self.attempt, report, max_bytes=self.req["budgets"]["evidence_bytes"])
        self.assertTrue(verify_received_report(self.req, report, manifest))
        with self.assertRaisesRegex(ValueError, "missing required work"):
            verify_received_report(self.req, dict(report, execution_outcome="completed"), manifest)
        with self.assertRaisesRegex(ValueError, "Unbound case error"):
            other = dict(report, case_errors={case["arm"]: {"unknown": "error"}})
            verify_received_report(self.req, other, manifest)

    def test_receiver_checks_raw_artifact_only_success_before_issuing_receipt(self):
        from jiuwenswarm.lab_agent.evidence import Evidence
        from jiuwenswarm.lab_agent.receiver import FixtureReceiver

        self.agent.submit(self.req)
        self.agent.once()
        case = self.req["cases"][0]
        case.update(metrics=[], checks=[], scorer_revision=None)
        name = Path(case["arm"], case["id"], "response.json")
        valid = (self.agent.evidence.directory(self.attempt) / name).read_bytes()

        for label, raw in (("wrong", b"{}"), ("valid", valid)):
            with self.subTest(label=label):
                receiver = FixtureReceiver(self.root / label / "receiver")
                spool = Evidence(self.root / label / "spool")
                directory = spool.directory(self.attempt)
                path = directory / name
                path.parent.mkdir(parents=True)
                path.write_bytes(raw)
                cleanup = {"cleanup_status": "clean", "machine_readiness": "ready"}
                report = build_report(self.req, 1, {"execution_outcome": "completed"}, cleanup, directory)
                self.assertEqual((report["missing"], report["checks"], report["observations"]), ([], [], []))
                manifest = spool.seal(self.attempt, report, max_bytes=self.req["budgets"]["evidence_bytes"])

                def receive():
                    return receiver.receive(
                        self.attempt, manifest, spool.open_artifact,
                        verify_report=lambda saved: verify_received_report(self.req, saved, manifest, receiver.objects),
                    )

                if label == "wrong":
                    with self.assertRaisesRegex(ValueError, "Unscorable stored evidence"):
                        receive()
                    self.assertEqual(receiver.pending_acks(), [])
                else:
                    self.assertEqual([receive()], receiver.pending_acks())

    def test_large_plan_preserves_raw_bytes_and_fits_escaped_case_errors_in_its_evidence_budget(self):
        from jiuwenswarm.lab_agent.assets import digest
        from jiuwenswarm.lab_agent.evidence import model_report_reserve

        case = self.req["cases"][0]
        self.req["cases"] = [dict(case, id=f"case-{i}") for i in range(64)]
        reserve = model_report_reserve(self.req["cases"])
        raw = b"x" * 4096
        self.req["budgets"]["evidence_bytes"] = reserve + len(raw)
        self.cfg["grants"][self.req["authorization"]]["request_sha256"] = digest(self.req)
        self.agent.submit(self.req)
        reason = "\x01" * 1024

        def fail_cases(request, assets, directory, **callbacks):
            (directory / "client.log").write_bytes(raw)
            errors = {c["id"]: reason for c in request["cases"]}
            return {"execution_outcome": "partial", "case_errors": {case["arm"]: errors}}

        with patch.object(self.backend, "execute", side_effect=fail_cases):
            self.assertTrue(self.agent.once())
        report = self.agent.evidence.pending_report(self.attempt)
        self.assertEqual(len(report["case_errors"][case["arm"]]), 64)
        self.assertEqual(report["case_errors"][case["arm"]]["case-0"], reason)
        self.assertTrue(all("case_errors" in row["reason"] for row in report["missing"]))
        manifest = self.agent.evidence.manifest(self.attempt)
        self.assertLessEqual(sum(f["size"] for f in manifest["artifacts"]), self.req["budgets"]["evidence_bytes"])
        with self.agent.evidence.open_artifact(self.attempt, "client.log") as stream:
            self.assertEqual(stream.read(), raw)
        self.assertTrue(verify_received_report(self.req, report, manifest))

    def test_fresh_run_rollback_and_configured_lock(self):
        with host_lock(self.root / "target.lock"):
            with self.assertRaises(BlockingIOError), host_lock(self.root / "target.lock"):
                self.fail("second lock holder admitted")
        with host_lock(self.root / "target.lock"):
            pass

    def test_orphan_pin_does_not_authorize_a_fresh_target(self):
        self.agent.cache.pin("lost-journal-owner", [self.req["arms"][0]["model"]])
        self.agent.reconcile()
        self.assertEqual(self.j.readiness()["state"], "quarantined")

    def test_interrupted_finalization_requires_the_same_generation(self):
        self.agent.submit(self.req)
        with patch.object(self.j, "seal", side_effect=OSError("interrupted")), self.assertRaises(OSError):
            self.agent.once()
        directory = self.agent.evidence.directory(self.attempt)
        frozen = directory / "report.json"
        value = json.loads(frozen.read_bytes())
        value["generation"] += 1
        frozen.chmod(0o600)
        frozen.write_text(json.dumps(value))
        self.agent.reconcile()
        self.assertEqual(self.j.readiness()["state"], "quarantined")
        self.assertEqual(self.backend.launches, 1)

    def test_missing_and_failed_cases_are_receivable_without_passing(self):
        self.agent.submit(self.req)
        self.agent.once()
        report = self.agent.evidence.pending_report(self.attempt)
        manifest = self.agent.evidence.manifest(self.attempt)
        self.assertEqual(
            set(report["verified_inputs"]),
            {self.req["arms"][0][k] for k in ("model", "tokenizer", "chat_template")},
        )
        check = report["checks"][0]
        check["status"] = "fail"
        report["check_outcome"] = "failed"
        self.assertTrue(verify_received_report(self.req, report, manifest))
        row = report["observations"][0]
        row.update(status="unavailable", reason="measurement interrupted", value=None, raw_artifact=None)
        report["execution_outcome"] = "partial"
        report["missing"].append(
            dict(arm=row["arm"], case=row["case"], kind="metric", name=row["metric"], required=True)
        )
        self.assertTrue(verify_received_report(self.req, report, manifest))
        report["observations"].append(row.copy())
        with self.assertRaises(ValueError):
            verify_received_report(self.req, report, manifest)

    def test_missing_retained_spool_blocks_reuse(self):
        self.agent.submit(self.req)
        self.agent.once()
        self.agent.evidence.directory(self.attempt).rename(self.root / "missing-evidence")
        self.agent.reconcile()
        self.assertEqual(self.j.readiness()["state"], "quarantined")

    def test_spool_from_a_different_history_blocks_reuse(self):
        self.agent.evidence.directory("unrecognized-attempt")
        self.agent.reconcile()
        self.assertEqual(self.j.readiness()["state"], "quarantined")
        self.assertEqual(self.backend.launches, 0)

    def test_receiver_can_retry_after_verifier_process_dies(self):
        import subprocess
        import sys

        from jiuwenswarm.lab_agent.receiver import FixtureReceiver

        self.agent.submit(self.req)
        self.agent.once()
        path = self.root / "approved.json"
        path.write_text(json.dumps(self.req))
        code = """
import json, os, sys
from pathlib import Path
from unittest.mock import patch
from jiuwenswarm.lab_agent.evidence import Evidence
from jiuwenswarm.lab_agent.receiver import FixtureReceiver
from jiuwenswarm.lab_agent.service import verify_received_report

root = Path(sys.argv[1])
request = json.loads((root/'approved.json').read_bytes())
spool = Evidence(root/'spool')
attempt = request['attempt_id']
manifest = spool.manifest(attempt)
receiver = FixtureReceiver(root/'receiver')
with patch('jiuwenswarm.lab_agent.adapters.score_case', side_effect=lambda *_: os._exit(23)):
    receiver.receive(attempt, manifest, spool.open_artifact,
        verify_report=lambda r: verify_received_report(request, r, manifest, receiver.objects))
"""
        result = subprocess.run([sys.executable, "-B", "-c", code, str(self.root)], timeout=10)
        self.assertEqual(result.returncode, 23)
        receiver = FixtureReceiver(self.root / "receiver")
        self.assertEqual(receiver.pending_acks(), [])
        manifest = self.agent.evidence.manifest(self.attempt)
        ack = receiver.receive(
            self.attempt,
            manifest,
            self.agent.evidence.open_artifact,
            verify_report=lambda r: verify_received_report(self.req, r, manifest, receiver.objects),
        )
        self.assertEqual(ack["manifest_sha256"], manifest_digest(manifest))
        self.assertEqual(self.backend.launches, 1)

    def test_expired_queue_returns_timed_out_without_a_launch(self):
        self.agent.submit(self.req)
        with patch.object(self.j, "admitted_at", return_value=0.0):
            self.agent.once()
        self.assertEqual(self.j.get(self.attempt)["execution_outcome"], "timed_out")
        self.assertEqual(self.backend.launches, 0)

    def test_valid_failed_check_is_verified_and_acknowledged(self):
        from jiuwenswarm.lab_agent.assets import digest
        from jiuwenswarm.lab_agent.receiver import FixtureReceiver

        self.req["cases"][0]["config"]["expected"] = "different from the synthetic response"
        self.cfg["grants"][self.req["authorization"]]["request_sha256"] = digest(self.req)
        self.agent.submit(self.req)
        self.agent.once()
        evidence = self.agent.evidence
        manifest = evidence.manifest(self.attempt)
        receiver = FixtureReceiver(self.root / "failed-check-receiver")
        ack = receiver.receive(
            self.attempt,
            manifest,
            evidence.open_artifact,
            verify_report=lambda r: verify_received_report(self.req, r, manifest, receiver.objects),
        )
        job = self.j.ack(self.attempt, ack["manifest_sha256"], ack["receipt_sha256"])
        report = evidence.pending_report(self.attempt)
        self.assertEqual(report["checks"][0]["status"], "fail")
        self.assertEqual(report["check_outcome"], "failed")
        self.assertEqual(report["acceptance"], "pending_manager")
        self.assertEqual(job["execution_outcome"], "completed")
        self.assertEqual(job["report_validity"], "valid")

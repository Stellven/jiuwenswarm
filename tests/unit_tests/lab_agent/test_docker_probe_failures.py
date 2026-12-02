"""Failure and recovery paths through the host supervisor with only the Docker CLI replaced."""

import importlib.util
import json
import runpy
import shutil
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from deploy.lab_agent.docker_probe_roundtrip import provision
from jiuwenswarm.lab_agent import docker_backend
from jiuwenswarm.lab_agent.assets import AssetCache, digest
from jiuwenswarm.lab_agent.docker_probe import DockerProbeBackend
from jiuwenswarm.lab_agent.evidence import Evidence
from jiuwenswarm.lab_agent.journal import Journal
from jiuwenswarm.lab_agent.policy import Policy
from jiuwenswarm.lab_agent.probe_contract import probe_case
from jiuwenswarm.lab_agent.service import Deferred, SparkAgent

# The pinned-runtime test wrapper keeps test sources outside the importable production tree.
fake = runpy.run_path(str(Path(__file__).with_name("fake_docker_cli.py")))


class ProbeFailureTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.daemon = self.root / "test-daemon"
        image = fake["initialize"](self.daemon)
        self.cfg, input_id = provision(
            self.root / "instance", image, fake["agent_command"](self.daemon)
        )
        self.enterContext(
            patch.object(docker_backend, "DOCKER", fake["command_prefix"](self.daemon))
        )
        self.paths = {name: Path(path) for name, path in self.cfg["paths"].items()}
        self.agent = self.reopen()
        self.attempt = "probe-a"
        self.request = {
            "schema": "spark.lab-request/1",
            "request_id": "native-probe",
            "attempt_id": self.attempt,
            "idempotency_key": "native-probe",
            "target": self.cfg["target"],
            "policy_id": self.cfg["policy_id"],
            "policy_sha256": self.agent.policy.security_digest(),
            "package_sha256": "1" * 64,
            "contract_sha256": "2" * 64,
            "authorization": "native-probe",
            "required_features": ["owned-docker/1"],
            "arms": [{"id": "probe", "engine_image": image, "input": input_id}],
            "cases": [probe_case("probe")],
            "budgets": dict(self.cfg["limits"]),
        }

    def reopen(self):
        paths = self.paths
        cache = AssetCache(paths["cache"], paths["source"])
        return SparkAgent(
            Journal(paths["journal"], self.cfg["target"]),
            cache,
            Evidence(paths["spool"]),
            Policy(self.cfg, cache),
            DockerProbeBackend(self.cfg),
            paths["spool"],
            self.cfg["reserve_bytes"],
            paths["scratch"],
        )

    def mode(self, value):
        (self.daemon / "mode").write_text(value)

    def submit(self):
        now = datetime.now(timezone.utc)
        self.cfg["grants"]["native-probe"] = {
            "request_sha256": digest(self.request),
            "not_before": now.isoformat(),
            "expires_at": (now + timedelta(minutes=5)).isoformat(),
        }
        return self.agent.submit(self.request)

    def result(self):
        report = self.agent.evidence.pending_report(self.attempt)
        self.assertEqual(report["report_validity"], "valid")
        manifest = self.agent.evidence.manifest(self.attempt)
        self.assertIn("report.json", {ent["name"] for ent in manifest["artifacts"]})
        return report

    def commands(self):
        return [
            json.loads(line)
            for line in (self.daemon / "commands.jsonl").read_text().splitlines()
        ]

    def assert_removed(self):
        self.assertFalse(list((self.daemon / "containers").iterdir()))
        self.assertFalse(list(self.paths["scratch"].iterdir()))
        self.assertTrue(self.agent.journal.readiness()["ready"])
        rows = self.agent.journal.resources(self.attempt)
        self.assertEqual({r["kind"] for r in rows}, {"scratch", "container"})
        self.assertTrue(all(r["object_id"] and r["state"] == "removed" for r in rows))

    def test_nonzero_exit_and_missing_output(self):
        for mode in ("nonzero", "missing"):
            with self.subTest(mode=mode):
                self.attempt = self.request["attempt_id"] = f"probe-{mode}"
                self.request["request_id"] = self.request["idempotency_key"] = (
                    self.attempt
                )
                self.mode(mode)
                self.submit()
                self.agent.once()
                report = self.result()
                self.assertIn(report["execution_outcome"], ("failed", "partial"))
                self.assertEqual(report["cleanup_status"], "clean")
                if mode == "missing":
                    self.assertIn(
                        "output.txt", [item["name"] for item in report["missing"]]
                    )
                self.assert_removed()

    def test_timeout_closes_only_owned_container(self):
        self.request["budgets"]["case_s"] = 2
        self.mode("hang")
        self.submit()
        self.agent.once()
        self.assertEqual(self.result()["execution_outcome"], "timed_out")
        self.assert_removed()

    def test_cancel_an_active_workload(self):
        self.mode("hang")
        self.submit()
        with ThreadPoolExecutor(max_workers=1) as executor:
            work = executor.submit(self.agent.once)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not work.done():
                rows = self.agent.journal.resources(self.attempt)
                if any(
                    r["kind"] == "container" and r["state"] == "started" for r in rows
                ):
                    break
                time.sleep(0.025)
            else:
                self.fail("The supervised workload never reached the running state")
            self.agent.journal.cancel(self.attempt)
            self.assertTrue(work.result(timeout=15))
        self.assertEqual(self.result()["execution_outcome"], "cancelled")
        self.assert_removed()

    def test_docker_unavailable_blocks_submission_and_reuse(self):
        self.mode("unavailable")
        with self.assertRaises((ValueError, Deferred)):
            self.submit()
        self.assertIsNone(self.agent.journal.next_job())
        self.agent.reconcile()
        self.assertEqual(self.agent.journal.readiness()["state"], "quarantined")
        self.assertFalse(any("create" in argv for argv in self.commands()))

    def test_failed_cleanup_preserves_evidence_and_blocks_next_experiment(self):
        self.mode("cleanup-fails")
        self.submit()
        self.agent.once()
        report = self.result()
        self.assertEqual(report["machine_readiness"], "quarantined")
        self.assertNotEqual(report["cleanup_status"], "clean")
        resources = self.agent.journal.resources(self.attempt)
        container = next(r for r in resources if r["kind"] == "container")
        self.assertTrue(
            (self.daemon / "containers" / (container["object_id"] + ".json")).is_file()
        )
        self.assertNotEqual(container["state"], "removed")
        self.assertTrue(
            (self.paths["spool"] / self.attempt / "manifest.json").is_file()
        )
        self.request["attempt_id"] = "probe-b"
        with self.assertRaises(Deferred):
            self.submit()

    def test_operator_reconciliation_requires_verified_absence_and_preserves_the_sealed_failure(self):
        from jiuwenswarm.lab_agent.__main__ import run

        self.mode("cleanup-fails")
        self.submit()
        self.agent.once()
        journal = self.agent.journal
        before = journal.get(self.attempt)
        frozen = self.result()
        rows = {row["kind"]: row for row in journal.resources(self.attempt)}
        args = SimpleNamespace(
            operation="reconcile", config=self.root / "instance" / "operator-init.json",
            generation=before["generation"], reason="inspected the fixture host",
        )
        with self.assertRaisesRegex(ValueError, "inventory"):
            run(args)

        # A resource can disappear from the label inventory while its exact Docker ID is still live.
        obj_path = self.daemon / "containers" / (rows["container"]["object_id"] + ".json")
        obj = json.loads(obj_path.read_bytes())
        obj["Config"]["Labels"] = {}
        obj_path.write_text(json.dumps(obj))
        shutil.rmtree(self.paths["scratch"] / rows["scratch"]["name"])
        with self.assertRaisesRegex(ValueError, "still exists"):
            run(args)
        self.assertEqual(journal.readiness()["state"], "quarantined")
        obj_path.unlink()  # Operator removed the exact fixture object out of band.
        with patch.object(AssetCache, "release", side_effect=OSError("pin store unavailable")):
            with self.assertRaisesRegex(OSError, "pin store unavailable"):
                run(args)
        self.assertEqual(journal.readiness()["state"], "quarantined")
        self.assertEqual(journal.resources(self.attempt), list(rows.values()))
        self.assertEqual(run(args)["state"], "ready")
        self.assertEqual(run(args)["state"], "ready")
        args.generation -= 1
        with self.assertRaisesRegex(ValueError, "generation"):
            run(args)
        self.assert_removed()
        self.assertEqual(self.result(), frozen)
        self.assertEqual(journal.get(self.attempt)["manifest_sha256"], before["manifest_sha256"])
        events = journal.events(self.attempt)
        recovered = [event for event in events if event["kind"] == "resources_reconciled"]
        self.assertEqual(len(recovered), 1)
        self.assertEqual({row["kind"] for row in recovered[0]["body"]["verified_absent"]}, set(rows))

    def test_restart_reconciles_exact_id_without_relaunch(self):
        class SimulatedHostExit(BaseException):
            pass

        self.submit()
        # Model a halt after create/start was persisted and before cleanup began.
        with (
            patch.object(self.agent.backend, "cleanup", side_effect=SimulatedHostExit),
            self.assertRaises(SimulatedHostExit),
        ):
            self.agent.once()
        container = next(
            r
            for r in self.agent.journal.resources(self.attempt)
            if r["kind"] == "container"
        )
        self.assertTrue(
            (self.daemon / "containers" / (container["object_id"] + ".json")).exists()
        )
        self.agent = self.reopen()
        self.agent.reconcile()
        self.agent.reconcile()
        self.assertEqual(self.result()["execution_outcome"], "interrupted")
        self.assertEqual(sum("start" in argv for argv in self.commands()), 1)
        self.assert_removed()

    def crash_before_container_id_is_committed(self):
        class PowerLoss(BaseException):
            pass

        self.submit()
        original = self.agent.journal.obtained

        def lose_power(attempt, kind, name, oid):
            if kind == "container":
                raise PowerLoss
            original(attempt, kind, name, oid)

        # A real power loss prevents finally from running too.
        with (
            patch.object(self.agent.journal, "obtained", side_effect=lose_power),
            patch.object(self.agent.backend, "cleanup", side_effect=PowerLoss),
            self.assertRaises(PowerLoss),
        ):
            self.agent.once()
        pending = next(
            row
            for row in self.agent.journal.resources(self.attempt)
            if row["kind"] == "container"
        )
        self.assertEqual(
            (pending["state"], pending["object_id"]), ("create_intent", None)
        )
        objects = list((self.daemon / "containers").glob("*.json"))
        self.assertEqual(len(objects), 1)
        return objects[0]

    def test_recovered_create_persists_id_before_removal_and_survives_second_crash(
        self,
    ):
        class PowerLoss(BaseException):
            pass

        obj = self.crash_before_container_id_is_committed()
        oid = json.loads(obj.read_bytes())["Id"]
        self.agent = self.reopen()
        command = docker_backend._docker

        def crash_after_remove(*args, **kwargs):
            if args[:2] == ("container", "rm"):
                saved = next(
                    row
                    for row in self.agent.journal.resources(self.attempt)
                    if row["kind"] == "container"
                )
                self.assertEqual(
                    (saved["state"], saved["object_id"], args[-1]),
                    ("created", oid, oid),
                )
                command(*args, **kwargs)
                raise PowerLoss
            return command(*args, **kwargs)

        with (
            patch.object(docker_backend, "_docker", side_effect=crash_after_remove),
            self.assertRaises(PowerLoss),
        ):
            self.agent.reconcile()
        self.assertFalse(obj.exists())
        self.agent = self.reopen()
        self.agent.reconcile()
        self.agent.reconcile()
        self.assert_removed()
        self.assertEqual(self.result()["cleanup"]["containers"][0]["id"], oid)
        self.assertEqual(
            sum(args[:2] == ["container", "rm"] for args in self.commands()), 1
        )
        self.assertFalse(
            any(args[:2] == ["container", "start"] for args in self.commands())
        )

    def test_recovery_rejects_name_collision_with_foreign_labels(self):
        path = self.crash_before_container_id_is_committed()
        obj = json.loads(path.read_bytes())
        obj["Config"]["Labels"][f"{docker_backend.LABEL}.run"] = "another-run"
        path.write_text(json.dumps(obj))
        self.agent = self.reopen()
        self.agent.reconcile()
        self.assertTrue(path.exists())
        row = next(
            row
            for row in self.agent.journal.resources(self.attempt)
            if row["kind"] == "container"
        )
        self.assertEqual((row["state"], row["object_id"]), ("create_intent", None))
        self.assertEqual(self.agent.journal.readiness()["state"], "quarantined")
        self.assertFalse(
            any(
                args[:2]
                in (["container", "stop"], ["container", "kill"], ["container", "rm"])
                for args in self.commands()
            )
        )


@unittest.skipUnless(
    importlib.util.find_spec("jiuwenswarm.factory"), "requires the pinned Muk runtime"
)
class ProbeMailboxFailureTests(unittest.TestCase):
    def test_cleanup_failure_reaches_manager_without_qualifying_the_worker(self):
        from deploy.lab_agent.docker_probe_roundtrip import attempt_roundtrip
        from deploy.lab_agent.mailbox_fixture import mailbox_peers

        parent = Path(self.enterContext(tempfile.TemporaryDirectory()))
        daemon, root = parent / "docker", parent / "agent-manager"
        image = fake["initialize"](daemon)
        cmd = fake["agent_command"](daemon)
        cfg, input_id = provision(root, image, cmd)
        (daemon / "mode").write_text("cleanup-fails")
        with mailbox_peers(root) as (manager, lab):
            result = attempt_roundtrip(root, manager, lab, cfg, input_id, 1, cmd)
        self.assertTrue(result["output"]["matches_known_bytes"])
        self.assertEqual(result["machine_readiness"], "quarantined")
        self.assertNotEqual(result["manager_verdict"], "pass")
        self.assertTrue(Path(result["manager_custody"]).is_file())
        self.assertEqual(len(list((daemon / "containers").iterdir())), 1)

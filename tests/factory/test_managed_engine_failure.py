"""Terminal Lab evidence is distinct from a measurement or a retry authorization."""
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from jiuwenswarm.factory import engine_experiment as worker, managed_engine_failure as failure
from jiuwenswarm.factory.lab_collect import record_terminal
from jiuwenswarm.factory.lab_mailbox import canonical, request_id_for
from jiuwenswarm.factory.lab_manager import LabManager
from jiuwenswarm.factory.store import Store


class ManagedEngineFailureTest(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        store = self.enterContext(Store(self.root / "factory"))
        self.reader = self.enterContext(Store.open_readonly(self.root / "factory"))
        request = {"schema": worker.MATRIX_REQUEST_SCHEMA, "factory_id": "test-factory", "case_id": "a" * 64,
                   "proposal_sha256": "a" * 64, "parent_report_sha256": "b" * 64, "config_sha256": "c" * 64,
                   "recipe": {"flash_attention": True, "speculation": None},
                   "subject": {"head_tree": "d" * 40, "build_key": "d" * 64,
                               "executable_sha256": "e" * 64, "model_sha256": "f" * 64},
                   "matrix": {"wave": 1, "decision_sha256": "1" * 64, "candidate_sha256": "2" * 64,
                              "candidate_id": "fixture", "choices": {"compute": "stock"}}}
        self.request = {**request, "job_id": worker.digest_of(request)}
        old = {**request, "proposal_sha256": "3" * 64}
        self.prior = {**old, "job_id": worker.digest_of(old)}
        jobs = self.root / "jobs"
        for job in (self.request, self.prior):
            path = jobs / "managed" / job["job_id"]
            path.mkdir(parents=True)
            worker.atomic_json(path / "request.json", job)
        worker.scheduler_admission(jobs, self.prior, worker.validate_request(self.prior))
        self.directory = jobs / "managed" / self.request["job_id"]
        job_id = self.request["job_id"]
        task = "engine-wave-" + job_id
        self.executable = request["subject"]["executable_sha256"]
        release = "5" * 64
        package = {"schema": "factory.lab-package/1", "package_id": "labpkg-fixture", "origin": {"task_id": task},
                   "lab_task": {}, "release": {"digest": release},
                   "contract": {"sha256": "6" * 64, "document": {"extensions": {
                       failure.managed.EXTENSION: {"request": self.request, "executable_sha256": self.executable}}}}}
        pkg = package["package_id"]
        rid = request_id_for(task, pkg, job_id)
        contract = self.root / "contract.json"
        contract.write_text("{}")
        store.create_task({"task_id": task, "contract_id": str(contract), "objective": "Matrix test"})
        self.writer = store
        manager = LabManager(store, self.root / "mailbox", route="mailbox")
        package_artifact = "lab-package:" + pkg
        manager._record(task, package_artifact, canonical(package).encode())
        worker_delivery = {"request_id": rid, "package_id": pkg, "release_digest": release}
        worker.atomic_json(self.directory / "delivery.json", worker_delivery)
        sent = dict(worker_delivery, idem_key=job_id, package_sha256=failure._digest(package))
        manager._observation(task, rid + ":request", {"kind": "lab_request", "values": sent,
                            "source_artifacts": [package_artifact], "limitations": "Fixture send"})
        reason = ("lab command exited 1 without a report: worker trace | "
                  f"raise ValueError('{failure.COLLISION}') | ValueError: Engine experiment wave...")
        record_terminal(manager, task, sent, {"request_id": rid, "state": "failed", "published": True,
                        "report": None, "note": reason, "message_id": "fixture-real-terminal"})
        self.run_id = "labrun-fixture"
        self.run = {"state": "failed", "run_id": self.run_id, "idem_key": job_id,
                    "request_id": rid, "package_id": pkg, "release_digest": release, "task_id": task,
                    "target_id": "target", "team_id": "team", "contract_sha256": package["contract"]["sha256"],
                    "proposal_id": request["proposal_sha256"], "hypothesis_id": request["case_id"],
                    "engine_id": self.executable, "summary": reason,
                    "factory_run_id": hashlib.sha256(f"{store.home}\0{task}".encode()).hexdigest()[:24]}

    def lookup(self):
        with Store.open_readonly(self.writer.home) as reader:
            return failure.verify_terminal(reader, self.root, self.request,
                                           self.run, self.run_id, self.executable, "target", "team")

    def test_terminal_collision_binds_both_jobs_and_stays_a_failure(self):
        result = self.lookup()
        self.assertEqual(result["status"], "verified_terminal_failure")
        self.assertEqual(result["failure"]["classification"], "scheduler_wave_collision")
        self.assertTrue(result["failure"]["retryable"])
        self.assertEqual(result["failure"]["proof"]["prior_job_id"], self.prior["job_id"])
        self.assertNotIn("report_sha256", result["failure"])
        # A reported build rules out the specific pre-build recovery.
        (self.directory / "build.json").write_text("{}")
        result = self.lookup()
        self.assertFalse(result["failure"]["retryable"])
        self.assertEqual(result["failure"]["classification"], "native_terminal_failure")

    def test_changed_delivery_and_unsettled_run_cannot_authorize_retry(self):
        delivery = self.directory / "delivery.json"
        worker.atomic_json(delivery, {})
        self.assertFalse(self.lookup()["failure"]["retryable"])
        self.run["summary"] = "Changed"
        with self.assertRaisesRegex(ValueError, "observation disagree"):
            self.lookup()
        self.run["state"] = "running"
        self.assertEqual(self.lookup(), {"status": "unavailable"})

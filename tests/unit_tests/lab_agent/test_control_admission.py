"""Reject unsupported changes to a real LabControl v0.4 package before Docker preflight."""

import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import runpy
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from jiuwenswarm.lab_agent.assets import AssetCache, digest
from jiuwenswarm.lab_agent.factory_bridge import EXTENSION, prepare_agent_request
from jiuwenswarm.lab_agent.muk_worker import SparkMailboxWorker
from jiuwenswarm.lab_agent.policy import Policy

HAS_V04 = importlib.util.find_spec("jiuwenswarm.factory") and importlib.util.find_spec(
    "jiuwenswarm.factory.lab_control"
)


@unittest.skipUnless(HAS_V04, "requires the Lab Manager v0.4 checkout")
class ControlAdmissionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from deploy.lab_agent.control_roundtrip import dispatch_control, setup_control
        from deploy.lab_agent.docker_probe_roundtrip import provision
        from deploy.lab_agent.mailbox_fixture import mailbox_peers

        parent = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        root, daemon = parent / "exchange", parent / "simulated-docker"
        fake = runpy.run_path(str(Path(__file__).with_name("fake_docker_cli.py")))
        image = fake["initialize"](daemon)
        cfg, asset = provision(root, image, fake["agent_command"](daemon))
        with mailbox_peers(root) as (manager, _):
            control, code_id, contract, lineage = setup_control(root, manager, cfg, asset)
            dispatched, _ = dispatch_control(
                root, manager, control, code_id, contract, cfg, asset, lineage, 1
            )
            cls.native, _, cfg_file, contract_file = dispatched
            rid = cls.native["request_id"]
            cls.original = manager.mailbox.package(rid)
            thread = manager.mailbox.thread(rid)
            cls.initial = next(m for m in thread["messages"] if m["type"] == "request")
            cls.contract_bytes = Path(contract_file).read_bytes()
            cls.config = json.loads(Path(cfg_file).read_bytes())
        cls.cache = AssetCache(cfg["paths"]["cache"], cfg["paths"]["source"])
        cls.policy = Policy(cls.config, cls.cache)
        cls.idem = cls.native["idempotency_key"]
        # Verify the untouched envelope first, so a broken fixture cannot make every rejection pass.
        actual = prepare_agent_request(
            cls.original, cls.initial, cls.contract_bytes, idempotency_key=cls.idem, policy=cls.policy
        )
        if actual != cls.native:
            raise AssertionError(
                "Dispatched v0.4 package differs from the operator's original native request"
            )

    def setUp(self):
        self.package = copy.deepcopy(self.original)
        self.message = copy.deepcopy(self.initial)
        self.task = self.package["lab_task"]
        self.plan = self.task["extensions"]["factory.lab-control"]
        self.native_plan = self.task["extensions"][EXTENSION]

    def reseal(self, *, recompute_plan=True):
        from jiuwenswarm.factory.lab_control.verification import evidence_plan_digest

        # Recompute all outer pins (and normally the plan pin). A stale envelope must
        # not hide a missing bound on executable source, arm count or control scope.
        if recompute_plan:
            self.plan["plan_sha256"] = evidence_plan_digest(self.plan)
        release = self.package["release"]
        self.message["body"]["release_digest"] = release["digest"] = digest(release["document"])
        payload = {k: v for k, v in self.package.items() if k != "package_id"}
        pkg = self.package["package_id"] = self.message["body"]["package_id"] = (
            "labpkg-" + digest(payload)[:32]
        )
        task_id = self.package["origin"]["task_id"]
        rid = "labreq-" + hashlib.sha256(f"{task_id}\0{pkg}\0{self.idem}".encode()).hexdigest()[:24]
        self.message["request_id"] = rid
        return rid

    def reject(self, reason, *, recompute_plan=True):
        rid = self.reseal(recompute_plan=recompute_plan)
        with self.assertRaisesRegex(ValueError, reason):
            prepare_agent_request(
                self.package, self.message, self.contract_bytes, idempotency_key=self.idem, policy=self.policy
            )
        backend, lab = Mock(), Mock()
        spark = SimpleNamespace(policy=self.policy, cache=self.cache, backend=backend)
        worker = SparkMailboxWorker(lab, spark, contract_bytes=self.contract_bytes, idempotency_key=self.idem)
        with self.assertRaises(ValueError):
            worker._admit(rid, self.package, self.message)
        backend.catalog.assert_not_called()
        lab.admit.assert_not_called()

    def test_deduplicated_run_record_must_match_the_transferred_blob_size(self):
        from jiuwenswarm.lab_agent import probe_contract

        document = self.package["release"]["document"]
        shared = document["workload"]["assets"][0]
        record = document["run_record"]
        record["sha256"] = shared["sha256"]
        policy = Policy(copy.deepcopy(self.config), self.cache)
        catalog = probe_contract.probe_catalog()
        catalog[probe_contract.ADAPTER]["available"] = True
        backend, lab = Mock(), Mock()
        backend.catalog.return_value = catalog
        spark = SimpleNamespace(policy=policy, cache=self.cache, backend=backend)
        worker = SparkMailboxWorker(lab, spark, contract_bytes=self.contract_bytes,
                                    idempotency_key=self.idem, max_release_bytes=0)
        # A consistent alias reaches the ordinary transfer budget; a conflict stops earlier.
        for size, reason in ((shared["size"], "release byte ceiling"),
                             (shared["size"] + 1, "run record differs")):
            with self.subTest(size=size):
                record["size"] = size
                rid = self.reseal()
                request = prepare_agent_request(
                    self.package, self.message, self.contract_bytes, idempotency_key=self.idem, policy=policy
                )
                policy.config["grants"][request["authorization"]]["request_sha256"] = digest(request)
                with self.assertRaisesRegex(ValueError, reason):
                    worker._admit(rid, self.package, self.message)
                lab.blob_store.assert_not_called()

    def test_rejects_fresh_outer_envelope_with_stale_control_plan_pin(self):
        self.plan["plan_sha256"] = "0" * 64
        self.reject("screening plan", recompute_plan=False)

    def test_rejects_resealed_profile_request(self):
        self.plan["passes"][0]["profiled"] = True
        self.reject("screening plan")

    def test_rejects_wrong_physical_target(self):
        self.plan["context"]["target_id"] += "-other"
        self.reject("physical target")

    def test_rejects_extra_candidate_arm(self):
        second = dict(self.native_plan["arms"][0], id="second")
        self.native_plan["arms"].append(second)
        self.task["arms"]["second"] = {"subject": "candidate"}
        self.reject("screening plan")

    def test_rejects_smoke_cap_shorter_than_prescribed_case(self):
        caps = self.plan["phase_caps"]
        caps["smoke_s"] = self.native_plan["budgets"]["case_s"] - 1
        self.task["constraints"]["wall_clock_s"] = sum(caps.values())
        self.reject("phase caps")

    def test_rejects_different_source_tree_even_when_release_and_subject_agree(self):
        other_tree = "a" * 40
        self.package["release"]["document"]["source"]["head_tree"] = other_tree
        self.package["subjects"]["candidate"]["identity"]["head_tree"] = other_tree
        self.package["subjects"]["candidate"]["payload"]["head_tree"] = other_tree
        self.task["subjects"]["candidate"]["identity"]["head_tree"] = other_tree
        self.reject("registered probe.py tree")

    def test_rejects_resealed_image_outside_operator_pin(self):
        engine = self.package["release"]["document"]["engine"]
        alternate = "sha256:" + "b" * 64
        engine["manifest"]["digest"] = alternate
        self.native_plan["arms"][0]["engine_image"] = engine["repository"] + "@" + alternate
        self.reject("operator image pin mismatch")

    def test_rejects_source_attachment_with_wrong_digest(self):
        self.message["files"][0]["sha256"] = "e" * 64
        self.reject("matching release/attachment")

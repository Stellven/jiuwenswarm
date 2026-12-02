import copy
import importlib.util
import json
import unittest

from jiuwenswarm.lab_agent.assets import digest
from jiuwenswarm.lab_agent.control_evidence import handle_teardown, make_evidence, teardown_proof
from jiuwenswarm.lab_agent.probe_contract import probe_case

try:
    HAS_CONTROL = importlib.util.find_spec("jiuwenswarm.factory.lab_control") is not None
except ModuleNotFoundError:
    HAS_CONTROL = False


@unittest.skipUnless(HAS_CONTROL, "requires lab-manager-v04")
class ControlEvidenceTests(unittest.TestCase):
    def setUp(self):
        from jiuwenswarm.factory.lab_control.lifecycle import directive_key
        from jiuwenswarm.factory.lab_control.verification import evidence_plan_digest

        self.oid = "a" * 64
        self.ctx = dict(version_id="ver-a", target_id="spark", proposal_id="proposal-a", run_id="labrun-a")
        self.plan = dict(
            context=self.ctx,
            purpose="fast_screening",
            passes=[dict(id="smoke", test_ids=["docker-probe"], profiled=False)],
            expected_telemetry={"agent_rss_bytes": {"status": "ok"}, "gpu_count": {"status": "unavailable"}},
        )
        self.plan["plan_sha256"] = evidence_plan_digest(self.plan)
        self.package = {"lab_task": {"extensions": {"factory.lab-control": self.plan}}}
        self.req = dict(
            target="spark",
            request_id="request-1",
            attempt_id="attempt-1",
            arms=[{"id": "B"}],
            cases=[probe_case("B")],
            package_sha256=digest(self.package),
        )
        self.rows = [
            dict(
                kind="container",
                name="worker",
                state="removed",
                object_id=self.oid,
                attempt_id="attempt-1",
                generation=2,
            )
        ]
        self.report = dict(
            request_id="request-1",
            attempt_id="attempt-1",
            cleanup_status="clean",
            machine_readiness="ready",
            execution_outcome="completed",
            check_outcome="passed",
            cleanup={"journaled_resources": self.rows},
        )
        self.job = dict(
            self.report,
            target="spark",
            request=self.req,
            generation=2,
            report_validity="valid",
            manifest_sha256="b" * 64,
        )
        self.sample = dict(
            schema="spark-agent.telemetry/1",
            phase="infrastructure-probe",
            request_id="request-1",
            attempt_id="attempt-1",
            container_id=self.oid,
            agent={"rss_bytes": 6789},
            system_mem_available_bytes=123456,
        )
        self.directive = dict(
            schema="factory.lab-directive/1",
            target_id="spark",
            version_id="ver-a",
            run_id="labrun-a",
            action="teardown_container",
            reason="Clean the attempt",
        )
        self.directive["idem_key"] = directive_key(self.directive)

    def evidence(self):
        return json.loads(
            make_evidence(self.package, self.req, self.report, json.dumps(self.sample).encode())
        )

    def test_control_evidence_derives_values_and_reports_missing_data(self):
        evidence = self.evidence()
        self.assertEqual(evidence["telemetry"]["agent_rss_bytes"], {"status": "ok", "value": 6789})
        self.assertEqual(evidence["telemetry"]["gpu_count"]["status"], "unavailable")
        self.assertIsNone(evidence["telemetry"]["gpu_count"]["value"])
        self.assertEqual(evidence["run_id"], self.ctx["run_id"])
        self.assertEqual(evidence["paired_samples"], [])
        self.assertEqual(evidence["failure_class"], "none")
        self.report["cleanup_status"] = "uncertain"
        self.assertEqual(self.evidence()["failure_class"], "infra_failed")

    def test_changed_policy_or_a_sample_from_another_attempt_is_rejected(self):
        self.sample["attempt_id"] = "elsewhere"
        with self.assertRaises(ValueError):
            self.evidence()
        self.sample["attempt_id"] = "attempt-1"
        self.sample["container_id"] = "d" * 64
        with self.assertRaises(ValueError):
            self.evidence()
        self.sample["container_id"] = self.oid
        self.plan["expected_telemetry"] = {}
        with self.assertRaises(ValueError):
            self.evidence()

    def test_cancelled_probe_reports_inconclusive_partial_with_no_assumed_test_failure(self):
        from jiuwenswarm.lab_agent.factory_bridge import factory_report

        self.req.update(package_sha256="", contract_sha256="c" * 64)
        self.package["contract"] = {"document": {"measurement": {"metrics": {}}}}
        self.package["lab_task"].update(contract={"id": "c", "sha256": "c" * 64}, lab_task_id="test")
        self.package["package_id"] = "labpkg-1"
        self.req["package_sha256"] = digest(self.package)
        self.report.update(
            schema="spark-agent.report/1",
            report_validity="valid",
            request_sha256=digest(self.req),
            execution_outcome="cancelled",
            check_outcome="incomplete",
            observations=[],
            checks=[],
            missing=[{"case": "docker-probe"}],
        )
        from jiuwenswarm.lab_agent.journal import canonical

        manifest = dict(
            schema="spark-agent.manifest/1",
            attempt_id="attempt-1",
            artifacts=[
                dict(name="report.json", sha256=digest(self.report), size=len(canonical(self.report)))
            ],
        )
        sidecar = make_evidence(self.package, self.req, self.report, None)
        self.assertEqual(json.loads(sidecar)["failure_class"], "none")
        body = factory_report(self.package, self.req, self.report, manifest, control_evidence=sidecar)
        self.assertEqual(body["outcome"], "partial")
        self.assertEqual(body["results"], [])
        self.assertEqual(body["not_run"][0]["test_id"], "docker-probe")
        self.report["cleanup_status"] = "uncertain"
        self.assertEqual(self.evidence()["failure_class"], "infra_failed")

    def test_unicode_lifecycle_directives_use_the_mailbox_encoding(self):
        from jiuwenswarm.factory.lab_control.lifecycle import _directive

        reason = "Vérifié sur l’hôte"
        for action, scope in (("teardown_container", {"run_id": self.ctx["run_id"]}),
                              ("gc_image", {"image_digest": "sha256:" + self.oid})):
            with self.subTest(action=action):
                directive = _directive(action, self.ctx["version_id"], self.ctx["target_id"], reason, **scope)
                wire_body = {key: value for key, value in directive.items() if key != "idem_key"}
                self.assertEqual(directive["idem_key"], "directive-" + digest(wire_body))
                if action == "teardown_container":
                    self.assertTrue(teardown_proof(self.package, directive, self.job, self.rows)["ack"])
                    with self.assertRaises(ValueError):
                        teardown_proof(self.package, dict(directive, reason=reason + "!"), self.job, self.rows)

    def test_teardown_bound_to_receipt_identity_and_verified_removal(self):
        self.assertEqual(
            teardown_proof(self.package, self.directive, self.job, self.rows)["removed_container_ids"],
            [self.oid],
        )
        for bad in [
            dict(self.directive, run_id="other-run"),
            dict(self.directive, idem_key="other-key"),
            dict(self.directive, action="gc_image"),
        ]:
            with self.subTest(directive=bad), self.assertRaises(ValueError):
                teardown_proof(self.package, bad, self.job, self.rows)
        with self.assertRaises(ValueError):
            teardown_proof(self.package, self.directive, self.job, [dict(self.rows[0], state="created")])
        with self.assertRaises(ValueError):
            teardown_proof(
                self.package, self.directive, dict(self.job, machine_readiness="quarantined"), self.rows
            )
        with self.assertRaises(ValueError):
            teardown_proof(self.package, self.directive, self.job, [])

    def test_unrelated_questions_remain_open_and_cleanup_answer_is_replayable(self):
        from unittest.mock import Mock

        lab = Mock()
        messages = [
            dict(id=key, sender="factory", type="question", body={"text": text})
            for key, text in (("q1", "unrelated"), ("q2", json.dumps(self.directive)))
        ]
        thread = {"messages": messages, "open_questions": ["q1", "q2"]}
        self.assertTrue(handle_teardown(lab, "request-1", self.package, self.job, self.rows, thread))
        lab.answer.assert_called_once()
        args = lab.answer.call_args
        self.assertEqual(args.args[:2], ("request-1", "q2"))
        thread["messages"].append(
            dict(
                id="answer", sender="lab", type="answer", body={"question": "q2", "data": args.kwargs["data"]}
            )
        )
        thread["open_questions"] = ["q1"]
        self.assertTrue(handle_teardown(lab, "request-1", self.package, self.job, self.rows, thread))
        lab.answer.assert_called_once()
        bad_thread = copy.deepcopy(thread)
        bad_thread["messages"][-1]["body"]["data"]["result"]["manifest_sha256"] = "d" * 64
        self.assertFalse(handle_teardown(lab, "request-1", self.package, self.job, self.rows, bad_thread))

    def test_no_start_requires_positive_inventory_and_replays_the_original_result(self):
        from unittest.mock import Mock

        lab = Mock()
        package = dict(self.package, package_id="package-1")
        question = dict(id="q", sender="factory", type="question", body={"text": json.dumps(self.directive)})
        thread = dict(state="cancelled", open_questions=["q"], messages=[question])
        check = Mock(side_effect=[OSError("Docker unreachable"), True])
        def respond():
            self.assertTrue(handle_teardown(lab, "req", package, None, [], thread,
                                           attempt_id="attempt", confirm_unstarted=check))
            return lab.answer.call_args.kwargs["data"]
        args = dict(request_id="req", attempt_id="attempt", package_id="package-1")
        declined = respond()
        self.assertEqual(declined["result"], dict(ack=False, cleanup_status="uncertain", **args))
        self.assertFalse(declined["ack"])
        accepted = respond()
        self.assertEqual(accepted["result"], dict(ack=True, cleanup_status="not_started", removed_container_ids=[], **args))
        thread["messages"].append(dict(sender="lab", type="answer", body={"question": "q", "data": accepted}))
        thread["open_questions"].clear()
        respond()
        self.assertEqual(check.call_count, 2)
        self.assertEqual(lab.answer.call_count, 2)

    def test_legacy_negative_only_completes_polling_with_quarantined_bound_report(self):
        from unittest.mock import Mock

        lab = Mock()
        thread = dict(
            state="reported", open_questions=[], messages=[
                dict(id="q", sender="factory", type="question", body={"text": json.dumps(self.directive)}),
                dict(sender="lab", type="answer", body={"question": "q", "data": {"ack": False}}),
            ]
        )
        self.assertFalse(handle_teardown(lab, "request-1", self.package, self.job, self.rows, thread))
        self.job.update(machine_readiness="quarantined", cleanup_status="uncertain")
        self.assertTrue(handle_teardown(lab, "request-1", self.package, self.job, self.rows, thread))
        self.assertFalse(handle_teardown(lab, "other-request", self.package, self.job, self.rows, thread))
        lab.answer.assert_not_called()

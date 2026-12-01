"""Manager-side custody preconditions and post-recovery semantics, fully offline."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from jiuwenswarm.lab_agent.journal import canonical
from jiuwenswarm.lab_agent.muk_receiver import ACK_PREFIX, _post_custody, custody_ack, receive_spark_report


class MukCustodyTests(unittest.TestCase):
    def setUp(self):
        self.ack = {
            "schema": "spark-agent.ack/1",
            "attempt_id": "fixture-one",
            "manifest_sha256": "1" * 64,
            "receipt_sha256": "2" * 64,
        }
        self.native = {"request_id": "r", "budgets": {"evidence_bytes": 16}}
        self.manager = Mock(route="mailbox")
        self.manager.store.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.package = {"origin": {"task_id": "t"}, "lab_task": {}}
        self.manager.mailbox.package.return_value = self.package

    def test_only_accept_a_canonical_versioned_ack_question(self):
        text = ACK_PREFIX + canonical(self.ack).decode()
        self.assertEqual(custody_ack({"text": text}), self.ack)
        self.assertIsNone(custody_ack({"text": "What was the peak RSS?"}))
        for body in [
            {"text": text, "wants": {}},
            {"text": text + " "},
            {"text": ACK_PREFIX + "{}"},
            {"text": ACK_PREFIX + canonical(dict(self.ack, attempt_id="../fixture")).decode()},
            {"text": ACK_PREFIX + canonical(dict(self.ack, receipt_sha256="")).decode()},
        ]:
            with self.subTest(body=body), self.assertRaises(ValueError):
                custody_ack(body)

    def test_refuse_before_ingestion_without_mailbox_request_binding_or_questions(self):
        self.manager.route = "queue"
        with self.assertRaisesRegex(ValueError, "mailbox-routed"):
            receive_spark_report(self.manager, "t", "r", self.native)
        self.manager.route = "mailbox"
        with self.assertRaisesRegex(ValueError, "approved Spark request"):
            receive_spark_report(self.manager, "t", "another", self.native)
        self.package["lab_task"]["questions"] = {"allowed": False}
        with self.assertRaisesRegex(ValueError, "questions disabled"):
            receive_spark_report(self.manager, "t", "r", self.native)
        self.manager.report.assert_not_called()
        self.manager.ask.assert_not_called()

    def test_bound_report_attachments_before_factory_ingestion(self):
        manifest = dict(name="spark-manifest.json", size=52, sha256="1" * 64)
        report = dict(name="spark-report.json", size=16, sha256="2" * 64)
        envelope = {"id": "lab-000002", "sender": "lab", "type": "report"}
        self.manager.mailbox.thread.return_value = {"state": "reported", "ignored": [], "messages": [envelope]}
        for files in [[report], [report, manifest, report], [dict(report, size=17), manifest]]:
            envelope["files"] = files
            with self.subTest(files=files), self.assertRaises(ValueError):
                receive_spark_report(self.manager, "t", "r", self.native)
        self.manager.report.assert_not_called()
        envelope["files"] = [report, manifest]
        self.manager.report.return_value = {"state": "reported", "valid": False, "problems": ["invalid receipt"]}
        with self.assertRaisesRegex(ValueError, "factory did not accept"):
            receive_spark_report(self.manager, "t", "r", self.native)
        self.manager.store.put_artifact.assert_not_called()
        self.manager.ask.assert_not_called()

    def test_recover_after_question_committed_but_connection_lost(self):
        messages = []
        self.manager.mailbox.thread.return_value = {"messages": messages}

        def lost_response(task_id, request_id, text):
            messages.append({"sender": "factory", "type": "question", "body": {"text": text}})
            raise ConnectionError("lost response after commit")

        self.manager.ask.side_effect = lost_response
        with tempfile.TemporaryDirectory() as root:
            self.manager.store.home = Path(root)
            record = {"location": "stored-custody-envelope"}
            (Path(root) / record["location"]).write_bytes(canonical(self.ack))
            with self.assertRaises(ConnectionError):
                _post_custody(self.manager, "t", "r", record, self.ack)
            _post_custody(self.manager, "t", "r", record, self.ack)
        self.assertEqual(self.manager.ask.call_count, 1)
        self.assertEqual(custody_ack(messages[0]["body"]), self.ack)

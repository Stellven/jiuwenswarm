"""Real Muk Manager and HTTP mailbox, plus deterministic Spark execution and fixture image inspection."""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import os
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

from deploy.lab_agent.mailbox_fixture import dispatch_smoke, mailbox_peers, smoke_worker
from deploy.lab_agent.offline_demo import FixtureBackend, setup
from jiuwenswarm.lab_agent.journal import canonical


@unittest.skipUnless(
    importlib.util.find_spec("jiuwenswarm.factory"), "run deploy/lab_agent/test_muk_integration.sh"
)
class RealMailboxTests(unittest.TestCase):
    task_id = "smoke"
    idem = "offline-dispatch"

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.backend = FixtureBackend()
        self.native, self.cfg, self.agent = setup(self.root / "spark", self.backend)
        self.agent.reconcile()
        self.manager, self.lab_box = self.enterContext(mailbox_peers(self.root))

    def send(self, *, approved=True):
        self.request, self.contract_bytes = dispatch_smoke(
            self.root, self.manager, self.native, self.cfg, self.task_id, self.idem, approved=approved
        )
        self.request_id, self.attempt = self.request["request_id"], self.request["attempt_id"]
        self.open_worker()

    def open_worker(self):
        self.worker = smoke_worker(self.root, self.lab_box, self.agent, self.request, self.contract_bytes)
        self.muk = self.worker.lab

    def step(self):
        self.worker.step(self.request_id)

    def follow(self, max_steps):
        from jiuwenswarm.lab_agent.muk_worker import follow

        stop = Mock()
        stop.is_set.side_effect = [False] * max_steps + [True]
        follow(self.worker, self.request_id, stop)
        return stop

    def thread(self):
        return self.manager.mailbox.thread(self.request_id)

    def execute(self):
        self.step()
        self.assertTrue(self.agent.once())
        self.assertEqual(self.backend.launches, 1)
        self.step()
        self.assertEqual(self.thread()["state"], "reported")

    def _send_indexed_image(self):
        release = self.manager.release
        index = "sha256:" + "a" * 64
        manifest = self.native["arms"][0]["engine_image"].partition("@")[2]
        config = "sha256:" + "b" * 64

        def indexed_release(*args, engine, **kwargs):
            engine = dict(engine, platform="linux/arm64/v8", index_digest=index, config_digest=config)
            return release(*args, engine=engine, **kwargs)

        with patch.object(self.manager, "release", side_effect=indexed_release):
            self.send()
        image = dict(Id=config, Os="linux", Architecture="arm64", Variant="v8")
        lookup = {manifest: image, index: dict(image, Descriptor={"digest": manifest})}
        self.worker.docker = lookup.get
        return lookup[index]

    def test_indexed_image_executes_same_pinned_manifest_and_returns_custody(self):
        from jiuwenswarm.lab_agent.muk_receiver import receive_spark_report

        self._send_indexed_image()
        self.execute()
        package = self.manager.mailbox.package(self.request_id)
        engine = package["release"]["document"]["engine"]
        image = self.muk.admission(self.request_id)["image"]
        self.assertEqual(image["platform"], engine["platform"])
        self.assertEqual(image["local_id"], engine["config"]["digest"])
        self.assertEqual(image["manifest_digest"], engine["manifest"]["digest"])
        receipt = receive_spark_report(self.manager, self.task_id, self.request_id, self.request)
        self.step()
        self.assertEqual(self.agent.journal.get(self.attempt)["receipt_sha256"], receipt["receipt_sha256"])

    def test_index_with_same_config_and_wrong_child_manifest_cannot_launch(self):
        selected = self._send_indexed_image()
        selected["Descriptor"] = {"digest": "sha256:" + "0" * 64}
        self.assertEqual(self.worker.step(self.request_id), "rejected")
        self.assertEqual(self.thread()["state"], "rejected")
        self.assertEqual(self.backend.launches, 0)
        self.assertIsNone(self.agent.journal.active())

    def test_manager_ingests_all_bytes_before_replayed_custody_ack(self):
        from jiuwenswarm.lab_agent.muk_receiver import receive_spark_report

        self.send()
        self.execute()
        messages = self.thread()["messages"]
        self.assertEqual([m["type"] for m in messages][0], "request")
        self.assertTrue({"accepted", "progress", "report"}.issubset({m["type"] for m in messages}))
        body = self.manager.report(self.task_id, self.request_id)
        self.assertTrue(body["valid"], body["problems"])
        self.assertEqual(body["report"]["verdict"], "pass")
        self.assertEqual(
            {r["metric"]: r["value"] for r in body["report"]["results"]},
            {
                "latency_s": 0.125,
                "input_tokens": 2,
                "output_tokens": 1,
            },
        )
        self.assertEqual([r["verdict"] for r in body["report"]["checks"]], ["pass"])
        self.assertEqual(self.muk.admission(self.request_id)["decision"], "admitted")
        self.assertEqual(
            self.muk.admission(self.request_id)["release_digest"], body["report"]["release_digest"]
        )
        manifest = self.agent.evidence.manifest(self.attempt)
        names = {ref["name"] for ref in body["report"]["files"]}
        readable = importlib.util.find_spec("jiuwenswarm.factory.lab_report_markdown") is not None
        self.assertIn("spark-manifest.json", names)
        self.assertEqual("report.md" in names, readable)
        self.assertEqual(len(names), len(manifest["artifacts"]) + 1 + int(readable))
        for row in body["report"]["files"]:
            data = self.manager.store.artifact_bytes(self.task_id, row["artifact_id"])
            self.assertEqual(len(data), row["size"])
            self.assertEqual(hashlib.sha256(data).hexdigest(), row["sha256"])
        self.assertIsNone(self.agent.journal.get(self.attempt)["receipt_sha256"])
        with self.assertRaisesRegex(ValueError, "evidence is retained"):
            self.agent.evidence.retire(self.agent.journal, self.attempt)
        ack = receive_spark_report(self.manager, self.task_id, self.request_id, self.request)
        self.assertEqual(receive_spark_report(self.manager, self.task_id, self.request_id, self.request), ack)
        self.step()
        self.step()
        self.assertEqual(self.agent.journal.get(self.attempt)["receipt_sha256"], ack["receipt_sha256"])
        self.assertEqual(self.thread()["open_questions"], [])
        self.agent.evidence.retire(self.agent.journal, self.attempt)
        self.assertEqual(self.agent.journal.get(self.attempt)["transfer_state"], "retired")
        self.assertFalse(self.agent.once())
        self.assertEqual(self.backend.launches, 1)

    def test_required_markdown_is_admitted_only_by_a_factory_with_readable_reports(self):
        from deploy.lab_agent import mailbox_fixture

        original = mailbox_fixture.task_for

        def require_markdown(native, contract):
            task = original(native, contract)
            task.setdefault("deliverables", {})["files"] = [{"name": "report.md", "media_type": "text/markdown"}]
            return task

        with patch.object(mailbox_fixture, "task_for", side_effect=require_markdown):
            self.send()
        self.step()
        thread = self.thread()
        if importlib.util.find_spec("jiuwenswarm.factory.lab_report_markdown") is None:
            self.assertEqual(thread["state"], "rejected")
            self.assertIn("requires the M2 reporting modules", thread["messages"][-1]["body"]["reason"])
            self.assertEqual(self.backend.launches, 0)
        else:
            self.assertIn(thread["state"], {"accepted", "running"})
            self.assertTrue(self.agent.once())
            self.step()
            self.assertIn("report.md", [ref["name"] for ref in self.thread()["messages"][-1]["files"]])

    def test_report_response_lost_after_publication(self):
        self.send()
        self.step()
        self.assertTrue(self.agent.once())
        original_post = self.lab_box.post

        def lose_report_reply(request_id, sender, kind, body=None, files=()):
            result = original_post(request_id, sender, kind, body, files)
            if kind == "report":
                raise ConnectionResetError("fixture lost response after durable report")
            return result

        with patch.object(self.lab_box, "post", side_effect=lose_report_reply):
            with self.assertRaises(ConnectionResetError):
                self.step()
        self.step()
        types = [m["type"] for m in self.thread()["messages"]]
        self.assertEqual(types.count("report"), 1)
        self.assertEqual(types.count("accepted"), 1)
        self.assertFalse(self.agent.once())
        self.assertEqual(self.backend.launches, 1)

    def test_manager_download_outage_retries_without_recording_an_invalid_report(self):
        from jiuwenswarm.factory.lab_http import RemoteError
        from jiuwenswarm.factory.store import NotFound
        from jiuwenswarm.lab_agent.muk_receiver import receive_spark_report

        self.send()
        self.execute()
        path = self.manager.mailbox.file_path

        def outage(rid, reference):
            if reference["name"] == "spark-manifest.json":
                raise RemoteError("interrupted fixture download")
            return path(rid, reference)

        with patch.object(self.manager.mailbox, "file_path", side_effect=outage):
            with self.assertRaisesRegex(OSError, "retry collection"):
                receive_spark_report(self.manager, self.task_id, self.request_id, self.request)
        with self.assertRaises(NotFound):
            self.manager.store.read(self.task_id, self.request_id + ":report")
        self.assertEqual(self.thread()["open_questions"], [])
        self.assertIsNone(self.agent.journal.get(self.attempt)["receipt_sha256"])
        receipt = receive_spark_report(self.manager, self.task_id, self.request_id, self.request)
        self.step()
        self.assertEqual(self.agent.journal.get(self.attempt)["receipt_sha256"], receipt["receipt_sha256"])
        self.assertEqual(self.backend.launches, 1)

    def test_manager_repairs_changed_download_cache_before_immutable_registration(self):
        from jiuwenswarm.factory.lab_http import RemoteError
        from jiuwenswarm.factory.store import NotFound
        from jiuwenswarm.lab_agent.muk_receiver import receive_spark_report

        self.send()
        self.execute()
        ref = next(row for row in self.manager.mailbox.latest(self.request_id, "report")["files"]
                   if row["name"] == "spark-report.json")
        cached = self.manager.mailbox.file_path(self.request_id, ref)
        original = cached.read_bytes()
        changed = bytes([original[0] ^ 1]) + original[1:]
        cached.chmod(0o600)
        cached.write_bytes(changed)
        download = type(self.manager.mailbox)._download

        def disconnect_repair(client, kind, rid, reference, store, progress=None):
            if client is not self.manager.mailbox and reference["sha256"] == ref["sha256"]:
                raise RemoteError("fixture repair unavailable")
            return download(client, kind, rid, reference, store, progress)

        with patch.object(type(self.manager.mailbox), "_download", disconnect_repair):
            with self.assertRaisesRegex(OSError, "could not be recovered"):
                receive_spark_report(self.manager, self.task_id, self.request_id, self.request)
        artifact_id = f'{self.request_id}:file:{ref["sha256"][:16]}:{ref["name"]}'
        with self.assertRaises(NotFound):
            self.manager.store.read_artifact(self.task_id, artifact_id)
        self.assertEqual(self.thread()["open_questions"], [])
        receipt = receive_spark_report(self.manager, self.task_id, self.request_id, self.request)
        self.step()
        self.assertEqual(cached.read_bytes(), original)
        self.assertEqual(self.manager.store.artifact_bytes(self.task_id, artifact_id), original)
        self.assertEqual(self.agent.journal.get(self.attempt)["receipt_sha256"], receipt["receipt_sha256"])
        self.assertEqual(self.backend.launches, 1)

    def test_semantically_valid_forged_metric_does_not_acknowledge_custody(self):
        from jiuwenswarm.lab_agent.muk_receiver import receive_spark_report

        self.send()
        self.step()
        self.assertTrue(self.agent.once())
        original_post = self.lab_box.post

        def replace_measurement(request_id, sender, kind, body=None, files=()):
            if kind == "report":
                body = copy.deepcopy(body)
                body["results"][0]["value"] = 100
            return original_post(request_id, sender, kind, body, files)

        with patch.object(self.lab_box, "post", side_effect=replace_measurement):
            self.step()
        self.assertTrue(self.manager.report(self.task_id, self.request_id)["valid"])
        with self.assertRaisesRegex(ValueError, "native Spark projection"):
            receive_spark_report(self.manager, self.task_id, self.request_id, self.request)
        self.assertIsNone(self.agent.journal.get(self.attempt)["receipt_sha256"])
        self.assertEqual(self.thread()["open_questions"], [])

    def test_manager_rejects_unreportable_evidence_budget_before_accepting_an_attempt(self):
        budget = self.native["budgets"]["evidence_bytes"]
        self.native["budgets"]["evidence_bytes"] = 1
        self.send()
        self.step()
        thread = self.thread()
        self.assertEqual(thread["state"], "rejected")
        self.assertIn("Evidence budget", str(thread["messages"][-1]["body"]))
        self.assertIsNone(self.agent.journal.active())
        self.assertEqual(self.backend.launches, 0)

        self.task_id, self.idem = "next-smoke", "feasible-budget"
        self.native["budgets"]["evidence_bytes"] = budget
        self.send()
        self.execute()

    def test_manager_receives_case_error_and_retains_unscorable_response(self):
        from jiuwenswarm.lab_agent.muk_receiver import receive_spark_report

        self.send()
        case = self.request["cases"][0]
        reason = "Missing token counts in response"
        raw = b'{"response": {}}'

        def unscorable_result(request, assets, directory, **callbacks):
            path = directory / case["arm"] / case["id"] / "response.json"
            path.parent.mkdir(parents=True)
            path.write_bytes(raw)
            return {"execution_outcome": "partial", "case_errors": {case["arm"]: {case["id"]: reason}}}

        self.step()
        with patch.object(self.backend, "execute", side_effect=unscorable_result) as execute:
            self.assertTrue(self.agent.once())
            execute.assert_called_once()
        self.step()
        result = self.manager.report(self.task_id, self.request_id)
        self.assertTrue(result["valid"], result["problems"])
        report = result["report"]
        self.assertEqual(report["outcome"], "partial")
        self.assertEqual(report["not_run"], [{"test_id": case["id"], "reason": reason}])
        self.assertEqual((report["results"], report["checks"]), ([], []))
        raw_file = next(row for row in report["files"] if row["sha256"] == hashlib.sha256(raw).hexdigest())
        self.assertEqual(self.manager.store.artifact_bytes(self.task_id, raw_file["artifact_id"]), raw)
        ack = receive_spark_report(self.manager, self.task_id, self.request_id, self.request)
        self.step()
        self.assertEqual(self.agent.journal.get(self.attempt)["receipt_sha256"], ack["receipt_sha256"])

    def test_failed_correctness_check_still_returns_verifiable_evidence(self):
        from jiuwenswarm.lab_agent.muk_receiver import receive_spark_report

        self.native["cases"][0]["config"]["expected"] = "deliberately wrong"
        self.send()
        self.execute()
        result = self.manager.report(self.task_id, self.request_id)
        self.assertTrue(result["valid"], result["problems"])
        self.assertEqual(result["report"]["verdict"], "fail")
        self.assertEqual(result["report"]["checks"][0]["verdict"], "fail")
        ack = receive_spark_report(self.manager, self.task_id, self.request_id, self.request)
        self.step()
        self.assertEqual(ack["receipt_sha256"], self.agent.journal.get(self.attempt)["receipt_sha256"])

    def _assert_sealed_file_loss_reaches_manager(self, *, remove):
        self.send()
        self.step()
        self.assertTrue(self.agent.once())
        job = self.agent.journal.get(self.attempt)
        case = self.request["cases"][0]
        raw = self.agent.evidence.directory(self.attempt) / case["arm"] / case["id"] / "response.json"
        if remove:
            raw.unlink()
        else:
            data = raw.read_bytes()
            raw.chmod(0o600)
            raw.write_bytes(bytes([data[0] ^ 1]) + data[1:])
        self.assertEqual(self.worker.step(self.request_id), "failed")
        self.assertEqual(self.thread()["state"], "failed")
        self.assertIsNone(self.manager.mailbox.latest(self.request_id, "report"))
        self.assertEqual(self.worker.step(self.request_id), "failed")
        self.assertFalse(self.agent.once())
        self.assertEqual(self.backend.launches, 1)
        after = self.agent.journal.get(self.attempt)
        self.assertEqual(after["manifest_sha256"], job["manifest_sha256"])
        self.assertIsNone(after["receipt_sha256"])

    def test_missing_sealed_output_fails_delivery_without_rerunning(self):
        self._assert_sealed_file_loss_reaches_manager(remove=True)

    def test_changed_sealed_output_fails_delivery_without_rerunning(self):
        self._assert_sealed_file_loss_reaches_manager(remove=False)

    def test_busy_journal_retries_pending_receipt_without_rerunning(self):
        from contextlib import closing
        from jiuwenswarm.lab_agent.muk_receiver import receive_spark_report
        from jiuwenswarm.lab_agent.muk_worker import follow

        self.send()
        self.execute()
        ack = receive_spark_report(self.manager, self.task_id, self.request_id, self.request)
        with closing(sqlite3.connect(self.agent.journal.path)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            stop = Mock()
            stop.is_set.side_effect = [False, False, True]
            stop.wait.side_effect = lambda _: writer.rollback()
            follow(self.worker, self.request_id, stop)
            stop.wait.assert_called_once()
        self.assertEqual(self.agent.journal.get(self.attempt)["receipt_sha256"], ack["receipt_sha256"])
        self.assertEqual(self.thread()["open_questions"], [])
        self.assertEqual(self.backend.launches, 1)

    def test_follow_stops_on_wrong_binding_and_denied_http_token(self):
        self.send()
        for field, value, expected in (
            (self.worker, {"key": "different-key"}, "Operator binding differs"),
            (self.lab_box, {"token": "invalid-fixture-token"}, "HTTP 401"),
            (self.lab_box, {"token": self.manager.mailbox.token}, "HTTP 403"),
        ):
            with self.subTest(expected=expected), patch.multiple(field, **value):
                with self.assertLogs("jiuwenswarm.lab_agent.muk_worker", level="ERROR") as logs:
                    stop = self.follow(2)
                stop.wait.assert_not_called()
                self.assertIn("stopped for request " + self.request_id, logs.output[0])
                self.assertIn(expected, logs.output[0])
                self.assertFalse(next(iter(value.values())) in logs.output[0])
                self.assertEqual([m["type"] for m in self.thread()["messages"]], ["request"])
                self.assertIsNone(self.agent.journal.active())

    def test_held_request_waits_before_admission_then_returns_the_bound_report(self):
        from jiuwenswarm.lab_agent.muk_receiver import receive_spark_report

        if not hasattr(self.lab_box, "set_delivery_readiness"):
            self.skipTest("Legacy mailbox has no preparation holds")
        self.send()
        held = self.lab_box.set_delivery_readiness(self.request_id, False, "waiting for inputs")
        with patch.object(self.worker, "_admit") as admit, patch.object(self.agent, "submit") as submit:
            self.assertEqual(self.follow(3).wait.call_args_list, [call(2)] * 3)
            with patch.object(self.worker, "key", "other-dispatch"):
                with self.assertRaisesRegex(ValueError, "Operator binding differs"):
                    self.step()
            admit.assert_not_called()
            submit.assert_not_called()
        self.assertEqual([m["type"] for m in self.thread()["messages"]], ["request"])
        self.assertEqual(self.backend.launches, 0)
        released = self.lab_box.set_delivery_readiness(self.request_id, True)
        self.assertEqual(held["receipt_sequence"], released["receipt_sequence"])
        self.execute()
        receipt = receive_spark_report(self.manager, self.task_id, self.request_id, self.request)
        self.assertEqual(self.worker.step(self.request_id), "acknowledged")
        self.assertEqual(self.agent.journal.get(self.attempt)["receipt_sha256"], receipt["receipt_sha256"])
        self.assertEqual(self.backend.launches, 1)

    def test_only_an_unsupported_queue_allows_admission_without_a_readiness_check(self):
        from jiuwenswarm.factory.lab_http import RemoteError

        self.send()
        for failure in (RemoteError("GET /v1/queue: 403 Forbidden"), ConnectionResetError()):
            with self.subTest(failure=type(failure)), patch.object(
                self.lab_box, "delivery_queue", side_effect=failure, create=True
            ), patch.object(self.worker, "_admit") as admit:
                with self.assertRaises(type(failure)):
                    self.step()
                admit.assert_not_called()
        with patch.object(self.lab_box, "delivery_queue", side_effect=NotImplementedError, create=True):
            self.execute()

    def test_unpublished_request_waits_but_other_profile_and_owner_stop(self):
        self.send()
        with patch.object(self, "request_id", "labreq-" + "a" * 24):
            self.follow(1).wait.assert_called_once_with(2)

        with patch.object(self.muk, "profile", "another-spark"):
            with self.assertLogs("jiuwenswarm.lab_agent.muk_worker", level="ERROR") as logs:
                self.follow(2).wait.assert_not_called()
            self.assertIn("different Lab Agent profile", logs.output[0])
        self.assertEqual(self.thread()["state"], "requested")
        with patch.object(self.muk, "name", "another-agent"):
            self.muk.accept(self.request_id)
        with self.assertLogs("jiuwenswarm.lab_agent.muk_worker", level="ERROR") as logs:
            self.follow(2).wait.assert_not_called()
        self.assertIn("Another Lab Agent already owns", logs.output[0])
        self.assertEqual([m["type"] for m in self.thread()["messages"]], ["request", "accepted"])
        self.assertIsNone(self.agent.journal.active())

    def test_follow_reconciles_cancel_that_won_the_accept_race(self):
        self.send()
        original_accept = self.muk.accept

        def raced_accept(rid, note):
            self.manager.cancel(self.task_id, rid, "cancelled during admission")
            self.muk.cancelled(rid)  # A second worker acknowledged the cancellation first.
            return original_accept(rid, note)

        with patch.object(self.muk, "accept", side_effect=raced_accept):
            stop = self.follow(3)
        stop.wait.assert_called_once()
        self.assertEqual(self.thread()["state"], "cancelled")
        self.assertIsNone(self.agent.journal.active())
        self.assertEqual(self.backend.launches, 0)

    def test_follow_stops_on_permanent_local_errors_and_omits_message_contents(self):
        self.send()
        for kind in (KeyError, TypeError, RuntimeError, PermissionError, sqlite3.OperationalError):
            with self.subTest(kind=kind), patch.object(
                self.worker, "step", side_effect=kind("private detail")
            ) as step:
                with self.assertLogs("jiuwenswarm.lab_agent.muk_worker", level="ERROR") as logs:
                    stop = self.follow(2)
                stop.wait.assert_not_called()
                step.assert_called_once_with(self.request_id)
                self.assertIn(kind.__name__, logs.output[0])
                self.assertNotIn("private detail", logs.output[0])

    def test_follow_stops_on_persistent_message_conflict(self):
        self.send()
        # Posting progress before accepting consistently returns HTTP 409.
        with patch.object(self.muk, "accept", side_effect=self.muk.progress) as writes:
            with self.assertLogs("jiuwenswarm.lab_agent.muk_worker", level="ERROR") as logs:
                stop = self.follow(4)
        self.assertIn("HTTP 409", logs.output[0])
        self.assertEqual(writes.call_count, 2)
        stop.wait.assert_called_once()
        self.assertEqual(self.thread()["state"], "requested")
        self.assertEqual(self.backend.launches, 0)

    def test_follow_retries_transient_errors_and_resets_backoff_after_progress(self):
        from jiuwenswarm.factory.lab_http import RemoteError
        from jiuwenswarm.lab_agent.service import Deferred

        self.send(approved=False)
        original_step = self.worker.step
        events = iter((
            ConnectionResetError(), RemoteError("GET /v1/requests: 503 busy"), "waiting", Deferred(),
        ))

        def step(rid):
            event = next(events, None)
            if event is None:
                return original_step(rid)
            if isinstance(event, ConnectionResetError):
                # Exercise Muk's RemoteError wrapping a real transport exception.
                with patch.object(self.lab_box, "_connection") as connection:
                    connection.return_value.request.side_effect = event
                    self.lab_box.post(rid, "lab", "accepted", {})
            if isinstance(event, Exception):
                raise event
            return event

        with patch.object(self.worker, "step", side_effect=step):
            stop = self.follow(6)
        self.assertEqual(stop.wait.call_args_list, [call(4), call(8), call(2), call(4)])
        self.assertEqual(self.thread()["state"], "rejected")
        self.assertIsNone(self.agent.journal.active())
        # Only the request with the invalid grant was rejected.
        self.task_id, self.idem = "successor", "approve-successor"
        self.send()
        self.execute()

    def test_cancel_before_admission_leaves_no_native_attempt(self):
        self.send()
        self.manager.cancel(self.task_id, self.request_id, "withdrawn offline fixture")
        self.step()
        self.assertEqual(self.thread()["state"], "cancelled")
        self.assertIsNone(self.muk.admission(self.request_id))
        with self.assertRaises(KeyError):
            self.agent.journal.get(self.attempt)
        self.assertFalse(self.agent.once())
        self.assertEqual(self.backend.launches, 0)

    def test_unauthorized_and_mismatched_questions_leave_evidence_retained(self):
        from jiuwenswarm.factory.lab_http import RemoteError
        from jiuwenswarm.lab_agent.muk_receiver import ACK_PREFIX, receive_spark_report

        self.send()
        self.execute()
        ack = {
            "schema": "spark-agent.ack/1",
            "attempt_id": self.attempt,
            "manifest_sha256": self.agent.journal.get(self.attempt)["manifest_sha256"],
            "receipt_sha256": "b" * 64,
        }
        with self.assertRaises(RemoteError):
            self.lab_box.post(
                self.request_id, "factory", "question", {"text": ACK_PREFIX + canonical(ack).decode()}
            )
        self.assertEqual(self.thread()["open_questions"], [])
        for override in ({"attempt_id": "another-attempt"}, {"manifest_sha256": "c" * 64}):
            bad_ack = dict(ack, **override)
            self.manager.ask(self.task_id, self.request_id, ACK_PREFIX + canonical(bad_ack).decode())
        self.step()
        self.assertIsNone(self.agent.journal.get(self.attempt)["receipt_sha256"])
        thread = self.thread()
        self.assertEqual(thread["open_questions"], [])
        answers = [m for m in thread["messages"] if m["type"] == "answer"]
        self.assertEqual([m["body"]["data"]["accepted"] for m in answers], [False, False])
        correct = receive_spark_report(self.manager, self.task_id, self.request_id, self.request)
        self.step()
        self.assertEqual(self.agent.journal.get(self.attempt)["receipt_sha256"], correct["receipt_sha256"])

    def test_restart_after_execution_and_after_lost_answer_response(self):
        from jiuwenswarm.lab_agent.muk_receiver import receive_spark_report

        self.send()
        self.step()
        self.assertTrue(self.agent.once())
        self.open_worker()
        self.assertEqual(self.muk.admission(self.request_id)["decision"], "admitted")
        self.step()
        ack = receive_spark_report(self.manager, self.task_id, self.request_id, self.request)
        original_post = self.lab_box.post

        def lose_answer_reply(request_id, sender, kind, body=None, files=()):
            result = original_post(request_id, sender, kind, body, files)
            if kind == "answer":
                raise ConnectionResetError("fixture lost HTTP response to committed ACK answer")
            return result

        with patch.object(self.lab_box, "post", side_effect=lose_answer_reply):
            with self.assertRaises(ConnectionResetError):
                self.step()
        self.open_worker()
        self.step()
        types = [m["type"] for m in self.thread()["messages"]]
        self.assertEqual([types.count(k) for k in ("accepted", "report", "question", "answer")], [1, 1, 1, 1])
        self.assertEqual(self.agent.journal.get(self.attempt)["receipt_sha256"], ack["receipt_sha256"])
        self.assertFalse(self.agent.once())
        self.assertEqual(self.backend.launches, 1)

    def test_serve_cli_runs_bound_request_and_records_manager_custody(self):
        from jiuwenswarm.lab_agent.muk_receiver import receive_spark_report

        self.send()
        root = self.root / "spark"

        def private_file(name, value):
            path = self.root / name
            path.write_text(value)
            path.chmod(0o600)
            return str(path)

        cfg = dict(self.cfg, schema="spark-agent.operator/1", port=0, reserve_bytes=1024)
        cfg["paths"] = {
            "journal": str(root / "state/agent.sqlite3"),
            "lock": str(root / "host.lock"),
            "cache": str(root / "cache"),
            "source": str(root / "examples/inputs"),
            "scratch": str(root / "scratch"),
            "spool": str(root / "spool"),
        }
        cfg["credential_files"] = {
            role: private_file(role, secrets.token_hex(24)) for role in ("control", "reader", "receipt")
        }
        binding = {
            "mailbox": self.lab_box.url,
            "token_file": private_file("lab-token", self.lab_box.token),
            "contract_file": str(self.root / "contract.json"),
            "request_id": self.request_id,
            "idempotency_key": self.idem,
            "state_dir": str(self.root / "binding-state"),
            "max_release_bytes": 4096,
        }
        cfg_path = private_file("operator.json", json.dumps(cfg))
        binding_path = private_file("binding.json", json.dumps(binding))
        # Substitute only the Docker operations, keeping the real CLI, host lock, native
        # service threads, operator binding, Muk mailbox protocol and Manager custody path.
        entry = """
import json
import sys
from unittest.mock import patch
from pathlib import Path
from deploy.lab_agent.mailbox_fixture import dispatch_smoke, mailbox_peers, smoke_worker
from deploy.lab_agent.offline_demo import FixtureBackend
from jiuwenswarm.lab_agent.__main__ import main
cfg = json.loads(Path(sys.argv[1]).read_bytes())
manifest = json.loads((Path(cfg["paths"]["source"]) / "empty-image-manifest.json").read_bytes())
image = {"Id": manifest["config"]["digest"], "Architecture": "arm64", "Os": "linux",
         "RepoDigests": [cfg["docker"]["engine_image"]]}
with patch("jiuwenswarm.lab_agent.__main__.DockerBackend", return_value=FixtureBackend()), \
     patch("jiuwenswarm.lab_agent.muk_worker._inspect", return_value=image):
    main(["--config", sys.argv[1], "serve", "--mailbox-binding", sys.argv[2]])
"""
        process = subprocess.Popen(
            [sys.executable, "-c", entry, cfg_path, binding_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={**os.environ, "FACTORY_LAB_CACHE": str(self.root / "cli-cache")},
        )

        def wait_for(predicate):
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    self.fail("Fixture Spark service exited: " + process.communicate()[1])
                if predicate():
                    return
                time.sleep(0.05)
            self.fail("Timed out waiting for Spark service and mailbox")

        try:
            wait_for(lambda: self.thread()["state"] == "reported")
            ack = receive_spark_report(self.manager, self.task_id, self.request_id, self.request)
            wait_for(lambda: self.thread()["open_questions"] == [])
            self.assertEqual(self.agent.journal.get(self.attempt)["receipt_sha256"], ack["receipt_sha256"])
        finally:
            process.terminate()
            try:
                stdout, stderr = process.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
                raise
        self.assertEqual(process.returncode, 0, stderr)
        self.assertEqual(json.loads(stdout), {"stopped": True})

    def test_wrong_exact_grant_cannot_start_execution(self):
        self.send(approved=False)
        self.step()
        self.assertEqual(self.thread()["state"], "rejected")
        self.assertFalse(self.agent.once())
        self.assertEqual(self.backend.launches, 0)

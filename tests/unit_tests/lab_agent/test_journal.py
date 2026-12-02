import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from jiuwenswarm.lab_agent.journal import Journal


class JournalTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "journal.sqlite"
        self.journal = Journal.initialize(self.path, "spark")
        self.request = dict(
            attempt_id="attempt-1", request_id="request-1", idempotency_key="once", target="spark"
        )
        self.digest = "1" * 64

    def test_v2_upgrade_fences_a_closed_request_across_restarts(self):
        with sqlite3.connect(self.path) as db:
            db.execute("DROP TABLE unstarted_requests")
            db.execute("PRAGMA user_version=2")
        j = Journal(self.path, "spark")
        identity = ("request-1", "attempt-1", self.digest)
        self.assertTrue(j.close_unstarted(*identity))
        reopened = Journal(self.path, "spark")
        self.assertTrue(reopened.close_unstarted(*identity))
        self.assertFalse(reopened.close_unstarted("request-1", "attempt-1", "a" * 64))
        self.assertTrue(reopened.idle_for_unstarted(*identity))
        with self.assertRaisesRegex(ValueError, "closed before native admission"):
            reopened.submit(self.request)
        unrelated = dict(self.request, request_id="request-2", attempt_id="attempt-2", idempotency_key="two")
        reopened.submit(unrelated)
        self.assertFalse(reopened.idle_for_unstarted(*identity))
        self.assertFalse(reopened.close_unstarted("request-2", "attempt-2", self.digest))
        self.assertEqual(reopened.next_job()["attempt_id"], "attempt-2")

    def test_concurrent_duplicates_claim_once_and_cancel_cutoff(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            jobs = list(pool.map(self.journal.submit, [self.request] * 16))
            claims = list(pool.map(lambda _: self.journal.next_job(), range(16)))
        self.assertEqual(len({j["payload_sha256"] for j in jobs}), 1)
        self.assertEqual(sum(j is not None for j in claims), 1)
        self.assertEqual(self.journal.readiness()["generation"], 1)
        with self.assertRaises(ValueError):
            self.journal.submit(dict(self.request, scope="changed"))
        self.journal.cancel("attempt-1")
        frozen = self.journal.begin_finalization("attempt-1")
        self.assertTrue(frozen["cancel_requested"])
        self.journal.seal("attempt-1", self.digest, "cancelled", "clean", True, validity="valid")
        self.assertEqual(self.journal.cancel("attempt-1")["stage"], "reported")

    def test_start_intent_restart_and_quarantine(self):
        self.journal.submit(self.request)
        self.journal.next_job()
        args = ("attempt-1", "container", "engine")
        self.journal.intent(*args)
        self.assertEqual(Journal(self.path, "spark").resources("attempt-1")[0]["state"], "create_intent")
        self.journal.obtained(*args, "a" * 64)
        self.journal.start_intent(*args)
        resumed = Journal(self.path, "spark")
        self.assertIsNone(resumed.next_job())
        self.assertEqual(resumed.active()["attempt_id"], "attempt-1")
        with self.assertRaises(ValueError):
            resumed.start_intent(*args)
        with self.assertRaises(ValueError):
            resumed.obtained(*args, "b" * 64)
        with self.assertRaises(ValueError):
            resumed.seal("attempt-1", self.digest, "interrupted", "clean", True)
        resumed.quarantine("ambiguous external ownership")
        resumed.seal("attempt-1", self.digest, "interrupted", "uncertain", False, validity="valid")
        self.assertEqual(resumed.readiness()["state"], "quarantined")
        self.assertEqual(resumed.resources("attempt-1")[0]["object_id"], "a" * 64)

    def test_retry_requires_explicit_predecessor_and_cannot_reuse_its_handles(self):
        self.journal.submit(self.request)
        self.journal.next_job()
        retry = dict(self.request, attempt_id="attempt-2", idempotency_key="retry")
        with self.assertRaises(ValueError):
            self.journal.submit(retry, retry_of="attempt-1")
        self.journal.seal("attempt-1", self.digest, "failed", "clean", True, validity="valid")
        with self.assertRaises(ValueError):
            self.journal.submit(retry)
        self.journal.submit(retry, retry_of="attempt-1")
        self.assertEqual(self.journal.next_job()["generation"], 2)
        with self.assertRaises(ValueError):
            self.journal.intent("attempt-1", "network", "old")

    def test_event_ack_gaps_replay_loss_audit_and_retention_gate(self):
        j = self.journal
        j.submit(self.request)
        j.next_job()
        j.seal("attempt-1", self.digest, "partial", "clean", True, validity="invalid")
        with self.assertRaises(ValueError):
            j.events("attempt-1", after=1)
        first = j.events("attempt-1", limit=1)
        self.assertEqual(first[0]["seq"], 1)
        self.assertEqual(j.events("attempt-1", limit=1), first)
        with self.assertRaises(ValueError):
            j.ack_events("attempt-1", 2)
        j.ack_events("attempt-1", 1)
        with self.assertRaises(ValueError):
            j.ack("attempt-1", self.digest, "b" * 64)
        with self.assertRaises(ValueError):
            j.retirement("attempt-1")
        j.record_loss("attempt-1", operator="fixture-operator", reason="injected simulated disk failure")
        self.assertEqual(j.events("attempt-1")[-1]["kind"], "operator_attested_evidence_loss")
        self.assertIsNone(j.get("attempt-1")["receipt_sha256"])

    def test_backup_restart_version_and_missing_disk(self):
        self.journal.submit(self.request)
        backup = self.path.with_name("independent-snapshot")
        self.journal.backup(backup)
        restored = Journal(backup, "spark")
        self.assertEqual(restored.instance_id, self.journal.instance_id)
        self.assertEqual(restored.get("attempt-1"), self.journal.get("attempt-1"))
        with self.assertRaises(FileExistsError):
            self.journal.backup(backup)
        with sqlite3.connect(backup) as db:
            db.execute("PRAGMA user_version=99")
        with self.assertRaisesRegex(ValueError, "unknown or corrupt"):
            Journal(backup, "spark")
        self.path.unlink()
        with self.assertRaisesRegex(ValueError, "operator recovery"):
            Journal(self.path, "spark")
        incomplete = self.path.with_name("interrupted-backup")
        with self.assertRaises(sqlite3.OperationalError):
            self.journal.backup(incomplete)
        self.assertFalse(incomplete.exists())

    def test_cutoff_late_cancel_and_quarantine_release_generation(self):
        j = self.journal
        j.submit(self.request)
        self.assertGreater(j.admitted_at("attempt-1"), 0)
        self.assertEqual(j.get("attempt-1")["offered_seq"], 0)
        j.next_job()
        j.quarantine("injected readiness failure")
        with self.assertRaisesRegex(ValueError, "unsealed"):
            j.release_quarantine(1, "fixture host inspected")
        self.assertFalse(j.begin_finalization("attempt-1")["cancel_requested"])
        self.assertFalse(j.cancel("attempt-1")["cancel_requested"])
        j.seal("attempt-1", self.digest, "interrupted", "clean", False, validity="valid")
        with self.assertRaisesRegex(ValueError, "generation"):
            j.release_quarantine(0, "fixture host inspected")
        j.release_quarantine(1, "fixture host freshly reconciled while locked")
        self.assertTrue(j.readiness()["ready"])
        self.assertEqual(j.get("attempt-1")["machine_readiness"], "quarantined")

    def test_transactional_v1_upgrade_and_interrupted_stream_checkpoint(self):
        self.journal.submit(self.request)
        self.journal.next_job()
        self.journal.seal("attempt-1", self.digest, "completed", "clean", True, validity="valid")
        with sqlite3.connect(self.path) as db:
            db.execute("DROP TABLE transfers")
            db.execute("DROP TABLE unstarted_requests")
            db.execute("PRAGMA user_version=1")
        resumed = Journal(self.path, "spark")
        resumed.begin_transfer("attempt-1", "trace", self.digest, 100)
        resumed.transfer_progress("attempt-1", "trace", 17, 17)
        # A crash before close retains the transfer start and last persisted prefix.
        reopened = Journal(self.path, "spark")
        reopened.begin_transfer("attempt-1", "trace", self.digest, 100)
        reopened.transfer_progress("attempt-1", "trace", 87, 100, result="served")
        summary = reopened.transfers("attempt-1")
        self.assertIsNone(summary["acknowledged_at"])
        (row,) = summary["artifacts"]
        self.assertEqual((row["connections"], row["closed_connections"]), (2, 1))
        self.assertEqual((row["socket_bytes"], row["max_written_end"]), (104, 100))
        self.assertGreaterEqual(row["last_end_monotonic_ns"], row["first_monotonic_ns"])
        reopened.ack("attempt-1", self.digest, "0" * 64)
        self.assertIsNotNone(reopened.transfers("attempt-1")["acknowledged_at"])

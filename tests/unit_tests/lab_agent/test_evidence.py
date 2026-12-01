import io
import os
import sqlite3
import tempfile
import tracemalloc
import unittest
from pathlib import Path

from jiuwenswarm.lab_agent.evidence import CHUNK, Evidence, manifest_digest
from jiuwenswarm.lab_agent.journal import Journal
from jiuwenswarm.lab_agent.receiver import FixtureReceiver


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.spool = Evidence(self.root / "spool")
        self.attempt = "case-1"
        self.work = self.spool.directory(self.attempt)
        self.report = dict(
            schema="spark-agent.report/1",
            attempt_id=self.attempt,
            report_validity="valid",
            checks=[{"case": "smoke", "status": "fail"}],
            execution_outcome="partial",
        )
        self.fixture = FixtureReceiver(self.root / "fixture")
        self.journal = Journal.initialize(self.root / "journal", "spark")
        self.journal.submit(
            dict(request_id="r", idempotency_key="id", attempt_id=self.attempt, target="spark")
        )
        self.journal.next_job()

    def seal(self):
        return self.spool.seal(self.attempt, self.report, max_bytes=64 * 1024 * 1024)

    def receive(self, manifest, opener=None):
        return self.fixture.receive(
            self.attempt,
            manifest,
            opener or self.spool.open_artifact,
            verify_report=lambda r: r["checks"] == self.report["checks"],
        )

    def test_disconnect_resume_and_lost_ack(self):
        size = CHUNK * 9
        path = self.work / "trace.nsys-rep"
        with path.open("wb") as f:
            f.write(b"X" * size)
        m = self.seal()
        digest = manifest_digest(m)
        self.assertEqual(self.spool.pending_report(self.attempt), self.report)
        self.assertEqual(self.seal(), m)
        self.journal.seal(self.attempt, digest, "partial", "clean", True, validity="valid")
        self.assertEqual(self.journal.retained_manifests(), {self.attempt: digest})
        with self.assertRaises(ValueError):
            self.spool.retire(self.journal, self.attempt)

        def cut(a, n, off):
            src = self.spool.open_artifact(a, n, off)
            if n != path.name:
                return src
            with src:
                return io.BytesIO(src.read(CHUNK))

        with self.assertRaises(IOError):
            self.receive(m, cut)
        self.assertFalse(self.fixture.pending_acks())
        offsets = []

        def resume(a, n, off):
            offsets.append((n, off))
            return self.spool.open_artifact(a, n, off)

        ack = self.receive(m, resume)
        self.assertIn((path.name, CHUNK), offsets)
        self.assertEqual(self.fixture.pending_acks(), [ack])
        self.assertEqual(self.receive(m), ack)
        self.assertEqual(self.journal.active(), None)
        with self.assertRaises(ValueError):
            self.journal.ack(self.attempt, "0" * 64, ack["receipt_sha256"])
        self.journal.ack(self.attempt, digest, ack["receipt_sha256"])
        self.journal.ack(self.attempt, digest, ack["receipt_sha256"])
        self.fixture.mark_delivered(ack)
        self.assertEqual(self.journal.retained_manifests(), {self.attempt: digest})
        self.assertFalse(self.fixture.pending_acks())
        self.spool.retire(self.journal, self.attempt)
        self.spool.retire(self.journal, self.attempt)
        self.assertFalse(self.work.exists())
        self.assertEqual(self.journal.retained_manifests(), {})
        with sqlite3.connect(self.root / "fixture" / "receiver.sqlite3") as db:
            self.assertEqual(
                [
                    db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                    for t in ("reports", "receipts", "ack_outbox")
                ],
                [1, 1, 1],
            )

    def test_mutated_artifact_and_invalid_report_have_no_ack(self):
        (self.work / "raw").write_bytes(b"AAAA")
        m = self.seal()
        os.chmod(self.work / "raw", 0o600)
        (self.work / "raw").write_bytes(b"BBBB")
        with self.assertRaisesRegex(ValueError, "hash mismatch"):
            self.receive(m)
        (self.work / "raw").write_bytes(b"AAAA")
        with self.assertRaisesRegex(ValueError, "validation"):
            self.fixture.receive(self.attempt, m, self.spool.open_artifact, verify_report=lambda _: False)
        self.assertFalse(self.fixture.pending_acks())

    def test_escape_and_budget(self):
        with self.assertRaises(ValueError):
            self.spool.directory("../x")
        (self.work / "raw").write_bytes(b"A" * 1024)
        with self.assertRaisesRegex(ValueError, "budget"):
            self.spool.seal(self.attempt, self.report, max_bytes=512)
        (self.work / "bad").symlink_to(self.root / "journal")
        with self.assertRaises((OSError, ValueError)):
            self.seal()
        (self.work / "bad").unlink()
        m = self.seal()
        with self.assertRaises(ValueError):
            self.spool.open_artifact(self.attempt, "../raw")
        with self.assertRaises(ValueError):
            self.spool.open_artifact(self.attempt, "raw", 4096)
        with self.assertRaises(ValueError):
            self.receive(dict(m, artifacts=m["artifacts"] * 2))

    def test_large_trace_streamed_bounded_python_allocations(self):
        size = 12 * 1024 * 1024
        with (self.work / "profile").open("wb") as stream:
            stream.truncate(size)
        tracemalloc.start()
        try:
            m = self.seal()
            self.receive(m)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 3 * 1024 * 1024)

    def test_receiver_metadata_commit_is_all_or_nothing(self):
        manifest = self.seal()
        with sqlite3.connect(self.root / "fixture" / "receiver.sqlite3") as db:
            db.execute("""CREATE TRIGGER inject BEFORE INSERT ON ack_outbox
                          BEGIN SELECT RAISE(ABORT,'injected outage before ack commit'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "injected outage"):
            self.receive(manifest)
        with sqlite3.connect(self.root / "fixture" / "receiver.sqlite3") as db:
            for table in ("receipts", "reports", "ack_outbox"):
                self.assertEqual(db.execute("SELECT COUNT(*) FROM " + table).fetchone()[0], 0)
            db.execute("DROP TRIGGER inject")
        self.assertEqual(len(self.fixture.pending_acks()), 0)
        ack = self.receive(manifest)
        self.assertEqual(self.fixture.pending_acks(), [ack])

    def test_recovery_of_owned_seal_partial_and_published_fixture_object(self):
        partial = self.spool.root / (".seal-" + self.attempt + "-report.json.partial")
        partial.write_bytes(b"incomplete")
        partial.chmod(0o400)
        manifest = self.seal()
        self.assertFalse(partial.exists())
        self.receive(manifest)
        blob = self.fixture.objects / manifest["artifacts"][0]["sha256"]
        # A receiver interrupted immediately after the verified rename can leave
        # the private content object writable, but no receipt yet. Retry hardens it.
        blob.chmod(0o600)
        self.receive(manifest)
        self.assertEqual(blob.stat().st_mode & 0o777, 0o400)

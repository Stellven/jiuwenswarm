"""Offline tests for the #299 observation, dispatch and receipt contract."""

import configparser
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from deploy.factory import m2_release_poller as poller

SHA_A, SHA_B, SHA_C, SHA_D = (char * 40 for char in "abcd")
REPO = "Stellven/Inferece-Engine-SW-Factory"
REF = "refs/heads/M2"


class ObservationTests(unittest.TestCase):
    @patch.object(poller.subprocess, "run")
    def test_reads_only_the_canonical_public_ref(self, run):
        run.return_value.stdout = f"{SHA_A}\t{REF}\n".encode()
        self.assertEqual(poller.observe_ref(), SHA_A)
        (argv,), options = run.call_args
        self.assertEqual(argv, [
            "/usr/bin/git", "-c", "http.followRedirects=false", "ls-remote", "--exit-code",
            "--refs", f"https://github.com/{REPO}.git", REF,
        ])
        self.assertEqual(options["cwd"], "/")
        self.assertTrue(options["check"])
        self.assertEqual(options["env"]["GIT_CONFIG_GLOBAL"], "/dev/null")
        self.assertEqual(options["env"]["GIT_CONFIG_NOSYSTEM"], "1")
        self.assertEqual(options["env"]["GIT_ALLOW_PROTOCOL"], "https")
        self.assertEqual(options["env"]["GIT_TERMINAL_PROMPT"], "0")
        self.assertNotIn("GH_TOKEN", options["env"])

    @patch.object(poller.subprocess, "run")
    def test_rejects_wrong_ref_ambiguous_output_and_inexact_sha(self, run):
        for output in (
            "",
            f"{SHA_A}\trefs/heads/m2\n",
            f"{SHA_A}\trefs/heads/feat/299-bluezone-m2-browser-gate\n",
            f"{SHA_A}\trefs/pull/309/head\n",
            f"{SHA_A}\trefs/pull/309/merge\n",
            f"{SHA_A}\trefs/tags/M2\n",
            f"{SHA_A[:12]}\t{REF}\n",
            f"{SHA_A.upper()}\t{REF}\n",
            f"{'0' * 40}\t{REF}\n",
            f"{SHA_A}\t{REF}\n{SHA_B}\t{REF}\n",
            f"{SHA_A}; id\t{REF}\n",
        ):
            with self.subTest(output=output):
                run.return_value.stdout = output.encode()
                with self.assertRaises(ValueError):
                    poller.observe_ref()


    def test_supplied_unit_uses_the_installed_entrypoint_and_persistent_state(self):
        unit = configparser.ConfigParser(interpolation=None)
        path = Path(poller.__file__).with_name("ai4r-m2-release-check.service")
        self.assertEqual(unit.read(path), [str(path)])
        service = unit["Service"]
        self.assertEqual(service["User"], "ai4r-m2-release")
        self.assertEqual(service["StateDirectory"], poller.STATE_DIR.name)
        self.assertEqual(service["StateDirectoryMode"], "0700")
        self.assertEqual(service["WorkingDirectory"], str(poller.STATE_DIR))
        self.assertEqual(
            shlex.split(service["ExecStart"]),
            ["/usr/bin/python3", "-I", str(poller.BROWSER_COMMAND.parents[1] / "m2_release_poller.py"), "run"],
        )
        self.assertNotIn("EnvironmentFile", service)
        self.assertNotIn("Environment", service)


class DispatchTests(unittest.TestCase):
    def setUp(self):
        scratch = self.enterContext(tempfile.TemporaryDirectory())
        self.state_dir = Path(scratch) / "state"
        self.adapter = Path(scratch) / "browser-release-check"
        self.adapter.write_text("#!/bin/sh\nexit 0\n")
        self.adapter.chmod(0o700)
        poller.initialize(self.state_dir)

    def open_poller(self, observations):
        db = self.enterContext(poller.open_state(self.state_dir))
        return poller.Poller(
            self.state_dir, db, browser_command=self.adapter,
            observe=Mock(side_effect=observations),
        )

    def rows(self):
        with poller.open_state(self.state_dir, readonly=True) as db:
            return db.execute("SELECT * FROM observations ORDER BY id").fetchall()

    def write_receipt(self, row, **overrides):
        path = self.state_dir / "campaigns" / row["campaign_id"] / "receipt.json"
        receipt = {
            "schema": poller.RECEIPT_SCHEMA, "repository": REPO, "ref": REF,
            "sha": row["sha"], "campaign_id": row["campaign_id"], "status": "passed",
        }
        path.write_text(json.dumps(receipt | overrides))
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def test_legacy_pass_keeps_its_dispatch_fence(self):
        service = self.open_poller((SHA_A, SHA_A, SHA_A))
        with patch.object(poller.subprocess, "Popen"):
            service.tick()
        row = self.rows()[0]
        self.write_receipt(row, schema=poller.LEGACY_RECEIPT_SCHEMA)
        path = poller.receipt_path(self.state_dir, row["campaign_id"])
        original = path.read_bytes()
        self.assertEqual(poller.read_receipt(path, row), (None, "unsupported_terminal_receipt_schema"))
        self.assertEqual(path.read_bytes(), original)
        self.write_receipt(row, schema=poller.LEGACY_RECEIPT_SCHEMA, status="failed")
        self.assertEqual(poller.read_receipt(path, row)[0][0], "failed")

    @patch.object(poller.subprocess, "Popen")
    def test_coalesces_without_cancelling_and_never_dispatches_same_sha_again(self, launch):
        first, second = Mock(), Mock()
        first.poll.return_value = second.poll.return_value = None
        launch.side_effect = [first, second]
        service = self.open_poller((SHA_A, SHA_B, SHA_C, SHA_C, SHA_A))
        service.tick()
        self.write_receipt(self.rows()[0])
        service.tick()
        service.tick()
        active, skipped, pending = self.rows()
        self.assertEqual(launch.call_count, 1)
        self.assertEqual((active["sha"], active["status"]), (SHA_A, "active"))
        self.assertEqual((skipped["sha"], skipped["status"]), (SHA_B, "superseded"))
        self.assertEqual(skipped["related_observation"], pending["id"])
        self.assertEqual((pending["sha"], pending["status"]), (SHA_C, "pending"))
        first.terminate.assert_not_called()
        first.kill.assert_not_called()

        first.poll.return_value = 0
        service.tick()
        self.assertEqual(launch.call_count, 2)
        self.write_receipt(self.rows()[2], status="failed")
        second.poll.return_value = 8
        service.tick()
        active, skipped, latest, reobserved = self.rows()
        self.assertEqual((active["result"], active["runner_exit_code"]), ("passed", 0))
        self.assertEqual((latest["sha"], latest["result"], latest["runner_exit_code"]), (SHA_C, "failed", 8))
        self.assertEqual(reobserved["status"], "already_dispatched")
        self.assertEqual(reobserved["related_observation"], active["id"])
        self.assertEqual(launch.call_count, 2)

    @patch.object(poller.subprocess, "Popen")
    def test_restart_holds_fence_until_a_matching_terminal_receipt_and_fresh_ref(self, launch):
        child = Mock()
        child.poll.return_value = None
        launch.return_value = child
        with poller.open_state(self.state_dir) as db:
            service = poller.Poller(self.state_dir, db, browser_command=self.adapter,
                                    observe=Mock(side_effect=(SHA_A, SHA_B)))
            service.tick()
            service.tick()

        active, pending = self.rows()
        restarted = self.open_poller((
            SHA_C, SHA_C, SHA_C, SHA_C, SHA_C, TimeoutError(), SHA_D,
        ))
        restarted.tick()
        self.assertEqual(self.rows()[0]["detail"], "missing_terminal_receipt")
        for updates in (
            {"repository": "a-fork/Inferece-Engine-SW-Factory"}, {"sha": SHA_C},
            {"campaign_id": "e" * 32}, {"status": "pending"},
        ):
            self.write_receipt(active, **updates)
            restarted.tick()
            self.assertEqual(self.rows()[0]["status"], "active")
            self.assertEqual(launch.call_count, 1)

        digest = self.write_receipt(active, status="cancelled")
        restarted.tick()  # Receipt settles A, but Git observation timed out.
        active, skipped, pending = self.rows()
        self.assertEqual((active["result"], active["receipt_sha256"]), ("cancelled", digest))
        self.assertEqual(active["detail"], "recovered_from_terminal_receipt")
        self.assertIsNone(active["runner_exit_code"])
        self.assertEqual((skipped["status"], pending["status"]), ("superseded", "pending"))
        self.assertEqual(launch.call_count, 1)
        restarted.tick()
        self.assertEqual(launch.call_count, 2)
        self.assertEqual((self.rows()[-2]["status"], self.rows()[-1]["sha"]), ("superseded", SHA_D))

    @patch.object(poller.subprocess, "Popen")
    def test_dispatch_fence_is_visible_before_starting_the_adapter(self, launch):
        def interrupt_before_start(argv, *, env, **kwargs):
            self.assertEqual(argv, [str(self.adapter)])
            (reserved,) = self.rows()
            self.assertEqual(reserved["status"], "active")
            self.assertEqual(reserved["detail"], "dispatch_reserved")
            self.assertEqual(reserved["campaign_id"], env["M2_RELEASE_CAMPAIGN_ID"])
            self.assertEqual(reserved["sha"], env["M2_RELEASE_SHA"])
            raise KeyboardInterrupt

        launch.side_effect = interrupt_before_start
        service = self.open_poller((SHA_A,))
        with self.assertRaises(KeyboardInterrupt):
            service.tick()

        restarted = self.open_poller((SHA_B,))
        restarted.tick()
        active, queued = self.rows()
        self.assertEqual((active["sha"], active["status"]), (SHA_A, "active"))
        self.assertEqual((queued["sha"], queued["status"]), (SHA_B, "pending"))
        launch.assert_called_once()

    @patch.object(poller.subprocess, "Popen", side_effect=OSError)
    def test_launch_error_leaves_durable_fence_and_no_retry(self, launch):
        service = self.open_poller((SHA_A, SHA_B))
        service.tick()
        service.tick()
        active, pending = self.rows()
        self.assertEqual((active["status"], active["detail"]), ("active", "browser_launch_failed"))
        self.assertEqual((pending["sha"], pending["status"]), (SHA_B, "pending"))
        launch.assert_called_once()

    @patch.object(poller.subprocess, "Popen")
    def test_exit_without_receipt_and_conflicting_pass_are_never_success(self, launch):
        launch.return_value.poll.return_value = 7
        service = self.open_poller((SHA_A, SHA_A, SHA_A))
        service.tick()
        service.tick()
        active, = self.rows()
        self.assertEqual((active["status"], active["runner_exit_code"]), ("active", 7))
        self.assertEqual(active["detail"], "missing_terminal_receipt")
        self.write_receipt(active)
        service.tick()
        resolved, = self.rows()
        self.assertEqual((resolved["runner_status"], resolved["result"]), ("passed", "runner_error"))
        self.assertEqual(resolved["detail"], "passed_receipt_with_nonzero_exit")

    def test_real_offline_adapter_receives_exact_data_and_returns_receipt(self):
        self.adapter.write_text("""#!/usr/bin/python3 -I
import json
import os
from pathlib import Path
import sys

assert len(sys.argv) == 1
assert "GH_TOKEN" not in os.environ
path = Path(os.environ["M2_RELEASE_RECEIPT"])
assert path.parent == Path.cwd()
receipt = {
    "schema": "ai4r.m2-release-check/1",
    "repository": os.environ["M2_RELEASE_REPOSITORY"],
    "ref": os.environ["M2_RELEASE_REF"],
    "sha": os.environ["M2_RELEASE_SHA"],
    "campaign_id": os.environ["M2_RELEASE_CAMPAIGN_ID"],
    "status": "missing_evidence",
}
tmp = path.with_suffix(".tmp")
tmp.write_text(json.dumps(receipt))
tmp.replace(path)
sys.exit(9)
""")
        service = self.open_poller((SHA_A, SHA_A))
        with patch.dict(os.environ, {"GH_TOKEN": "must-not-be-inherited"}):
            service.tick()
            self.assertEqual(service.child.wait(timeout=5), 9)
        service.tick()
        result, = self.rows()
        self.assertEqual(result["result"], "missing_evidence")
        self.assertEqual(result["sha"], SHA_A)
        self.assertEqual(result["runner_exit_code"], 9)
        status = subprocess.check_output(
            [sys.executable, "-I", poller.__file__, "--state-dir", str(self.state_dir), "status"],
            text=True,
        )
        report = json.loads(status)
        self.assertEqual((report["repository"], report["ref"]), (REPO, REF))
        receipt = Path(report["observations"][0]["receipt_path"])
        self.assertEqual(result["receipt_sha256"], hashlib.sha256(receipt.read_bytes()).hexdigest())

    def test_lock_is_scoped_and_state_cannot_be_reinitialized(self):
        argv = [sys.executable, "-I", poller.__file__, "--state-dir", str(self.state_dir), "init"]
        with poller.poller_lock(self.state_dir):
            locked = subprocess.run(argv, check=False, capture_output=True, text=True)
            self.assertEqual(locked.returncode, 1)
            self.assertIn("another poller", locked.stderr)
            other_dir = self.state_dir.parent / "other"
            poller.initialize(other_dir)
        repeated = subprocess.run(argv, check=False, capture_output=True, text=True)
        self.assertEqual(repeated.returncode, 1)
        self.assertIn("File exists", repeated.stderr)

    def test_missing_and_unrecognized_state_cannot_be_opened_for_dispatch(self):
        empty = self.state_dir.parent / "empty"
        empty.mkdir()
        with self.assertRaises(poller.sqlite3.OperationalError):
            with poller.open_state(empty):
                self.fail("state created implicitly")
        (empty / "state.sqlite3").touch()
        with self.assertRaisesRegex(RuntimeError, "unrecognized"):
            with poller.open_state(empty):
                self.fail("unknown state accepted")


if __name__ == "__main__":
    unittest.main()

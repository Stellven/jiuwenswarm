import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from jiuwenswarm.lab_agent.agent import LabAgent


class LabAgentTests(TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.agent = LabAgent({
            "echo": [sys.executable, "-m", "json.tool"],
            "fail": [sys.executable, "-c", "import sys; sys.stderr.write('bad input'); sys.exit(3)"],
            "slow": [sys.executable, "-c", "import time; time.sleep(10)"],
            "missing": [str(Path(root.name) / "missing")],
        }, Path(root.name))

    def test_echo_and_repeat_preserve_separate_evidence(self):
        inputs = {"ticket": "example"}
        runs = [self.agent.run("echo", inputs, timeout_seconds=5) for _ in range(2)]
        self.assertNotEqual(runs[0].directory, runs[1].directory)
        for run in runs:
            self.assertEqual((run.status, run.returncode), ("succeeded", 0))
            self.assertEqual(json.loads((run.directory / "stdout.log").read_bytes()), inputs)
            self.assertEqual(json.loads((run.directory / "input.json").read_bytes()), inputs)
            self.assertGreater(run.elapsed_seconds, 0)

    def test_failure(self):
        result = self.agent.run("fail", {}, timeout_seconds=5)
        self.assertEqual((result.status, result.returncode), ("failed", 3))
        self.assertEqual((result.directory / "stderr.log").read_text(), "bad input")

    def test_timeout(self):
        result = self.agent.run("slow", {}, timeout_seconds=0.05)
        self.assertEqual(result.status, "timed_out")

    def test_missing_executable(self):
        result = self.agent.run("missing", {}, timeout_seconds=2)
        self.assertEqual((result.status, result.returncode), ("failed", None))
        self.assertTrue((result.directory / "stderr.log").stat().st_size)

    def test_invalid_requests(self):
        for name, data, timeout in [("unknown", {}, 5), ("echo", [], 2), ("echo", {}, 0)]:
            with self.subTest(name=name, data=data, timeout=timeout), self.assertRaises(ValueError):
                self.agent.run(name, data, timeout_seconds=timeout)

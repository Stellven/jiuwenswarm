from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from telemetry import Sampler


class TelemetryTest(unittest.TestCase):
    def test_slice_is_aggregate_and_workers_are_scoped(self):
        with tempfile.TemporaryDirectory() as temp, patch("telemetry.gpu_sample", return_value={"devices": None}):
            root = Path(temp)
            proc = root / "proc"
            (proc / "self").mkdir(parents=True)
            (proc / "self/cgroup").write_text("0::/user.slice/rsidemo.slice/rsi-operations-collect.service\n")
            group = root / "cgroups/user.slice/rsidemo.slice"
            worker = group / "rsi-orchestrator.service"
            worker.mkdir(parents=True)
            (group / "cpu.stat").write_text("usage_usec 8000000\n")
            (group / "cpu.max").write_text("1400000 100000\n")
            (group / "memory.current").write_text("1048576\n")
            (group / "memory.max").write_text("32000000000\n")
            (proc / "stat").write_text("cpu 25 0 25 50 0 0 0 0\n")
            (proc / "meminfo").write_text("MemTotal: 200 kB\nMemAvailable: 50 kB\n")
            (proc / "12").mkdir()
            (proc / "12/cmdline").write_bytes(b"node\0operations/orchestrator.mjs\0")
            (worker / "cgroup.procs").write_text("12\n")
            sampler = Sampler(proc, root / "cgroups", iter([1, 3]).__next__)
            resources, _, workers = sampler.sample()
            self.assertIsNone(resources["cpu"])
            self.assertEqual(workers, [{"pid": 12, "role": "orchestrator"}])
            (group / "cpu.stat").write_text("usage_usec 11000000\n")
            (proc / "stat").write_text("cpu 35 0 45 60 0 0 0 0\n")
            resources, _, _ = sampler.sample()
            self.assertEqual(resources["cpu"], 1.5)
            self.assertEqual(resources["cpu_limit"], 14)
            self.assertEqual(resources["memory_limit"], 32_000_000_000)
            self.assertEqual(resources["host_memory"], 150 * 1024)
            self.assertEqual(resources["host_cpu"], 75)

    def test_missing_slice_does_not_present_machine_usage_as_rsi_usage(self):
        with tempfile.TemporaryDirectory() as temp, patch("telemetry.gpu_sample", return_value={"devices": None}):
            root = Path(temp)
            (root / "self").mkdir()
            (root / "self/cgroup").write_text("0::/user.slice/other.service\n")
            resources, gpu, workers = Sampler(root, root).sample()
            self.assertIsNone(resources["cpu_limit"])
            self.assertIsNone(resources["memory"])
            self.assertIsNone(gpu["devices"])
            self.assertIsNone(workers)

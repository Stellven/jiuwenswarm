import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
HELPERS = HERE.parent / "helpers"
NAME = "host_expert_store"
MMAP = "load_tensors: loading tensors (load_mode = mmap)\n"
GOOD_STATS = "hits=40 misses=12 evictions=4 advised_bytes=8388608 peak_bytes=4194304"


class HelpersTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(dir=HERE)
        self.addCleanup(scratch.cleanup)
        self.scratch = Path(scratch.name)
        self.log = self.scratch / "server.log"

    def run_cli(self, helper, *args):
        return subprocess.run([sys.executable, "-B", str(HELPERS / helper), *map(str, args)],
                              capture_output=True, text=True)

    def test_expect_silent_checks_every_prefixed_line(self):
        command = ("check_markers.py", self.log, "--name", NAME, "--expect-silent")
        self.log.write_text(f"stock: loading\nother_{NAME}: active\n")
        self.assertEqual(self.run_cli(*command).returncode, 0)
        self.log.write_text(f"INFO {NAME}: undocumented marker\n")
        noisy = self.run_cli(*command)
        self.assertEqual(noisy.returncode, 1, noisy.stderr)
        self.assertEqual(json.loads(noisy.stdout)["unexpected_marker_lines"], [1])

    def test_markers_require_active_and_mmap(self):
        self.assertEqual(self.run_cli("check_markers.py", "--help").returncode, 0)
        self.log.write_text(MMAP + f"INFO {NAME}: active\n")
        self.assertEqual(self.run_cli("check_markers.py", self.log, "--require-active", "--require-mmap").returncode, 0)
        self.log.write_text(MMAP.replace("mmap", "none") + f"{NAME}: active\n")
        self.assertEqual(self.run_cli("check_markers.py", self.log, "--require-active").returncode, 0)
        self.assertEqual(self.run_cli("check_markers.py", self.log, "--require-active", "--require-mmap").returncode, 1)
        self.log.write_text(MMAP + f"{NAME}: inactive (test bypass)\n")
        self.assertEqual(self.run_cli("check_markers.py", self.log, "--require-active").returncode, 1)

    def test_stats_rules_and_engagement(self):
        self.assertEqual(self.run_cli("check_stats.py", "--help").returncode, 0)
        self.log.write_text(f"{NAME}: stats {GOOD_STATS}\n")
        self.assertEqual(self.run_cli("check_stats.py", self.log, "--expect", "engaged").returncode, 0)
        self.assertEqual(self.run_cli("check_stats.py", self.log, "--expect", "idle").returncode, 1)
        self.log.write_text(f"{NAME}: stats {GOOD_STATS.split()[0]}\n")
        self.assertEqual(self.run_cli("check_stats.py", self.log).returncode, 1)
        self.log.write_text(f"{NAME}: stats {GOOD_STATS}\n{NAME}: stats {GOOD_STATS}\n")
        self.assertEqual(self.run_cli("check_stats.py", self.log).returncode, 1)

    def test_stats_peak_bounded_by_admission(self):
        self.log.write_text(f"{NAME}: stats {GOOD_STATS}\n")
        peak = json.loads(self.run_cli("check_stats.py", self.log).stdout)["stats"]["peak_bytes"]
        self.assertEqual(self.run_cli("check_stats.py", self.log, "--admitted-bytes", peak).returncode, 0)
        self.assertEqual(self.run_cli("check_stats.py", self.log, "--admitted-bytes", peak - 1).returncode, 1)

    def test_compare_outputs_detects_a_changed_byte(self):
        self.assertEqual(self.run_cli("compare_outputs.py", "--help").returncode, 0)
        files = [self.scratch / name for name in ("stock", "unset", "set")]
        for path in files:
            path.write_bytes(b"token one\ntoken two\n")
        self.assertEqual(self.run_cli("compare_outputs.py", *files).returncode, 0)
        files[2].write_bytes(b"token one\ntoken twp\n")
        result = self.run_cli("compare_outputs.py", *files)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)["files"][str(files[2])]["first_difference"], 18)

    def test_domain_replay_bounds_budget_and_protects_pins(self):
        sys.path.insert(0, str(HELPERS))
        import replay_policy as rp
        trace = [(0, [1, 2]), (0, [1, 3]), (0, [1, 4]), (0, [2, 1])]
        store = rp.replay(trace, budget_bytes=200, expert_bytes=100, policy="lru")
        self.assertEqual(store.stats(), {"hits": 2, "misses": 6, "evictions": 4,
                                         "advised_bytes": 600, "peak_bytes": 200})
        pinned = rp.replay(trace, 200, 100, "lfulru", pinned=[(0, 1)])
        self.assertEqual(pinned.pinned_evicted, 0)
        self.assertLessEqual(pinned.peak, 200)
        self.assertIn((0, 1), pinned.resident)

    def test_domain_lfu_keeps_the_hot_expert(self):
        sys.path.insert(0, str(HELPERS))
        import replay_policy as rp
        trace = [(0, [9])] * 5 + [(0, [1]), (0, [2]), (0, [3])]
        lfu = rp.replay(trace, 200, 100, "lfu")
        lru = rp.replay(trace, 200, 100, "lru")
        self.assertIn((0, 9), lfu.resident)
        self.assertNotIn((0, 9), lru.resident)

    def test_domain_oversize_and_pinned_full_do_not_admit(self):
        sys.path.insert(0, str(HELPERS))
        import replay_policy as rp
        store = rp.Store(100, 200)
        self.assertEqual(store.touch(0, 1), "oversize")
        store = rp.Store(100, 100, pinned=[(0, 1)])
        self.assertEqual(store.touch(0, 1), "admitted")
        self.assertEqual(store.touch(0, 2), "pinned-full")
        self.assertEqual(store.bytes(), 100)

    def test_domain_cli_exit_status(self):
        trace = self.scratch / "trace.jsonl"
        trace.write_text('{"layer": 0, "experts": [1, 2]}\n{"layer": 0, "experts": [1, 3]}\n')
        args = (trace, "--budget-bytes", 200, "--expert-bytes", 100, "--policy", "lru")
        result = self.run_cli("replay_policy.py", *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["hits"], 1)


if __name__ == "__main__":
    unittest.main()

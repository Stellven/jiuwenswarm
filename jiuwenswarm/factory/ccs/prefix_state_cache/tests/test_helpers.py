import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
HELPERS = HERE.parent / "helpers"
NAME = "prefix_state_cache"
MMAP = "load_tensors: loading tensors (load_mode = mmap)\n"
GOOD_STATS = "saves=12 hits=7 misses=5 evictions=3 tokens_reused=9216 peak_bytes=1073741824"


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

    def test_domain_reuse_policy_keeps_the_entry_that_was_hit(self):
        sys.path.insert(0, str(HELPERS))
        import replay_prefix as rp
        a, b, c = list(range(0, 10)), list(range(100, 110)), list(range(200, 210))
        events = [("save", a), ("save", b), ("load", a + [1]), ("save", c), ("load", a + [2])]
        fifo = rp.replay(events, limit_bytes=20, bytes_per_token=1, policy="fifo")
        reuse = rp.replay(events, limit_bytes=20, bytes_per_token=1, policy="reuse")
        self.assertEqual((fifo.hits, fifo.misses), (1, 1))
        self.assertEqual((reuse.hits, reuse.misses), (2, 0))
        self.assertEqual(reuse.tokens_reused, 20)
        self.assertLessEqual(reuse.peak, 20)
        self.assertLessEqual(fifo.peak, 20)

    def test_domain_identity_mismatch_never_reuses_state(self):
        sys.path.insert(0, str(HELPERS))
        import replay_prefix as rp
        cache = rp.PrefixCache(100, 1)
        cache.save(range(10), identity="model-a")
        self.assertEqual(cache.load(list(range(10)) + [7], identity="model-b"), 0)
        self.assertEqual(cache.load(list(range(10)) + [7], identity="model-a"), 10)

    def test_domain_contained_prompts_and_oversize_entries(self):
        sys.path.insert(0, str(HELPERS))
        import replay_prefix as rp
        cache = rp.PrefixCache(30, 1)
        self.assertTrue(cache.save(range(10)))
        self.assertFalse(cache.save(range(5)))              # already contained
        self.assertTrue(cache.save(range(20)))              # supersedes the shorter entry
        self.assertEqual(len(cache.entries), 1)
        self.assertFalse(cache.save(range(100)))            # over the limit: skipped, nothing evicted
        self.assertEqual(cache.evictions, 0)
        self.assertEqual(cache.load(list(range(3)) + [99]), 0)   # below the 25 percent keep floor

    def test_domain_cli(self):
        trace = self.scratch / "trace.jsonl"
        trace.write_text('{"op": "save", "tokens": [1, 2, 3, 4]}\n{"op": "load", "tokens": [1, 2, 3, 4, 5]}\n')
        result = self.run_cli("replay_prefix.py", trace, "--limit-bytes", 10, "--bytes-per-token", 1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["tokens_reused"], 4)


if __name__ == "__main__":
    unittest.main()

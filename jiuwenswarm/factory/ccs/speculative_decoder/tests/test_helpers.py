import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
HELPERS = HERE.parent / "helpers"
NAME = "speculative_decoder"
MMAP = "load_tensors: loading tensors (load_mode = mmap)\n"
GOOD_STATS = "drafts=420 tokens_drafted=1260 tokens_accepted=730 depth_changes=37 depth_last=2 depth_max=4"


class HelpersTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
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

    def test_domain_depth_follows_acceptance_inside_the_bounds(self):
        sys.path.insert(0, str(HELPERS))
        import depth_controller as dc
        high, low = dc.DepthController(initial_acceptance=0.9), dc.DepthController(initial_acceptance=0.05)
        self.assertEqual(high.depth(), 6)
        self.assertEqual(low.depth(), 1)
        mid = dc.DepthController(initial_acceptance=0.3)
        self.assertEqual(mid.depth(), 1)  # one guaranteed target token per round
        self.assertEqual(dc.DepthController(marginal_cost=0.0, initial_acceptance=0.2).depth(), 8)
        self.assertEqual(dc.DepthController(marginal_cost=50.0, initial_acceptance=0.9).depth(), 1)
        for a in (0.01, 0.2, 0.5, 0.8, 0.99):
            depth = dc.DepthController(d_min=2, d_max=5, initial_acceptance=a).depth()
            self.assertTrue(2 <= depth <= 5)

    def test_domain_observation_moves_the_estimate_and_validates_input(self):
        sys.path.insert(0, str(HELPERS))
        import depth_controller as dc
        c = dc.DepthController(alpha=0.5, initial_acceptance=0.5)
        c.observe(4, 4)
        self.assertAlmostEqual(c.acceptance, 0.75)
        c.observe(0, 0)
        self.assertAlmostEqual(c.acceptance, 0.75)
        with self.assertRaises(ValueError):
            c.observe(2, 3)
        with self.assertRaises(ValueError):
            dc.DepthController(d_min=3, d_max=2)

    def test_domain_replay_counts_changes_and_never_accepts_more_than_drafted(self):
        sys.path.insert(0, str(HELPERS))
        import depth_controller as dc
        stats, depths = dc.replay([1.0] * 6 + [0.0] * 12)
        self.assertGreater(stats["depth_changes"], 0)
        self.assertLessEqual(stats["tokens_accepted"], stats["tokens_drafted"])
        self.assertEqual(stats["drafts"], 18)
        self.assertLessEqual(max(depths), stats["depth_max"])
        self.assertLess(depths[-1], depths[0] + 1)
        _, rising = dc.replay([1.0] * 20)
        self.assertEqual(rising, sorted(rising))
        self.assertEqual(rising[-1], 8)

    def test_domain_cli(self):
        trace = self.scratch / "accept.jsonl"
        trace.write_text("".join('{"accepted_fraction": %s}\n' % f for f in (1.0, 1.0, 0.0, 0.0)))
        result = self.run_cli("depth_controller.py", trace)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["stats"]["drafts"], 4)


if __name__ == "__main__":
    unittest.main()

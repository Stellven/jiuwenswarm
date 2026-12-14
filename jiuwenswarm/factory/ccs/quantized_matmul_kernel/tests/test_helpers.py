import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
HELPERS = HERE.parent / "helpers"
NAME = "quantized_matmul_kernel"
MMAP = "load_tensors: loading tensors (load_mode = mmap)\n"
GOOD_STATS = "calls=5120 vector_path=3000 tile_path=2000 fallback_path=120 switch_changed=640"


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

    def test_domain_cases_cover_the_switch_and_block_edges(self):
        sys.path.insert(0, str(HELPERS))
        import switch_sweep as ss
        cases = ss.boundary_cases(block_elems=256, threshold=6, n_experts=8, n_used=2)
        batches = {c["batch"] for c in cases}
        self.assertTrue({1, 5, 6, 7, 8, 9, 16, 33} <= batches)
        self.assertEqual({c["k"] for c in cases}, {256, 512, 1280})
        paths = {(c["batch"], c["expected_path"]) for c in cases}
        self.assertIn((6, "vector"), paths)
        self.assertIn((7, "tile"), paths)
        single = next(c for c in cases if c["grouping"] == "single_expert" and c["batch"] == 5)
        self.assertEqual({e for row in single["assignment"] for e in row}, {0})
        self.assertEqual(len(single["assignment"]), 5)

    def test_domain_nmse_matches_the_backend_op_metric(self):
        sys.path.insert(0, str(HELPERS))
        import switch_sweep as ss
        self.assertEqual(ss.nmse([1.0, 2.0], [1.0, 2.0]), 0.0)
        self.assertAlmostEqual(ss.nmse([1.0, 0.0], [0.0, 0.0]), 1.0)
        self.assertEqual(ss.nmse([0.0], [0.0]), 0.0)
        self.assertEqual(ss.compare({"a": [1.0, 2.0]}, {"a": [1.0, 2.0]}), {})
        failing = ss.compare({"a": [1.0, 2.0], "b": [1.0]}, {"a": [1.0, 2.1]})
        self.assertEqual(set(failing), {"a", "b"})
        self.assertEqual(failing["b"], "missing")
        self.assertEqual(ss.compare({"a": [1.0]}, {"a": [1.0], "extra": [0.0]}), {"extra": "unexpected"})
        self.assertIn("finite", ss.compare({"a": [1.0]}, {"a": [float("nan")]})["a"])
        self.assertIn("length", ss.compare({"a": [1.0]}, {"a": [1.0, 0.0]})["a"])
        with self.assertRaises(ValueError):
            ss.compare({}, {})

    def test_domain_cli_compare_exit_status(self):
        ref, good, bad = (self.scratch / n for n in ("ref.json", "good.json", "bad.json"))
        ref.write_text(json.dumps({"c": [1.0, 2.0, 3.0]}))
        good.write_text(json.dumps({"c": [1.0, 2.0, 3.0]}))
        bad.write_text(json.dumps({"c": [1.0, 2.0, 3.5]}))
        self.assertEqual(self.run_cli("switch_sweep.py", "compare", ref, good).returncode, 0)
        self.assertEqual(self.run_cli("switch_sweep.py", "compare", ref, bad).returncode, 1)
        out = self.run_cli("switch_sweep.py", "cases", "--threshold", 4)
        self.assertEqual(out.returncode, 0)
        self.assertTrue(json.loads(out.stdout))


if __name__ == "__main__":
    unittest.main()

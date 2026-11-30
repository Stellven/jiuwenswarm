import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
HELPERS = HERE.parent / "helpers"
NAME = "cpu_weight_repack"
MMAP = "load_tensors: loading tensors (load_mode = mmap)\n"
GOOD_STATS = "tensors=24 bytes_in=402653184 bytes_out=402653184 fallback_tensors=2 selfcheck_fail=0"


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
        peak = json.loads(self.run_cli("check_stats.py", self.log).stdout)["stats"]["bytes_out"]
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

    def test_domain_repack_is_an_exact_permutation(self):
        sys.path.insert(0, str(HELPERS))
        import repack_reference as rr
        rows = rr.make_rows(3)
        for interleave in (4, 8):
            same, size = rr.roundtrip(rows, interleave)
            self.assertTrue(same)
            self.assertEqual(size, 4 * 3 * rr.BLOCK)
        self.assertNotEqual(rr.repack(rows, 4), rr.repack(rows, 8))
        with self.assertRaises(ValueError):
            rr.pack_block([rows[0][0]] * 3, 4)

    def test_domain_repacked_gemv_matches_the_plain_scalar_reference(self):
        sys.path.insert(0, str(HELPERS))
        import random
        import struct
        import repack_reference as rr
        rows = rr.make_rows(2, seed=7)
        for r in range(4):                 # keep scales finite: a half with a normal exponent
            for b in range(2):
                rows[r][b] = struct.pack("<e", 0.25 * (r + 1)) + rows[r][b][2:]
        rng = random.Random(3)
        act = [rng.uniform(-1, 1) for _ in range(2 * rr.QS_BYTES)]
        plain = rr.gemv_plain(rows, act)
        for interleave in (4, 8):
            packed = rr.repack(rows, interleave)
            for a, b in zip(plain, rr.gemv_repacked(packed, 2, act, interleave)):
                self.assertAlmostEqual(a, b, places=9)

    def test_domain_cli_reports_equal_sizes(self):
        result = self.run_cli("repack_reference.py", "--blocks", 2, "--interleave", 4)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertTrue(report["roundtrip_exact"])
        self.assertEqual(report["bytes_in"], report["bytes_out"])


if __name__ == "__main__":
    unittest.main()

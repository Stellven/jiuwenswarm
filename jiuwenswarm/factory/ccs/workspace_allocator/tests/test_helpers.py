import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
HELPERS = HERE.parent / "helpers"
NAME = "workspace_allocator"
MMAP = "load_tensors: loading tensors (load_mode = mmap)\n"
GOOD_STATS = "reserved_bytes=536870912 peak_bytes=671088640 n_ubatch_requested=2048 n_ubatch_admitted=1024 reserves=2 alloc_failures=0"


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

    def test_domain_parses_compute_buffer_lines_per_backend(self):
        sys.path.insert(0, str(HELPERS))
        import workspace_budget as wb
        text = ("sched_reserve:       CUDA0 compute buffer size =   512.00 MiB\n"
                "sched_reserve:  CUDA_Host compute buffer size =    16.50 MiB\n"
                "sched_reserve: graph nodes  = 1234\n")
        sizes = wb.parse_compute_buffers(text)
        self.assertEqual(sizes, {"CUDA0": 512 * 1024 * 1024, "CUDA_Host": 16 * 1024 * 1024 + 512 * 1024})
        self.assertEqual(wb.parse_compute_buffers("nothing here\n"), {})

    def test_domain_admission_picks_a_divisor_of_n_batch_that_fits(self):
        sys.path.insert(0, str(HELPERS))
        import workspace_budget as wb
        mib = wb.MIB
        model = wb.fit_linear((512, 300 * mib), (2048, 900 * mib))
        self.assertAlmostEqual(wb.predict(model, 1024), 500 * mib, delta=mib // 100)
        self.assertEqual(wb.admit_ubatch(model, 10 ** 12, 2048, 2048)[0], 2048)
        u, size = wb.admit_ubatch(model, 600 * mib, 2048, 2048)
        self.assertEqual(u, 1024)
        self.assertEqual(2048 % u, 0)
        self.assertLessEqual(size, 600 * mib)
        self.assertGreater(wb.predict(model, u * 2), 600 * mib)
        self.assertEqual(wb.admit_ubatch(model, 1, 2048, 2048)[0], 0)

    def test_domain_budget_check_cli(self):
        log = self.scratch / "load.log"
        log.write_text("sched_reserve:       CUDA0 compute buffer size =   100.00 MiB\n")
        self.assertEqual(self.run_cli("workspace_budget.py", log, "--budget-bytes", 100 * 1024 * 1024).returncode, 0)
        result = self.run_cli("workspace_budget.py", log, "--budget-bytes", 100 * 1024 * 1024 - 1)
        self.assertEqual(result.returncode, 1)
        self.assertFalse(json.loads(result.stdout)["within_budget"])
        sys.path.insert(0, str(HELPERS))
        import workspace_budget as wb
        with self.assertRaises(ValueError):
            wb.fit_linear((512, 1), (512, 2))


if __name__ == "__main__":
    unittest.main()

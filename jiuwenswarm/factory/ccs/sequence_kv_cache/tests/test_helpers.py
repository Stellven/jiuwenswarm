import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
HELPERS = HERE.parent / "helpers"
NAME = "sequence_kv_cache"
MMAP = "load_tensors: loading tensors (load_mode = mmap)\n"
GOOD_STATS = "kv_bytes=2147483648 n_ctx_requested=32768 n_ctx_admitted=32768 pos_peak=4210 seq_releases=3 slot_failures=0"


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
        peak = json.loads(self.run_cli("check_stats.py", self.log).stdout)["stats"]["kv_bytes"]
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

    def test_domain_row_and_cell_arithmetic(self):
        sys.path.insert(0, str(HELPERS))
        import kv_ledger as kl
        self.assertEqual(kl.row_bytes("f16", 1024), 2048)
        self.assertEqual(kl.row_bytes("q8_0", 1024), 1088)
        with self.assertRaises(ValueError):
            kl.row_bytes("q8_0", 1000)
        layers = [(1024, 1024)] * 4
        self.assertEqual(kl.bytes_per_cell(layers), 4 * (2048 + 2048))
        self.assertEqual(kl.bytes_per_cell([(1024, 0)]), 2048)          # a layer without a V cache
        self.assertEqual(kl.kv_bytes(layers, 512), 512 * 16384)

    def test_domain_admission_clamps_to_the_budget_in_padded_steps(self):
        sys.path.insert(0, str(HELPERS))
        import kv_ledger as kl
        layers = [(1024, 1024)] * 4
        cell = kl.bytes_per_cell(layers)
        self.assertEqual(kl.admit_n_ctx(layers, 4096, 10 ** 12), (4096, 4096 * cell))
        n_ctx, size = kl.admit_n_ctx(layers, 4096, 1000 * cell)
        self.assertEqual(n_ctx, 768)
        self.assertLessEqual(size, 1000 * cell)
        self.assertGreater(kl.kv_bytes(layers, n_ctx + 256), 1000 * cell)
        self.assertEqual(kl.admit_n_ctx(layers, 4096, cell), (0, 0))

    def test_domain_admission_per_sequence_when_not_unified(self):
        sys.path.insert(0, str(HELPERS))
        import kv_ledger as kl
        layers = [(512, 512)] * 2
        cell = kl.bytes_per_cell(layers)
        n_ctx, size = kl.admit_n_ctx(layers, 4096, 3000 * cell, n_seq_max=4, kv_unified=False)
        self.assertEqual(n_ctx % (256 * 4), 0)
        self.assertLessEqual(size, 3000 * cell)
        self.assertEqual(n_ctx, 2048)
        result = self.run_cli("kv_ledger.py", "--layers", 2, "--n-embd-k", 512, "--n-embd-v", 512, "--n-ctx", 4096,
                              "--admitted-bytes", 3000 * cell, "--n-seq-max", 4, "--no-unified")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["n_ctx_admitted"], 2048)


if __name__ == "__main__":
    unittest.main()

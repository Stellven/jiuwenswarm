import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
HELPERS = HERE.parent / "helpers"
NAME = "expert_precision_bank"
MMAP = "load_tensors: loading tensors (load_mode = mmap)\n"
GOOD_STATS = "layers=62 banked_layers=62 experts=15872 hot_experts=900 cold_experts=14972 hot_nodes=186 cold_nodes=186"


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

    def test_stats_counts_cannot_exceed_experts(self):
        bad = GOOD_STATS.replace("hot_experts=900", "hot_experts=99999")
        self.log.write_text(f"{NAME}: stats {bad}\n")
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

    def test_domain_map_covers_every_expert_once_and_slots_ascend(self):
        sys.path.insert(0, str(HELPERS))
        import remap_ids as rid
        mapping, counts = rid.build_map([5, 1, 6], 8)
        self.assertEqual(counts, [5, 3])
        self.assertEqual([m for m in mapping if m[0] == rid.HOT], [(1, 0), (1, 1), (1, 2)])
        self.assertEqual(sorted(m for m in mapping if m[0] == rid.COLD), [(0, i) for i in range(5)])
        with self.assertRaises(ValueError):
            rid.build_map([9], 8)

    def test_domain_zero_slots_are_distinct_per_token_and_bounded(self):
        sys.path.insert(0, str(HELPERS))
        import remap_ids as rid
        mapping, counts = rid.build_map([0, 1], 6)
        out = rid.remap_token([0, 3, 4, 1], mapping, counts, 4)
        self.assertEqual(out[rid.HOT], [0, 2, 3, 1])      # the two misses read distinct zero slots 2 and 3
        self.assertEqual(out[rid.COLD], [4, 1, 2, 5])     # experts 3 and 4 are cold slots 1 and 2
        with self.assertRaises(ValueError):
            rid.remap_token([0, 3, 4, 1], mapping, counts, 3)

    def test_domain_two_bank_sum_equals_the_single_bank_result_exactly(self):
        sys.path.insert(0, str(HELPERS))
        import random
        import remap_ids as rid
        rng = random.Random(7)
        n_expert, n_used = 8, 3
        mats = [[[rng.uniform(-1, 1) for _ in range(4)] for _ in range(5)] for _ in range(n_expert)]
        vec = [rng.uniform(-1, 1) for _ in range(4)]
        for hot in ([], [2], [0, 3, 7], list(range(8))):
            mapping, counts = rid.build_map(hot, n_expert)
            for _ in range(20):
                ids = rng.sample(range(n_expert), n_used)
                self.assertEqual(rid.combine(mats, ids, mapping, counts, vec, n_used), rid.single_bank(mats, ids, vec))

    def test_domain_cli_prints_the_remap(self):
        result = self.run_cli("remap_ids.py", "--n-expert", "6", "--hot", "0", "1", "--ids", "0", "3")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["counts"], {"cold": 4, "hot": 2})


if __name__ == "__main__":
    unittest.main()

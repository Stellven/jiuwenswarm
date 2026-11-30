import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
HELPERS = HERE.parent / "helpers"
NAME = "checkpoint_reader"
MMAP = "load_tensors: loading tensors (load_mode = mmap)\n"
GOOD_STATS = "tensors=291 shards=2 bytes_indexed=4096 expert_tensors=3 rejected=0"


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

    def build_gguf(self, specs, alignment=32, truncate=0):
        import struct

        def s(text):
            raw = text.encode()
            return struct.pack("<Q", len(raw)) + raw

        header = b"GGUF" + struct.pack("<IQQ", 3, len(specs), 1)
        header += s("general.alignment") + struct.pack("<II", 4, alignment)
        offset, infos, sizes = 0, b"", []
        for name, dims, kind, nbytes in specs:
            infos += s(name) + struct.pack("<I", len(dims)) + b"".join(struct.pack("<Q", d) for d in dims)
            infos += struct.pack("<IQ", kind, offset)
            offset += -(-nbytes // alignment) * alignment
        head = header + infos
        head += b"\0" * (-len(head) % alignment)
        return head + b"\0" * (offset - truncate)

    def test_domain_directory_validates_and_slices_experts(self):
        sys.path.insert(0, str(HELPERS))
        import validate_ranges as vr
        data = self.build_gguf([("token_embd.weight", [8, 4], 0, 128),
                                ("blk.0.ffn_up_exps.weight", [8, 2, 3], 0, 192)])
        directory = vr.read_directory(data)
        report = vr.validate(directory)
        self.assertEqual(report["hard"], [], report)
        self.assertEqual(report["stats"], {"tensors": 2, "bytes_indexed": 320, "expert_tensors": 1, "rejected": 0})
        first = directory["data_offset"] + 128
        self.assertEqual(vr.expert_range(directory, "blk.0.ffn_up_exps.weight", 2), (first + 128, first + 192))

    def test_domain_truncated_shard_is_a_hard_problem(self):
        sys.path.insert(0, str(HELPERS))
        import validate_ranges as vr
        data = self.build_gguf([("token_embd.weight", [8, 4], 0, 128)], truncate=64)
        report = vr.validate(vr.read_directory(data))
        self.assertTrue(any("not within the file bounds" in p for p in report["hard"]), report)
        path = self.scratch / "short.gguf"
        path.write_bytes(data)
        self.assertEqual(self.run_cli("validate_ranges.py", path).returncode, 1)
        path.write_bytes(self.build_gguf([("token_embd.weight", [8, 4], 0, 128)]))
        self.assertEqual(self.run_cli("validate_ranges.py", path).returncode, 0)

    def test_domain_overlap_and_alias_are_told_apart(self):
        sys.path.insert(0, str(HELPERS))
        import validate_ranges as vr
        directory = vr.read_directory(self.build_gguf([("a.weight", [8, 4], 0, 128), ("b.weight", [8, 4], 0, 128)]))
        directory["tensors"][1]["offset"] = 0
        report = vr.validate(directory)
        self.assertEqual(report["hard"], [])
        self.assertEqual(report["stats"]["rejected"], 1)
        directory["tensors"][1]["offset"] = 64
        self.assertTrue(any("overlap" in p for p in vr.validate(directory)["hard"]))


if __name__ == "__main__":
    unittest.main()

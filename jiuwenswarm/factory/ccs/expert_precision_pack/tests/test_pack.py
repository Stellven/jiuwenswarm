"""Tests with a tiny synthetic GGUF generated with gguf-py. They skip when numpy or gguf-py is unavailable.

Point GGUF_PY at the `gguf-py` directory of a llama.cpp checkout when gguf is not installed.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

CAPSULE = Path(__file__).resolve().parents[1]
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(CAPSULE / "helpers"))

if os.environ.get("GGUF_PY"):
    sys.path.insert(0, os.environ["GGUF_PY"])
try:
    import numpy as np
    import gguf
    from gguf.quants import quantize
    HAVE_GGUF = True
except ImportError:  # pragma: no cover
    HAVE_GGUF = False

import pack_plan  # noqa: E402

N_LAYER, N_EXPERT, N_IN, N_OUT = 3, 8, 64, 32
ARCH = "testmoe"
ZERO = 3  # expert_used_count 2, plus one pad slot
NAMES = ("up", "gate", "down")


def counts_json(path, rows):
    path.write_text(json.dumps({"layers": [{"layer": i, "counts": row} for i, row in enumerate(rows)]}))
    return path


@unittest.skipUnless(HAVE_GGUF, "numpy and gguf-py are needed to build the synthetic GGUF")
class PackTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=HERE)
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.rng = np.random.default_rng(3)
        self.values = {}
        self.source = self.dir / "stock.gguf"
        self.donor = self.dir / "donor.gguf"
        self.fp = self.dir / "fp32.gguf"
        self.make(self.source, gguf.GGMLQuantizationType.Q4_0)
        self.make(self.donor, gguf.GGMLQuantizationType.Q8_0, experts_only=True)
        self.make(self.fp, None, experts_only=True)
        # layer 0 is skewed to experts 2 and 5, layer 1 to expert 7, layer 2 is idle
        self.profile = counts_json(self.dir / "profile.json", [
            [0, 1, 90, 0, 2, 80, 1, 0], [1, 0, 0, 0, 3, 0, 2, 70], [0] * 8])

    def make(self, path, qtype, experts_only=False):
        writer = gguf.GGUFWriter(str(path), arch=ARCH)
        writer.add_uint32(f"{ARCH}.block_count", N_LAYER)
        writer.add_uint32(f"{ARCH}.expert_count", N_EXPERT)
        writer.add_uint32(f"{ARCH}.expert_used_count", 2)
        writer.add_string("general.name", "synthetic")
        if not experts_only:
            writer.add_tensor("token_embd.weight", self.rng.standard_normal((10, N_IN)).astype(np.float32))
            writer.add_tensor("output_norm.weight", np.ones(N_IN, dtype=np.float32))
        for layer in range(N_LAYER):
            if not experts_only:
                writer.add_tensor(f"blk.{layer}.ffn_gate_inp.weight", self.rng.standard_normal((N_EXPERT, N_IN)).astype(np.float32))
            for name in NAMES:
                key = (layer, name)
                if key not in self.values:
                    self.values[key] = self.rng.standard_normal((N_EXPERT, N_OUT, N_IN)).astype(np.float32)
                data = self.values[key]
                tname = f"blk.{layer}.ffn_{name}_exps.weight"
                if qtype is None:
                    writer.add_tensor(tname, data)
                else:
                    writer.add_tensor(tname, quantize(data, qtype), raw_dtype=qtype)
            if layer == 0 and not experts_only:
                writer.add_tensor("blk.0.ffn_up_exps.scale", np.arange(1, N_EXPERT + 1, dtype=np.float32))
        writer.write_header_to_file()
        writer.write_kv_data_to_file()
        writer.write_tensors_to_file()
        writer.close()

    def run_tool(self, capability, **inputs):
        packet = {"capability": capability, "inputs": {k: str(v) if isinstance(v, Path) else v for k, v in inputs.items()}}
        child = subprocess.run([sys.executable, "-B", str(CAPSULE / "run.py")], input=json.dumps(packet),
                               capture_output=True, text=True, env={**os.environ})
        self.assertEqual(child.returncode, 0, child.stderr)
        return json.loads(child.stdout)["outputs"]

    def extra_for(self, hot_per_layer):
        """Exact extra bytes of a plan with these hot counts per layer, from the stock and hot sizes of each layer."""
        from pack_writer import Source
        groups = pack_plan.expert_tensors(Source(self.source).tensors)
        total = 0
        for layer, count in enumerate(hot_per_layer):
            n_expert, cold, hot, _ = pack_plan.layer_costs(groups[layer], "q8_0")
            if count:
                total += count * (hot - cold) + pack_plan.map_bytes(n_expert) + ZERO * (cold + hot)
        return total

    def pack(self, **extra):
        inputs = dict(source=self.source, profile=self.profile, hot_type="q8_0", hot_donor=self.donor,
                      budget_extra_bytes=self.extra_for([2, 1, 0]), out_dir=self.dir / "out")
        inputs.update(extra)
        return self.run_tool("pack", **inputs)

    def checks(self, out):
        return {c["name"]: c for c in out["checks"]}

    def test_pack_is_verified_and_budget_exact(self):
        out = self.pack()
        self.assertTrue(out["done"], out["checks"])
        names = self.checks(out)
        for name in ("map_covers_every_expert_once", "bank_sizes_match_map", "cold_bank_matches_stock",
                     "hot_bank_type_and_source", "non_expert_identical", "budget_respected"):
            self.assertEqual(names[name]["status"], "pass", names[name])
        self.assertEqual(out["plan"]["hot"], {"0": [2, 5], "1": [7]})
        self.assertEqual(out["artifact"]["stats"]["hot_experts"], 3)
        self.assertEqual(out["artifact"]["stats"]["extra_bytes"], self.extra_for([2, 1, 0]))

    def test_hot_bank_is_the_donor_slab_and_cold_the_stock_slab(self):
        out = self.pack()
        from gguf_header import read_header
        header = read_header(out["artifact"]["files"][0])
        shapes = {t["name"]: (t["shape"], t["type"]) for t in header["tensors"]}
        self.assertEqual(shapes["blk.0.ffn_up_exps_hot.weight"], ([N_IN, N_OUT, 2 + ZERO], "q8_0"))
        self.assertEqual(shapes["blk.0.ffn_up_exps_cold.weight"], ([N_IN, N_OUT, 6 + ZERO], "q4_0"))
        self.assertEqual(shapes["blk.0.ffn_up_exps_hot.scale"], ([2 + ZERO], "f32"))
        self.assertEqual(shapes["blk.0.expert_bank_map.weight"], ([2, N_EXPERT], "i32"))
        self.assertIn("blk.2.ffn_up_exps.weight", shapes)          # an idle layer keeps the stock names
        self.assertNotIn("blk.2.expert_bank_map.weight", shapes)

    def test_tight_budget_selects_fewer_and_zero_budget_is_stock(self):
        one = self.pack(budget_extra_bytes=self.extra_for([1, 0, 0]), out_dir=self.dir / "one")
        self.assertEqual(one["plan"]["hot"], {"0": [2]})
        self.assertTrue(one["done"], one["checks"])
        none = self.pack(budget_extra_bytes=0, out_dir=self.dir / "none")
        self.assertEqual(none["artifact"]["format"], "stock")
        self.assertTrue(none["done"], none["checks"])
        self.assertEqual(none["checks"][0]["name"], "stock_fallback")

    def test_disabled_writes_the_stock_pack_byte_for_byte(self):
        out = self.pack(enabled=False, out_dir=self.dir / "off")
        self.assertTrue(out["done"], out["checks"])
        self.assertEqual(pack_plan.sha256_file(out["artifact"]["files"][0]), pack_plan.sha256_file(self.source))

    def test_corrupt_cold_byte_and_bad_map_are_caught(self):
        out = self.pack()
        pack = Path(out["artifact"]["files"][0])
        from gguf_header import read_header
        header = read_header(pack)
        cold = next(t for t in header["tensors"] if t["name"] == "blk.1.ffn_gate_exps_cold.weight")
        mp = next(t for t in header["tensors"] if t["name"] == "blk.1.expert_bank_map.weight")
        raw = bytearray(pack.read_bytes())
        raw[header["data_start"] + cold["offset"] + 3] ^= 0xFF
        bad = self.dir / "bad-cold.gguf"
        bad.write_bytes(raw)
        verdict = self.run_tool("verify", source=self.source, pack=bad)
        self.assertFalse(verdict["done"])
        self.assertEqual(self.checks(verdict)["cold_bank_matches_stock"]["status"], "fail")
        raw = bytearray(pack.read_bytes())
        base = header["data_start"] + mp["offset"]
        raw[base + 8:base + 12] = raw[base:base + 4]                  # expert 1 now reuses expert 0's bank
        raw[base + 12:base + 16] = raw[base + 4:base + 8]            # and its slot
        bad = self.dir / "bad-map.gguf"
        bad.write_bytes(raw)
        verdict = self.run_tool("verify", source=self.source, pack=bad)
        self.assertEqual(self.checks(verdict)["map_covers_every_expert_once"]["status"], "fail")

    def test_modified_non_expert_tensor_and_budget_overrun_are_caught(self):
        out = self.pack()
        pack = Path(out["artifact"]["files"][0])
        from gguf_header import read_header
        header = read_header(pack)
        emb = next(t for t in header["tensors"] if t["name"] == "token_embd.weight")
        raw = bytearray(pack.read_bytes())
        raw[header["data_start"] + emb["offset"]] ^= 0x01
        bad = self.dir / "bad-embd.gguf"
        bad.write_bytes(raw)
        verdict = self.run_tool("verify", source=self.source, pack=bad)
        self.assertEqual(self.checks(verdict)["non_expert_identical"]["status"], "fail")
        tight = self.run_tool("verify", source=self.source, pack=pack, budget_extra_bytes=self.extra_for([2, 1, 0]) - 1)
        self.assertEqual(self.checks(tight)["budget_respected"]["status"], "fail")

    def test_wrong_donor_type_is_refused(self):
        out = self.pack(hot_type="q5_0")
        self.assertFalse(out["done"])
        self.assertIn("input", self.checks(out))

    def test_quantizer_route_matches_the_donor_slabs(self):
        stub = HERE / "quantizer_stub.py"
        out = self.pack(hot_donor=None, hot_source=self.fp, llama_quantize=[sys.executable, "-B", str(stub)],
                        out_dir=self.dir / "q")
        self.assertTrue(out["done"], out["checks"])
        verdict = self.run_tool("verify", source=self.source, pack=out["artifact"]["files"][0], hot_donor=self.donor,
                                budget_extra_bytes=self.extra_for([2, 1, 0]))
        self.assertTrue(verdict["done"], verdict["checks"])
        self.assertIn("--tensor-type", out["plan"]["quantizer_command"])

    def test_split_output_verifies(self):
        out = self.pack(max_shard_bytes=20000, out_dir=self.dir / "split")
        self.assertGreater(len(out["artifact"]["files"]), 1)
        self.assertTrue(out["done"], out["checks"])


class PlannerTest(unittest.TestCase):
    """Pure planner arithmetic, no gguf-py needed."""

    def info(self, n_layer=3, n_expert=8, cold=100, hot=300, eligible=True):
        return {layer: (n_expert, cold, hot, eligible) for layer in range(n_layer)}

    def test_budget_is_spent_on_the_highest_counts_first(self):
        counts = {0: [5, 1, 0, 0, 0, 0, 0, 0], 1: [9, 0, 0, 0, 0, 0, 0, 2], 2: [0] * 8}
        cost = 200 + pack_plan.map_bytes(8)
        plan = pack_plan.plan_pack(self.info(), counts, 2 * cost + 200)
        self.assertEqual(plan["hot"], {"0": [0], "1": [0, 7]})
        self.assertLessEqual(plan["extra_bytes"], plan["budget_extra_bytes"])

    def test_map_is_charged_once_per_layer_and_zero_counts_never_promote(self):
        counts = {0: [3, 3, 3, 3, 0, 0, 0, 0], 1: [0] * 8, 2: [0] * 8}
        plan = pack_plan.plan_pack(self.info(), counts, 4 * 200 + pack_plan.map_bytes(8))
        self.assertEqual(plan["hot"], {"0": [0, 1, 2, 3]})
        self.assertEqual(plan["extra_bytes"], 4 * 200 + pack_plan.map_bytes(8))

    def test_layer_weights_and_max_hot_per_layer_steer_the_choice(self):
        counts = {0: [4] * 8, 1: [3] * 8, 2: [0] * 8}
        plan = pack_plan.plan_pack(self.info(), counts, 10 ** 9, max_hot_per_layer=2, layer_weights={1: 2.0})
        self.assertEqual({k: len(v) for k, v in plan["hot"].items()}, {"0": 2, "1": 2})
        plan = pack_plan.plan_pack(self.info(), counts, 200 + pack_plan.map_bytes(8), layer_weights={1: 2.0})
        self.assertEqual(list(plan["hot"]), ["1"])

    def test_ineligible_layer_and_profile_mismatch(self):
        info = self.info()
        info[0] = (8, 100, 300, False)
        plan = pack_plan.plan_pack(info, {0: [9] * 8, 1: [1] * 8, 2: [1] * 8}, 10 ** 9)
        self.assertNotIn("0", plan["hot"])
        with self.assertRaises(ValueError):
            pack_plan.plan_pack(self.info(), {0: [1] * 4, 1: [1] * 8, 2: [1] * 8}, 10 ** 9)

    def test_zero_slots_are_charged_once_per_banked_layer(self):
        counts = {0: [3, 3, 0, 0, 0, 0, 0, 0], 1: [0] * 8, 2: [0] * 8}
        cost = 2 * 200 + pack_plan.map_bytes(8) + 3 * (100 + 300)
        self.assertEqual(pack_plan.plan_pack(self.info(), counts, cost, zero_slots=3)["extra_bytes"], cost)
        self.assertEqual(pack_plan.plan_pack(self.info(), counts, cost - 1, zero_slots=3)["hot"], {"0": [0]})

    def test_min_hot_per_layer_leaves_a_thin_layer_stock(self):
        counts = {0: [9, 8, 7, 0, 0, 0, 0, 0], 1: [1, 0, 0, 0, 0, 0, 0, 0], 2: [0] * 8}
        plan = pack_plan.plan_pack(self.info(), counts, 10 ** 9, min_hot_per_layer=2)
        self.assertEqual(list(plan["hot"]), ["0"])

    def test_map_has_ascending_slots_per_bank(self):
        rows, counts = pack_plan.build_map(6, [4, 1])
        self.assertEqual(rows, [(0, 0), (1, 0), (0, 1), (0, 2), (1, 1), (0, 3)])
        self.assertEqual(counts, [4, 2])

    def test_bank_names_and_profile_validation(self):
        self.assertEqual(pack_plan.bank_tensor_name("blk.3.ffn_up_exps.weight", pack_plan.HOT), "blk.3.ffn_up_exps_hot.weight")
        self.assertEqual(pack_plan.bank_tensor_name("blk.3.ffn_down_exps.scale", pack_plan.COLD), "blk.3.ffn_down_exps_cold.scale")
        with tempfile.TemporaryDirectory(dir=HERE) as tmp:
            path = Path(tmp) / "p.json"
            path.write_text(json.dumps({"layers": [{"layer": 0, "counts": [1, -1]}]}))
            with self.assertRaises(ValueError):
                pack_plan.load_profile(path)


if __name__ == "__main__":
    unittest.main()

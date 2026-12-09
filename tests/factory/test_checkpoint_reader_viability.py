"""Replay the owner-supplied viability patch against a private clone of its exact base."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys

CAPSULES = Path(__file__).resolve().parents[2] / "jiuwenswarm/factory/ccs"
EVIDENCE = Path(os.environ.get("FACTORY_CC10_VIABILITY", "/data/cc10-viability-20261123/impl"))
PIN = "9048bad8d6e3a0f9f1726e238e451181c7e02613"


def git(checkout, *args):
    return subprocess.run(["git", "-C", str(checkout), *args], check=True, capture_output=True)


def candidate(tmp_path, capsule):
    checkout = tmp_path / "engine"
    git(tmp_path, "clone", "--shared", "--quiet", os.environ.get("FACTORY_LLAMA_SOURCE", "/llama-stock"), str(checkout))
    git(checkout, "checkout", "--detach", PIN)
    git(checkout, "apply", str(EVIDENCE / capsule / "change.diff"))
    return checkout


def verify(checkout, capsule):
    packet = {"capability": "verify", "inputs": {"checkout": str(checkout)}}
    reply = subprocess.run([sys.executable, "-B", str(CAPSULES / capsule / "run.py")],
                           input=json.dumps(packet), text=True, capture_output=True, check=True)
    result = json.loads(reply.stdout)
    assert result["outcome"] == "ok", result
    return result["outputs"]


def replay(tmp_path, capsule, expected):
    checkout = candidate(tmp_path, capsule)
    before = verify(checkout, capsule)
    failures = {row["name"]: row for row in before["checks"] if row["status"] == "fail"}
    assert set(failures) == set(expected), before
    for row in failures.values():
        assert row["stage"] == "native CC execution"
        assert all(re.search(r"[^ ]+:\d+ — .+", location) for location in row["detail"]), row
    # This incremental patch belongs only to the test and applies atop the historical change.
    git(checkout, "apply", str(CAPSULES / capsule / "tests/fixtures/viability-correction.diff"))
    after = verify(checkout, capsule)
    assert after["done"], after["checks"]
    rows = {row["name"]: row for row in after["checks"]}
    for name in expected:
        assert rows[name]["status"] == "pass", rows[name]
    return checkout


def test_checkpoint_reader_viability(tmp_path):
    replay(tmp_path, "checkpoint_reader", ['index_reservation'])


def test_directory_read_stops_before_payload():
    import io
    import struct
    from jiuwenswarm.factory.ccs.checkpoint_reader.helpers.validate_ranges import read_directory

    header = b"GGUF" + struct.pack("<IQQ", 3, 0, 0)
    stream = io.BytesIO(header + bytes(1024))
    assert read_directory(stream, 1048)["data_offset"] == 32
    assert stream.tell() == len(header)


def test_expert_range_rejects_out_of_range_and_dense_tensors():
    import pytest
    from jiuwenswarm.factory.ccs.checkpoint_reader.helpers.validate_ranges import expert_range

    t = {"name": "blk.0.ffn_up_exps.weight", "type": 0, "dims": [4, 2, 3], "offset": 0}
    directory = {"data_offset": 128, "tensors": [t], "file_size": 224}
    for expert in (-1, 3):
        with pytest.raises(ValueError):
            expert_range(directory, t["name"], expert)
    for dims, kind in (([4, 2], 0), ([], 0), ([128, 2, 2], 16)):
        t.update(dims=dims, type=kind)
        with pytest.raises(ValueError):
            expert_range(directory, t["name"], 0)


def test_staged_checks_on_indirect_allocations_and_capacity(tmp_path):
    """Same API, different variable names and layout from the historical patch."""
    cc = "checkpoint_reader"
    tree = candidate(tmp_path, cc)
    unit = tree / "src/llama-checkpoint-index.cpp"
    original = unit.read_text()
    helper = """
static void extend(std::vector<char> &storage, size_t requested, size_t limit) {
    storage.resize(requested);
    if (requested > limit) throw std::bad_alloc();
}
static bool prepare(std::vector<char> &storage, size_t n, size_t limit) {
    try { extend(storage, n, limit); return true; }
    catch (const std::exception &) { return false; }
}
"""
    unit.write_text(original + helper)
    rows = {r["name"]: r for r in verify(tree, cc)["checks"]}
    assert rows["allocation_fallback"]["status"] == "pass", rows
    assert rows["admission_order"]["status"] == "fail", rows
    first = "    storage.resize(requested);\n"
    checked = helper.replace(first, "").replace("throw std::bad_alloc();", "throw std::bad_alloc();\n" + first)
    unit.write_text(original + checked)
    assert next(r for r in verify(tree, cc)["checks"] if r["name"] == "admission_order")["status"] == "pass"
    unit.write_text(original + checked.replace("return false;", "throw;"))
    assert next(r for r in verify(tree, cc)["checks"] if r["name"] == "allocation_fallback")["status"] == "fail"


def test_disk_directory_rejects_alias_and_unknown_format():
    import struct
    import pytest
    from jiuwenswarm.factory.ccs.checkpoint_reader.helpers.validate_ranges import read_directory

    def entry(name, kind, offset):
        return struct.pack("<Q", len(name)) + name + struct.pack("<IQIQ", 1, 8, kind, offset)

    header = b"GGUF" + struct.pack("<IQQ", 3, 2, 0)
    for kind, expected in ((0, "offset"), (999, "type")):
        data = header + entry(b"first", 0, 0) + entry(b"second", kind, 0) + bytes(128)
        with pytest.raises(ValueError, match=expected):
            read_directory(data)


def test_null_warning_without_recovery_is_not_a_fallback(tmp_path):
    cc = "checkpoint_reader"
    tree = candidate(tmp_path, cc)
    unit = tree / "src/llama-checkpoint-index.cpp"
    original = unit.read_text()
    body = """
static bool optional_read(size_t n) {
    auto *ptr = static_cast<char *>(malloc(n));
    if (!ptr) { std::fprintf(stderr, "allocation failed"); }
    ptr[0] = 0;
    free(ptr);
    return true;
}
"""
    for recovery in (False, True):
        guard = body.replace('failed");', 'failed"); return false;') if recovery else body
        unit.write_text(original + guard)
        row = next(r for r in verify(tree, cc)["checks"] if r["name"] == "allocation_fallback")
        assert row["status"] == ("pass" if recovery else "fail"), row


def test_w4_roles_bind_both_halves_and_match_the_declared_target():
    import yaml

    for cc in ("checkpoint_reader", "cpu_weight_repack", "host_expert_store",
               "prefix_state_cache", "quantized_matmul_kernel"):
        bundle = CAPSULES / cc
        decl = yaml.safe_load((bundle / "cc.yaml").read_text())
        roles = json.loads((bundle / "roles.json").read_text())
        assert roles["format"] == "factory-roles/2"
        assert set(roles["materials"]) == set(decl["materials"])
        assert roles["capabilities"]["verify"] == {"kind": "tool", "for": "checker"}
        assert set(roles["capabilities"]) <= {"verify", "locate_hooks", "local_patch_check"}
        for name, role in roles["materials"].items():
            assert role["for"] in ("actor", "checker", "both")
            assert (bundle / decl["materials"][name]["path"]).is_file()
        assert roles["materials"]["checker"]["for"] == "checker"
        assert decl["materials"]["checker"]["path"] == "CHECKER.md"
        assert roles["materials"]["method"]["for"] == "actor"
        assert roles["materials"]["source_map"]["for"] == "both"
        mapping = (bundle / decl["materials"]["source_map"]["path"]).read_text()
        assert not re.search(r"\.(?:cpp|cu|h):\d+", mapping)
        component = yaml.safe_load((bundle / decl["materials"][cc]["path"]).read_text())
        assert "sm_121" in component["configuration"]["source"]
        assert "sm_87" not in str(component)
        assert component["change"].get("kind") != "observability"


def test_local_limit_alone_never_reserves_index_bytes(tmp_path):
    cc = "checkpoint_reader"
    tree = candidate(tmp_path, cc)
    unit = tree / "src/llama-checkpoint-index.cpp"
    source = unit.read_text()
    # Moving the local arithmetic earlier still doesn't debit any shared account.
    source = source.replace("    entries.reserve(loader.weights_map.size());\n", "")
    source = source.replace("entries.capacity() * sizeof(entry)", "loader.weights_map.size() * sizeof(entry)")
    unit.write_text(source.replace("    if (alignments.size() !=", "    entries.reserve(loader.weights_map.size());\n    if (alignments.size() !="))
    row = next(r for r in verify(tree, cc)["checks"] if r["name"] == "index_reservation")
    assert row["status"] == "fail", row

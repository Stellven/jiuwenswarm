"""Replay the three W5 capsule checks on the owner's before/after engine candidates."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest
import yaml


CCS = Path(__file__).resolve().parents[2] / "jiuwenswarm/factory/ccs"
STOCK = Path(os.environ.get("FACTORY_LLAMA_SOURCE", "/llama-stock"))
EVIDENCE = Path(os.environ.get("FACTORY_VIABILITY_ROOT", "/data/cc10-viability-20261123"))
PIN = "9048bad8d6e3a0f9f1726e238e451181c7e02613"
BLOCKERS = {
    "sequence_kv_cache": ("allocation_boundary", "host_capacity", "compute_reservation", "kv_create_recovery"),
    "speculative_decoder": ("allocation_boundary",),
    "workspace_allocator": ("allocation_boundary", "host_capacity", "all_candidates", "measure_result", "reservation_history"),
}


UNITS = {
    "sequence_kv_cache": "src/llama-kv-ledger.cpp",
    "workspace_allocator": "src/llama-workspace-ledger.cpp",
    "speculative_decoder": "tools/server/server-spec-depth.cpp",
}


def clone_stock(checkout):
    subprocess.run(["git", "clone", "-q", "--shared", str(STOCK), str(checkout)], check=True)
    subprocess.run(["git", "checkout", "-q", "--detach", PIN], cwd=checkout, check=True)


def verify(capsule, checkout, **inputs):
    packet = {"capability": "verify", "inputs": {"checkout": str(checkout), **inputs}}
    proc = subprocess.run([sys.executable, "-B", str(capsule / "run.py")], input=json.dumps(packet),
                          text=True, capture_output=True, check=True, timeout=120)
    response = json.loads(proc.stdout)
    assert response["outcome"] == "ok", response
    return response["outputs"]


@pytest.fixture(scope="module", params=BLOCKERS)
def candidate(request, tmp_path_factory):
    name = request.param
    capsule = CCS / name
    checkout = tmp_path_factory.mktemp(name)
    clone_stock(checkout)
    subprocess.run(["git", "apply", str(EVIDENCE / "impl" / name / "change.diff")], cwd=checkout, check=True)
    original = verify(capsule, checkout)
    subprocess.run(["git", "apply", str(capsule / "tests/fixtures/viability-repair.diff")], cwd=checkout, check=True)
    return name, original, verify(capsule, checkout), checkout


def test_historical_blockers_and_repaired_candidate(candidate):
    name, original, corrected, _ = candidate
    assert original["done"] is False
    before = {r["name"]: r for r in original["checks"]}
    after = {r["name"]: r for r in corrected["checks"]}
    for rule in BLOCKERS[name]:
        assert before[rule]["status"] == "fail", before[rule]
        assert before[rule]["stage"] == "native CC execution"
        assert re.search(r"[\w/-]+\.cpp:\d+", before[rule]["detail"])
        assert after[rule]["status"] == "pass", after[rule]
    assert after["new_files_syntax"]["status"] == "pass", after
    assert not [r for r in after.values() if r["status"] == "fail" or "missing_tool" in r]


@pytest.mark.parametrize("name", BLOCKERS)
def test_checker_is_declared_in_the_sealed_role_materials(name):
    capsule = CCS / name
    roles = json.loads((capsule / "roles.json").read_text())
    manifest = yaml.safe_load((capsule / "cc.yaml").read_text())
    assert roles["format"] == "factory-roles/2"
    assert set(roles["materials"]) == set(manifest["materials"]) - {"roles"}
    assert set(roles["capabilities"]) == set(manifest["capabilities"])
    for section in ("capabilities", "materials"):
        for entry in roles[section].values():
            assert entry["for"] in ("actor", "checker", "both")
            assert entry["kind"] in ("method", "reference", "tool", "skill", "component")
    assert roles["capabilities"]["verify"]["for"] == roles["materials"]["checker"]["for"] == "checker"
    assert any(role["for"] == "actor" for role in roles["capabilities"].values())
    rules = (capsule / manifest["materials"]["checker"]["path"]).read_text()
    for rule in BLOCKERS[name]:
        assert rule in rules


def test_split_cache_rounding_starts_from_the_stock_normalized_context():
    import runpy
    admit = runpy.run_path(str(CCS / "sequence_kv_cache/helpers/kv_ledger.py"))["admit_n_ctx"]
    # Stock pads the total first, then pads each stream. A raw per-stream floor loses a step.
    assert admit([(1, 1)], 769, 1 << 20, n_seq_max=3, kv_unified=False) == (1536, 6144)
    assert admit([], 1024, 1 << 20) == (0, 0)


def test_null_result_check_follows_the_allocation(candidate):
    name, _, _, checkout = candidate
    capsule = CCS / name
    path = checkout / UNITS[name]
    corrected = path.read_text()
    # Test-only mutation, away from the original failing sites and variable names.
    body = "\n#include <cstdlib>\nstatic bool try_storage() {\n    auto *buffer = std::malloc(256);\n"
    try:
        for guard, expected in [("", "fail"), ("    if (!buffer) return false;\n", "pass")]:
            path.write_text(corrected + body + guard + "    std::free(buffer);\n    return true;\n}\n")
            rows = {row["name"]: row for row in verify(capsule, checkout)["checks"]}
            assert rows["allocation_result"]["status"] == expected
            assert rows["new_files_syntax"]["status"] == "pass"
    finally:
        path.write_text(corrected)


def test_inconclusive_gate_needs_matching_unset_capture(candidate, tmp_path):
    """Synthetic transport fixtures exercise evidence binding, never engine runtime acceptance."""
    name, _, corrected, checkout = candidate
    assert not corrected["done"]
    subprocess.run(["git", "add", "."], cwd=checkout, check=True)
    diff = subprocess.check_output(["git", "diff", "--binary", "--no-renames", "HEAD"], cwd=checkout)
    stock, unset, log = (tmp_path / n for n in ("stock", "unset", "stderr"))
    stock.write_bytes(b"fixture output")
    unset.write_bytes(stock.read_bytes())
    log.write_text("fixture stock log\n")
    capture = dict(diff_sha256=hashlib.sha256(diff).hexdigest(), stock_output=str(stock),
                   unset_output=str(unset), unset_log=str(log))
    capsule = CCS / name

    def check():
        out = verify(capsule, checkout, unset_capture=capture)
        return out["done"], next(r["status"] for r in out["checks"] if r["name"] == "gate_unset_parity")

    assert check() == (True, "pass")
    log.write_text(f"{name}: stats unexpected\n")
    assert check() == (False, "fail")
    log.write_text("fixture stock log\n")
    unset.write_bytes(b"different")
    assert check() == (False, "fail")
    unset.write_bytes(stock.read_bytes())
    capture["diff_sha256"] = "0" * 64
    assert check() == (False, "fail")


@pytest.mark.parametrize(("name", "tool", "inputs", "field", "expected"), [
    ("sequence_kv_cache", "estimate", {"layers": [[1, 1]], "type_k": "f16", "type_v": "f16",
     "requested_n_ctx": 769, "admitted_bytes": 6144, "n_seq_max": 3, "kv_unified": False},
     "n_ctx_admitted", 1536),
    ("speculative_decoder", "replay", {"trace": [1, 0], "d_max": 1, "marginal_cost": 0.25},
     "depths", [1, 1]),
    ("workspace_allocator", "compare_budget", {"log": "CPU compute buffer size = 1.00 MiB",
     "budget_bytes": 2000000}, "within_budget", True),
])
def test_actor_tools_through_host(tmp_path, name, tool, inputs, field, expected):
    from jiuwenswarm.ccv2.ccv2 import Host

    host = Host(tmp_path / "host", session_grants=["process.exec"])
    release = host.prepare(CCS / name)
    receipt = host.call(release, tool, inputs)
    assert receipt["state"] == "succeeded", receipt
    assert receipt["outputs"][field] == expected
    assert host.call(release, tool, {})["state"] != "succeeded"


def test_log_only_handler_does_not_recover_the_allocation(candidate):
    name, _, _, checkout = candidate
    path = checkout / UNITS[name]
    corrected = path.read_text()
    try:
        path.write_text(corrected + """
#include <vector>
#include <cstdio>
#undef LOG_INF
#define LOG_INF(...) std::fprintf(stderr, __VA_ARGS__)
static int configure_slots() {
    std::vector<int> slots;
    try { slots.resize(50); }
    catch (const std::exception &) { LOG_INF("allocation failed"); }
    return slots[0];
}
""")
        rows = {row["name"]: row for row in verify(CCS / name, checkout)["checks"]}
        assert rows["allocation_boundary"]["status"] == "fail"
        assert rows["new_files_syntax"]["status"] == "pass"
    finally:
        path.write_text(corrected)


@pytest.mark.parametrize("name", ["sequence_kv_cache", "workspace_allocator"])
def test_preallocation_budget_check_in_header(name, tmp_path):
    capsule = CCS / name
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    subprocess.run(["git", "-c", "user.name=fixture", "-c", "user.email=fixture@invalid",
                    "commit", "--allow-empty", "-qm", "base"], check=True, cwd=checkout)
    path = checkout / ("src/llama-kv-ledger.h" if name == "sequence_kv_cache" else "src/llama-workspace-ledger.h")
    path.parent.mkdir()
    signature = "#include <cstdlib>\ninline void *attempt(size_t needed, size_t grant) {\n"
    alloc = "    void *p = std::malloc(needed);\n    if (!p) return nullptr;\n"
    for body, expected in [
        (alloc + "    if (needed > grant) { std::free(p); return nullptr; }\n", "fail"),
        ("    if (needed > grant) return nullptr;\n" + alloc, "pass"),
    ]:
        path.write_text(signature + body + "    return p;\n}\n")
        rows = {row["name"]: row for row in verify(capsule, checkout)["checks"]}
        assert rows["budget_before_allocation"]["status"] == expected
        assert rows["new_files_syntax"]["status"] == "pass"
        if expected == "fail":
            assert f"{path.relative_to(checkout)}:3" in rows["budget_before_allocation"]["detail"]


@pytest.mark.parametrize(("name", "stats"), [
    ("sequence_kv_cache", "kv_bytes=8192 n_ctx_requested=1024 n_ctx_admitted=1024 pos_peak=0 seq_releases=0 slot_failures=0"),
    ("workspace_allocator", "reserved_bytes=8192 peak_bytes=16384 n_ubatch_requested=128 n_ubatch_admitted=128 reserves=2 alloc_failures=0"),
])
def test_stock_bytes_on_inactive_fallback(name, stats, tmp_path):
    log = tmp_path / "fallback.log"
    args = [sys.executable, str(CCS / name / "helpers/check_stats.py"), str(log), "--expect", "idle"]
    log.write_text(f"{name}: inactive (no capacity)\n{name}: stats {stats}\n")
    assert subprocess.run(args, check=False).returncode == 0
    assert subprocess.run(args + ["--admitted-bytes", "0"], check=False).returncode != 0
    log.write_text(f"{name}: active\n{name}: stats {stats}\n")
    assert subprocess.run(args, check=False).returncode != 0


def test_inline_nonallocating_resize_and_vector_growth(candidate):
    name, _, _, checkout = candidate
    path = (checkout / UNITS[name]).with_suffix(".h")
    base = path.read_text()
    dimensions = """
struct shape { int count; void resize(int n) noexcept { count = n; } };
inline void set_shape(shape &s) { s.resize(32); }
"""
    growth = "#include <vector>\ninline void add_slot(std::vector<int> &v) { v.push_back(32); }\n"
    try:
        for code, expected in [(dimensions, "pass"), (dimensions + growth, "fail")]:
            path.write_text(base + code)
            rows = {r["name"]: r for r in verify(CCS / name, checkout)["checks"]}
            assert rows["allocation_boundary"]["status"] == expected
            assert rows["new_files_syntax"]["status"] == "pass"
    finally:
        path.write_text(base)


@pytest.mark.parametrize("name", ["sequence_kv_cache", "workspace_allocator"])
def test_backend_capacity_return_vs_diagnostic(name, tmp_path):
    checkout = tmp_path / "source"
    clone_stock(checkout)
    unit = checkout / ("src/llama-kv-ledger.cpp" if name == "sequence_kv_cache" else "src/llama-workspace-ledger.cpp")
    body = """
#include "ggml-backend.h"
#include <cstdio>
static size_t compute_grant(ggml_backend_dev_t device, size_t reserved_grant) {
    size_t unused, total;
    ggml_backend_dev_memory(device, &unused, &total);
    std::fprintf(stderr, "%zu", unused);
    return RESULT;
}
"""
    for result, expected in [("unused / 2", "fail"), ("reserved_grant", "pass")]:
        unit.write_text(body.replace("RESULT", result))
        rows = {r["name"]: r for r in verify(CCS / name, checkout)["checks"]}
        assert rows["host_capacity"]["status"] == expected
        assert rows["new_files_syntax"]["status"] == "pass"


@pytest.mark.parametrize("name", BLOCKERS)
def test_capsule_fixtures_respect_scratch_directory(name, tmp_path):
    # Exercise the capsule's two existing unittest setups with an operator-selected TMPDIR.
    program = """
import os, runpy, sys
from pathlib import Path
for filename, cls, member in [("test_helpers.py", "HelpersTest", "scratch"), ("test_verify.py", "VerifyTest", "checkout")]:
    case = runpy.run_path(str(Path(sys.argv[1]) / "tests" / filename))[cls]()
    try:
        case.setUp()
        assert getattr(case, member).is_relative_to(Path(os.environ["TMPDIR"]))
    finally:
        case.doCleanups()
"""
    subprocess.run([sys.executable, "-B", "-c", program, str(CCS / name)],
                   env={**os.environ, "TMPDIR": str(tmp_path)}, check=True)

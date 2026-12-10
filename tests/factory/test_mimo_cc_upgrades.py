"""Tests for across-the-board MiMo specialist CC actor tool upgrades and cc_mimo_tools."""
from __future__ import annotations

import json
from pathlib import Path
import struct
import subprocess
import sys

import jsonschema
import pytest

from jiuwenswarm.ccv2.ccv2 import Host, load
from jiuwenswarm.ccv2.roles import read_audience_roles
from jiuwenswarm.factory import cc_declaration, cc_mimo_tools, cc_roles

ROOT = Path(__file__).resolve().parents[2]
CCS = ROOT / "jiuwenswarm/factory/ccs"
CC_SCHEMA = json.loads((ROOT / "jiuwenswarm/ccv2/schemas/cc.schema.json").read_text(encoding="utf-8"))

UPGRADED_SPECIALISTS = [
    ("expert_weight_cache", "engine.build_expert_weight_cache", {"verify", "check_seeding_premise"}),
    ("expert_demand_predictor", "routing.build_expert_demand_predictor", {"verify"}),
    ("expert_residency_preloader", "engine.build_expert_residency_preloader", {"verify", "check_ranking"}),
    ("prefix_state_cache", "memory.build_prefix_state_cache", {"verify"}),
    ("quantized_matmul_kernel", "backend.build_quantized_matmul_kernel", {"verify"}),
    ("weight_placement_planner", "placement.build_weight_placement_planner", {"verify"}),
    ("checkpoint_reader", "weights.build_checkpoint_reader", {"verify"}),
    ("cpu_weight_repack", "backend.build_cpu_weight_repack", {"verify"}),
    ("expert_fill", "engine.build_expert_fill", {"verify"}),
    ("batch_layout_mapper", "engine.build_batch_layout_mapper", {"verify"}),
]


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _make_mock_llama_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "mock-llama-cpp"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Factory Test")
    _git(repo, "config", "user.email", "factory@example.invalid")

    files = {
        "src/llama-context.cpp": (
            "// Mock llama-context.cpp\n"
            "void llama_context::sched_copy_experts() {\n"
            "    if (moe_cache_size > 0) {\n"
            "        llama_moe_cache::copy_experts();\n"
            "    }\n"
            "}\n"
        ),
        "src/llama-graph.cpp": (
            "// Mock llama-graph.cpp\n"
            "ggml_tensor * build_moe_ffn(ggml_tensor * cur) {\n"
            "    return ggml_mul_mat_id(nullptr, cur, nullptr, nullptr);\n"
            "}\n"
        ),
        "src/llama-model-loader.cpp": (
            "// Mock llama-model-loader.cpp\n"
            "struct llama_model_loader {\n"
            "    void init_mappings() {}\n"
            "    void done_getting_tensors() { gguf_init_from_file(nullptr, {}); }\n"
            "};\n"
        ),
        "tools/server/server-slot-sched.cpp": (
            "// Mock server-slot-sched.cpp\n"
            "struct server_prompt_cache {\n"
            "    int get_common_prefix(int n_past) { return n_past; }\n"
            "};\n"
        ),
        "ggml/src/ggml-cuda/mmvq.cu": (
            "// Mock mmvq.cu\n"
            "void ggml_cuda_op_mul_mat_vec_q(int type) {\n"
            "    if (type == GGML_TYPE_IQ2_XXS) {\n"
            "        ggml_cuda_mul_mat_id();\n"
            "    }\n"
            "}\n"
        ),
        "ggml/src/ggml-cpu/repack.cpp": (
            "// Mock repack.cpp\n"
            "bool ggml_backend_cpu_repack_supports_op() { return true; }\n"
        ),
    }
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "initial mock llama.cpp")
    base_commit = _git(repo, "rev-parse", "HEAD")
    return repo, base_commit


def _run_cc_subprocess(cc_name: str, packet: dict, *, bundle: Path | None = None) -> dict:
    run_py = (bundle or CCS / cc_name) / "run.py"
    # Sealed actor runners need only the standard library and their own bundle.
    options = ["-E", "-B", "-S"] if bundle else ["-E", "-B"]
    proc = subprocess.run(
        [sys.executable, *options, str(run_py)],
        input=json.dumps(packet),
        capture_output=True,
        text=True,
        cwd=run_py.parent,
        timeout=30,
    )
    assert proc.returncode == 0, f"{cc_name} failed rc={proc.returncode}\nstderr={proc.stderr}\nstdout={proc.stdout}"
    return json.loads(proc.stdout)


def _write_minimal_gguf(path: Path, tensors: list[tuple[str, int]]) -> None:
    """Write a minimal valid GGUF v3 header (zero payload bytes needed for header inspection)."""
    buf = bytearray()
    buf += b"GGUF"
    buf += struct.pack("<IQQ", 3, len(tensors), 0)
    for name, ggml_type in tensors:
        encoded = name.encode("utf-8")
        buf += struct.pack("<Q", len(encoded)) + encoded
        buf += struct.pack("<I", 2)       # n_dims = 2
        buf += struct.pack("<QQ", 64, 64) # dims
        buf += struct.pack("<IQ", ggml_type, 0)
    path.write_bytes(bytes(buf))


@pytest.mark.parametrize(("cc_name", "expected_id", "expected_checker_caps"), UPGRADED_SPECIALISTS)
def test_upgraded_specialist_declarations_and_roles(cc_name, expected_id, expected_checker_caps):
    folder = CCS / cc_name
    raw_yaml = (folder / "cc.yaml").read_text(encoding="utf-8")
    parsed = cc_declaration.parse_declaration(raw_yaml)
    jsonschema.validate(parsed, CC_SCHEMA)
    loaded = load(folder / "cc.yaml")
    assert loaded["id"] == expected_id

    roles = read_audience_roles(parsed, folder)
    actor = cc_roles.release_kit(parsed, folder, "actor")
    checker = cc_roles.release_kit(parsed, folder, "checker")

    assert "locate_hooks" in actor["capabilities"]
    assert "local_patch_check" in actor["capabilities"]
    assert roles["capabilities"]["locate_hooks"] == {"for": "actor", "kind": "tool"}
    assert roles["capabilities"]["local_patch_check"] == {"for": "actor", "kind": "tool"}

    assert expected_checker_caps.issubset(set(checker["capabilities"]))
    assert "verify" not in actor["capabilities"]
    assert "locate_hooks" not in checker["capabilities"]
    assert "local_patch_check" not in checker["capabilities"]

    method_text = (folder / "METHOD.md").read_text(encoding="utf-8")
    assert "locate_hooks" in method_text
    assert "local_patch_check" in method_text
    assert "source-only delivery" in method_text.lower() or "no factory docker image build" in method_text.lower()


def test_mimo_moe_specialist_loads_cleanly_with_actor_and_checker_roles():
    folder = CCS / "mimo_moe_specialist"
    parsed = cc_declaration.parse_declaration((folder / "cc.yaml").read_text(encoding="utf-8"))
    jsonschema.validate(parsed, CC_SCHEMA)
    assert load(folder / "cc.yaml")["id"] == "mimo.moe_specialist"
    actor = cc_roles.release_kit(parsed, folder, "actor")
    checker = cc_roles.release_kit(parsed, folder, "checker")
    assert set(actor["capabilities"]) == {"locate_moe_symbols", "local_patch_check"}
    assert set(checker["capabilities"]) == {"verify"}


def _capture_patch(repo: Path, diff_path: Path) -> None:
    _git(repo, "add", "-A")
    diff_path.write_bytes(subprocess.check_output(
        ["git", "-C", str(repo), "diff", "--cached", "--binary", "HEAD"],
    ))
    _git(repo, "restore", "--source=HEAD", "--staged", "--worktree", "--", ".")
    assert _git(repo, "status", "--porcelain") == ""


def _mimo_check(repo: Path, capability: str, diff_path: Path | None = None) -> tuple[dict, dict]:
    inputs = {"checkout": str(repo)}
    if diff_path is not None:
        inputs["diff_path"] = str(diff_path)
    reply = _run_cc_subprocess("mimo_moe_specialist", {"capability": capability, "inputs": inputs})
    assert reply["outcome"] == "ok", reply
    outputs = reply["outputs"]
    return outputs, {check["name"]: check for check in outputs["checks"]}


@pytest.mark.parametrize("rel", ["src/llama-graph.cpp", "src/llama-model.cpp"], ids=["modified", "added"])
@pytest.mark.parametrize("broken", [True, False], ids=["broken", "valid"])
def test_mimo_verify_reads_patched_blobs_from_clean_checkout(tmp_path, rel, broken):
    repo, _ = _make_mock_llama_repo(tmp_path)
    target = repo / rel
    preimage = target.read_bytes() if target.exists() else None
    target.write_text("void build_moe_ffn() {\n" + ("" if broken else "}\n"), encoding="utf-8")
    diff_path = tmp_path / "candidate.diff"
    _capture_patch(repo, diff_path)

    result, checks = _mimo_check(repo, "verify", diff_path)

    assert checks["git_apply_check"]["status"] == "pass"
    assert checks["mimo_allowed_paths"]["status"] == "pass"
    assert checks["mimo_symbol_target"]["status"] == "pass"
    assert result["done"] is not broken
    assert checks["syntax_check"]["status"] == ("fail" if broken else "pass")
    if broken:
        assert any(rel in error and "unclosed" in error for error in checks["syntax_check"]["detail"])
    assert (target.read_bytes() if target.exists() else None) == preimage
    assert _git(repo, "status", "--porcelain") == ""


def test_mimo_local_patch_check_reads_untracked_files(tmp_path):
    repo, _ = _make_mock_llama_repo(tmp_path)
    rel = "src/llama-model.cpp"
    (repo / rel).write_text("void build_moe_ffn() {\n", encoding="utf-8")
    index = (repo / ".git" / "index").read_bytes()

    result, checks = _mimo_check(repo, "local_patch_check")

    assert result["passed"] is False
    assert result["changed_files"] == [rel]
    assert checks["syntax_check"]["status"] == "fail"
    assert _git(repo, "status", "--porcelain") == f"?? {rel}"
    assert (repo / ".git" / "index").read_bytes() == index


@pytest.mark.parametrize("symbol_location", ["context", "deleted", "outside_hunk", "longer_identifier"])
def test_mimo_verify_requires_symbol_on_added_line(tmp_path, symbol_location):
    repo, _ = _make_mock_llama_repo(tmp_path)
    target = repo / "src/llama-graph.cpp"
    original = target.read_text(encoding="utf-8")
    diff_path = tmp_path / "candidate.diff"
    if symbol_location == "context":
        changed = original.replace("// Mock llama-graph.cpp", "// Edited graph")
    elif symbol_location == "deleted":
        changed = "void generic_graph() {}\n"
    elif symbol_location == "outside_hunk":
        target.write_text(original + "\n" * 10 + "// Tail\n", encoding="utf-8")
        _git(repo, "commit", "-qam", "add unrelated tail")
        changed = target.read_text(encoding="utf-8").replace("// Tail", "// Edited tail")
    else:
        changed = "void build_moe_ffn_unrelated() {}\n"
    target.write_text(changed, encoding="utf-8")
    _capture_patch(repo, diff_path)

    result, checks = _mimo_check(repo, "verify", diff_path)
    assert result["done"] is False
    assert checks["syntax_check"]["status"] == "pass"
    assert checks["mimo_allowed_paths"]["status"] == "pass"
    assert checks["mimo_symbol_target"]["status"] == "fail"


def test_mimo_verify_rejects_any_path_outside_declared_touches(tmp_path):
    repo, _ = _make_mock_llama_repo(tmp_path)
    allowed = "src/llama-graph.cpp"
    disallowed = "src/unapproved moe.cpp"
    for rel in (allowed, disallowed):
        (repo / rel).write_text("void build_moe_ffn() {}\n", encoding="utf-8")
    diff_path = tmp_path / "candidate.diff"
    _capture_patch(repo, diff_path)

    result, checks = _mimo_check(repo, "verify", diff_path)
    assert result["done"] is False
    assert checks["mimo_symbol_target"]["status"] == "pass"
    assert checks["mimo_allowed_paths"]["status"] == "fail"
    assert checks["mimo_allowed_paths"]["detail"] == [disallowed]


@pytest.mark.parametrize("oversized", ["blob", "patch"])
def test_mimo_verify_enforces_size_bounds(tmp_path, oversized):
    repo, _ = _make_mock_llama_repo(tmp_path)
    diff_path = tmp_path / "candidate.diff"
    if oversized == "blob":
        target = repo / "src/llama-graph.cpp"
        target.write_text("// " + "a" * (2 * 1024 * 1024) + "\n" * 5, encoding="utf-8")
        _git(repo, "commit", "-qam", "oversized source")
        with target.open("a", encoding="utf-8") as stream:
            stream.write("\n" * 5 + "void build_moe_ffn() {}\n")
        _capture_patch(repo, diff_path)
        assert diff_path.stat().st_size < 1024
        check_name = "file_bounds"
    else:
        diff_path.write_bytes(b" " * (2 * 1024 * 1024 + 1))
        check_name = "patch_size"

    result, checks = _mimo_check(repo, "verify", diff_path)
    assert result["done"] is False
    assert checks[check_name]["status"] == "fail"


@pytest.mark.parametrize("cc_name", [name for name, _, _ in UPGRADED_SPECIALISTS])
def test_upgraded_specialist_executes_from_sealed_bundle_without_external_imports(tmp_path, cc_name):
    repo, _ = _make_mock_llama_repo(tmp_path)
    host = Host(tmp_path / "ccstore", session_grants=[])
    release = host.seal(CCS / cc_name)
    _, bundle = host.release(release)
    manifest = json.loads((bundle.parent / "manifest.json").read_text(encoding="utf-8"))
    assert "cc_mimo_tools.py" in {row["path"] for row in manifest["files"]}
    assert (bundle / "cc_mimo_tools.py").read_bytes() == (CCS.parent / "cc_mimo_tools.py").read_bytes()

    result = _run_cc_subprocess(cc_name, {
        "capability": "locate_hooks",
        "inputs": {"checkout": str(repo), "patterns": ["build_moe_ffn"]},
    }, bundle=bundle)

    assert result["outcome"] == "ok", result
    assert result["outputs"]["files_hit"] == ["src/llama-graph.cpp"]


def test_weight_pack_compiler_and_engine_inspector_method_docs():
    wpc = (CCS / "weight_pack_compiler/METHOD.md").read_text(encoding="utf-8")
    assert "Lab Manager" in wpc
    assert "cached shards" in wpc.lower()

    ei = (CCS / "engine_inspector/METHOD.md").read_text(encoding="utf-8")
    assert "Lab Manager" in ei
    assert "cached" in ei.lower()


@pytest.mark.parametrize(("cc_name", "expected_file", "expected_symbol"), [
    ("expert_weight_cache", "src/llama-context.cpp", "sched_copy_experts"),
    ("quantized_matmul_kernel", "ggml/src/ggml-cuda/mmvq.cu", "ggml_cuda_op_mul_mat_vec_q"),
    ("prefix_state_cache", "tools/server/server-slot-sched.cpp", "server_prompt_cache"),
    ("checkpoint_reader", "src/llama-model-loader.cpp", "gguf_init_from_file"),
])
def test_representative_ccs_subprocess_locate_hooks_and_local_patch_check(
    tmp_path, cc_name, expected_file, expected_symbol
):
    repo, base_commit = _make_mock_llama_repo(tmp_path)

    # 1. locate_hooks finds exact file+line anchors for this specialist
    locate_resp = _run_cc_subprocess(cc_name, {
        "capability": "locate_hooks",
        "inputs": {"checkout": str(repo)},
    })
    assert locate_resp["outcome"] == "ok", locate_resp
    out = locate_resp["outputs"]
    assert out["pattern_count"] > 0
    assert expected_file in out["files_hit"]
    matching = [m for m in out["matches"] if m["file"] == expected_file and m["symbol"] == expected_symbol]
    assert matching, f"expected {expected_symbol} in {expected_file}, got {out['matches']}"
    assert isinstance(matching[0]["line"], int) and matching[0]["line"] >= 1
    assert expected_symbol in matching[0]["text"]

    # 2. Unchanged tree fails local_patch_check
    unchanged_resp = _run_cc_subprocess(cc_name, {
        "capability": "local_patch_check",
        "inputs": {"checkout": str(repo), "base_commit": base_commit},
    })
    assert unchanged_resp["outcome"] == "ok", unchanged_resp
    assert unchanged_resp["outputs"]["passed"] is False
    assert unchanged_resp["outputs"]["paths"] == []
    assert any("no changed" in issue.lower() for issue in unchanged_resp["outputs"]["issues"])

    # 3. Real clean edit passes local_patch_check (working tree)
    target = repo / expected_file
    original = target.read_text(encoding="utf-8")
    target.write_text(original + "\n// additive MiMo specialist hook\n", encoding="utf-8")
    clean_resp = _run_cc_subprocess(cc_name, {
        "capability": "local_patch_check",
        "inputs": {"checkout": str(repo)},
    })
    assert clean_resp["outcome"] == "ok", clean_resp
    clean_out = clean_resp["outputs"]
    assert clean_out["passed"] is True, clean_out
    assert clean_out["paths"] == [expected_file]
    assert clean_out["base_commit"] == base_commit
    assert clean_out["head"] == base_commit
    assert len(clean_out["head_tree"]) == 40
    assert len(clean_out["diff_sha256"]) == 64
    assert clean_out["issues"] == []

    # 4. Committed change ahead of base_commit also passes local_patch_check
    _git(repo, "add", expected_file)
    _git(repo, "commit", "-qm", "candidate change")
    new_head = _git(repo, "rev-parse", "HEAD")
    committed_resp = _run_cc_subprocess(cc_name, {
        "capability": "local_patch_check",
        "inputs": {"checkout": str(repo), "base_commit": base_commit},
    })
    assert committed_resp["outcome"] == "ok"
    assert committed_resp["outputs"]["passed"] is True
    assert committed_resp["outputs"]["head"] == new_head
    assert committed_resp["outputs"]["base_commit"] == base_commit
    assert committed_resp["outputs"]["paths"] == [expected_file]

    # 5. Merge conflict markers are caught immediately
    target.write_text(
        original + "\n<<<<<<< HEAD\nint a = 1;\n=======\nint a = 2;\n>>>>>>> branch\n",
        encoding="utf-8",
    )
    conflict_resp = _run_cc_subprocess(cc_name, {
        "capability": "local_patch_check",
        "inputs": {"checkout": str(repo), "base_commit": base_commit},
    })
    assert conflict_resp["outcome"] == "ok"
    assert conflict_resp["outputs"]["passed"] is False
    assert any("conflict" in issue.lower() for issue in conflict_resp["outputs"]["issues"])


def test_local_patch_digest_matches_candidate_with_untracked_source(tmp_path):
    from hashlib import sha256

    from jiuwenswarm.factory.node_check import working_diff

    repo, base = _make_mock_llama_repo(tmp_path)
    index = repo / ".git" / "index"
    before_index = index.read_bytes()
    tracked = repo / "src/llama-context.cpp"
    tracked.write_text(tracked.read_text() + "\nint changed = 1;\n")
    (repo / "src/new.cpp").write_text("int added = 1;\n")
    objects = {path for path in (repo / ".git/objects").rglob("*") if path.is_file()}

    receipt = cc_mimo_tools.local_patch_check(repo, base_commit=base)

    assert receipt["passed"]
    assert receipt["paths"] == ["src/llama-context.cpp", "src/new.cpp"]
    assert index.read_bytes() == before_index
    assert {path for path in (repo / ".git/objects").rglob("*") if path.is_file()} == objects
    assert receipt["diff_sha256"] == sha256(working_diff(repo, base=base)).hexdigest()


def test_cc_mimo_tools_edge_cases_and_gguf_layout(tmp_path):
    repo, base_commit = _make_mock_llama_repo(tmp_path)

    # Python syntax error is caught by local_patch_check
    bad_py = repo / "helper_broken.py"
    bad_py.write_text("def broken(:\n    pass\n", encoding="utf-8")
    res = cc_mimo_tools.local_patch_check(repo, base_commit=base_commit)
    assert res["passed"] is False
    assert any("syntax error" in issue.lower() for issue in res["issues"])
    bad_py.unlink()

    # Unbalanced C++ braces emit a warning
    cpp = repo / "src/llama-context.cpp"
    cpp.write_text(cpp.read_text(encoding="utf-8") + "\nvoid unclosed() {\n", encoding="utf-8")
    res_warn = cc_mimo_tools.local_patch_check(repo)
    assert res_warn["passed"] is True
    assert any("unbalanced braces" in w.lower() for w in res_warn["warnings"])

    # inspect_gguf_layout on synthetic .gguf shard directory
    pack_dir = tmp_path / "gguf-pack"
    pack_dir.mkdir()
    _write_minimal_gguf(pack_dir / "model-00001-of-00002.gguf", [
        ("blk.0.ffn_gate_exps.weight", 10),  # Q2_K
        ("blk.0.attn_q.weight", 30),         # BF16
    ])
    _write_minimal_gguf(pack_dir / "model-00002-of-00002.gguf", [
        ("blk.1.ffn_up_exps.weight", 10),    # Q2_K
        ("blk.1.ffn_down_exps.scale", 0),    # F32
    ])
    layout = cc_mimo_tools.inspect_gguf_layout(pack_dir)
    assert layout["source_kind"] == "directory"
    assert layout["shard_count"] == 2
    assert layout["total_bytes"] > 0
    assert layout["tensor_count"] == 4
    assert layout["precision_groups"] == {"Q2_K": 2, "BF16": 1, "F32": 1}

    # inspect_gguf_layout on manifest JSON without touching/re-hashing shards
    manifest = tmp_path / "pack-manifest.json"
    manifest.write_text(json.dumps({
        "files": [
            {"name": "model-00001-of-00002.gguf", "bytes": 1000, "sha256": "a" * 64},
            {"name": "model-00002-of-00002.gguf", "bytes": 2000, "sha256": "b" * 64},
        ],
        "role_census": {
            "routed_experts": {"types": {"Q2_K": 180}},
            "attention": {"types": {"BF16": 240}},
        },
    }), encoding="utf-8")
    mlayout = cc_mimo_tools.inspect_gguf_layout(manifest)
    assert mlayout["source_kind"] == "manifest"
    assert mlayout["shard_count"] == 2
    assert mlayout["total_bytes"] == 3000
    assert mlayout["tensor_count"] == 420
    assert mlayout["precision_groups"] == {"routed_experts:Q2_K": 180, "attention:BF16": 240}

    # dispatch_actor_tool returns None for verify so CC checker paths fall through cleanly
    assert cc_mimo_tools.dispatch_actor_tool("verify", {"checkout": str(repo)}, domain_patterns=("x",)) is None

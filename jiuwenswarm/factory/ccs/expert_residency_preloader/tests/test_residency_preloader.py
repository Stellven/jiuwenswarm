"""Self-contained capsule unit tests for ``engine.build_expert_residency_preloader``."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

BUNDLE = Path(__file__).resolve().parents[1]
if str(BUNDLE) not in sys.path:
    sys.path.insert(0, str(BUNDLE))

from helpers.verify_gate import check_ranking_and_arbitration_hooks  # noqa: E402
from helpers.verify_ranking import validate_and_plan_ranking  # noqa: E402
import run as preloader_run  # noqa: E402


def _init_fake_llama_checkout(root: Path) -> Path:
    checkout = root / "llama.cpp"
    (checkout / "src").mkdir(parents=True)
    (checkout / "include").mkdir()
    (checkout / "include" / "llama.h").write_text("struct llama_context;\n", encoding="utf-8")
    (checkout / "src" / "CMakeLists.txt").write_text("add_library(llama src/llama-context.cpp)\n", encoding="utf-8")
    (checkout / "src" / "llama-context.cpp").write_text("int llama_init() { return 0; }\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=checkout, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=checkout, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=checkout, check=True)
    subprocess.run(["git", "add", "."], cwd=checkout, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "stock"], cwd=checkout, check=True)
    return checkout


VALID_PRELOAD_HEADER = """\
#pragma once
#include <cstddef>
#include <cstdint>

struct llama_expert_preload_stats {
    size_t seeded = 0;
    size_t retained = 0;
    size_t warming_headroom_slots = 0;
    size_t evictions_deferred = 0;
};

bool llama_expert_preload_enabled();
size_t llama_expert_preload_budget(size_t cache_slots, double max_share);
"""

VALID_PRELOAD_CPP = """\
#include "llama-expert-preload.h"
#include <algorithm>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstring>

bool llama_expert_preload_enabled() {
    static const int gate = []() {
        const char * raw = std::getenv("LLAMA_EXPERT_PRELOAD");
        return (raw != nullptr && std::strcmp(raw, "1") == 0) ? 1 : 0;
    }();
    return gate != 0;
}

size_t llama_expert_preload_budget(size_t cache_slots, double max_share) {
    if (!llama_expert_preload_enabled() || cache_slots <= 1) {
        return 0;
    }
    const double share_cap = std::min(0.80, std::max(0.05, max_share));
    const size_t preload_slots = static_cast<size_t>(std::floor(static_cast<double>(cache_slots) * share_cap));
    return std::min(preload_slots, cache_slots - 1);
}

bool llama_expert_preload_seed_entry(
    int32_t layer, int32_t n_layer, int32_t expert_id, int32_t n_expert, int32_t lease_count
) {
    if (!llama_expert_preload_enabled()) {
        return false;
    }
    const char * ranking_path = std::getenv("LLAMA_EXPERT_PRELOAD_RANKING");
    if (ranking_path == nullptr || ranking_path[0] == '\\0') {
        std::fprintf(stderr, "expert_residency_preloader: inactive (missing_ranking)\\n");
        return false;
    }
    if (layer < 0 || layer >= n_layer || expert_id < 0 || expert_id >= n_expert) {
        std::fprintf(stderr, "expert_residency_preloader: inactive (out_of_bounds_ranking)\\n");
        return false;
    }
    if (lease_count > 0) {
        return false; // never overwrite an active computation lease
    }
    std::fprintf(stderr, "expert_residency_preloader: active seeded=1 bytes=4096 share_cap=0.50\\n");
    std::fprintf(stderr, "expert_residency_preloader: stats seeded=1 retained=1 warming_headroom_slots=1\\n");
    return true;
}
"""


def test_verify_accepts_compliant_preloader_diff_and_ranking(tmp_path: Path):
    checkout = _init_fake_llama_checkout(tmp_path)
    (checkout / "src" / "llama-expert-preload.h").write_text(VALID_PRELOAD_HEADER, encoding="utf-8")
    (checkout / "src" / "llama-expert-preload.cpp").write_text(VALID_PRELOAD_CPP, encoding="utf-8")

    ranking_file = tmp_path / "n_ranking.json"
    ranking_file.write_text(
        json.dumps({
            "schema": "muse.expert-ranking/1",
            "layers": 62,
            "experts_per_layer": 256,
            "entries": [
                {"layer": 0, "expert_id": 7, "frequency": 0.085},
                {"layer": 1, "expert_id": 19, "frequency": 0.062},
                {"layer": 2, "expert_id": 3, "frequency": 0.051},
            ],
        }),
        encoding="utf-8",
    )

    out = preloader_run.verify({
        "checkout": str(checkout),
        "ranking_path": str(ranking_file),
    })
    assert out["done"] is True, out
    by_name = {c["name"]: c["status"] for c in out["checks"]}
    assert by_name["patch_scope"] == "pass"
    assert by_name["env_gate_default_off"] == "pass"
    assert by_name["activation_markers"] == "pass"
    assert by_name["n_ranking_validation"] == "pass"
    assert by_name["slot_arbitration_and_lease_guard"] == "pass"
    assert by_name["ranking_fixture"] == "pass"


def test_verify_rejects_forbidden_path_and_missing_default_off_gate(tmp_path: Path):
    checkout = _init_fake_llama_checkout(tmp_path)
    (checkout / "src" / "llama-sampling.cpp").write_text("// forbidden touch\n", encoding="utf-8")
    bad_scope = preloader_run.verify({"checkout": str(checkout)})
    assert bad_scope["done"] is False
    assert any(c["name"] == "patch_scope" and c["status"] == "fail" for c in bad_scope["checks"])

    (checkout / "src" / "llama-sampling.cpp").unlink()
    (checkout / "src" / "llama-expert-preload.cpp").write_text(
        'int preload_always_on() { return 1; }\n',
        encoding="utf-8",
    )
    bad_gate = preloader_run.verify({"checkout": str(checkout)})
    assert bad_gate["done"] is False
    failed = {c["name"] for c in bad_gate["checks"] if c["status"] == "fail"}
    assert {"env_gate_default_off", "activation_markers", "n_ranking_validation", "slot_arbitration_and_lease_guard"} <= failed


def test_check_ranking_computes_preload_and_warming_headroom():
    res = validate_and_plan_ranking(
        {
            "layers": 62,
            "experts_per_layer": 256,
            "entries": [
                {"layer": 0, "expert_id": i, "frequency": 1.0 / (i + 1)}
                for i in range(20)
            ],
        },
        layers=62,
        experts_per_layer=256,
        cache_slots=16,
        max_preload_share=0.50,
    )
    assert res["done"] is True
    assert res["plan"]["preload_slot_budget"] == 8
    assert res["plan"]["seeded_count"] == 8
    assert res["plan"]["warming_headroom_slots"] == 8
    assert [e["expert_id"] for e in res["plan"]["seeded_experts"]] == list(range(8))

    # Reject out-of-range expert_id and excessive max_preload_share that starves warming
    bad_exp = validate_and_plan_ranking(
        {"layers": 62, "experts_per_layer": 256, "entries": [{"layer": 0, "expert_id": 999, "frequency": 0.5}]},
    )
    assert bad_exp["done"] is False
    bad_share = validate_and_plan_ranking(
        {"layers": 62, "experts_per_layer": 256, "entries": [{"layer": 0, "expert_id": 0, "frequency": 0.5}]},
        max_preload_share=0.95,
    )
    assert bad_share["done"] is False


def test_verify_checks_cpp_that_includes_its_own_preloader_header(tmp_path: Path):
    checkout = _init_fake_llama_checkout(tmp_path)
    (checkout / "src" / "llama-expert-preload.h").write_text(VALID_PRELOAD_HEADER, encoding="utf-8")
    (checkout / "src" / "llama-expert-preload.cpp").write_text(
        VALID_PRELOAD_CPP + "\nint invalid_syntax( {\n",
        encoding="utf-8",
    )

    out = preloader_run.verify({"checkout": str(checkout)})
    syntax = next(check for check in out["checks"] if check["name"] == "new_files_syntax")
    if syntax["status"] == "skipped" and syntax["detail"].startswith("No host C++ compiler"):
        import pytest

        pytest.skip(syntax["detail"])
    assert out["done"] is False
    assert (syntax["status"], syntax["stage"]) == ("fail", "compile")


def test_verify_compiles_candidate_with_unchanged_checkout_header(tmp_path: Path):
    checkout = _init_fake_llama_checkout(tmp_path)
    (checkout / "src" / "llama-expert-preload.h").write_text(
        VALID_PRELOAD_HEADER + '\n#include "llama.h"\nvoid seed(llama_context * ctx);\n',
        encoding="utf-8",
    )
    (checkout / "src" / "llama-expert-preload.cpp").write_text(VALID_PRELOAD_CPP, encoding="utf-8")

    out = preloader_run.verify({"checkout": str(checkout)})
    syntax = next(check for check in out["checks"] if check["name"] == "new_files_syntax")
    if syntax["status"] == "skipped" and syntax["detail"].startswith("No host C++ compiler"):
        import pytest

        pytest.skip(syntax["detail"])
    assert (syntax["status"], syntax["stage"]) == ("pass", "compile")


def test_slot_check_recognizes_upload_only_with_both_fences():
    startup = """
        const auto preload_share = 0.5;
        ggml_backend_synchronize(backend);
        ggml_backend_tensor_set_async(backend, bank, data, offset, size);
    """
    _, unfenced = check_ranking_and_arbitration_hooks(startup)
    _, fenced = check_ranking_and_arbitration_hooks(startup + "ggml_backend_synchronize(backend);")
    assert unfenced[0] == "fail"
    assert fenced[0] == "pass"

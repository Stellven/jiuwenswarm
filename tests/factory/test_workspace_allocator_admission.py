"""The reference search must remain exhaustive and rounded logs must fail closed."""
import importlib.util
from pathlib import Path
import subprocess

import pytest


CC = Path(__file__).resolve().parents[2] / "jiuwenswarm/factory/ccs/workspace_allocator"


def test_late_fit_and_failed_measurement(tmp_path):
    source = tmp_path / "search.cpp"
    source.write_text(f'#include "{CC / "samples/ubatch_search.cpp"}"\n' + """
int main() {
    auto demand = [](unsigned u) { return std::size_t(u); };
    if (admit_ubatch(2520, 2520, 280, demand) != 280) return 1;
    auto failed = [](unsigned) -> std::optional<std::size_t> { return {}; };
    try { admit_ubatch(2520, 2520, 280, failed); }
    catch (const std::runtime_error &) { return 0; }
    return 2;
}
""")
    exe = tmp_path / "search"
    subprocess.run(["g++", "-std=c++17", str(source), "-o", str(exe)], check=True)
    subprocess.run([str(exe)], check=True)


def test_rounded_or_missing_reservations_cannot_prove_an_exact_grant():
    spec = importlib.util.spec_from_file_location("workspace_budget", CC / "helpers/workspace_budget.py")
    budget = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(budget)
    log = "sched_reserve: CPU compute buffer size = 1.00 MiB\n"
    with pytest.raises(ValueError, match="exact scheduler bytes"):
        budget.check_budget(budget.parse_compute_buffers(log), 1 << 20)
    with pytest.raises(ValueError, match="no stock compute"):
        budget.check_budget({}, 0)
    with pytest.raises(ValueError, match="isolate one reservation"):
        budget.parse_compute_buffers(log * 2)


def test_actual_candidate_finds_ninth_or_later_divisor(tmp_path):
    from tests.factory.test_sequence_kv_cache_viability import EVIDENCE, clone_stock

    checkout = tmp_path / "source"
    clone_stock(checkout)
    main = tmp_path / "late.cpp"
    main.write_text("""
#include "llama-workspace-ledger.h"
#include "llama-impl.h"
#include <cstdio>
void llama_log_internal(ggml_log_level, const char *, ...) {}
int main() {
    llama_workspace_ledger ledger;
    ledger.budget = 280;
    std::printf("%u", ledger.admit(2520, 2520, [](uint32_t u) { return u; }));
}
""")
    exe = tmp_path / "late"
    for patch, expected in [(EVIDENCE / "impl/workspace_allocator/change.diff", "0"),
                            (CC / "tests/fixtures/viability-repair.diff", "280")]:
        subprocess.run(["git", "apply", str(patch)], cwd=checkout, check=True)
        subprocess.run(["g++", "-std=c++17", "-I", "src", "-I", "ggml/include", str(main),
                        "src/llama-workspace-ledger.cpp", "-o", str(exe)], cwd=checkout, check=True)
        assert subprocess.check_output([str(exe)], text=True) == expected


def test_conditional_measurement_still_needs_its_result_checked(tmp_path):
    from tests.factory.test_sequence_kv_cache_viability import EVIDENCE, clone_stock, verify

    checkout = tmp_path / "source"
    clone_stock(checkout)
    for patch in (EVIDENCE / "impl/workspace_allocator/change.diff", CC / "tests/fixtures/viability-repair.diff"):
        subprocess.run(["git", "apply", str(patch)], cwd=checkout, check=True)
    unit = checkout / "src/llama-context.cpp"
    good = unit.read_text()
    call = "graph_reserve(n_seqs, n_seqs, n_seqs, mctx.get(), true, tg_sizes.data())"
    bad = good.replace(f"if (!{call})", f"if (enabled) {call};\n                    if (!enabled)")
    assert bad != good
    for code, expected in [(bad, "fail"), (good, "pass")]:
        unit.write_text(code)
        rows = {r["name"]: r for r in verify(CC, checkout)["checks"]}
        assert rows["measure_result"]["status"] == expected

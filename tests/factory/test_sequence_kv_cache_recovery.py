"""Exercise the pinned candidate's constructor hooks with a failing memory factory, without a model."""
import subprocess

from tests.factory.test_sequence_kv_cache_viability import CCS, EVIDENCE, clone_stock, verify


def creation_hooks(source):
    # The stock constructor normalizes the request, logs it, and later builds params_mem.
    # Keep the candidate statements in those two gaps verbatim, including its stock create.
    before_log = source.split('LLAMA_LOG_INFO("%s: n_seq_max ', 1)[0]
    after_normalization = before_log.split('LLAMA_LOG_WARN("%s: n_ctx is not divisible', 1)[1]
    setup = after_normalization.split("\n    }\n", 1)[1]
    memory_block = source.split("llama_memory_params params_mem = {", 1)[1]
    create = memory_block.split("};", 1)[1].split("\n    }\n", 1)[0]
    return setup + create


HARNESS = r"""
#include <cstdint>
#include <cstdio>
#include <memory>
#include <stdexcept>
#define LLAMA_LOG_INFO(...) std::fprintf(stderr, __VA_ARGS__)
void llama_kv_admission_enabled(bool *present) { *present = true; }
struct config { uint32_t n_ctx = 1024, n_ctx_seq = 512, n_seq_max = 2; bool kv_unified = true; };
struct cache {};
struct model_fixture {
    unsigned fail_on, calls = 0;
    bool throw_failure;
    cache *create_memory(int, config &) {
        if (++calls == fail_on) {
            if (throw_failure) throw std::bad_alloc();
            return nullptr;
        }
        return new cache;
    }
};
struct llama_kv_ledger {
    uint32_t requested = 1024, budget = 1;
    const char *reason = "";
    bool active = true;
    llama_kv_ledger(model_fixture &, int, config &cp) { resize(cp, 512); }
    void resize(config &cp, uint32_t cells) { cp.n_ctx = cells; cp.n_ctx_seq = cells / 2; }
    static size_t allocated(cache *mem) { return mem ? 2 : 0; }
    void finish(cache *, config &) {}
};
int run(unsigned fail_on, bool throw_failure) {
    struct { bool vocab_only = false; } hparams;
    config cparams;
    model_fixture model{fail_on, 0, throw_failure};
    int params = 0, params_mem = 0;
    std::unique_ptr<cache> memory;
    std::unique_ptr<llama_kv_ledger> kv_ledger;
    // CANDIDATE
    return memory && cparams.n_ctx == 1024 && cparams.n_ctx_seq == 512 && model.calls == fail_on + 1 ? 0 : 2;
}
int main(int argc, char **argv) {
    if (argc != 3) return 3;
    try { return run(argv[1][0] - '0', argv[2][0] == '1'); }
    catch (const std::bad_alloc &) { return 1; }
}
"""


def test_first_and_second_create_restore_both_stock_dimensions(tmp_path):
    checkout = tmp_path / "source"
    clone_stock(checkout)
    capsule = CCS / "sequence_kv_cache"
    main = tmp_path / "constructor.cpp"
    binary = tmp_path / "constructor"
    for repaired, patch in [(False, EVIDENCE / "impl/sequence_kv_cache/change.diff"),
                            (True, capsule / "tests/fixtures/viability-repair.diff")]:
        subprocess.run(["git", "apply", str(patch)], cwd=checkout, check=True)
        hooks = creation_hooks((checkout / "src/llama-context.cpp").read_text())
        main.write_text(HARNESS.replace("// CANDIDATE", hooks))
        subprocess.run(["g++", "-std=c++17", str(main), "-o", str(binary)], check=True)
        for fail_on in (1, 2):
            for throwing in (0, 1):
                trial = subprocess.run([str(binary), str(fail_on), str(throwing)], capture_output=True)
                expected = 0 if repaired else (1 if throwing else 2)
                assert trial.returncode == expected, trial.stderr


def test_separate_compute_charge_survives_renamed_budget_formula(tmp_path):
    checkout = tmp_path / "source"
    clone_stock(checkout)
    unit = checkout / "src/llama-kv-ledger.cpp"
    for charge, expected in [("headroom", "fail"), ("headroom + future_compute", "pass")]:
        unit.write_text(f"""
#include <cstddef>
static size_t kv_grant(size_t available, size_t headroom, size_t future_compute) {{
    size_t holdback = {charge};
    return available > holdback ? available - holdback : 0;
}}
""")
        rows = {r["name"]: r for r in verify(CCS / "sequence_kv_cache", checkout)["checks"]}
        assert rows["compute_reservation"]["status"] == expected
        assert rows["new_files_syntax"]["status"] == "pass"


def test_estimate_accounts_for_fixed_rotation_and_stream_padding(tmp_path):
    source = tmp_path / "estimate.cpp"
    source.write_text(f'#include "{CCS / "sequence_kv_cache/samples/kv_estimate.cpp"}"\n' + """
int main() {
    // Three independent streams, 4 bytes per cell, and a measured fixed rotation buffer.
    if (admit_n_ctx(1536, 4, 512, 6656, 3, 256) != 1536) return 1;
    if (admit_n_ctx(1536, 4, 512, 6655, 3, 256) != 768) return 2;
    return admit_n_ctx(1536, 4, 512, 512, 3, 256) != 0;
}
""")
    exe = tmp_path / "estimate"
    subprocess.run(["g++", "-std=c++17", str(source), "-o", str(exe)], check=True)
    subprocess.run([str(exe)], check=True)

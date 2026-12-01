"""The extra verified target token and per-mode ceilings change real choices."""
import os
from pathlib import Path
import runpy
import subprocess


CC = Path(__file__).resolve().parents[2] / "jiuwenswarm/factory/ccs/speculative_decoder"


def test_bonus_token_and_replay_bypass(tmp_path):
    controller = runpy.run_path(str(CC / "helpers/depth_controller.py"))["DepthController"]()
    assert controller.expected(1) == 1 + controller.acceptance
    source = tmp_path / "request.cpp"
    source.write_text(f'#include "{CC / "samples/apply_depth.cpp"}"\n' + """
int calls;
int controller_depth(int) { ++calls; return 7; }
int main() {
    draft_request req;
    build_draft_request(req, 0, 8, 3, false);
    if (calls || req.n_max != 8) return 1;
    build_draft_request(req, 0, 1, 8, true);
    if (calls || req.n_max != 1) return 2;
    build_draft_request(req, 0, 8, 3, true);
    return calls != 1 || req.n_max != 3;
}
""")
    exe = tmp_path / "request"
    subprocess.run(["g++", "-std=c++17", str(source), "-o", str(exe)], check=True)
    subprocess.run([str(exe)], env={**os.environ, "LLAMA_SPEC_DEPTH_CONTROL": "1"}, check=True)


def test_candidate_controller_recovers_from_real_vector_allocation_failure(tmp_path):
    from tests.factory.test_sequence_kv_cache_viability import EVIDENCE, clone_stock

    # Compile the real controller unit. Substitute only its server logging dependency.
    checkout = tmp_path / "source"
    clone_stock(checkout)
    server = checkout / "tools/server"
    (tmp_path / "log.h").write_text('#include <cstdio>\n#define LOG_INF(...) std::fprintf(stderr, __VA_ARGS__)\n'
                                    '#define LOG_DBG(...) std::fprintf(stderr, __VA_ARGS__)\n')
    main = tmp_path / "oom.cpp"
    main.write_text("""
#include "server-spec-depth.h"
#include <cstdlib>
#include <new>
static bool inject;
void *operator new(std::size_t size) {
    if (inject) { inject = false; throw std::bad_alloc(); }
    if (auto *p = std::malloc(size)) return p;
    throw std::bad_alloc();
}
int main(int argc, char **) {
    if (argc > 1) {
        server_spec_depth_configure(8, 1, nullptr);
        (void) server_spec_depth_limit(0, 7);
    }
    inject = true;
    try { server_spec_depth_configure(8, 4, nullptr); }
    catch (const std::bad_alloc &) { return 10; }
    server_spec_depth_reset(2);
    return server_spec_depth_limit(2, 7) == 7 ? 0 : 11;
}
""")
    exe = tmp_path / "oom"
    for patch, expected in [(EVIDENCE / "impl/speculative_decoder/change.diff", 10),
                            (CC / "tests/fixtures/viability-repair.diff", 0)]:
        subprocess.run(["git", "apply", str(patch)], cwd=checkout, check=True)
        subprocess.run(["g++", "-std=c++17", "-I", str(server), "-I", str(tmp_path),
                        str(main), str(server / "server-spec-depth.cpp"), "-o", str(exe)], check=True)
        for flags in ([], ["reload"]):
            out = subprocess.run([str(exe), *flags], capture_output=True, text=True,
                                 env={**os.environ, "LLAMA_SPEC_DEPTH_CONTROL": "1"})
            assert out.returncode == expected, out.stderr
            if expected == 0:
                assert "bad_alloc" in out.stderr


def test_shutdown_summary_moved_to_request_timing(tmp_path):
    from tests.factory.test_sequence_kv_cache_viability import EVIDENCE, clone_stock, verify

    checkout = tmp_path / "source"
    clone_stock(checkout)
    subprocess.run(["git", "apply", str(EVIDENCE / "impl/speculative_decoder/change.diff")], cwd=checkout, check=True)
    path = checkout / "tools/server/server-context.cpp"
    teardown = path.read_text()
    request = teardown.replace("            server_spec_depth_report();", "")
    request = request.replace("void print_timings() const {", "void print_timings() const {\n        server_spec_depth_report();")
    for source, expected in [(request, "fail"), (teardown, "pass")]:
        path.write_text(source)
        rows = {r["name"]: r for r in verify(CC, checkout)["checks"]}
        assert rows["stats_lifetime"]["status"] == expected
        if expected == "fail":
            assert "tools/server/server-context.cpp:" in rows["stats_lifetime"]["detail"]

"""engine.build_expert_fill: static rules, verify (static stages) and the run parsers on fixtures.

Standard library + pytest (+ git for the checkout cases). The full build-and-run case runs only on a host with
EXPERT_FILL_TREE (a llama.cpp checkout at 9048bad8) and EXPERT_FILL_TINY_DIR (holding tiny-q2exps.gguf), and
optionally EXPERT_FILL_STOCK_BIN (stock llama-simple and llama-perplexity of the same commit).
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

HERE = Path(__file__).resolve().parent
CAPSULE = HERE.parent
FIXTURES = HERE / "fixtures"
STOCK = FIXTURES / "stock"
sys.path.insert(0, str(CAPSULE / "helpers"))
import fill_rules  # noqa: E402
import fill_runs  # noqa: E402
import patchlib  # noqa: E402

FAULTS = {"gate-default-on.diff": {"gate_default_off"}, "fill-after-matmul.diff": {"fill_before_matmul"},
          "fill-writes-tensor.diff": {"no_tensor_writes"}, "touches-ggml-cpu.diff": {"allowed_paths", "protected_paths"},
          "cache-behaviour-change.diff": {"moe_cache_read_only"}, "no-cached-skip.diff": {"skip_cached_knob"},
          "no-budget-knob.diff": {"budget_knob"}}
STATIC = "native CC execution"


def call(env=None, **inputs):
    proc = subprocess.run([sys.executable, str(CAPSULE / "run.py")], capture_output=True, text=True, env=env,
                          input=json.dumps({"capability": "verify", "inputs": inputs}))
    assert proc.returncode == 0, proc.stderr
    response = json.loads(proc.stdout)
    assert response["outcome"] == "ok", response
    for c in response["outputs"]["checks"]:
        assert set(c) - {"missing_tool"} == {"name", "status", "stage", "detail"}
        assert c["stage"] in {"fixture", "native CC execution", "compile", "runtime acceptance"}
    return response["outputs"]


def failed(out):
    return {c["name"] for c in out["checks"] if c["status"] == "fail"}


def static(diff_text, **policy):
    files = patchlib.parse_patch(diff_text)
    patchlib.post_images(files, lambda p: (STOCK / p).read_text(encoding="utf-8") if (STOCK / p).is_file() else None)
    return fill_rules.fill_checks(files, **policy)


def statuses(checks):
    return {c["name"]: c["status"] for c in checks}


def good_diff():
    return (FIXTURES / "good.diff").read_text(encoding="utf-8")


# ---- static rules from the diff text alone ---------------------------------------------------------------
def test_good_diff_passes_every_rule_cleanly():
    checks = static(good_diff())
    assert all(c["status"] == "pass" for c in checks), checks
    assert {"moe_cache_read_only", "skip_cached_knob", "budget_knob", "stats_counters"} <= set(statuses(checks))


def test_good_diff_touches_the_moe_cache_only_additively():
    files = patchlib.parse_patch(good_diff())
    cache = [fp for fp in files if (fp["new"] or fp["old"]) in fill_rules.MOE_CACHE]
    assert len(cache) == 2 and not fill_rules.cache_query_problems(files)
    assert all(tag != "-" for fp in cache for h in fp["hunks"] for tag, _ in h["lines"])


@pytest.mark.parametrize("diff,expected", sorted(FAULTS.items()))
def test_each_planted_fault_fails_exactly_its_rule(diff, expected):
    checks = static((FIXTURES / diff).read_text(encoding="utf-8"))
    bad = {c["name"] for c in checks if c["status"] == "fail"}
    assert bad == expected, (diff, bad)
    assert not [c for c in checks if c["status"] == "inconclusive"], checks


@pytest.mark.parametrize("code,state", [
    ('enabled = env_long("LLAMA_EXPERT_FILL", 0, 0, 1) == 1;', "off"),
    ('enabled = env_flag("LLAMA_EXPERT_FILL", true);', "on"),
    ('const char * e = getenv("LLAMA_EXPERT_FILL"); bool on = e && atoi(e) == 1;', "off"),
    ('const char * e = std::getenv("LLAMA_EXPERT_FILL"); bool on = !e || atoi(e) != 0;', "on"),
    ('const char * e = getenv("LLAMA_EXPERT_FILL"); bool on = e == nullptr || strcmp(e, "0");', "on"),
    ('bool on = getenv("LLAMA_EXPERT_FILL") && strcmp(getenv("LLAMA_EXPERT_FILL"), "1") == 0;', "off"),
    ('bool on = read_gate();', None),
])
def test_gate_default_forms(code, state):
    assert fill_rules.gate_default(code)[0] == state


def test_default_on_requires_explicit_opt_out_and_retains_fill_order():
    legacy = 'c.enabled       = env_long("LLAMA_EXPERT_FILL", 0, 0, 1) == 1;'
    gate = ('const char * value = std::getenv("LLAMA_EXPERT_FILL");\n'
            '+        const bool enabled = value == nullptr || std::strcmp(value, "0") != 0;')
    # Keep the hunk length fixed by replacing one otherwise empty added line.
    diff = good_diff().replace('+\n+    static llama_expert_fill_config from_env()',
                               '+    static llama_expert_fill_config from_env()').replace(legacy, gate)
    enabled = statuses(static(diff, activation_policy="default_on"))
    assert all(status == "pass" for status in enabled.values())
    assert statuses(static(diff))["gate_default_off"] == "fail"
    assert statuses(static(diff.replace('value, "0"', 'value, "1"'),
                           activation_policy="default_on"))["gate_default_on"] == "fail"
    assert statuses(static(diff.replace('"ffn_moe_topk-"', '"ffn_moe_up-"'),
                           activation_policy="default_on"))["fill_before_matmul"] == "fail"


def moe_cache_patch(added, removed=()):
    """One hunk of src/llama-moe-cache.cpp: the stock get_experts of the impl struct, then `removed` lines taken
    out and `added` lines put in after it."""
    anchor = ["    ggml_tensor * get_experts(const ggml_tensor * w) const {",
              "        const auto it = bindings.find(w);",
              "        return it != bindings.end() ? it->second.cached : nullptr;",
              "    }"]
    body = [" " + ln for ln in anchor] + ["-" + ln for ln in removed] + ["+" + ln for ln in added]
    return ("diff --git a/src/llama-moe-cache.cpp b/src/llama-moe-cache.cpp\n--- a/src/llama-moe-cache.cpp\n"
            f"+++ b/src/llama-moe-cache.cpp\n@@ -727,{len(anchor) + len(removed)} +727,{len(anchor) + len(added)} @@\n"
            + "\n".join(body) + "\n")


@pytest.mark.parametrize("added,ok", [
    (["    bool is_cached(int32_t il, int32_t e) const {",
      "        const int32_t * slots = groups[layers[il].ig].lru.slot_map[il];",
      "        return slots != nullptr && slots[e] < groups[layers[il].ig].n_slots;", "    }"], True),
    (["", "    // a comment only"], True),
    (["    bool is_cached(int32_t il, int32_t e) {", "        return false;", "    }"], False),  # not const
    (["    int32_t queries = 0;"], False),  # a new data member
    (["    bool is_cached(int32_t il, int32_t e) const {", "        auto & g = groups[layers[il].ig];",
      "        const_cast<moe_cache_lru &>(g.lru).use(il, g.lru.make_key(il, e));", "        return true;", "    }"],
     False),  # touches the LRU
    (["    bool is_cached(int32_t il, int32_t e) const {",
      "        int32_t * slots = groups[layers[il].ig].lru.slot_map[il];", "        slots[e] = 0;",
      "        return true;", "    }"], False),  # a store through the slot map pointer
    (["    bool is_cached(int32_t il, int32_t e) const {", "        ((int32_t *) layers[il].cpu_map->data)[e]++;",
      "        return true;", "    }"], False),
    (["        stats_small.hits++;"], False),  # a statement, not a function
])
def test_moe_cache_rule_allows_only_const_queries(added, ok):
    problems = fill_rules.cache_query_problems(patchlib.parse_patch(moe_cache_patch(added)))
    assert (not problems) == ok, problems


def test_moe_cache_rule_rejects_a_changed_line():
    patch = moe_cache_patch(["        return nullptr;"],
                            removed=["        return it != bindings.end() ? it->second.cached : nullptr;"])
    assert any("changes existing lines" in p for p in fill_rules.cache_query_problems(patchlib.parse_patch(patch)))


def test_knob_without_a_recognized_query_is_inconclusive():
    odd = good_diff().replace("cache->is_cached(il, id)", "probe_gpu(cache, il, id)")
    assert statuses(static(odd))["skip_cached_knob"] == "inconclusive"


def test_stats_line_must_name_every_counter():
    assert statuses(static(good_diff().replace("budget_skipped_bytes=%llu", "skipped=%llu")))["stats_counters"] == "fail"


def test_unrecognized_trigger_is_inconclusive_not_pass():
    odd = good_diff().replace('"ffn_moe_topk-"', 'kRouterNode').replace('std::strlen("ffn_moe_topk-")',
                                                                        'std::strlen(kRouterNode)')
    assert statuses(static(odd))["fill_before_matmul"] == "inconclusive"


def test_graph_op_in_the_fill_is_caught():
    good = good_diff()
    anchor = "+    expert_fill->fill(ranges);\n"
    assert good.count(anchor) == 1
    lines = good.split("\n")
    at = lines.index(anchor.rstrip("\n"))
    head = next(i for i in range(at, -1, -1) if lines[i].startswith("@@ "))
    old, new = lines[head].split(" ")[1:3]
    start, count = new.split(",")
    lines[head] = lines[head].replace(f"{old} {new}", f"{old} {start},{int(count) + 1}", 1)
    lines.insert(at + 1, "+    ggml_scale_inplace(nullptr, nullptr, 1.0f);")
    assert statuses(static("\n".join(lines)))["no_graph_change"] == "fail"


def test_stats_and_marker_parse():
    err = ("llama_context: n_ctx = 36\nexpert_fill: active threads=8 chunk_kib=1024 max_tokens=1 skip_resident=1 "
           "skip_cached=1 max_mib=1024\n"
           "0.02.7 I expert_fill: stats calls=124 selected=1488 gpu_cached=0 unmapped=0 bytes_requested=38572032 "
           "host_resident_bytes=38572032 bytes_read=0 budget_skipped_bytes=0 reads=0 read_errors=0 fill_us=1018 "
           "max_fill_us=161\n")
    assert len(fill_runs.markers(err)) == 1
    s = fill_runs.stats(err)
    assert set(fill_rules.STATS_KEYS) <= set(s) and s["calls"] == 124 and s["host_resident_bytes"] == 38572032
    assert fill_runs.stats("nothing here") is None
    assert fill_runs.PPL.search("0.02 I Final estimate: PPL = 205577.2103 +/- 2365.38096").group(1) == "205577.2103"


def run_module():
    sys.path.insert(0, str(CAPSULE))
    import run  # noqa: E402
    return run


def test_stats_contract_on_a_cpu_build():
    run = run_module()
    on = {"calls": 124, "selected": 1488, "gpu_cached": 0, "unmapped": 0, "host_resident_bytes": 38572032,
          "bytes_read": 0, "budget_skipped_bytes": 0, "reads": 0, "read_errors": 0, "fill_us": 900}
    cold = {**on, "host_resident_bytes": 0, "bytes_read": 38572032, "reads": 1488, "fill_us": 38000}
    assert run.stats_problems(on, cold) == []
    assert run.stats_problems({**on, "gpu_cached": 3}, cold)              # no GPU cache on a CPU build
    assert run.stats_problems(on, {**cold, "reads": 0})                    # the read pool never read
    assert run.stats_problems(on, {**cold, "host_resident_bytes": 4096})   # probed although the skip is off
    assert run.stats_problems({k: v for k, v in on.items() if k != "selected"}, cold)  # a missing counter


def test_gpu_stage_is_info_without_a_cuda_build(tmp_path):
    run = run_module()
    checks = run.gpu_stage({}, tmp_path / "tiny.gguf", "none")
    assert {c["name"]: c["status"] for c in checks} == {"cuda_parity_on_target": "info", "gpu_stage": "info"}
    checks = run.gpu_stage({"cuda_build": str(tmp_path)}, tmp_path / "tiny.gguf", "none")
    assert {c["name"]: c["status"] for c in checks}["gpu_stage"] == "fail"  # no stock CUDA reference


# ---- verify through run.py against a git checkout (static stages) -----------------------------------------
@pytest.fixture
def checkout(tmp_path):
    if not shutil.which("git"):
        pytest.skip("git not available")
    root = tmp_path / "llama.cpp"
    shutil.copytree(STOCK, root)
    git = lambda *a: subprocess.run(["git", "-C", str(root), *a], check=True, capture_output=True)  # noqa: E731
    git("init", "-q", "--template=")
    git("-c", "core.autocrlf=false", "add", "-A")
    git("-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "stock")
    return root


def test_verify_good_static_only(checkout):
    out = call(checkout=str(checkout), diff_path=str(FIXTURES / "good.diff"), build=False, require_stage=STATIC)
    st = {c["name"]: (c["status"], c["stage"]) for c in out["checks"]}
    assert out["done"] and out["stage_reached"] == STATIC, out["checks"]
    assert st["fixture_calibration"] == ("pass", "fixture")
    assert st["compile"][0] == "skipped" and st["runtime_acceptance"][0] == "skipped"


def test_skipped_compile_and_runtime_are_not_done_at_runtime_acceptance(checkout):
    out = call(checkout=str(checkout), diff_path=str(FIXTURES / "good.diff"), build=False)
    assert not out["done"] and out["stage_reached"] == STATIC
    assert any("skipped but needed" in w for w in out["not_done_because"]), out["not_done_because"]


@pytest.mark.parametrize("diff,expected", sorted(FAULTS.items()))
def test_verify_rejects_planted_faults(checkout, diff, expected):
    out = call(checkout=str(checkout), diff_path=str(FIXTURES / diff))
    assert not out["done"] and expected <= failed(out)
    assert statuses(out["checks"])["compile"] == "skipped"


def test_verify_working_tree_change(checkout):
    files = patchlib.parse_patch(good_diff())
    post = patchlib.post_images(files, lambda p: (STOCK / p).read_text(encoding="utf-8") if (STOCK / p).is_file() else None)
    for path, text in post.items():
        (checkout / path).write_text(text, encoding="utf-8", newline="\n")
    out = call(checkout=str(checkout), build=False, require_stage=STATIC)
    assert out["done"], out["checks"]


def test_no_change_is_a_failed_input(checkout):
    out = call(checkout=str(checkout), build=False, require_stage=STATIC)
    assert not out["done"] and "patch_input" in failed(out)


# ---- full build and runtime acceptance (on the target host only) -------------------------------------------
TREE, TINY = os.environ.get("EXPERT_FILL_TREE"), os.environ.get("EXPERT_FILL_TINY_DIR")


@pytest.mark.skipif(not (TREE and TINY), reason="set EXPERT_FILL_TREE and EXPERT_FILL_TINY_DIR on the target host")
@pytest.mark.parametrize("diff,bad", [("good.diff", set()), ("gate-default-on.diff", {"marker_only_with_gate"})])
def test_runtime_acceptance_on_tiny_pack(tmp_path, diff, bad):
    extra = {"stock_bin": os.environ["EXPERT_FILL_STOCK_BIN"]} if os.environ.get("EXPERT_FILL_STOCK_BIN") else {}
    out = call(checkout=TREE, diff_path=str(FIXTURES / diff), tiny_dir=TINY, work_dir=str(tmp_path), jobs=8,
               runtime_even_if_static_fails=bool(bad), **extra)
    if not bad:
        assert out["done"] and out["stage_reached"] == "runtime acceptance", out
    else:
        assert not out["done"] and bad <= failed(out), out


def test_absent_cmake_is_a_missing_tool_not_a_skip(checkout, tmp_path):
    """Without cmake the candidate cannot be built: the row names the tool, so node checks retry it as an error."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "git").symlink_to(shutil.which("git"))
    env = {**os.environ, "PATH": str(bin_dir)}
    out = call(env=env, checkout=str(checkout), diff_path=str(FIXTURES / "good.diff"))
    compile_row = next(c for c in out["checks"] if c["name"] == "compile")
    assert compile_row["status"] == "skipped" and compile_row["missing_tool"] == "cmake", compile_row
    assert not out["done"]


def test_absent_git_is_a_missing_tool(checkout, tmp_path):
    out = call(env={**os.environ, "PATH": str(tmp_path)}, checkout=str(checkout))
    assert not out["done"]
    assert [(row["status"], row.get("missing_tool")) for row in out["checks"]] == [("skipped", "git")]


@pytest.mark.parametrize("scope_installed", [False, True])
def test_memory_cap_failure_stops_before_running_stock(checkout, tmp_path, monkeypatch, scope_installed):
    run = run_module()
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "git").symlink_to(shutil.which("git"))
    marker = tmp_path / "child-ran"
    for name in run.TARGETS:
        executable = tools / name
        executable.write_text(f"#!{sys.executable}\nfrom pathlib import Path\nPath({str(marker)!r}).touch()\n")
        executable.chmod(0o755)
    if scope_installed:
        scope = tools / "systemd-run"
        scope.write_text("#!/bin/sh\necho 'scope creation refused' >&2\nexit 1\n")
        scope.chmod(0o755)
    monkeypatch.setenv("PATH", str(tools))
    monkeypatch.setattr(run, "build", lambda *args: run.check("compile", "pass", "fixture build", run.COMPILE))
    (tmp_path / run.DEFAULT_PACK).touch()
    out = run.do_verify(dict(checkout=str(checkout), diff_path=str(FIXTURES / "good.diff"),
                             tiny_dir=str(tmp_path), stock_bin=str(tools), mem_cap="16G"))
    assert not marker.exists(), "stock executable ran outside the requested memory cap"
    assert not out["done"]
    runtime = [row for row in out["checks"] if row["stage"] == run.RUNTIME]
    if scope_installed:
        assert any(row["status"] == "fail" and "scope creation refused" in row["detail"] for row in runtime)
    else:
        assert any(row["status"] == "skipped" and row.get("missing_tool") == "systemd-run" for row in runtime)


def test_requested_cap_applies_to_build(checkout, tmp_path):
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "git").symlink_to(shutil.which("git"))
    marker = tmp_path / "cmake-ran"
    cmake = tools / "cmake"
    cmake.write_text(f"#!{sys.executable}\nfrom pathlib import Path\nPath({str(marker)!r}).touch()\n")
    cmake.chmod(0o755)
    out = call(env={**os.environ, "PATH": str(tools)}, checkout=str(checkout),
               diff_path=str(FIXTURES / "good.diff"), mem_cap="256M")
    assert not marker.exists() and not out["done"]
    compile_row = next(row for row in out["checks"] if row["name"] == "compile")
    assert compile_row["status"] == "skipped" and compile_row["missing_tool"] == "systemd-run"

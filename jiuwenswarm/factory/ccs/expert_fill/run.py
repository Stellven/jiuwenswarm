"""CC v2 native entry of engine.build_expert_fill: one JSON packet on stdin, one JSON result on stdout.

Capability `verify` checks a change that adds tier-aware demand-driven parallel expert fill to llama.cpp:
  fixture               the bundled good diff passes and each planted fault fails its rule on this base
  native CC execution   static rules on the change under review (scope, gate default off, fill before the
                        expert matmul, no tensor writes, no graph change, MoE cache touched only by an additive
                        const query, the GPU-cache skip and byte-budget knobs read, the stats line names every
                        tier counter)
  compile               CPU build of llama-simple and llama-perplexity from base + the change (scratch dir)
  runtime acceptance    on a tiny MoE pack: greedy output byte-identical to stock with the gate unset and set
                        (resident-skip on and off), activation marker only with the gate set, tier counters
                        consistent (gpu_cached 0 on a CPU build, reads with the resident skip off), prefill not
                        filled by default, several ubatches with the fill on every ubatch and a longer generation
                        byte-identical, a tiny byte budget skipping bytes with identical output, perplexity with
                        the fill on every ubatch finite and equal to stock; reached only when all of them ran and
                        passed. Optional GPU stage (cuda_build + cuda_stock_bin): --cpu-moe with a small GPU MoE
                        cache, gpu_cached > 0 and stdout byte-identical to stock CUDA; without it an info check.
`done` needs require_stage (default runtime acceptance): a check that stage needs and that was skipped, or a
stage not reached, leaves it false; an inconclusive check counts only when runtime acceptance passed.
Nothing is written inside the checkout. Pass absolute paths.
"""
import json
import math
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "helpers"))
import checkout as co  # noqa: E402
import fill_rules  # noqa: E402
import fill_runs  # noqa: E402
import patchlib  # noqa: E402

FIXTURE, STATIC, COMPILE, RUNTIME = "fixture", "native CC execution", "compile", "runtime acceptance"
LADDER = (FIXTURE, STATIC, COMPILE, RUNTIME)
FIXTURES = HERE / "tests" / "fixtures"
PLANTED = {"gate-default-on.diff": "gate_default_off", "fill-after-matmul.diff": "fill_before_matmul",
           "fill-writes-tensor.diff": "no_tensor_writes", "touches-ggml-cpu.diff": "allowed_paths",
           "cache-behaviour-change.diff": "moe_cache_read_only", "no-cached-skip.diff": "skip_cached_knob",
           "no-budget-knob.diff": "budget_knob"}
TARGETS = ("llama-simple", "llama-perplexity")
ACCEPTANCE = ("parity_gate_unset", "parity_gate_set", "marker_only_with_gate", "fill_stats", "prefill_not_filled",
              "parity_multi_ubatch", "budget_bounds_reads", "no_nan")
DEFAULT_PACK = "tiny-q2exps.gguf"
ON = {"LLAMA_EXPERT_FILL": "1"}
OFF = {"LLAMA_EXPERT_FILL": "0"}
COLD = {**ON, "LLAMA_EXPERT_FILL_SKIP_RESIDENT": "0"}  # read every selected range (the tiny pack is resident)
EVERY = {**COLD, "LLAMA_EXPERT_FILL_MAX_TOKENS": "0"}  # and fill every ubatch, prefill included


def check(name, status, detail, stage):
    return {"name": name, "status": status, "stage": stage, "detail": detail}


def stage_reached(checks):
    reached = None
    for stage in LADDER:
        here = [c["status"] for c in checks if c["stage"] == stage]
        if "fail" in here or "skipped" in here:
            break
        if "pass" in here:
            reached = stage
    return reached


def result(checks, require=None):
    why = []
    failed = [c["name"] for c in checks if c["status"] == "fail"]
    if failed:
        why.append(f"failed: {failed}")
    for row in checks:
        if "missing_tool" in row:
            why.append(f"{row['name']} requires {row['missing_tool']}: {row['detail']}")
    reached = stage_reached(checks)
    if require:
        need = LADDER.index(require)
        skipped = [c["name"] for c in checks if c["status"] == "skipped" and LADDER.index(c["stage"]) <= need]
        if skipped:
            why.append(f"skipped but needed for {require}: {skipped}")
        if reached is None or LADDER.index(reached) < need:
            why.append(f"reached {reached or 'no stage'}, {require} required")
    undecided = [c["name"] for c in checks if c["status"] == "inconclusive"]
    if undecided and reached != RUNTIME:
        why.append(f"inconclusive {undecided} and runtime acceptance did not pass (the runtime stage decides them)")
    return {"done": bool(checks) and not why, "checks": checks, "stage_reached": reached, "not_done_because": why}


def calibrate(pre_reader):
    """Fixtures that do not apply (a base other than stock 9048bad8) leave the rules uncalibrated: inconclusive."""
    if not FIXTURES.is_dir():
        return check("fixture_calibration", "inconclusive", "no bundled fixtures in this release: runtime "
                     "acceptance decides", FIXTURE)
    outcomes, missed = {}, []
    for name in ["good.diff", *PLANTED]:
        try:
            files = patchlib.parse_patch((FIXTURES / name).read_text(encoding="utf-8"))
            patchlib.post_images(files, pre_reader)  # the fixture must apply to this base
            checks = fill_rules.fill_checks(files)
        except (OSError, patchlib.PatchError) as exc:
            return check("fixture_calibration", "inconclusive", f"{name} does not apply to this base ({exc}); the "
                         "fixtures target stock 9048bad8, so runtime acceptance decides", FIXTURE)
        failed = sorted(c["name"] for c in checks if c["status"] == "fail")
        outcomes[name] = failed or "passes"
        if name == "good.diff" and (failed or any(c["status"] == "inconclusive" for c in checks)):
            missed.append(f"good.diff does not pass cleanly: {failed or 'inconclusive'}")
        elif name != "good.diff" and PLANTED[name] not in failed:
            missed.append(f"{name} did not fail {PLANTED[name]}")
    if missed:
        return check("fixture_calibration", "fail", "rules not calibrated on this tree: " + "; ".join(missed), FIXTURE)
    return check("fixture_calibration", "pass", outcomes, FIXTURE)


def build(src, build_dir, jobs, log, cap, name):
    """Build both CPU targets and report the compile result at its source."""
    cmake = shutil.which("cmake")
    if not cmake:
        return dict(check(name, "skipped", "cmake is not on PATH", COMPILE), missing_tool="cmake")
    gen = ["-G", "Ninja"] if shutil.which("ninja") else []
    configure = [cmake, "-S", str(src), "-B", str(build_dir), *gen, "-DCMAKE_BUILD_TYPE=Release", "-DGGML_CUDA=OFF",
                 "-DGGML_NATIVE=ON", "-DLLAMA_BUILD_TESTS=OFF", "-DLLAMA_BUILD_SERVER=OFF", "-DLLAMA_CURL=OFF",
                 "-DLLAMA_OPENSSL=OFF"]
    steps = [configure, [cmake, "--build", str(build_dir), "--target", *TARGETS, "-j", str(jobs)]]
    with open(log, "wb") as handle:
        for step in steps:
            try:
                command, _ = co.capped(step, cap)
                proc = subprocess.run(command, stdout=handle, stderr=subprocess.STDOUT, timeout=3600)
            except FileNotFoundError as exc:
                if exc.filename != "systemd-run":
                    raise
                return dict(check(name, "skipped", str(exc), COMPILE), missing_tool="systemd-run")
            if proc.returncode:
                tail = Path(log).read_bytes()[-1500:].decode(errors="replace")
                return check(name, "fail", f"{Path(step[0]).name} {step[1]} exited {proc.returncode}: {tail}", COMPILE)
    missing = [t for t in TARGETS if not (build_dir / "bin" / t).is_file()]
    if missing:
        return check(name, "fail", f"built, but {missing} not in {build_dir / 'bin'}", COMPILE)
    return check(name, "pass", str(build_dir / "bin"), COMPILE)


def finite(value):
    try:
        return value is not None and math.isfinite(float(value))
    except ValueError:
        return False


def runtime(inputs, checkout, head, work, src, require, cap):
    """Stock build (or stock_bin), then the acceptance runs and the optional GPU stage. Returns checks."""
    missing = "fail" if require == RUNTIME else "skipped"
    if not inputs.get("tiny_dir"):
        return [check("runtime_acceptance", missing, "no tiny_dir: parity and fill runs not done", RUNTIME)]
    pack = Path(inputs["tiny_dir"]) / inputs.get("pack", DEFAULT_PACK)
    if not pack.is_file():
        return [check("tiny_pack_present", "fail", f"{pack} missing", RUNTIME)]
    jobs = int(inputs.get("jobs", 8))
    cand = work / "cand-build" / "bin"
    checks = []

    stock = inputs.get("stock_bin")
    if stock:
        stock = Path(stock)
        if not all((stock / t).is_file() for t in TARGETS):
            return [check("stock_bin", "fail", f"{stock} lacks {list(TARGETS)}", COMPILE)]
    else:
        root = Path(inputs["work_dir"]) if inputs.get("work_dir") else work
        stock_dir = root / f"stock-fill-{head[:12]}"
        if not all((stock_dir / "build" / "bin" / t).is_file() for t in TARGETS):
            stock_src = co.export_tree(checkout, stock_dir / "src", base=head)
            row = build(stock_src, stock_dir / "build", jobs, stock_dir / "build.log", cap, "stock_build")
            if row["status"] != "pass":
                return [row]
        stock = stock_dir / "build" / "bin"
        checks.append(check("stock_build", "info", f"stock {head[:12]} at {stock}", COMPILE))

    rc_s, out_s, err_s, note = fill_runs.simple(stock, pack, co.capped, cap)
    if rc_s or len(out_s) <= len(fill_runs.PROMPT):
        return checks + [check("stock_reference", "fail", f"stock llama-simple rc {rc_s}: {err_s[-400:]}", RUNTIME)]
    acc = []
    rc0, out0, err0, _ = fill_runs.simple(cand, pack, co.capped, cap)
    ok = rc0 == 0 and out0 == out_s
    acc.append(check("parity_gate_unset", "pass" if ok else "fail",
                     f"greedy llama-simple -n 32 on {pack.name}, {fill_runs.GATE} unset: stdout byte-identical to "
                     f"stock ({len(out0)} bytes; {note})" if ok else
                     f"rc {rc0}; outputs differ: {out0[-160:]!r} vs stock {out_s[-160:]!r} {err0[-300:]}", RUNTIME))
    rc1, out1, err1, _ = fill_runs.simple(cand, pack, co.capped, cap, env=ON)
    rc2, out2, err2, _ = fill_runs.simple(cand, pack, co.capped, cap, env=COLD)
    ok = rc1 == 0 and rc2 == 0 and out1 == out_s and out2 == out_s
    acc.append(check("parity_gate_set", "pass" if ok else "fail",
                     f"{fill_runs.GATE}=1 (resident skip on, and off with LLAMA_EXPERT_FILL_SKIP_RESIDENT=0): both "
                     "stdouts byte-identical to stock" if ok else
                     f"rc {rc1}/{rc2}; gate-set output {'matches' if out1 == out_s else 'differs'}, read-all output "
                     f"{'matches' if out2 == out_s else 'differs'}: {out1[-160:]!r} {err1[-300:]} {err2[-300:]}",
                     RUNTIME))
    m1 = fill_runs.markers(err1)
    if inputs.get("activation_policy") == "default_on":
        rc_off, out_off, err_off, _ = fill_runs.simple(cand, pack, co.capped, cap, env=OFF)
        ok = (rc_off == 0 and out_off == out_s and not fill_runs.markers(err_off)
              and len(fill_runs.markers(err0)) == len(m1) == 1)
        marker_detail = "Unset and explicit enable activate once; explicit opt-out is inactive and matches stock."
    else:
        stray = [ln for ln in err0.splitlines() if "expert_fill" in ln]
        ok = not stray and len(m1) == 1
        marker_detail = f"Gate unset: {stray[:3]}; gate set: {len(m1)} active markers {m1[:2]}."
    acc.append(check("marker_only_with_gate", "pass" if ok else "fail", marker_detail, RUNTIME))
    s1, s2 = fill_runs.stats(err1), fill_runs.stats(err2)
    problems = stats_problems(s1, s2)
    acc.append(check("fill_stats", "fail" if problems else "pass", problems or
                     {"gate_set": s1, "read_all": s2}, RUNTIME))
    rcp, _, errp, _ = fill_runs.simple(cand, pack, co.capped, cap, env=COLD, n=1)
    sp = fill_runs.stats(errp)
    ok = rcp == 0 and sp is not None and sp.get("calls", -1) == 0
    acc.append(check("prefill_not_filled", "pass" if ok else "fail",
                     "standard multi-token prompt fixture (-n 1) with the gate set: stats calls=0" if ok else
                     f"prompt-only run rc {rcp}, stats {sp}: the standard multi-token prompt fixture did not stay inactive", RUNTIME))

    # several ubatches: a prompt longer than the default ubatch, the fill on every ubatch, a longer generation
    rcl_s, outl_s, errl_s, _ = fill_runs.simple(stock, pack, co.capped, cap, n=96, prompt=fill_runs.LONG_PROMPT)
    rcl, outl, errl, _ = fill_runs.simple(cand, pack, co.capped, cap, env=EVERY, n=96, prompt=fill_runs.LONG_PROMPT)
    sl = fill_runs.stats(errl) or {}
    ok = rcl_s == 0 and rcl == 0 and outl == outl_s and len(outl_s) > len(fill_runs.LONG_PROMPT) and \
        sl.get("calls", 0) > 0 and not sl.get("read_errors", 0)
    acc.append(check("parity_multi_ubatch", "pass" if ok else "fail",
                     f"prompt of {len(fill_runs.LONG_PROMPT)} chars (several 512-token ubatches) + 96 greedy tokens, "
                     f"fill on every ubatch and read-all: stdout byte-identical to stock ({len(outl)} bytes; "
                     f"calls={sl.get('calls')} bytes_read={sl.get('bytes_read')})" if ok else
                     f"rc {rcl} (stock {rcl_s}); output {'matches' if outl == outl_s else 'differs'}; stats {sl}; "
                     f"first difference at byte {first_difference(outl, outl_s)}: {errl[-300:]} {errl_s[-200:]}",
                     RUNTIME))

    # the read budget: 1 MiB per ubatch is less than one decode token reads on the tiny pack
    budget = {**COLD, "LLAMA_EXPERT_FILL_MAX_MIB": "1"}
    rcb, outb, errb, _ = fill_runs.simple(cand, pack, co.capped, cap, env=budget)
    sb = fill_runs.stats(errb) or {}
    read_all = (s2 or {}).get("bytes_read", 0)
    ok = rcb == 0 and outb == out_s and sb.get("calls", 0) > 0 and sb.get("budget_skipped_bytes", 0) > 0 and \
        0 < sb.get("bytes_read", 0) < read_all
    acc.append(check("budget_bounds_reads", "pass" if ok else "fail",
                     f"LLAMA_EXPERT_FILL_MAX_MIB=1, read-all: budget_skipped_bytes={sb.get('budget_skipped_bytes')}, "
                     f"bytes_read={sb.get('bytes_read')} < {read_all} unbudgeted, stdout byte-identical to stock" if ok
                     else f"rc {rcb}; output {'matches' if outb == out_s else 'differs'}; stats {sb} (want calls > 0, "
                     f"budget_skipped_bytes > 0, 0 < bytes_read < {read_all}): {errb[-300:]}", RUNTIME))

    text = Path(inputs.get("text") or (src / "README.md"))
    rps, ppl_s, errps = fill_runs.perplexity(stock, pack, text, co.capped, cap, jobs=jobs)
    rpc, ppl_c, errpc = fill_runs.perplexity(cand, pack, text, co.capped, cap, env=EVERY, jobs=jobs)
    spc = fill_runs.stats(errpc) or {}
    ok = rps == 0 and rpc == 0 and finite(ppl_c) and ppl_c == ppl_s and spc.get("calls", 0) > 0
    acc.append(check("no_nan", "pass" if ok else "fail",
                     f"llama-perplexity -c 128 -ub 32 --chunks 4 with the fill on every ubatch (calls={spc.get('calls')}):"
                     f" PPL {ppl_c} finite and equal to stock {ppl_s}" if ok else
                     f"rc {rpc} (stock {rps}); PPL {ppl_c} vs stock {ppl_s}; fill calls {spc.get('calls')}: "
                     f"{errpc[-300:]}", RUNTIME))
    return checks + acc + gpu_stage(inputs, pack, cap)


def stats_problems(s1, s2):
    """Why the gate-set (s1) and read-all (s2) stats lines of a CPU build break the counter contract."""
    problems = []
    for label, s in (("gate set", s1), ("read-all", s2)):
        if s is None:
            problems.append(f"{label}: no 'expert_fill: stats' line")
        elif [k for k in fill_rules.STATS_KEYS if k not in s]:
            problems.append(f"{label}: stats lack {[k for k in fill_rules.STATS_KEYS if k not in s]}")
    if problems:
        return problems
    if s1["calls"] <= 0 or s1["selected"] <= 0:
        problems.append(f"gate set: calls={s1['calls']} selected={s1['selected']} (the fill never ran on a decode token)")
    for label, s in (("gate set", s1), ("read-all", s2)):
        if s["gpu_cached"]:
            problems.append(f"{label}: gpu_cached={s['gpu_cached']} on a CPU build (there is no GPU MoE cache)")
        if s["gpu_cached"] + s["unmapped"] > s["selected"]:
            problems.append(f"{label}: gpu_cached + unmapped > selected ({s})")
        if s["read_errors"]:
            problems.append(f"{label}: read_errors={s['read_errors']}")
    if s2["calls"] <= 0 or s2["reads"] <= 0 or s2["bytes_read"] <= 0:
        problems.append(f"read-all: calls={s2['calls']} reads={s2['reads']} bytes_read={s2['bytes_read']} "
                        "(the read pool never read)")
    if s2["host_resident_bytes"]:
        problems.append(f"read-all: host_resident_bytes={s2['host_resident_bytes']} with the resident skip off "
                        "(nothing is probed, so nothing can be counted resident)")
    return problems


def first_difference(a, b):
    n = min(len(a), len(b))
    return next((i for i in range(n) if a[i] != b[i]), n if len(a) != len(b) else None)


def gpu_stage(inputs, pack, cap):
    """Optional: the GPU MoE cache path on a CUDA build (cuda_build, cuda_stock_bin). Returns checks."""
    note = check("cuda_parity_on_target", "info", "this verifier runs the tiny pack only and cannot see CUDA scheduling "
                 "effects on the full pack: before any speed claim the lab runs the CUDA-path parity on the target "
                 "(gate set vs unset, the A/B's own flags, greedy at a long prompt such as p2048) and compares the "
                 "text byte for byte", RUNTIME)
    if not inputs.get("cuda_build"):
        return [note, check("gpu_stage", "info", "no cuda_build given: the GPU MoE cache path (gpu_cached > 0 and "
                            "CUDA parity) was not run", RUNTIME)]
    cand, stock = bin_dir(inputs["cuda_build"]), bin_dir(inputs.get("cuda_stock_bin") or "")
    lacking = [str(d) for d in (cand, stock) if not (d / "llama-completion").is_file()]
    if not inputs.get("cuda_stock_bin") or lacking:
        return [note, check("gpu_stage", "fail", f"cuda_build needs cuda_stock_bin, and both need llama-completion "
                            f"(missing in {lacking or ['cuda_stock_bin']})", RUNTIME)]
    mib = int(inputs.get("moe_cache_mib", 2))
    if inputs.get("gpu_pack"):
        pack = Path(inputs["tiny_dir"]) / inputs["gpu_pack"]
        if not pack.is_file():
            return [note, check("gpu_stage", "fail", f"gpu_pack {pack} missing", RUNTIME)]
    rc_s, out_s, err_s = fill_runs.completion(stock, pack, co.capped, cap, cache_mib=mib)
    if rc_s or not out_s or "llama_moe_cache" not in err_s:
        return [note, check("gpu_reference", "fail", f"stock CUDA llama-completion rc {rc_s} (MoE cache "
                            f"{'on' if 'llama_moe_cache' in err_s else 'not reported'}): {err_s[-400:]}", RUNTIME)]
    rc0, out0, err0 = fill_runs.completion(cand, pack, co.capped, cap, cache_mib=mib)
    rc1, out1, err1 = fill_runs.completion(cand, pack, co.capped, cap, env=ON, cache_mib=mib)
    rc2, out2, err2 = fill_runs.completion(cand, pack, co.capped, cap, env={**ON, "LLAMA_EXPERT_FILL_SKIP_CACHED": "0"},
                                           cache_mib=mib)
    s1, s2 = fill_runs.stats(err1) or {}, fill_runs.stats(err2) or {}
    ok = s1.get("calls", 0) > 0 and 0 < s1.get("gpu_cached", 0) <= s1.get("selected", 0) and s2.get("gpu_cached", 0) > 0
    out = [note, check("gpu_cache_skip", "pass" if ok else "fail",
                       f"--cpu-moe --moe-cache-mib {mib}: gpu_cached={s1.get('gpu_cached')} of selected="
                       f"{s1.get('selected')} skipped (SKIP_CACHED=0: gpu_cached={s2.get('gpu_cached')}, "
                       f"bytes_requested {s1.get('bytes_requested')} -> {s2.get('bytes_requested')})" if ok else
                       f"stats gate set {s1}, SKIP_CACHED=0 {s2}: want calls > 0 and 0 < gpu_cached <= selected "
                       f"(rc {rc1}/{rc2}): {err1[-300:]}", RUNTIME)]
    same = [rc == 0 and o == out_s for rc, o in ((rc0, out0), (rc1, out1), (rc2, out2))]
    out.append(check("gpu_parity", "pass" if all(same) else "fail",
                     f"CUDA --cpu-moe --moe-cache-mib {mib}, {len(fill_runs.LONG_PROMPT)}-char prompt + 64 greedy "
                     "tokens: gate unset, gate set and SKIP_CACHED=0 stdouts byte-identical to stock CUDA" if all(same)
                     else f"byte-identical to stock CUDA (unset, set, SKIP_CACHED=0): {same}; rc {rc0}/{rc1}/{rc2}; "
                     f"first difference at byte {[first_difference(o, out_s) for o in (out0, out1, out2)]}", RUNTIME))
    return out


def bin_dir(path):
    p = Path(path)
    return p / "bin" if (p / "bin").is_dir() else p


def required_stage(inputs):
    stage = inputs.get("require_stage") or RUNTIME
    if stage not in LADDER:
        raise ValueError(f"require_stage must be one of {list(LADDER)}, not {stage!r}")
    return stage


def do_verify(inputs):
    checks = []
    require = required_stage(inputs)
    if shutil.which("git") is None:
        row = check("git_checkout", "skipped", "Git is required to inspect the checkout.", STATIC)
        return result([dict(row, missing_tool="git")], require)
    try:
        policy = inputs.get("activation_policy", "default_off")
        if policy not in ("default_off", "default_on"):
            raise ValueError("activation_policy must be default_off or default_on")
        change = co.review_change(inputs["checkout"], inputs.get("diff_path"), inputs.get("base"),
                                  inputs.get("carried_diff"))
        files, post, pre = change["files"], change["post"], change["pre"]
        static_checks = fill_rules.fill_checks(files, activation_policy=policy)
    except (KeyError, OSError, ValueError) as exc:
        return result([check("patch_input", "fail", f"{type(exc).__name__}: {exc}", STATIC)], require)
    checkout, head = change["checkout"], change["head"]
    carried = f"; carried from an earlier node, not reviewed: {change['carried']}" if change["carried"] else ""
    checks.append(check("patch_input", "pass", f"{change['mode']} change against {head[:12]}: {sorted(post)}{carried}",
                        STATIC))
    checks.append(calibrate(pre))
    checks += static_checks
    forced = bool(inputs.get("runtime_even_if_static_fails"))
    if (any(c["status"] == "fail" for c in static_checks) and not forced) or inputs.get("build") is False:
        why = "static gate failed" if inputs.get("build") is not False else "build: false"
        return result(checks + [check("compile", "skipped", f"{why}; not built", COMPILE),
                                check("runtime_acceptance", "skipped", f"{why}; not run", RUNTIME)], require)
    owned = inputs.get("work_dir")
    if owned:
        Path(owned).mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="expert-fill-verify-", dir=owned))
    try:
        src = co.export_tree(checkout, work / "cand-src", post={**change["carried_post"], **post}, base=head)
        cap = inputs.get("mem_cap", "16G")
        row = build(src, work / "cand-build", int(inputs.get("jobs", 8)), work / "cand-build.log", cap, "compile")
        checks.append(row)
        if row["status"] != "pass":
            return result(checks + [check("runtime_acceptance", "skipped", "no candidate build", RUNTIME)], require)
        try:
            rt = runtime(inputs, checkout, head, work, src, require, cap)
        except FileNotFoundError as exc:
            if exc.filename != "systemd-run":
                raise
            row = check("runtime_acceptance", "skipped", str(exc), RUNTIME)
            return result(checks + [dict(row, missing_tool="systemd-run")], require)
        if any("missing_tool" in row for row in rt):
            return result(checks + rt, require)
        ran = {c["name"] for c in rt if c["name"] in ACCEPTANCE and c["status"] in ("pass", "fail")}
        if ran != set(ACCEPTANCE):
            for c in rt:
                if c["stage"] == RUNTIME and c["status"] == "pass":
                    c["status"], c["detail"] = "info", f"{c['detail']} (runtime acceptance needs all of {list(ACCEPTANCE)})"
            if not any(c["status"] == "fail" for c in rt):
                rt.append(check("runtime_acceptance", "fail", f"ran {sorted(ran)} of {list(ACCEPTANCE)}", RUNTIME))
        checks += rt
        if inputs.get("keep_work"):
            checks.append(check("work_dir", "info", str(work), RUNTIME))
        return result(checks, require)
    except subprocess.TimeoutExpired as exc:
        return result(checks + [check("runtime_acceptance", "fail", f"timed out: {exc}", RUNTIME)], require)
    finally:
        if not inputs.get("keep_work"):
            shutil.rmtree(work, ignore_errors=True)



DOMAIN_HOOK_PATTERNS = (
    'sched_copy_experts',
    'llama_moe_cache',
    'is_cached',
    'llama_mmap',
    'llama_prefetch',
    'ggml_mul_mat_id',
    'build_moe_ffn',
    'ffn_moe_topk',
    'process_ubatch',
    'LLAMA_EXPERT_FILL',
)


def _dispatch_actor_capability(packet):
    capability = packet.get("capability") if isinstance(packet, dict) else None
    if capability not in ("locate_hooks", "local_patch_check"):
        return None
    repo_root = Path(__file__).resolve().parents[3]
    if (repo_root / "jiuwenswarm").is_dir() and str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from jiuwenswarm.factory.cc_mimo_tools import dispatch_actor_tool

    return dispatch_actor_tool(
        capability,
        packet.get("inputs"),
        domain_patterns=DOMAIN_HOOK_PATTERNS,
    )


def main():
    packet = json.load(sys.stdin)
    actor_reply = _dispatch_actor_capability(packet)
    if actor_reply is not None:
        print(json.dumps(actor_reply))
        return
    if packet.get("capability") != "verify":
        print(json.dumps({"outcome": "error", "error": {"code": "INVALID_INPUT", "message": "Expected the verify capability"}}))
        return
    try:
        outputs = do_verify(packet.get("inputs", {}))
    except (KeyError, OSError, TypeError, ValueError) as exc:
        outputs = result([check("verification_input", "fail", f"{type(exc).__name__}: {exc}", STATIC)])
    print(json.dumps({"outcome": "ok", "outputs": outputs}))


if __name__ == "__main__":
    main()

# Verification method

## Actor Workflow & Callable Tools

Use the actor's deterministic callable tools in your own session before editing or handing off:

1. **Anchor hooks with `memory.build_prefix_state_cache.locate_hooks`** — pass `checkout` (and optional `patterns` / `globs`) to get exact `{file, line, symbol, text}` locations for server prompt/prefix state cache and KV reuse hooks (`server_prompt_cache`, `llama_kv_cache`, `get_common_prefix`, `server_slot`) without blind grepping.
2. **Keep edits surgical & off by default** — stay within the allowed source files, preserve stock behavior when `LLAMA_PREFIX_STATE_CACHE` is unset/non-`1`, and follow the marker/invariant contract below.
3. **Self-verify with `memory.build_prefix_state_cache.local_patch_check`** — validate `base_commit`, `head`, `diff_sha256`, changed paths, UTF-8/size limits, absence of merge-conflict markers, and lightweight syntax directly in your session.
4. **Source-only delivery boundary** — deliver the verified source diff/commit on your owned checkout for checker and Lab Manager custody; **no Factory Docker image build is required** in this specialist node.

Run these checks in order and retain the diff, source pin, workload identity,
commands and outputs with the task.

| Order | Stage | Check |
| --- | --- | --- |
| 1 | fixture | Run the capsule's unittest suite. Exercise a good diff, a commented and a missing INFO marker, a stats line missing a field, a protected-path edit, an inapplicable diff, a gate that enables by default, a gate without the literal `1` and a plain (uncached) gate read. Replay the candidate's admission and eviction against `helpers/replay_prefix.py` on the same synthetic save and load sequence: compare hits, misses, evictions and reused tokens for both policies, assert `peak_bytes` at most the limit, assert that a reused entry outlives an unreused one, that an identity mismatch never reuses, and that an over-limit entry is skipped without evicting. |
| 2 | native CC execution | The CC checker runs `verify` on the owned checkout and diff. Require a passing `git apply --check`, the verifier path allowlist, the protected-path scan, an added default-off gate declaration, the three INFO marker signatures with every stats field named, and a `gate_unset_silence` result of `pass` or an explained `inconclusive`. Check by inspection what the scan cannot see: that the identity is computed only behind the gate, that the victim choice excludes the entry being saved, that `-1` is replaced by a finite cap and that the allocation-failure path still shrinks the limit as stock does. |
| 3 | compile | Review the verifier's best-effort `g++ -fsyntax-only` result for new sources and headers. Then compile every changed translation unit under the configured engine build and link a runnable binary. The server target links many translation units; build `llama-server` itself, not only the changed files. |
| 4 | runtime acceptance | Within each frozen configuration compare plain stock, patched gate unset and patched gate set via byte-identical greedy stdout over a repeated-prefix request sequence, with `-lv 4` and a cache cap small enough to force eviction. Require one active line, one stats line, positive `hits` and `tokens_reused`, `evictions` positive, and `peak_bytes` at most the admitted cap (`check_stats.py --admitted-bytes`). Confirm from the server log that a resumed request reports a prompt-cache hit and that its output equals a fresh prefill. Run with `--cache-ram 0` and confirm `inactive` with zero counters. Run two requests with different adapter settings and confirm no state is shared. |
| 5 | hardware measurement | If authorized, measure time to first token for repeated long prefixes, stock against the engaged component under the same frozen workload and placement with the factory's paired method. Record prompt-processing tokens avoided, expert bytes streamed during prefill and host memory. Report null or negative outcomes as measured. |

The checker retains the host receipt or captures the native JSON reply from stdout. The host packet reserves output_dir for artifact ports. This tool declares JSON outputs; redirect stdout to verify.json for a standalone receipt. The equivalent native stdin packet is
`{"capability":"verify","inputs":{"checkout":"/owned/llama.cpp","diff_path":"/owned/candidate.diff"}}`.
Relative patch paths resolve from the native process working directory. Omitting
`diff_path` checks staged, unstaged and nonignored untracked edits against HEAD.
The verifier expects adjacent added C++ declarations equivalent to
`const char * gate = std::getenv("LLAMA_PREFIX_STATE_CACHE");` and
`const bool enabled = gate != nullptr && std::strcmp(gate, "1") == 0;`
(either may carry `static`). Use `LOG_INF` with each required literal prefix in added lines:
`prefix_state_cache: active`, `prefix_state_cache: inactive (` and `prefix_state_cache: stats`. The stats literal must name every field in
`saves, hits, misses, evictions, tokens_reused, peak_bytes`. For an existing part include the final declarations and log calls in the
candidate diff, rather than relying on strings outside the diff. The static gate and marker scans check source
shape. Inspect control flow and use runtime acceptance to establish their behavior. The syntax probe checks an
isolated overlay of the patched files.

Any failed check makes verifier `done` false. A skipped syntax probe permits static completion and supplies no
compile evidence. A fixture pass establishes fixture coverage. An apply pass establishes applicability. A
configured compile establishes compilation and linking. Use runtime acceptance for parity, activation and
observed fallback. Use hardware measurement for a speed claim. Do not infer runtime engagement, output parity,
the component's own invariants or speed from a fixture, a native signature check or a compile.

## Gate-unset silence check

Inspect `verify` result `gate_unset_silence` and trace any inconclusive call through the local code and its
callers. Review first use, fallback and teardown for an early stock return with no component work beyond one
cached `getenv` check. Inspect `gate_read_cached`: `load` and `alloc` run for every request, so the gate must be a `static` read evaluated once, and no counter or identity hash may be computed before it. In the gate-unset arm at `-lv 4`,
require the saved server log to pass:

```sh
python helpers/check_markers.py candidate-unset.server.log --name prefix_state_cache --expect-silent
python helpers/compare_outputs.py stock.stdout candidate-unset.stdout
```

Require all component marker lines to come from gate-set arms.

## Real effect: what to compare against

A component can be on and do nothing. Compare the candidate with stock under identical settings and report the
difference, including a null or negative one:

- Stock server with `--cache-ram` set to the same cap, oldest-first eviction and no identity key (the arm the component must beat).
- Stock with `--cache-ram 0` as the no-cache floor, and with `--cache-reuse` matched, since both reuse prefixes.
- Same model, prompts, request order, seed, `-np`, `-c` and `-ngl` in every arm; only `LLAMA_PREFIX_STATE_CACHE` changes.
- A workload whose working set fits the cap shows no difference between eviction policies; use one that overflows it.

Match model, prompt, seed, request length, placement, load mode and every flag above between arms. Change only
`LLAMA_PREFIX_STATE_CACHE`. Require the engagement counters in the stats line to be positive on a workload that should engage the
component before reading any timing.

## Resource admission and recovery

On the 128 GB unified-memory Spark, bound host admission by the smaller of Linux
`MemAvailable` and remaining cgroup bytes. Resolve the process's actual cgroup and every
finite ancestor limit, subtract current usage at that level, and floor at zero. Treat
`max` as unlimited only at that level. Preserve headroom (4 GiB on this pin) and account
for outstanding weights, KV and compute reservations once. Missing or invalid required
measurements disable the optional path with a reason. The backend free-memory query on
this pin returns total RAM. A snapshot can bound a request; only a shared debit held for
the allocation lifetime reserves capacity.

Put optional, fallible work behind a no-throw boundary at its engine entry, including construction, helper calls, container growth and cleanup. Check null and status returns. Roll back partial state and charges, report the reason once and resume the stock path. Keep stock input errors observable. Inject failures at the component operation and verify continued stock output and usable state.

## Implementation and evidence

1. Stock restore clears byte vectors, moves the prompt and erases its entry. For reuse-aware eviction retain complete target/draft snapshots behind the gate; clone slot metadata, refresh recency and apply identity to lookup, containment and obsolete removal. Include adapters/scales, model and effective cache settings. Cover alloc and update byte/token evictions, pinned live slots and an oversize save.

2. Publish a save only after complete serialization. On allocation, clone, save or partial restore failure, discard incomplete state, clear the affected slot, and purge retained entries before stock lookup can bypass identity filtering. Keep the stock shrink-limit reaction. Inject failure after saving two distinct identities, then issue the other identity again.

3. Bound retained state, including draft, checkpoints and transient copies, before allocation. Never encode a refused grant as zero limit, which means unlimited to stock. Preserve explicit zero and decision-model defaults, make -1 finite, distinguish an absent setting via cache_ram_explicit. Enclose ledger construction and all new failure-prone work in the recovery boundary.

4. Count saves at publication, hits and reused tokens at final n_past after checkpoint fallback and the final-token logits adjustment. Exercise competition with a live slot, cancellation and draft restore. Compare actual resumed logits with fresh prefill. The retained-entry replay accepts observed resumed lengths; it does not execute serialization or stock FIFO's consuming restore.

## Gates

Keep evidence for these component obligations with the candidate. The CC checker signs off the part at the stage the node requests.

**Pass** when all of these hold:

- Greedy stdout with the gate set equals stock byte for byte, and a request that resumes a cached prefix equals the fresh prefill output.
- `hits` and `tokens_reused` are positive on a repeated-prefix workload, `evictions` are positive when the cap is exceeded, and `peak_bytes` is at most the admitted cap.
- A request under a different adapter or setting identity never resumes another identity's state.
- With `LLAMA_PREFIX_STATE_CACHE` unset, the `prefix_state_cache: ` prefix appears nowhere in a `-lv 4` server log, stdout is byte-identical to stock, and the diff shows only one cached `getenv` check on that path.
- With `LLAMA_PREFIX_STATE_CACHE=1`, the log carries one `prefix_state_cache: active` or `prefix_state_cache: inactive (<reason>)` line, at most one subsequent inactive transition on an injected failure, and one `prefix_state_cache: stats` line whose fields satisfy the rules in `helpers/check_stats.py`.
- `verify` returns `done: true` with no failed check, and every `inconclusive` or `skipped` result has a written explanation.

**Fail** when any of these hold:

- A cap equal to the request when the ledger or fallback would grant less, or an unbounded cache under the gate.
- An identity hash, counter or lock executed per request with the gate unset.
- A restored state that changes output, or a state resumed across identities.
- A hit-rate or time-to-first-token claim without matching `--cache-reuse`, `-np` and the request order.
- Any `prefix_state_cache: ` line with the gate unset, any extra work on the unset path (a counter read, an allocation, a lock, a log call) or any change to stock output.
- A claim of engagement from a log that has only `inactive (...)`, or counters that are all zero on a workload built to engage the component.
- A budget taken from the requested size alone, without the admission and fallback described under Resource admission.
- An edit outside the allowlist or inside a protected path, a diff that does not apply, or a syntax error in a new file.
- A speed or benefit claim without a same-flag stock comparison on the target hardware.

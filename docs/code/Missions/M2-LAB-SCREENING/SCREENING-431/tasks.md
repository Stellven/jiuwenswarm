# Verification record · 2026-12-16

## CDR paired sweep after #443 · AC-007 and AC-008

The follow-up branch uses M2 `ea39dde5`, including #443, #441, #457 and #463. The managed launch selects the staged Granite-4.0-H-Tiny Q4_K_M pack, keeps the Lab's f16 KV default, and requests automatic diagnostics and weight reuse. The Fresh and Release routes have separate evidence contracts. The shared eight-delivery run for #462 is pending deployment.

### Isolated preflight history

- The original two-delivery run `gui-wave-crun-c92eaf94aaff-iter1` used a private target fixture before #457. The source checker could not match the operator JSON digest with the Markdown document locked by Intent. No build ran. Replaying the retained 5,308-byte document in an isolated store verified the original hash, artifact link and claim coverage after the fix. That replay only exercises the evidence check.
- On #457, `gui-wave-crun-eb350aff6bac-iter1` used the bundled Granite target from Cockpit. The real source checker and independent inspection verdict passed. The Scheduler paused for a replan because a whole MoE fusion required more than the assigned weighted reduction site. Neither delivery reached the Lab. The new replan diagnostic preserves this pause. The managed resident objective now asks the Planner to match the method to the entire assigned region and identify verifiable changes per lane.
- On #463, the launcher moved the resident checkbox into Advanced Overrides. A read-only browser check matched the selected model, pack, shape, budget and diagnostics to the previous request. Selecting an explicit weight or KV override suppressed the resident field.
- The next run `gui-wave-crun-87cbaa8e4321-iter1` passed Intent, Planner and the independent engine inspection. Two integration lanes reached source review. A one-column input can occur in prefill, so the reviewers required proof of a generation-only dispatch. During repair the configured model route returned HTTP 502 after five attempts. Neither candidate reached a GPU. The managed objective now asks for a generation-aware caller or a site already restricted to generation. Model transport failures and replans produce separate sanitized diagnostics. Neither can grant admission.
- Two later managed attempts, `gui-wave-crun-ab27d54726b0-iter1` and `gui-wave-crun-d1c71fe263ac-iter1`, stopped during the first Intent round with HTTP 502 (`model_transport_failed`). Both recorded 0/2 builds and 0/2 paired measurements. The second attempt confirmed that the terminal view cleared the running acknowledgement. It also exposed a generic stage failure overriding the transport reason. The final reader classified both retained stage files as `model_bridge_unavailable`. Regression tests cover the worker result for both Intent and Planner. The original failed attempts remain unchanged.
- In the isolated UI the default Bluezone preset was 4×2×4 with N=32. Changing N alone left the shape unchanged. The new 4×1×2 preset produced the expected request preview with the Granite Q4_K_M pack, one iteration, N=8, resident mode and automatic winner diagnostics. Explicit quantization or KV overrides hid the managed setting. No eight-candidate request was submitted.

**Still open.** No isolated run reached paired Lab measurements. There is no new `lab-report.json`, report hash, token comparison, throughput, memory-release measurement or live Nsight trace. Retry the private two-candidate run after model access recovers. The shared eight-candidate acceptance requires a separate deployed M2 run.

### Automated verification

On a private Linux copy with GPUs disabled, the 22-file Factory selection passed 465 tests, the wider regression selection passed 330 and the Cockpit and catalog selection passed 12. These selections overlap. The browser replay and opt-in gate passed four tests with one live test skipped. TypeScript, Vite, both paired Lab component tests, the Cockpit model tests and the CDR heatmap tests passed.

## Historical baselines from #443

Branch `feat/bluezone-fast-screen-431` was rebased onto M2 `ffbeda61be656bdadfa8ed57c2b608d2ae92092c` with the Cockpit changes from #438 and #440. Both features are disabled by default.

The paired Top-32 comparison, matrix measurements and 657 offline tests below used M2 `582af0a1039ff1a17519ff3e1c4ebfbe7a7933f1` before the rebase. The initial instrumented baseline, compatibility trials and pilot runs used `285410aec564ebcbf68d1d64c7f59ef6a2faa641`. See the PR checks for validation against the rebased tree.

## PR #443 diagnostic accounting · AC-006

The offline `lab_run` fixture injected a failure on one GPU in Tier 1 or Tier 2, with residency on and screening either off or on. On `39778bdd`, the four timeouts lost the dispatch and the four exceptions with an empty message were counted as output mismatches. All four genuine mismatches kept their failure verdicts.

After the fix all 12 cases record one dispatch and no eligible winner, throughput or device comparison. Timeouts keep parity unset. Actual output mismatches retain failed parity. The on-disk receipts and the next iteration's ledger agree. The duplicate with no work is excluded. Simulated costs across both devices are 12 seconds for screening, 30 for Tier 1 and 60 for Tier 2. The expected totals at failure are 0.5 and 1.5 GPU minutes without screening, or 0.7 and 1.7 with screening.

Ran the following in an isolated Python 3.12 environment with CUDA hidden and live tests disabled. The focused suite passed 97 tests. The scorecard lifecycle suite passed 19. The 17-file Factory CI selection passed 407 tests including the 97 focused tests. The earlier hardware measurements below are unchanged.

```sh
PYTHONPATH=. python -B -m pytest -o addopts="" -q -p no:cacheprovider --tb=short tests/factory/test_bluezone_fast_screen.py
PYTHONPATH=. python -B -m pytest -o addopts="" -q -p no:cacheprovider --tb=short tests/factory/test_cc_290_roi_scorecard_lifecycle.py
```

## PR #443 review verification · AC-006

The review fixes were applied on top of `5c2b9d15` (M2 base `ffbeda61`). Both flags remain off by default. The following runs used the same Granite Q4_K_M pin, archived binaries, 32 ngram-mod configurations and two GPUs as control32. Both paths used the revised timing code and full Tier 1. The cold comparison copy labeled the Q4_K_M pin and enabled the extra timing fields for the audit. The archived two-line patch was confined to that copy.

| Isolated Lab run | Wall time | Seconds per candidate | Loads including stock | Tier 2 in final order | Exact candidate samples |
| --- | ---: | ---: | ---: | --- | ---: |
| rev443-cold32 | 201.03 s | 6.28 | 76 | c29, c13, c21, c05 | 192/192 |
| rev443-full32b, resident | 154.71 s | 4.83 | 22 | c13, c29, c05, c21 | 192/192 |

The resident path saved 46.32 s (23.0%) and retained all four finalists. Their order changed. The first attempt at the resident run stopped before measurement when a GPU lease was busy. The retry acquired both shared leases. All 384 candidate rates were recalculated from saved token counts, first-event sizes and elapsed times. Outputs matched both the same-device stock and the archived controls on tokens, text and stop type. Neither 32-candidate run emitted grouped events. Deterministic tests cover single-token, four-token and uneven groups on the single, paired and fallback paths. A single timestamp or zero elapsed time yields no score.

A custody test admitted ngram-cache batches 2, 4, 6 and 8 in the same package. The separate resident run `rev443-cache4` measured those four settings on both GPUs. All four completed both tiers and all 80 outputs matched. With all four candidates in Tier 2 this was a correctness check (97.44 s), separate from the Top-32 timing comparison. Parser tests cover all seven batches from 2 through 8 and reject malformed values.

The duplicate fixture merges a source default and an explicit equivalent override, preserves the delivery IDs and admits four unique finalists from five submissions. An offline replay attributed the 32 real resident measurements to a fixture owner in a temporary store. It recovered all 32 dispatches and 4.2563 GPU minutes, including 2.8520 minutes for the 28 Tier-1-only entries. Only the four finalists had throughput comparisons. Separate fixtures cover a diagnostic wave with no winner, quality deferral, screen failures and zero-work duplicates.

The Factory CI selection passed 395 tests including 85 focused tests. The additional selection passed 311. Cockpit checks passed (5 Python, 14 model and 2 heatmap tests), as did TypeScript and Vite with the existing chunk-size warning. Offline replay passed 4 tests and skipped the opt-in live gate. The runs used private directories, prebuilt binaries and the direct Lab call. No live campaign, service change, deployment or new cross-quantization comparison was performed.

The private evidence archive contains the timing patch, receipts, sample data, file hashes and verification scripts. With the archived fixtures, isolated environment and idle GPU leases, run the cold command in the instrumented comparison copy and the remaining commands in the PR test copy. Use empty output paths for a new run.

```sh
python -B -u "$ROOT/compare443.py" rev443-cold32 32 linked-a
python -B -u "$ROOT/full431.py" rev443-full32b 32 linked-a
python -B -u "$ROOT/cache443.py" rev443-cache4 4 linked-a
python -B "$ROOT/review443/ledger.py" rev443-full32b
bash "$ROOT/review443/verify.sh"
cd "$ROOT"
python -B review443/check.py rev443-cold32 rev443-full32b rev443-cache4
```

## Phase 2 · candidate residency and Top-8

Both options remain off by default. For this workload, enable `FACTORY_BLUEZONE_RESIDENT=1` alone to keep every bit-exact contender in Tier 1. Screening remains experimental. The same four candidates reached Tier 2 in the full control and the resident-only run. Their order changed.

| Q4_K_M run, same 32 arms | Tier 1 | Lab wall time | Loads on both GPUs | Full Top-4 retained | Fastest finalist | Candidate samples checked |
| --- | ---: | ---: | ---: | ---: | --- | ---: |
| control32, matched M2 | 32 | 196.68 s | 76 | 4/4 | c13, 671.06 tok/s | 192 |
| warm8a, 32-token warmup, Top-8 | 8 | 166.15 s | 90 | 3/4 | c13, 674.83 tok/s | 224 |
| res32a, same screen with residency | 8 | 120.43 s | 34 | 1/4 | c29, 663.04 tok/s | 224 |
| res32b, same screen with residency repeated | 8 | 114.39 s | 30 | 3/4 | c13, 670.99 tok/s | 224 |
| full32a, residency alone | 32 | 154.94 s | 22 | 4/4 | c29, 664.53 tok/s | 192 |

**AC-001 through AC-004.** Used the same two archived applications, runtime settings, GPU UUIDs and Q4_K_M pin as the Phase 1 matched control below. The timer spans the full Lab call with both GPUs, stock and all formal measurements. The 32-token code warmup produced 1,512 proposed and 1,344 accepted draft tokens across the short windows in each of warm8a, res32a and res32b. Drafting occurred, yet short throughput still missed strong contenders. For each screened run the audit checked 128 short, 32 Tier 1 and 64 Tier 2 candidate outputs against the corresponding stock device. Top-8 alone added launches. Screening is unsuitable as a reliable proxy for formal ranking on this set.

**AC-005.** The resident-only run saved 41.74 s (21.2%) with a mean of 4.84 s per combination. All 128 Tier 1 and 64 Tier 2 samples matched independent control outputs and their own stock on token IDs, decoded text and stop type. Each GPU recorded 36 candidate visits over ten sessions. The median server ready time was 1.115 s on each session's first visit and 0.103 s on subsequent visits. Each visit created and released a separate context. The two stock sessions add two loads. Counts use native load receipts for resident workers and one load per ordinary server launch for stock and cold candidates. Elapsed time includes process startup and cleanup. This single matched comparison does not establish a universal speedup.

The small res4b trial used c01, c05, c09, c13 with fixed speculative batch 8 and four lookup lengths. One candidate load per GPU covered all 12 visits per card across screen, Tier 1 and Tier 2. All 96 samples matched. An earlier res4a trial failed on shutdown when the pool threads exited before their bubblewrap children. Its evidence is retained and excluded from the successes. Close workers inside the pool and keep GPU leases until all workers exit.

**4 × 2 × 4 check.** Four archived source trees (4322395b, 6b9560f9, f01f17d1, c9788947) × Granite 4.0 H Tiny Q4_K_M and Q2_K × lookup 4, 6, 3, 8 with batch 8. Q2_K SHA-256 was `c88fe8f38461636734ec6facab9a4a2977d122b6d85b925d2596271feebacefe`. Ran two separate 16-candidate waves with both flags, each with its own same-quant stock, eight Tier 1 entries and four Tier 2 finalists. Matrix-q4 took 96.94 s and matrix-q2 took 89.99 s. The two runs totaled 186.93 s, 40 loads and 320/320 matching samples. These are separate rankings. No cross-quantization quality claim or #228 certification follows.

**Checks and scope.** The Factory workflow selection passed 347 tests including the 37 dedicated cases. The additional offline suite passed 310. TypeScript and Vite passed with a bundle size warning. Verified the adapter source hash against the six private link receipts and the setuptools package data entry.
The adapter linked against the retained CMake objects and staged libraries in a private namespace. The benchmark used real Granite weights and both 4080 SUPER cards under their existing idle-device locks. Timing excludes preparing the adapter, compiling applications, queuing, source generation and profiling. The live Scheduler, a paid gate, deployment and Top-64 were outside this run. No service configuration, production checkout or GPU lock settings were changed. The user service log showed stop/start events for both Cockpit services during the experiment. At 12:12 EST all ten monitored units were active. Both Cockpits reported successful status and zero automatic restarts. The experiment issued no service control commands. The initiator of these events was not determined.

The Phase 2 archive contains the per-device outputs, timing, native receipts, build and model pins, control patch, audit script, regression commands and service status snapshots. Use a private `ROOT`, temporary HOME and empty output names as in the Phase 1 procedure below. The scripts assume the matching archived inputs and the two idle GPU leases. Reproduce the Lab checks from the isolated worktree, then audit from the experiment root.

```sh
python -B -u "$ROOT/sweep431.py" warm8a 32
python -B -u "$ROOT/link431.py" linked-a
python -B -u "$ROOT/resident431.py" res4b 32 linked-a 1,5,9,13
python -B -u "$ROOT/resident431.py" res32a 32 linked-a
python -B -u "$ROOT/linkmatrix.py" matrix-p2
python -B -u "$ROOT/matrix431.py" matrix-q4 16 matrix-p2 Q4_K_M
python -B -u "$ROOT/matrix431.py" matrix-q2 16 matrix-p2 Q2_K
python -B -u "$ROOT/full431.py" full32a 32 linked-a
python -B -u "$ROOT/resident431.py" res32b 32 linked-a
cd "$ROOT"
python -B audit-phase2.py warm8a res4b res32a matrix-q4 matrix-q2 full32a res32b
```

## Phase 1 · original screen and matched control

### Checks

| Requirement | Procedure | Observed |
| --- | --- | --- |
| AC-001 | Read a custody package with three arms, repeat one runtime, switch two settings, verify staged executable digest and profile launch. | Two distinct choices survive. The invalid environment case aborts. One build is used in the staging fixture. Real runs use two previously built applications. |
| AC-002 | Compare the original native request pair with a single stream for both tiers, both applications and both GPUs. Exercise bad IDs, truncated streams and checked fallback. | 40/40 token sequences, decoded texts and stop types agreed. All 128 candidate screen samples in the final wave used one stream. |
| AC-003 | Check both GPU receipts, references, exact outputs and leaderboard status. Exercise missing GPUs, short streams, mismatches and the quality policy in fixtures. | All 24 stock outputs from a shared process on each GPU matched separate launches. 128 screen, 16 Tier 1 and 64 Tier 2 candidate samples matched their same-card reference. Four finalists passed. The other 28 have no official score. |
| AC-004 | Run the Factory workflow selection and additional offline tests including Fresh, profiling, resident job, CDR, device queues and Cockpit. | 335 passed including the 25 focused tests, plus 310 passed in the additional selection. No skipped tests after building the SPA. |

### Host and protocol

Bluezone PC, two RTX 4080 SUPER GPUs, driver 595.99.02, CUDA toolkit 13.2, Python 3.12.16. The runner acquired both shared UUID locks when idle. Each native process used an isolated namespace and loopback with the pinned input directories mounted read-only. The checks did not deploy, start a live campaign or manage production services. The 10 monitored services were active on the final check. The main Cockpit restarted at 10:50:24 EST during the session. Its restart was outside the experiment and its cause was not investigated.

The model was Granite 4.0 H Tiny Q4_K_M with f16 KV, SHA-256 `5a38b08c441ae1adbafb1d2b8a7167e0d48734d83af68b268cefea1eec553dcd`. The two admitted executable digests were `79f0a93c76083ab0fa93aa9afcf8db61ebe1d3453f4529b6e50a308636b24eac` and `bd259706e4b1238f1ead70f39bee3c930f5dba34192294141d4cded8345e6852`. Each had 16 ngram-mod combinations, in lookup order 4, 6, 3, 8 and batch order 8, 4, 6, 3. Candidate IDs c01–c16 and c17–c32 follow that order. GQA RoPE, Mamba block fusion and MoE fusion V2 were enabled.

The timed segment is the native `gui_wave_lab.benchmark` call including stock, GPU checks, candidate loading and both formal tiers. It excludes source generation, builds, queueing and profiling. This is a 2 × 1 × 16 runtime sweep on one quantization. The production Scheduler, a 4 × 2 × 4 cross-quantization sweep, Top-64 and C++ resident weight switching were outside this test.

### Measurements

On the starting M2 revision, readiness took 1.01–1.47 s and warmup 0.14–0.15 s. For the measured candidate the Tier 2 prompt work took 7.44–7.77 s with the original request pair and 4.33–4.56 s with a single stream. The original second request already saw a repeated prompt. Tier 1 throughput changed from 561–583 to 318–320 tok/s in that experiment. Keep the original measurement protocol for formal ranking.

| Run | Candidates | Screen including stock | Total Lab wall time | Result |
| --- | ---: | ---: | ---: | --- |
| pilot1 | 2 | 6.81 s | 58.27 s | Both passed |
| pilot4 | 4 | 11.27 s | 91.80 s | All four passed |
| sweep32 | 32 | 73.14 s | 151.76 s | Excluded from comparison. GPU 0 failed readiness for 14 candidates. |
| sweep32b | 32 | 73.87 s | 153.81 s | Separate stock launches. All pairs completed. |
| sweep32c | 32 | 89.69 s | 150.82 s | One stock launch on each card. All pairs completed. |

In sweep32c the screen included 17.66 s to prepare **all** reference stages up front. Candidate screens took 72.02 s in aggregate. Total Lab wall time averaged 4.71 s per candidate. The shortlist was c27, c11, c21 and c18. Formal measurement ranked c21 first at 645.89 tok/s, against 295.93 tok/s for stock. The earlier full run with separate controls selected c27, c11, c25 and c05. Two of the four shortlisted candidates changed. The initial GPU 0 failures did not recur in the subsequent complete sweeps. Their cause remains unknown.

### Matched control and shortlist check

The control ran Tier 1 on all 32 configurations, then Tier 2 on four. To measure the same configurations on M2 we corrected two lines in an isolated copy for the control only. These changes forwarded the admitted runtime to the existing driver and identified the pinned model as Q4_K_M. The original managed path dropped the runtime, which would make the 16 settings per executable identical. The exact control patch is included. All 128 Tier 1 and 64 Tier 2 candidate samples matched stock.

| Protocol | Lab wall time | Shared with full Top-4 | Fastest finalist |
| --- | ---: | ---: | ---: |
| control32, Tier 1 for every candidate | 196.68 s | 4/4 | c13, 671.06 tok/s |
| sweep32c, short probes after 16-token warmup | 150.82 s | 1/4 | c21, 645.89 tok/s |
| sweep32d, short probes after 32-token code warmup | 150.64 s | 0/4 | c17, 585.64 tok/s |
| sweep32e, cold 32 and warmed 128 tokens | 206.26 s | 1/4 | c29, 648.78 tok/s |

Phase 1 retained sweep32c, the 16-token warmup and two 32-token streams. It saved 45.87 s (23.3%) compared with control32. The fastest shortlisted candidate measured 3.75% below the fastest control candidate. Only c21 appeared in both sets of four. The controls chose c13, c29, c21 and c05. The 32-token warmup made the original four-slot shortlist worse. The extended probe took longer than the control. Phase 2 reevaluated the warmup with eight slots.

The 208 candidate samples in sweep32c are 32 candidates × two screen workloads × two GPUs, four finalists × two Tier 1 workloads × two GPUs, and four finalists × four Tier 2 workloads × two repetitions × two GPUs. These counts do not include stock. Failed initial runs are kept in the evidence archive. No fast-screen-only candidate received a measured quality or formal parity verdict.

The short probes are a ranking heuristic. A correct screen does not prove long-form parity or guarantee that the fastest candidate survives. The sweep shares its model and candidate set with the tuning experiments. A held-out wave would be needed to estimate generalization. No deployment or live paid Release gate was run. The helpers used prebuilt inputs and a direct benchmark call. They did not exercise live custody, compilation or promotion.

### Reproduction and evidence

The Phase 1 evidence archive retains per-device JSON, exact inputs and hashes, the timing and audit helpers, test logs and the control-only patch. On a host with the same pinned assets, the isolated runner used these commands with a private HOME and temporary directory, the shared GPU lock directory, the M2 virtual environment and local Java 21/TLA+ tools. The Python helpers are in the archive. The historical screen requires the Phase 1 code. Run the measurement commands in separate, empty output locations.

```sh
python -B -m pytest -o addopts="" -q -p no:cacheprovider --tb=short tests/factory/test_bluezone_fast_screen.py
# Factory workflow file list and the additional suite are retained in the verification script.
cd jiuwenswarm/channels/web/frontend
node_modules/.bin/tsc --noEmit
node_modules/.bin/vite build
```

```sh
# Final wave in work-m2
python -B -u "$ROOT/sweep431.py" sweep32c 32
# Control in control-m2 with the same system assets and candidate list from sweep32c
python -B -u "$ROOT/control431.py"
# Verify archived trials from the experiment root
python -B "$ROOT/audit08.py"
```

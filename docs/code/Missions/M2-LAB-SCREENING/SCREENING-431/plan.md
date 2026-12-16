# Implementation and verification

1. Record the unmodified M2 baseline and inspect the Granite runtime controls.
2. Carry admitted switches through launch, profiling and receipts. Test source reuse, variant identity and invalid parameters.
3. Validate stream completeness and timings. Exercise malformed and bundled events. Run a bounded screen before the existing benchmark in the same GPU leases.
4. Verify selection, handoff, reporting and missing evidence with deterministic tests. Compare the same Granite Q4_K_M model, binaries and GPUs in isolated native runs. Keep the production checkout and services unchanged.

## Execution

Set these options only in the isolated managed worker process. Both default to off. Fresh and Release ignore both flags. Use `FACTORY_BLUEZONE_MODEL` for the pinned Granite Q4_K_M GGUF. Run the Q2_K model separately with its own controls.

| Resident | Fast screen | Behavior |
| --- | --- | --- |
| Off | Off | Existing managed execution |
| On | Off | All bit-exact candidates enter Tier 1. Recommended for ranking speculative decoding. |
| Off | On | One process per candidate visit. Useful as a screening comparison. |
| On | On | Share compatible weights and measure the short probes before selecting eight candidates. |

The flags are `FACTORY_BLUEZONE_RESIDENT=1` and `FACTORY_BLUEZONE_FAST_SCREEN=1`. A value of 1 enables the corresponding column.

1. Decode the admitted arm options. Only existing boolean switches, capsule-generated ngram settings, bounded batch sizes and Flash Attention modes are accepted. A runtime choice overrides its source default. Group identical Git bases and trees for one staged executable and check its digest on reuse. Keep separate receipts for distinct settings and gate policies.
2. Inside both GPU leases, start an isolated stock process on each card. Warm up independently for the screen, Tier 1 and Tier 2 with prompt caching disabled. Check consistency before using the controls. Attribute startup once. The screen timer includes all three controls and the recorded peak is session-wide for stock.
3. When screening, use a 32-token code warmup followed by two 32-token greedy windows on each GPU. A malformed stream fails. Insufficient timing metadata triggers the original checked request pair. Compare token IDs, text and stop reason on each device. Record draft and acceptance counts if supplied. Rank complete bit-exact pairs with the existing paired speed statistic. Save separate probes and `lab/screening.json`. Without screening, omit these requests and artifacts entirely. Quality-policy results wait for #228.
4. Keep the 16-token formal warmup and full-length request protocol because a repeated prompt changes ngram performance. Rank the top four by Tier 1 paired performance. Only independently checked Tier 2 finalists on both cards can win. Preserve the Tier 1 records of those outside the final four with no official score.

## Admission, timing and accounting

For ngram-cache the batch comes from `LLAMA_M6_MAMBA_SPEC_BATCH`. Validate the capsule environment and arguments together. After applying source defaults, compare the base commit, tree, final arguments, sorted environment and gate policy. Keep one measurement per distinct launch. Link equivalent deliveries to the first one before screening or ranking.

Use the same stream parser for single and paired requests. In a pair, require matching token IDs, text and stop type. Measure client decode from the first token-bearing event to the last. Divide the number of tokens delivered after the first event by this duration. It takes at least two distinct arrival times to observe a rate. Retain client arrival gaps as observed without interpolating token times within a packet.

Sum both GPUs across the stages actually run for each attributable delivery. Store unranked work with null parity and rates and no device comparison. Reconcile both certified and diagnostic waves against the sealed ledger. A diagnostic wave cannot claim passing parity or performance credit. Cockpit shows the terminal status with a dash when no throughput was measured.

## Runtime boundaries

For residency, stage a private C++ executable per source build inside the existing isolated build process. This requires the tested Linux llama.cpp build layout, GNU linker, matching common.cpp.o and library interfaces. A missing object or mismatched library fails the build. Preserve the original executable for the cold path and profiling.

Keep one candidate worker per GPU inside the existing leases. Group by staged application, hashes, environment and speculation mode. Changing the static Mamba speculative batch cap or fusion flags starts a new process. Compatible settings, such as ngram lookup length, can share weights. Reuse the last group across a tier boundary when possible. Each visit starts a separate native server lifetime, checks that its new context has an empty sequence and destroys it before returning a receipt. Model ownership ends with that worker. Verify the driver digest and counters before ranking. Close the children before their parent pool threads exit and release leases last.

Validate matching outputs and load counts for independent and resident visits on each GPU. Compare top-four membership separately from output agreement. Separate Lab time from end-to-end time.

## Paired CDR follow-up

Use `cdr_fast_build.lookup_or_build_binary` with the isolated Lab build callback. Each wave starts an empty cache scoped by base commit. Reuse a tree only with its original admitted build receipt. Preserve the per-delivery runtime and executable checks. The CDR round-robin screen distributes different combinations across devices. The paired Lab uses `cdr_fast_build.paired_gpu_sweep` to send each combination to both devices under the shared leases. Keep the existing Planner batch policy and prediction report independent of this change.

Use a private loopback Cockpit with isolated Factory storage and the normal Agent, Planner, Scheduler and Lab paths for a two-delivery preflight. Select the staged Granite Tiny Q4_K_M pack, the managed f16 KV default, weight reuse and automatic GPU diagnostics. Use the bundled model-specific target. Verify the source profile bytes against the Intent contract before publishing them to the Scheduler. Keep production services, Fresh, Release and GB10 outside this check.

For #462, repeat from the shared Software Factory Intent page after a maintainer deploys the reviewed code. Check the default 4×1×2 shape and eight deliveries, both GPU leases and existing work before starting one wave. Compare the report hash and actual per-device samples with Live Benchmarking and CDR Inspector. Capture the winner's Nsight timings, any counter restrictions and memory before and after. Record the isolated preflight separately.

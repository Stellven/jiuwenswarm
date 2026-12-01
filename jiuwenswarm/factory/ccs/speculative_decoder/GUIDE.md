# Speculative decoder

Build an adaptive draft depth for the server's speculative decoding in the owned llama.cpp checkout at
`9048bad8d6e3a0f9f1726e238e451181c7e02613`. Stock drafts as many tokens as the configured maximum allows on every step, then
verifies them in one batched decode. For a model whose experts stream from storage, each extra drafted row can pull extra
experts through the verify pass, so a draft that is mostly rejected pays for rows it throws away. The component keeps
an exponential estimate of the acceptance rate per slot, chooses the depth that maximizes expected accepted tokens per
unit of verification cost, applies it through the per-slot `n_max` override that `common_speculative_draft_params`
already provides, and counts drafts, accepted tokens and depth changes. The target model checks every drafted token. Changing batch width can still change a greedy
token. Qualify parity for the selected mode and workload.

## Zero footprint when off

When `LLAMA_SPEC_DEPTH_CONTROL` is unset, use the stock path after one cached `getenv` check. Do zero component work beyond that
check: no allocation, no lock, no counter read or write, no extra log call. Emit zero lines with the `speculative_decoder:`
prefix, including at teardown. The `active`, `inactive (<reason>)` and `stats` markers are emitted only when the
gate is set. Keep the cached presence bit distinct from eligibility so a set but invalid value can still report a
reason. Any value other than the literal `1` leaves the feature off.

```cpp
static const char * gate = std::getenv("LLAMA_SPEC_DEPTH_CONTROL");
static const bool enabled = gate != nullptr && std::strcmp(gate, "1") == 0;
if (!enabled) return;  // stock path: nothing else runs
```

## Scope

Allowed and protected paths are listed in [SOURCE-MAP.md](SOURCE-MAP.md) and enforced by the capsule checker. Prefer
additive, local hooks, a new file and an overload over editing a stock signature. The capsule checker reports likely
signature replacements in the stock files this capsule may edit as informational findings.

## Inputs

Read the task's source pin, owned checkout, `component_cc`, `constraints.engine_slice`, `contract_id`, target, grants and
budget. From the contract use the model and drafter (`--spec-type`, the draft model or n-gram source), the configured
`--spec-draft-n-max`, the workload and the greedy stdout baseline. The marginal cost of one more drafted row comes from
the contract's measurement of verify-batch cost against batch width if it supplies one; otherwise use the default below and
say so. Preserve explicit contract settings.

## Defaults

| Field | chosen_by_cc | Reason |
| --- | --- | --- |
| Depth bounds | `d_min` 1, `d_max` the intersection of operator, drafter-mode and slot ceilings | The controller only lowers the draft; it never exceeds what the operator configured or what `get_n_draft_max` allows. |
| Acceptance estimate | Exponential average per slot of accepted / drafted, `alpha` 0.3, start 0.6, clamped to 0.01 to 0.99 | Reacts within a few steps, never reaches a degenerate 0 or 1. |
| Cost model | A verify batch of `d` drafted tokens costs `1 + c * d` decode steps, with `c` the marginal cost, default 0.25 (`LLAMA_SPEC_DEPTH_COST_PCT=25`) | Memory-bound decode makes extra rows cheap but not free; on streamed experts `c` is larger. Replace the default with a measured value. |
| Choice | `argmax over d in [d_min, d_max]` of `(1 + a + a^2 + ... + a^d) / (1 + c * d)`, ties to the smaller depth | Includes one guaranteed target token. The EMA is a heuristic for prefix survival; measure full drafting and verification costs. |
| Scope | Server slots only; `llama-cli` and example speculative loops are untouched | The hook is the slot loop's draft request. |
| Memory | A few counters and one float per slot; no ledger entry | Stated so a reviewer does not look for an admission that does not apply. |
| Counters | Per-process, updated only after the cached gate is true | The unset path touches nothing. |

## Markers and counters

| Marker | Meaning |
| --- | --- |
| `speculative_decoder: active depth_max=<n> marginal_cost_pct=<n>` | Once, when the first slot drafts. `depth_max` is the ceiling in force. |
| `speculative_decoder: inactive (<reason>)` | Gate set but speculation is off or unsupported: no drafter configured, configured maximum of 1, unsupported mode. |
| `speculative_decoder: stats drafts=<n> tokens_drafted=<n> tokens_accepted=<n> depth_changes=<n> depth_last=<n> depth_max=<n>` | Once at server shutdown. `drafts` counts draft requests, `depth_changes` times the chosen depth differed from the previous one, `depth_last` the last depth. |

## Build or revise

1. Confirm the checkout pin and inspect its current diff. Use [SOURCE-MAP.md](SOURCE-MAP.md) to trace `get_n_draft_max`, the draft request and the accept call in the slot loop. If an adaptive depth already exists in the owned tree, revise it in place.
2. Put the controller (acceptance estimate, depth choice and counters) in `tools/server/server-spec-depth.{h,cpp}`. Allocate one controller per slot before publishing active state. If allocation fails, report inactive and preserve stock depth for every slot. Reset each slot for a new request.
3. Exclude checkpoint-only target or draft KV rollback and synthetic verification unless partial replay is observed exactly once. Intersect the mode ceiling (size-m for ngram-simple), operator maximum and slot room. At the draft request, behind the cached gate, take `min(n_draft_max, controller depth)` as `.n_max`. With the gate unset keep `.n_max = n_draft_max` exactly.
4. At the accept call, pass the drafted and accepted counts to the controller. Do not change `common_speculative_accept` or the stock tallies.
5. Emit the first-use decision once and the stats line at server-context teardown with the gate set. Stock `common_speculative_print_stats` runs inside per-request timings.
6. Take the marginal cost from the contract when it is supplied, from `LLAMA_SPEC_DEPTH_COST_PCT` otherwise, and record the value in the active line.

## Runtime pitfalls

- Speculation is lossless only if verification is exact. A different draft depth changes the verify batch width, and batched matmuls can differ in the last bit. Compare gate-set output with a stock run at a fixed depth only where output is byte-stable, and investigate changed tokens with fixed-prefix logits and matched draft widths. A repeatable divergence fails exact parity.
- The configured maximum also sizes the output limits (`common_speculative_get_output_limits`). The controller must never exceed it.
- A depth of 1 is not off. If acceptance collapses, depth 1 still verifies one drafted row per step; if that loses, the operator must disable speculation.
- An n-gram drafter's acceptance is bursty (high on repeated text, near zero on novel text). Use a workload that mixes both, or depth changes will not show.
- Do not tune `c` on one prompt. Measure verify cost against batch width on the target model and workload.
- Server INFO lines appear at `-lv 4`. Use `LOG_INF` (the `SRV_INF` wrapper needs a format argument) and require the `speculative_decoder: active` line.

[Samples](samples/) illustrate the gate, the INFO lines and the component's core arithmetic.
[Helpers](helpers/README.md) cover log checks, output comparison and a replay of the core logic.

The actor tool `replay` uses the bundled helper. Replay adaptive draft depths on a synthetic acceptance trace.

## Bound capsule

Deliver the candidate diff and the build, parity and activation evidence requested by the
assigned task. The capsule checker uses this capsule’s rules and native tool to sign off its
part. The node verifier judges the integrated outputs against the node contract.

For a node that delivers `change`, the scheduler can bind this capsule in its node contract.

```json
{"cc": "decode.build_speculative_decoder", "outputs": ["change"],
 "checker": {"tool": "decode.build_speculative_decoder.verify", "stage": "native CC execution"}}
```

## Done

Keep the candidate diff and the ordered checks in [METHOD.md](METHOD.md). The native `verify` result covers
static checks. Builder completion also requires a configured compile of every touched translation unit, runtime
marker evidence including the gate-unset silence arm, output parity, and the replay named in METHOD stage 1.
Equality of the controller with the reference on a recorded acceptance trace is part of completion. A speed or benefit claim requires measurements on the target hardware under the same frozen workload.
If an obligation cannot be checked, report the evidence available and leave builder completion open.

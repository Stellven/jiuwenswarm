# llama.cpp source map

Anchors were checked with grep in `~/predemo/llama.cpp-stock` at
`9048bad8d6e3a0f9f1726e238e451181c7e02613`. Line numbers are those of that pin.

| Access | Stock file and anchor | Purpose |
| --- | --- | --- |
| Edit | `tools/server/server-context.cpp:583`, `int get_n_draft_max() const {` | Per-slot upper bound on the draft (context room and remaining tokens); the controller lowers it, never raises it. |
| Edit | `tools/server/server-context.cpp:3836`, `common_speculative_get_draft_params(spec.get(), slot.id) = {` | Where each slot's draft request is built, with `.n_max = n_draft_max`; apply the controller's depth here. |
| Read | `tools/server/server-context.cpp:3857`, `common_speculative_draft(spec.get());` | The single draft call for all drafting slots. |
| Edit | `tools/server/server-context.cpp:4919`, `common_speculative_accept(spec.get(), slot.id, accepted.s...` | Verified result per slot: the accepted count that feeds the controller. |
| Read | `tools/server/server-context.cpp:4940`, `n_accepted_per_pos.resize(common_speculative_n_max(spec.g...` | Stock per-position acceptance tallies, an input the controller can use instead of keeping its own. |
| Read | `tools/server/server-context.cpp:813`, `common_speculative_print_stats(spec);` | Stock stats print at shutdown; the stats line goes next to it. |
| Read | `tools/server/server-context.cpp:64`, `params.n_batch, params.n_parallel, common_speculative_n_m...` | Output limits are sized from the configured maximum; the controller must stay at or below it. |
| Read | `common/speculative.h:56`, `struct common_speculative_draft_params {` | Per-slot draft request, including the `n_max` override documented for constraining the draft. |
| Read | `common/speculative.h:65`, `int32_t n_max = -1;` | Override of the individual configurations; -1 disables it. |
| Read | `common/speculative.cpp:3522`, `void common_speculative_accept(common_speculative * spec,...` | Stock acceptance bookkeeping (`n_acc_drafts`, `n_acc_tokens`); leave unchanged. |
| Read | `common/speculative.cpp:3583`, `void common_speculative_print_stats(const common_speculat...` | Stock per-implementation stats the component does not duplicate. |
| Read | `common/speculative.cpp:2892`, `int32_t common_speculative_n_max(const common_params_spec...` | Configured maximum draft length. |
| Read | `common/common.h:345`, `int32_t n_max = 3; // maximum number of tokens to draft d...` | Stock default draft length. |
| Read | `common/arg.cpp:4195`, `{"--spec-draft-n-max"}, "N",` | Operator control the controller treats as its ceiling. |
| Read | `common/arg.cpp:4329`, `{"--spec-type"}, common_speculative_all_types_str(),` | Drafter selection; the controller works over any of them. |
| Edit | `tools/server/CMakeLists.txt:30`, `server-slot-sched.cpp` | Source list: register the new unit. |
| Read | `common/log.h:124`, `#define LOG_INF(...)` | Common INFO macro the markers use. |

## Allowed paths

The verifier accepts a diff only when every changed path is one of these. New files have no stock anchor.

New files:

- `tools/server/server-spec-depth.cpp`
- `tools/server/server-spec-depth.h`

Existing stock files (edit additively):

- `tools/server/CMakeLists.txt`
- `tools/server/server-context.cpp`

## Protected paths

The verifier fails a diff that touches a path matching `^(?:src/|include/|ggml/|common/|tools/(?!server/)|tools/server/(?!server-context\.cpp$|server-spec-depth\.|CMakeLists\.txt$))`, and fails any path outside the
allowlist. These stay read-only:

- `common/speculative.cpp, common/speculative.h`: the drafters (draft model, n-gram, MTP, DFlash) and the accept bookkeeping stay stock; the component only sets the per-slot `n_max` override that `common_speculative_draft_params` already exposes
- `src/, include/, ggml/`: verification is an ordinary batched decode; no model, sampler or backend change
- `common/arg.cpp, common/common.h`: `--spec-draft-n-max` and `--spec-type` keep their meaning; the configured value is the controller's upper bound
- `tools/server/ other than the slot loop, the new controller unit and the CMake list`: request handling and streaming stay stock

## Not in stock at this pin

- No adaptive draft depth exists: each drafting slot receives the same `n_draft_max` (context room or configured maximum) on every step, whatever the acceptance history. The stock statistics are printed at shutdown only and do not feed back.
- No cost model of verification exists in the server. A verify batch of `n` drafted tokens costs a decode of `n + 1` rows, and on a streamed-expert model every extra row can touch extra experts; nothing in stock accounts for that.

## High-churn files

The existing files listed above are scanned by the verifier for likely replacement of a function signature
(`high_churn_signatures`, informational). `server-context.cpp` is a very large shared file that changes often upstream; keep the hooks to the three call sites above and put the controller in the new unit.
Prefer additive, local hooks: observe through existing callbacks and public queries, wrap a stock function, add
an overload that preserves the existing signature, or add a new file. When none of these works, make the
smallest additive diff and name the file and the reason in the final report.

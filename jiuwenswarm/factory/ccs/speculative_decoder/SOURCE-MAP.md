# llama.cpp source map

Locate these responsibilities by symbol and caller in the assigned lineage. The reference checkout is `9048bad8d`.

| Follow in this checkout | What to inspect |
| --- | --- |
| `server_slot::get_n_draft_max` and the assignment to `common_speculative_get_draft_params` | Intersect remaining context, operator ceiling and the selected drafter’s actual maximum (ngram-simple uses size-m). |
| Slot reset, checkpoint replay and `common_speculative_accept` | Identify every verified round and partial rejection; qualify PART mode, or handle replay explicitly. Exclude unsupported synthetic rounds. |
| `server_slot::print_timings` and `server_context_impl` destruction | The first calls `common_speculative_print_stats` per request. Emit one aggregate at context teardown. |
| `common_speculative_draft` and server/CMake source lists | Keep draft, sampler and verification semantics stock; register the controller unit. |

## Allowed paths

The capsule checker accepts a diff only when every changed path is one of these. New files have no stock anchor.

New files:

- `tools/server/server-spec-depth.cpp`
- `tools/server/server-spec-depth.h`

Existing stock files (edit additively):

- `tools/server/CMakeLists.txt`
- `tools/server/server-context.cpp`

## Protected paths

The capsule checker fails a diff that touches a path matching `^(?:src/|include/|ggml/|common/|tools/(?!server/)|tools/server/(?!server-context\.cpp$|server-spec-depth\.|CMakeLists\.txt$))`, and fails any path outside the
allowlist. These stay read-only:

- `common/speculative.cpp, common/speculative.h`: the drafters (draft model, n-gram, MTP, DFlash) and the accept bookkeeping stay stock; the component only sets the per-slot `n_max` override that `common_speculative_draft_params` already exposes
- `src/, include/, ggml/`: verification is an ordinary batched decode; no model, sampler or backend change
- `common/arg.cpp, common/common.h`: `--spec-draft-n-max` and `--spec-type` keep their meaning; the configured value is the controller's upper bound
- `tools/server/ other than the slot loop, the new controller unit and the CMake list`: request handling and streaming stay stock

## Not in stock at this pin

- No adaptive draft depth exists: each drafting slot receives the same `n_draft_max` (context room or configured maximum) on every step, whatever the acceptance history. The stock statistics are printed per request and do not feed back.
- No cost model of verification exists in the server. A verify batch of `n` drafted tokens costs a decode of `n + 1` rows, and on a streamed-expert model every extra row can touch extra experts; nothing in stock accounts for that.

## High-churn files

The existing files listed above are scanned by the capsule checker for likely replacement of a function signature
(`high_churn_signatures`, informational). `server-context.cpp` is a very large shared file that changes often upstream; keep the hooks to the three call sites above and put the controller in the new unit.
Prefer additive, local hooks: observe through existing callbacks and public queries, wrap a stock function, add
an overload that preserves the existing signature, or add a new file. When none of these works, make the
smallest additive diff and name the file and the reason in the final report.

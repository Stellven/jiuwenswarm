# Engine source map

Locate the following responsibilities in the assigned engine lineage. The paths below describe the stock viability pin.

Follow the server's explicit cache settings to prompt cache construction. Read `server_prompt_cache::alloc`, `load` and `update` in the slot scheduler. Trace both target and draft state I/O through slot save/load and checkpoint fallback to the final resumed `n_past`. On stock a successful load consumes the saved entry. Register new units in the server target.

## Allowed paths

The verifier accepts a diff only when every changed path is one of these. New files have no stock anchor.

New files:

- `tools/server/server-prefix-ledger.cpp`
- `tools/server/server-prefix-ledger.h`

Existing stock files (edit additively):

- `tools/server/CMakeLists.txt`
- `tools/server/server-context.cpp`
- `tools/server/server-slot-sched.cpp`
- `tools/server/server-slot-sched.h`

## Protected paths

The verifier fails a diff that touches a path matching `^(?:src/|include/|ggml/|common/|tools/(?!server/)|tools/server/(?!server-slot-sched\.|server-context\.cpp$|server-prefix-ledger\.|CMakeLists\.txt$))`, and fails any path outside the
allowlist. These stay read-only:

- `src/llama-kv-cache.cpp, src/llama-memory*.cpp, include/llama.h`: state serialization (`llama_state_seq_*_ext`) is the interface the cache calls; it must stay stock
- `src/llama-graph.cpp, src/llama-sampler.cpp, src/models/`: the model and sampling stay stock
- `common/`: no flag, parameter default or log-macro change; the cache reads `cache_ram_mib`, it does not redefine it
- `tools/server/ other than the cache, the slot scheduler, `server-context.cpp` and the CMake list`: request parsing, routing, streaming and scheduling stay stock; slot save/restore and final accounting hooks are in scope

## Not in stock at this pin

- No memory admission exists: the cache limit is `cache_ram_mib` (default 8192) with no check against free host memory, the weights or the KV cache. On unified memory that limit competes with the model. Checked by reading `server_prompt_cache` and the construction site.
- No reuse-aware eviction exists: `alloc` removes `states.front()` (the oldest insertion) until the new entry fits, so an entry hit many times is evicted as readily as one never hit.
- No model or adapter identity is stored with a cached state: entries are keyed by tokens alone (`server_prompt::tokens`). Within one server process the model is fixed, so the identity key is a guard against adapter or setting changes, not a stock defect claim.

## High-churn files

The existing files listed above are scanned by the verifier for likely replacement of a function signature
(`high_churn_signatures`, informational). The server files change often upstream; keep edits to the cache type, its two methods and its construction site.
Prefer additive, local hooks: observe through existing callbacks and public queries, wrap a stock function, add
an overload that preserves the existing signature, or add a new file. When none of these works, make the
smallest additive diff and name the file and the reason in the final report.

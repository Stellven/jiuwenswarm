# llama.cpp source map

Anchors were checked with grep in `~/predemo/llama.cpp-stock` at
`9048bad8d6e3a0f9f1726e238e451181c7e02613`. Line numbers are those of that pin.

| Access | Stock file and anchor | Purpose |
| --- | --- | --- |
| Edit | `tools/server/server-slot-sched.h:74`, `struct server_prompt_cache {` | Cache type: a list of states, `limit_size` in bytes, `limit_tokens`; admission and policy fields go next to them. |
| Read | `tools/server/server-slot-sched.h:59`, `struct server_prompt_cache_state {` | One cached state: the prompt with its checkpoints plus the main and draft state bytes. |
| Edit | `tools/server/server-slot-sched.cpp:84`, `server_prompt_cache_state * server_prompt_cache::alloc(` | Save path: contained-prompt skip, over-limit skip, obsolete removal, make-room loop. Replace the oldest-first eviction behind the gate. |
| Edit | `tools/server/server-slot-sched.cpp:129`, `states.pop_front();` | The stock eviction: removes the oldest entry whatever its reuse. |
| Read | `tools/server/server-slot-sched.cpp:143`, `limit_size = std::max<size_t>(1, 0.4*size());` | Stock reaction to an allocation failure: shrink the limit. The admitted cap must also respect it. |
| Edit | `tools/server/server-slot-sched.cpp:166`, `bool server_prompt_cache::load(` | Lookup path: best common prefix with the 25 percent keep floor; count hits, misses and reused tokens here. |
| Read | `tools/server/server-slot-sched.cpp:251`, `void server_prompt_cache::update() {` | Cache size report; do not duplicate it. |
| Edit | `tools/server/server-context.cpp:1615`, `prompt_cache = std::make_unique<server_prompt_cache>(para...` | Construction: the limit comes from `--cache-ram`; clamp it to ledger admission here. |
| Read | `tools/server/server-context.cpp:1608`, `params_base.cache_ram_mib < 0` | `-1` means no limit; with the gate set the cap must stay finite. |
| Read | `tools/server/server-context.cpp:344`, `bool prompt_save(server_prompt_cache & prompt_cache) const {` | Slot to cache: state size from `llama_state_seq_get_size_ext`, data from `llama_state_seq_get_data_ext`. |
| Read | `tools/server/server-context.cpp:373`, `bool prompt_load(server_prompt_cache & prompt_cache, cons...` | Cache to slot. |
| Read | `tools/server/server-context.cpp:1820`, `void update_prompt_cache(server_slot & slot, const server...` | Where save and load run per task. |
| Read | `tools/server/server-context.cpp:1602`, `decision model: prompt cache disabled by default` | A decision model leaves the cache off unless `--cache-ram` is explicit; the component respects that. |
| Read | `tools/server/server-common.h:38`, `#define SRV_INF(fmt, ...)` | Server INFO macro; it needs a format argument, so markers use `LOG_INF`. |
| Read | `common/log.h:124`, `#define LOG_INF(...)` | Common INFO macro the markers use. |
| Read | `common/common.h:664`, `int32_t cache_ram_mib       = 8192;` | Stock default cap: 8 GiB of host RAM, unconditioned on free memory. |
| Read | `common/arg.cpp:1699`, `{"-cram", "--cache-ram"}, "N",` | Operator control; `cache_ram_explicit` is set here. |
| Read | `include/llama.h:931`, `llama_state_seq_get_size_ext` | State size query used by `prompt_save`. |
| Edit | `tools/server/CMakeLists.txt:30`, `server-slot-sched.cpp` | Source list: register the new unit. |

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
- `tools/server/ other than the cache, the slot scheduler, `server-context.cpp` and the CMake list`: request parsing, routing, streaming and slot logic stay stock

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

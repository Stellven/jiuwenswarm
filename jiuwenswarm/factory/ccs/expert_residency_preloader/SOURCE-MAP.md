# Source Map (`llama.cpp` @ `9048bad8d6e3a0f9f1726e238e451181c7e02613`)

Allowed candidate touch paths verified by `engine.build_expert_residency_preloader.verify`:

- `src/CMakeLists.txt` — register `llama-expert-preload.cpp` in the `llama` library target.
- `src/llama-expert-preload.h` / `src/llama-expert-preload.cpp` — cached `LLAMA_EXPERT_PRELOAD` gate, `N-ranking` parser/validator, bounded slot-share calculator, and INFO diagnostic markers.
- `src/llama-moe-cache.h` / `src/llama-moe-cache.cpp` / `src/llama-expert-weight-cache.h` / `src/llama-expert-weight-cache.cpp` — expose unleased pre-generation slot seeding and `warming_headroom_slots` reservation without altering lease-count invariants.
- `src/llama-context.h` / `src/llama-context.cpp` — invoke startup pre-generation seeding when `LLAMA_EXPERT_PRELOAD=1` and log exit stats.
- `tools/server/server-context.cpp` — optional startup readiness hook before serving cold-start requests.

Router, sampling, tokenizer, and quantization kernels must remain untouched.

## Mandatory implementation & activation rules (DGX Spark GB10 / sm_121)

- **Header/implementation parity (no unresolved link symbols):** Every new method or overload declared in src/llama-moe-cache.h (for example any llama_moe_cache::copy(...) overload) MUST be defined in src/llama-moe-cache.cpp in the same diff, and any new .cpp file MUST be added to src/CMakeLists.txt.
- **Logging macro signature (common/log.h:131):** LOG_INFV(verbosity, fmt, ...) requires a leading integer verbosity argument; inside src/ prefer LLAMA_LOG_INFO(...) (src/llama-impl.h:28) so activation lines are always visible at default -lv 3.
- **Observable opt-in activation:** When LLAMA_EXPERT_PRELOAD=1 is set, emit one startup LLAMA_LOG_INFO("expert_residency_preloader: active ...") marker confirming the preloader path engaged.

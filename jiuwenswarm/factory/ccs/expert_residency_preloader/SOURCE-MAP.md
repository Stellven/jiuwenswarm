# Source Map (`llama.cpp` @ `9048bad8d6e3a0f9f1726e238e451181c7e02613`)

Allowed candidate touch paths verified by `engine.build_expert_residency_preloader.verify`:

- `src/CMakeLists.txt` — register `llama-expert-preload.cpp` in the `llama` library target.
- `src/llama-expert-preload.h` / `src/llama-expert-preload.cpp` — cached `LLAMA_EXPERT_PRELOAD` gate, `N-ranking` parser/validator, bounded slot-share calculator, and INFO telemetry markers.
- `src/llama-moe-cache.h` / `src/llama-moe-cache.cpp` / `src/llama-expert-weight-cache.h` / `src/llama-expert-weight-cache.cpp` — expose unleased pre-generation slot seeding and `warming_headroom_slots` reservation without altering lease-count invariants.
- `src/llama-context.h` / `src/llama-context.cpp` — invoke startup pre-generation seeding when `LLAMA_EXPERT_PRELOAD=1` and log exit stats.
- `tools/server/server-context.cpp` — optional startup readiness hook before serving cold-start requests (`O17`).

Router, sampling, tokenizer, and quantization kernels must remain untouched.

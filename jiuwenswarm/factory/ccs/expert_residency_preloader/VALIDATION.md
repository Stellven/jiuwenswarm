# Validation Checklist

`engine.build_expert_residency_preloader.verify` executes six deterministic checks over an owned checkout and candidate diff:

1. `patch_scope`: `git apply --check` succeeds cleanly and every modified/added path belongs to `SOURCE-MAP.md`.
2. `env_gate_default_off`: `LLAMA_EXPERT_PRELOAD` (or custom `env_gate`) is checked against literal `"1"`, and unset-gate execution emits zero `expert_residency_preloader:` log lines.
3. `activation_markers`: Added code emits `expert_residency_preloader: active`, `expert_residency_preloader: inactive (`, and `expert_residency_preloader: stats`.
4. `n_ranking_validation`: Added code parses/validates offline `N-ranking` (`LLAMA_EXPERT_PRELOAD_RANKING`, `layer`, `expert_id`, `frequency` bounds).
5. `slot_arbitration_and_lease_guard`: Added code enforces `max_preload_share` (`LLAMA_EXPERT_PRELOAD_MAX_SHARE` / `warming_headroom_slots`) and checks `lease` count before slot replacement (`O10`, `O20`).
6. `new_files_syntax`: Compiles standalone new `.h`/`.cpp` files with `-fsyntax-only -std=c++17` when a C++ compiler is available (or verifies balanced preprocessor/brace structure).

# MiMo MoE Specialist Checker Rules

When verifying a candidate patch produced under `mimo.moe_specialist`:

1. Run `mimo.moe_specialist.verify` on the candidate checkout (or explicit `diff_path`).
2. Confirm the diff is non-empty, applies cleanly to `HEAD` via `git apply --check`, and touches only bounded regular UTF-8 source files with no conflict markers or syntax corruption.
3. Confirm the touched files or added hunks target valid MiMo MoE routing, residency, KV cache, or grouped-expert symbols/paths (`src/`, `ggml/`).
4. Record `done: false` if any mandatory check reports `status: fail`.

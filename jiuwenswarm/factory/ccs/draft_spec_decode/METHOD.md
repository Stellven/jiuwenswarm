# Method: Configure & Validate Draft-Model Speculative Decoding

1. Verify `compute_traits` includes `C:mamba_rollback`.
2. Validate `draft_model_path` (non-empty, no leading `-`, no NUL or whitespace), `1 <= draft_max <= 12`, and positive VRAM sizes fitting the canonical target ceiling.
3. Emit deterministic `launch_flags` and `env_flags` (`LLAMA_M6_MAMBA_SPEC=1`, `LLAMA_DRAFT_SPEC_ROLLBACK=1`).

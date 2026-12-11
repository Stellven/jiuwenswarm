# Method: Configure & Validate Draft-Model Speculative Decoding

1. Verify the candidate compute stack advertises `C:mamba_rollback` (blocking illegal pairings pre-build).
2. Check combined target + draft VRAM fits within the target hardware VRAM ceiling.
3. Emit deterministic `launch_flags` (`--model-draft`, `--draft-max`, `--draft-min`, `--draft-p-min`) and
   `env_flags` (`LLAMA_M6_MAMBA_SPEC=1`, `LLAMA_DRAFT_SPEC_ROLLBACK=1`) plus expected accepted-length multiplier.

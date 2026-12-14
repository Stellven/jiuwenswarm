# Checker: Verify Draft Speculative Decode Safety Invariants

1. Reject any plan missing `C:mamba_rollback` in `compute_traits`.
2. Verify `runtime_option.total_vram_mib == total_vram_mib` and fits canonical target VRAM ceiling.
3. Validate exact argv structure (`--model-draft <safe_path>`, `--draft-max <1..12>`) and both `LLAMA_M6_MAMBA_SPEC=1` and `LLAMA_DRAFT_SPEC_ROLLBACK=1`.

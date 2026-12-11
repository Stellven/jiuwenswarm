# Checker: Verify Draft Speculative Decode Safety Invariants

1. Reject any plan missing `C:mamba_rollback` in `compute_traits` (prevents silent hybrid Mamba2 parity corruption).
2. Enforce `1 <= draft_max <= 12` and `total_vram_mib <= vram_limit_mib`.

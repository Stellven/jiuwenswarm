# Draft-Model / EAGLE Speculative Decoding with Mamba2 Rollback (v1.0.0)

Runtime builder/configurator CC that pairs a compact draft model (`--model-draft`) or EAGLE head
with exact Mamba2 recurrent-state rollback (`requires_traits: ["C:mamba_rollback"]`) so single-request
decode verifies K=4..6 draft tokens per target forward pass — increasing arithmetic intensity I/I*
horizontally on the Roofline even for non-repetitive prose and reasoning prompts.

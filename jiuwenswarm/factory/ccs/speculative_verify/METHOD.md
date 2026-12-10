# Draftless Speculative Decode + batch=2..8 mmq-few Verification (DGX Spark GB10)

- Single-token decode is strictly memory-bandwidth-bound at 273 GB/s on GB10.
- Verifying K=3..4 draft tokens (
gram-cache / MTP) in one batch amortizes shared dense weights (read once) and merges overlapping top-k expert reads across tokens via mmq-few MUL_MAT_ID (1.5-2.0x effective decode tok/s on Uniform IQ2_XS 94.04 GB).
- Preserve exact greedy verification parity (never relax target-model acceptance check).
- Guard behind LLAMA_SPEC_VERIFY=1 and emit LLAMA_LOG_INFO("speculative_verify: active ...") at -lv 3.

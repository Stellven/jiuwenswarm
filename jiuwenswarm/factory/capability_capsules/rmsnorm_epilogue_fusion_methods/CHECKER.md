# Ada sm_89 Norm, Projection and Argmax Fusion

Compare Q8_1 blocks, projection/residual outputs and exact greedy token IDs with stock. Include ties and fallback cases, exercise guarded paths, and retain copy byte counts and TTFT. Use `verify_op_delta` to compare both the targeted operations and untouched operations from full CUDA captures. Record removed D2H bytes separately from kernel time.

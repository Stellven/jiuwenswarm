# profiler.cuda_op_timer

Use a llama.cpp binary built with CUDA event instrumentation. Keep the binary, model and library snapshot pinned. Run one ten-token request after startup. Rank the incremental decode events by GPU microseconds per token and retain the full trace. Use the rank and shapes to prioritize source work. CUDA Graph is disabled during the probe, so quote throughput only from ordinary benchmark runs.

- `profile_decode` Run an isolated CUDA-event probe and return hot operations.
- `parse_profile` Extract ranked GPU microseconds per incremental token.

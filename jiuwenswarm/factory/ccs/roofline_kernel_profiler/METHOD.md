# Method: Profile Decode & Classify Roofline Bottleneck

1. Call `profile_decode` with `target_profile`, `measured_tok_s`, `active_bytes_gb`, and optional `arithmetic_intensity_ratio`.
2. Compute `achieved_bw_gb_s`, `bw_utilization`, `ideal_bw_ms`, and `launch_overhead_ms` against the canonical hardware profile.
3. Return `profile` and `recommended_ccs` for Scheduler + RSI prioritization.

Set `kernel_profile: true` or `profile_tier` to `tier3a`, `tier3b` or `auto`
on a Lab comparison plan or measurement request. The default `none` keeps
screening on the ordinary timing path. The Lab report attaches
`kernel-profile.json` beside its other evidence. Pass that document as
`kernel_profile` to the Roofline CC or to the matrix Scheduler. The Scheduler
also accepts `kernel_profile_path`.

Use `provenance.timing_source` to interpret the top 15 rows. Nsight Systems
scopes kernels and CUDA launch API time to the incremental decode window.
An instrumented llama.cpp binary can report per-op CUDA-event timings. A stock
binary can supply decode and GPU-placement observations for GGUF-based per-op
estimates. Nsight Compute can sample DRAM counters when permitted, weighting
those samples with the decode trace. A missing field value is represented by
`null`. Each row's estimated DRAM bytes cover the same token window as its
total microseconds. Concurrent CUDA kernels can overlap in the decode window.

Use `recommended_cc_targets` to identify slots for the next Lab experiment.
The reported measurements remain tied to the current workload and engine.

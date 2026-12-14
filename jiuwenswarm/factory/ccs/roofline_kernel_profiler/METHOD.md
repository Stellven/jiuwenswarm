# Method: Profile Decode & Classify Roofline Bottleneck

1. Call `profile_decode` with `target_profile`, `measured_tok_s`, `active_bytes_gb`, and optional `arithmetic_intensity_ratio`.
2. Compute `achieved_bw_gb_s`, `bw_utilization`, `ideal_bw_ms`, and `launch_overhead_ms` against the canonical hardware profile.
3. Return `profile` and `recommended_ccs` for Scheduler + RSI prioritization.

With v1.1, pass the decoded `kernel_profile` together with the independently pinned `profile_context`.
A mismatched identity fails verification. `top_5_bottleneck_kernels` uses GPU time in the decode window.
`launch_overhead_ms` is exposed launch API time per step and can be null. The former bandwidth residual
is retained as `modeled_launch_overhead_ms`. Only a verified complete counter step can replace modeled
bandwidth and intensity. Keep measured throughput from the original uninstrumented pass.

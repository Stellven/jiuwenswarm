# Method: Profile Decode & Classify Roofline Bottleneck

1. Call `profile_decode` with `target_profile`, `measured_tok_s`, `active_bytes_gb`, and optional `arithmetic_intensity_ratio`.
2. Compute `achieved_bw_gb_s`, `bw_utilization`, `ideal_bw_ms`, and `launch_overhead_ms` against the canonical hardware profile.
3. Return `profile` and `recommended_ccs` for Scheduler + RSI prioritization.

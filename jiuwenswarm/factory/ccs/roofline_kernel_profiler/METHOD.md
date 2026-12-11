# Method: Profile Decode & Classify Roofline Bottleneck

1. Call `profile_decode` with `target_profile`, `measured_tok_s`, `active_bytes_gb`, and optional `ncu_report_path` or `layer_count`.
2. Compute `achieved_bw_gb_s = measured_tok_s * active_bytes_gb`, `bw_utilization = achieved_bw_gb_s / peak_bw_gb_s`,
   `ideal_bw_ms = (active_bytes_gb / peak_bw_gb_s) * 1000.0`, and `launch_overhead_ms = max(0.0, (1000.0 / measured_tok_s) - ideal_bw_ms)`.
3. Recommend the top follow-up CC families (`backend.build_between_kernel_fuser`, `backend.build_moe_block_fuser`, or `runtime.build_draft_spec_decode`).

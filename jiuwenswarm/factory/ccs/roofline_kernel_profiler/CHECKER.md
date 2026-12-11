# Checker: Verify Roofline Profile Integrity

Validate that `achieved_bw_gb_s` is strictly positive and does not exceed `peak_bw_gb_s * 1.15`
(allowing cache-resident bursts), `bottleneck_class` is in `{launch_overhead, memory_bandwidth, compute}`,
and `recommended_ccs` is non-empty.

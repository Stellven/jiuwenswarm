# Checker: Verify Roofline Profile Integrity

Validate that `peak_bw_gb_s` and `achieved_bw_gb_s` are strictly positive numbers,
`achieved_bw_gb_s <= peak_bw_gb_s * 1.15`, `bottleneck_class` is in `{launch_overhead, memory_bandwidth, compute}`,
and `recommended_ccs` is a non-empty list of strings.

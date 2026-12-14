# Roofline Kernel Profiler (v1.1.0)

Profiles a compiled inference engine (`llama-server`) against its canonical target `HardwareProfile`
(peak GDDR6X/HBM bandwidth & VRAM) and classifies the primary decode bottleneck:
- `launch_overhead` (achieved bandwidth < 45% of peak while I/I* < 1.0)
- `memory_bandwidth` (achieved bandwidth >= 45% of peak while I/I* < 1.0)
- `compute` (arithmetic intensity I/I* >= 1.0)

For Tier 3 comparisons pass a verified `kernel_profile` and the expected `profile_context`.
The measured bandwidth and arithmetic intensity fields change their source when corresponding
evidence is complete. Bottleneck classification remains a heuristic. The uninstrumented rate is authoritative.

Returns pure structured JSON telemetry (`profile`, `recommended_ccs`) with zero host file writes.

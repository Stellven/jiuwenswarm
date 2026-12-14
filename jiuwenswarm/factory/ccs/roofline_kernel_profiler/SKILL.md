# Roofline Kernel Profiler (v1.0.0)

Profiles a compiled inference engine (`llama-server`) against its canonical target `HardwareProfile`
(peak GDDR6X/HBM bandwidth & VRAM) and classifies the primary decode bottleneck:
- `launch_overhead` (achieved bandwidth < 45% of peak while I/I* < 1.0)
- `memory_bandwidth` (achieved bandwidth >= 45% of peak while I/I* < 1.0)
- `compute` (arithmetic intensity I/I* >= 1.0)

Returns pure structured JSON telemetry (`profile`, `recommended_ccs`) with zero host file writes.

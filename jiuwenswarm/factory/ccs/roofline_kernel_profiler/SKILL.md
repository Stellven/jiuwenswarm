# Roofline Kernel Profiler (v1.0.0)

Profiles a compiled inference engine (`llama-server`) against its target `HardwareProfile`
(peak GDDR6X/HBM bandwidth & VRAM) and classifies the primary decode bottleneck:
- `launch_overhead` (achieved bandwidth < 45% of peak while active bytes/tok is small — e.g. Q2_K micro-kernels)
- `memory_bandwidth` (achieved bandwidth >= 45% of peak and arithmetic intensity I/I* < 1.0)
- `compute` (arithmetic intensity I/I* >= 1.0)

Emits structured JSON telemetry (`roofline-profile.json`) for Scheduler + RSI prioritization.

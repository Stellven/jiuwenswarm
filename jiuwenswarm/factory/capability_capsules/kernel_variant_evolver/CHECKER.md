# Profiler-Guided Kernel Co-Design

Use `verify_op_delta` with `before` and `after` JSON objects or local capture paths. Identify `targets` and optional fused `replacements` by exact `op` and `shape`. Use full captures from `cuda_op_timer/run.py … --full` for qualification, including removed rows. Require a strict decrease for the target group and zero unrelated regressions by default. Compare the same workload, token count, GPU and launch settings. Repeat on both cards and retain raw captures, hit counters, binary digests and exact greedy parity evidence.

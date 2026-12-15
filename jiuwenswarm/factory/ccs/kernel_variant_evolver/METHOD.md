# Profiler-Guided Kernel Co-Design

Use `analyze_profile` on `op_profile_sm89.json`. Rank by GPU microseconds per token, then identify which timing rows mark completed fusions, partial fusions, or separate dispatches. Inspect exact CUDA identifiers with `locate_anchors`, which returns file digests and matching lines in the candidate checkout.

Trace producers, consumers, side exits, and layout guards before choosing a boundary. Measure whether launch overhead, traffic, occupancy, or synchronization dominates. Co-design execution geometry and memory layout for the measured shapes, retain the stock path for unmatched layouts, and instrument entry to prove the candidate executes. Build the actual CUDA object for sm_89 and test fast path and fallback against the same reference.

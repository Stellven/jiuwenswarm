# Profiler-Guided Kernel Co-Design

Use `analyze_profile` on `op_profile_sm89.json`. Rank by GPU microseconds per token, then identify which timing rows mark completed fusions, partial fusions, or separate dispatches. Inspect exact CUDA identifiers with `locate_anchors`, which returns file digests and matching lines in the candidate checkout.

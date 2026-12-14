# Ada sm_89 Warp-Cooperative MoE Routing

Capture unfused and fused indices and weights keyed by workload, layer and token position. `verify_router_equivalence` requires the same ordered six indices, distinct expert IDs in [0, 64), finite weights and elementwise agreement with the unfused normalized output. Include ties, small margins, clamp boundary and fallback shapes. Use `verify_op_delta` with the router GEMV and the full softmax/top-k chain as targets, then require exact end-to-end greedy parity on both GPUs.

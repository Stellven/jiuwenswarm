# Ada sm_89 Warp-Cooperative MoE Routing

Inspect ranks 6 and 9 (314.5 μs/token in the initial capture). Trace the 64-output router GEMV into softmax, ordered top-6, gather, sum, clamp and division. Use `locate_router_hooks` to find current dispatch and fallback sites.

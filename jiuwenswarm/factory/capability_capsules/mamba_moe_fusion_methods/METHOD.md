# Granite Mamba and MoE Fusion

Use `locate_hooks` to find the implemented Granite matvec, fused norm, routing and CUDA graph hooks at the pinned revision.

Trace recurrent state, expert gather and residual consumers. For Mamba decode, preserve update order and state ownership through speculative rejection and graph replay. For MoE, trace routed and shared accumulators to their join. Fuse a producer and its consumer only when neither intermediate is observed elsewhere and the current stream, aliasing and quantized layout constraints are satisfied. Derive launch geometry from participating lanes and memory traffic. Preserve fallback for unsupported inputs and validate its routing explicitly.

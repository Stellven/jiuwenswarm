# Mamba2 block integration

Use [METHOD.md](METHOD.md) and `locate_hooks` to map the target's convolution, scan, state stores and gated norm. Treat both persistent caches as outputs. Verify safe graph replay and match exact greedy token IDs and subsequent state against stock. Record the covered layers from the target graph, including all 36 on Granite-4.0-H-Tiny.

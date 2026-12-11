# Mamba2 SSM acceptance

- Run `verify` against the task-pinned base and candidate checkout. Inspect the actual eligible dispatch from convolution through gated normalization and confirm both cache writes are retained with the right sequence and layout. Check the admitted layer inventory against the target model.
- Require the INFO marker only on gate value `1` with an eligible graph. Exercise unset, `0`, invalid, unsupported shape and multi-token fallback. Compare convolution history, scan state and gated outputs after successive steps and reuse/reset against stock using the task-pinned numerical tolerances.
- Require exact greedy token IDs and lengths against same-model, same-quant stock on every pinned prompt. Require successful CUDA Graph capture and repeated replay with stable state updates. Compare eager results and check capture is still enabled and executable reuse survives ordinary decode.
- Record pinned model and binary digests, device, graph settings and measured stock/candidate decode rate. Check the target prefill and memory obligations with the task's own measurements.

# MoE FFN acceptance

- Run `verify` against the task-pinned base and candidate checkout. A source pass covers basic diff checks, a literal opt-in comparison and an INFO marker. Inspect that the actual matched dispatch owns the whole RMSNorm-to-residual region and cannot skip any value with a live consumer.
- Require gate unset, `0`, invalid value, and ineligible graph cases to use stock dispatch and omit the marker. Require the enabled eligible case to show the marker and engage the replacement. Check routing IDs exactly, including ties, and compare selected weights and block outputs using the task-pinned numerical tolerances.
- Require exact greedy token IDs and lengths against same-model, same-quant stock for every pinned prompt. Require capture and repeated graph replay with the gate enabled, including the engine's supported graph-key changes. Compare capture/replay with eager generation and check for silent graph disablement or repeated recapture.
- Read the matched stock/candidate decode receipts on each claimed GPU and include prefill, memory and batch limits under the task contract. Report unexercised GPU or graph modes as unqualified.

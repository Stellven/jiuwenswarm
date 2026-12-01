# factory.methodology_out_of_core checker

**Job:** Produce an evidence-linked protocol for comparing first and repeat requests when the full model cannot be kept resident.

**Rules:**

1. Identify the returned cache_protocol analysis and distinguish first request after initialization from the fixed repeat phase. Check the proposed arms preserve tokenizer, prompt, seed, output cap and full-expert configuration.
2. Check the protocol identifies cache and prefix controls, process restarts, headroom, phased I/O, observer overhead and counterbalanced order. Label physical coldness as unknown unless actually measured.

**Planted faults:**

- Describe the first request after restart as proof of cold SSD. Rule 2 catches the unsupported inference.
- Change the repeated prompt or enable prefix reuse in one arm. Rules 1 and 2 catch the confound.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

The native `check` tool takes `operation`, the original actor inputs (`source`), and the complete output ports (`product`). Recompute the proposal or analysis from the original task-scoped report records. Supported capsule checks are `cache_protocol` (`cache_controls`).

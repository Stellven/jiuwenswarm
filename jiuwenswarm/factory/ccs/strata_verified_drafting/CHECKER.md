# engine.strata_verified_drafting checker

**Job:** Produce a candidate Strata profile with only its native verified-drafting switch changed.

**Rules:**

1. Match the returned change record and its input/output hashes to the two profiles. Diff the argv and require the claimed change between --dspark none and on, with the confidence setting unchanged.
2. Check model and runtime configuration preserved in the profiles, including full-six experts, the static expert cache and disabled prefix reuse. A profile transform receipt establishes the switch change; any claim of live drafting needs actual offered and accepted draft evidence.

**Planted faults:**

- Substitute auto for the explicit none baseline. Rule 1 rejects the different setup.
- Enable prefix reuse in the treatment as well. Rule 2 catches the extra change.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

The native `check` tool takes `operation`, the original actor inputs (`source`), and the complete output ports (`product`). Rebuild the change and both digests from the baseline profile and requested switch. Supported capsule checks are `apply` (`single_drafting_change`).

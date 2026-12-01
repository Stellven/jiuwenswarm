# factory.inference_lab checker

**Job:** Produce the requested scoped experiment analysis, candidate profile or durable lab-cycle evidence.

**Rules:**

1. For an analysis or proposal match the returned analysis or observation with the retained report IDs, claim scope and missing evidence. For an applied profile compare the baseline and candidate fields to the single requested prefill or drafting change.
2. For an executed cycle trace the selection through its owned child attempt to the collected evidence. Preserve failed or partial results and distinguish a saved profile qualification from observed engine activation. Check verify rows against the declared development suites.

**Planted faults:**

- Claim runtime engagement from a successful profile-only qualification. Rule 2 requires child-run evidence.
- Alter expert routing as well as the requested prefill setting. Rule 1 compares the profiles.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

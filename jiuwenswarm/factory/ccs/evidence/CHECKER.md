# factory.evidence checker

**Job:** Retrieve or publish the requested task evidence or work-graph revision with its identity and scope intact.

**Rules:**

1. For a read or query check the returned record IDs, task scope and bounded preview or cursor. For publication match the stored payload to the observation, artifact or decision revision returned by the operation.
2. For graph operations match the plan and ready frontier to the returned revision and dependencies. A patch must cite its published decision and advance from its expected revision; a proposed node has no execution receipt.

**Planted faults:**

- Present a record from a different unauthorized task as the requested observation. Rule 1 catches it.
- Report a stale graph patch as applied at the latest revision. Rule 2 compares the expected and resulting revisions.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

The native `check` tool takes `operation`, the original actor inputs (`source`), and the complete output ports (`product`). Check a read, query or graph revision against the authorized task store. Supported capsule checks are `read` (`scoped_record`), `query` (`scoped_query`), `plan_get` (`graph_revision`).

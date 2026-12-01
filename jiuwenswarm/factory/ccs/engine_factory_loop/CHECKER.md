# factory.engine_factory_loop checker

**Job:** Advance the selected experiment through its authorized lifecycle while preserving the durable cycle and evidence.

**Rules:**

1. For a preparation or selection, trace the frozen experiment or template, hypothesis, evidence IDs and reservation to the returned record. Selection must charge the cycle once.
2. For execution or collection, reconcile the child task, build if needed and durable attempt with the same cycle. Replay must refer to the same attempt, and a failed child must remain identifiable in the collection. Abandonment applies only before submission.

**Planted faults:**

- Create a new child attempt on acknowledgement replay. Rule 2 catches the second identity.
- Return the budget of an abandoned cycle as unspent. Rule 1 checks its recorded reservation.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

The native `check` tool takes `operation`, the original actor inputs (`source`), and the complete output ports (`product`). Check the returned cycle against the immutable host lifecycle event. Supported capsule checks are `select` (`cycle_identity`), `execute` (`cycle_identity`), `collect` (`cycle_identity`), `abandon` (`cycle_identity`).

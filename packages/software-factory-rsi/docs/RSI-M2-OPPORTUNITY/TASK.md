# RSI-M2-OPPORTUNITY

The RSI package maintainer owns the host assessment command and its assessment records. The Factory owns scheduler data and run decisions. The Lab owns report measurements and checks. The operator approves the development run scope, target source revision and paths, comparison conditions, reproduction inputs, and cost bounds. The controller owns read readiness, autonomy, the human budget, and the opportunity-opening decision.

**RSI-M2-IF-OPPORTUNITY@r1** connects the host review and PR04 observer receipts to M2's read-only trace and the RSI controller. The review format is `software-factory-rsi/m2-opportunity-review/1` and uses the [reviewed TTFT mapping](../../integrations/m2/ttft.md). Source inspection uses immutable Git objects from the operator-approved commit. Evidence of what a specific run chose requires verified runtime lineage. The command writes assessment state only to the RSI-owned controller workspace.

See the [acceptance criteria](../../specs/rsi-m2-opportunity/spec.md), [implementation plan](../../specs/rsi-m2-opportunity/plan.md) and [verification](../../specs/rsi-m2-opportunity/tasks.md).

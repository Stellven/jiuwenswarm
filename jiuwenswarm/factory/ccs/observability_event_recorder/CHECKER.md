# observability.build_runtime_event_recorder capsule checker

**Job:** Record routed dispatch events with enough identity and loss accounting to reconcile them to the observed run.

**Rules:**

1. Require the candidate's verify receipt for patch scope, default-off gate and marker signatures. Compare matched stock, unset and enabled outputs for parity.
2. For activation require one active and one exit stats marker in the enabled log and silence with the gate unset. Match event keys to the independent microbatch/layer manifest. Reconcile written and dropped events with the terminal summary, including the bounded loss case.

**Planted faults:**

- Duplicate an event for one layer while omitting another. Rule 2 and check_jsonl.py catch the repeated key.
- Lose events while reporting zero drops. Rule 2 fails the count reconciliation.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

**Mechanical evidence.** Use `verify` for scope, default-off gate and source marker signatures.
Run `check_markers.py LOG --expect active` and `check_jsonl.py TRACE MANIFEST --stats-log LOG`
on the enabled run. `exit_loss_accounting` rejects an exit line whose written or lost count differs
from the manifest-checked trace, including zero loss claimed for a lossy trace.

**Checker-agent rules.** Confirm the log and manifest are from the matched candidate run, and
confirm stock/unset/enabled greedy parity and unset silence. If a change adds provider joins,
plant a completion from a replaced slot and compare the generation against the raw provider key.
Check provider field units and bound order claims by clock uncertainty when those claims apply.

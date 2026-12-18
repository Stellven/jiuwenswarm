# Software Factory RSI tasks

[RSI-M2-REPRODUCTION](RSI-M2-REPRODUCTION/TASK.md) also owns the #239 handoff from one verified engine report to a Factory improvement proposal. The Lab Manager retains report custody and the PC controller owns case recovery.

| Task | Source and scope | Dependencies |
| --- | --- | --- |
| [RSI-CORE](RSI-CORE/TASK.md) | Package the third-draft policy and standalone controller for M2. [Scope](../01-scope.md), [Planner changes](../05-changes.md), [memory](../09-rsi-memory.md). | Node.js 24 or later |
| [RSI-M2-TRACE](RSI-M2-TRACE/TASK.md) | Trace a Factory run to its sealed releases, Lab measurements and evidence. | M2 Factory records, Python 3.9 or later |
| [RSI-DIAGNOSIS-LOOKUP](RSI-DIAGNOSIS-LOOKUP/TASK.md) | Retrieve cited prior findings for a selected M2 report cell. | M2 trace adapter, SQLite FTS5 |
| [RSI-M2-OBSERVER](RSI-M2-OBSERVER/TASK.md) | Continuously discover reports ingested by the demo Studio scheduler and retain an RSI receipt across restarts. | M2 trace adapter, Studio scheduler volume, Node 24 and Python |
| [RSI-M2-OPPORTUNITY](RSI-M2-OPPORTUNITY/TASK.md) | Assess comparable finished M2 development runs, open opportunities through the controller, and inspect a selected target at an approved Factory commit. [Evidence and triggers](../02-evidence-and-triggers.md), [diagnosis](../03-diagnosis.md), [onboarding](../07-onboarding.md). | M2 trace and observer receipts, reviewed development scope and TTFT mapping, human budget, local Git commit |
| [RSI-M2-REPRODUCTION](RSI-M2-REPRODUCTION/TASK.md) | Request and recover a frozen metric reproduction through M2 Lab Manager under [experiment policy](../04-experiments.md). | Reviewed opportunity, human budget, PR04 receipt, authorized PC producer and Lab agent |
| [RSI-PLANNER-ADMISSION](RSI-PLANNER-ADMISSION/TASK.md) | Admit planner compiler revisions using scheduler corrections and the Factory graph verifier. Route Scheduler implementation findings to a separate non-activating owner trial and send cited capsule faults to the enrolled Factory socket (#122, RSI-IF-SCHEDULER-CHANGE@r2). | Linux Factory host, scoped RSI service, original planner inputs and a control case |
| [RSI-CC-REQUESTS](RSI-CC-REQUESTS/TASK.md) | Submit a new capsule request, a behavioral repair, or an exact patch from an RSI finding. | Enrolled Factory task and node, Scheduler admission, CC Factory and CCv2 host |
| [RSI-PREDICTION](RSI-PREDICTION/TASK.md) | Generate a bounded prediction CC from released observations. Compare the frozen candidate on archived campaigns with equal warm-ups and pick budgets. Select an approved method at each isolated runtime boundary, then reserve an untested recipe and replay its decision after live UC6. | Frozen candidate schema, approved policy, verified Lab receipt and UC6 handoff |

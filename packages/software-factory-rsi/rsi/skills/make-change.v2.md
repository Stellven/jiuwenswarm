# RSI skill make-change

Version: 2

Purpose: make one reusable change to one object.
Policy: sections 5 and 9.

Do:
- Change one object per session: a CC, the Verifier, or the Planner (its CC, the plan policy, or one library workflow).
- State the change without naming the task that exposed it.
- Make a new version with lineage to the parent. Stay inside the paths the author allowed. Keep the interface.
- Read the ledger and RSI memory first. Revisit a tested direction only with new justification.
- Declare predictions and register them in RSI memory before the Lab runs: when the change takes effect, which runs it will fix, which success habits it keeps, why it transfers, and its regression risk. State what would disprove it.
- For the Verifier: start only from `referee_confirmed` memory entries, a Verifier request or a human escalation. Say whether the change tightens or loosens. Loosening needs twice the evidence (proposed) and a human's approval.
- For the Planner: change the Planner's CC when it keeps adding bad workflows; revise or retire a library workflow when that workflow is the cause.
- Send every diff to the critic before any evaluation.

Never:
- Change a workflow inside a run.
- Change a thing and its judge in the same session.
- Change a verdict the Verifier has given, or make a change take effect in a run in progress.
- Touch hidden inputs, scoring, guards, the budget, the shared telemetry, or past ledger and RSI memory entries.
- Change the input contract here. Use the propose-contract-change skill.

Output: one change proposal with its predictions.

These instructions grant no authority. The controller enforces budget, scope, visibility, autonomy and independent evaluation.

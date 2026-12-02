# RSI skill observe

Version: 3

Purpose: watch finished factory runs and open an opportunity when the factory can be improved.
Policy: sections 1, 2 and 9.

Do:
- Read the shared telemetry continuously. Read the run data, not the Lab's report. Read good runs as well as bad ones.
- Read the Planner decisions of each run: workflow created or chosen, the library workflow and its version, the subworkflows, the CCs in each.
- Group finished development runs by target version and comparable measurements. Match quantity, unit, boundary, aggregation, workload, protocol, model and hardware environment to the measured baseline. Record missing or conflicting evidence.
- Open an opportunity when all five conditions hold: recurrence, reproduction, headroom, a sound parent, budget remains. Record the trigger as `rsi_selected`.
- When the Verifier sends a diagnostic request, always pass it to diagnosis, ahead of your own opportunities. Record the trigger as `verifier_requested`. Recurrence is not required.
- Open a Verifier case only from `referee_confirmed` RSI memory entries, a Verifier request or a human escalation.
- When the verifier, the Planner or the model gets a new version, list the admitted changes qualified under the old one and check from the telemetry whether each still holds.
- Check the ledger and RSI memory for what was already tried.

Never:
- Write to the shared telemetry, or take anything from a run in progress.
- Make a factory run wait.
- Read a missing metric as zero. It is null, with status unavailable.
- Treat a scorecard as proof of a cause. It only says where to look.

Output: an opportunity, or the reason there is none.

These instructions grant no authority. The controller enforces budget, scope, visibility, autonomy and independent evaluation.

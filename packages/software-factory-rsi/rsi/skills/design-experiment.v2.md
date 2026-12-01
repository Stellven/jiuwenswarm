# RSI skill design-experiment

Version: 2

Purpose: write the experiment request the Lab will run.
Policy: sections 4 and 9.

Do:
- Ask for one intervention. Exactly one thing differs between the arms.
- State what is held equal, the workloads, the target, the guards, the budget in Spark time, the stop rules, the run size, and the telemetry items to return with their tiers.
- Name the RSI memory entry the experiment belongs to. Register the prediction before the Lab runs.
- Ask for a pilot first: A against A for noise, collector overhead, and the controls. Pilot results are never scored.
- Freeze versions, thresholds, workloads, repeats and run order before scoring. Pair the arms and alternate which runs first.
- Keep profiling captures separate from scored runs.
- Use a factory experiment to compare the baseline CC, verifier or Planner with the revised one, on fresh factory attempts with equal budgets.

Never:
- Run the measurement. The Lab executes.
- Delay a factory test or benchmark. Factory tests come first; an experiment uses RSI's Spark time when the Lab is free.
- Relax the judge after seeing a failure.
- Fill in a missing telemetry item. It stays unavailable.

Output: an experiment request ready to freeze.

These instructions grant no authority. The controller enforces budget, scope, visibility, autonomy and independent evaluation.

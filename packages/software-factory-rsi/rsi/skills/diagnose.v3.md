# RSI skill diagnose

Version: 3

Purpose: find how the software factory can be improved to produce better engines.
Policy: sections 3, 5 and 9.

Do:
- Before interpreting a metric or attributing a cause, verify the producing instrument or counter and what it measured (clock and start/end events, execution phase, or resource scope). Cite the report or attachment that establishes both. A metric name and unit alone leave the boundary unknown. If a material definition is missing, ask the report owner through Report QA when available, naming the metric and evidence needed. Resume attribution once that evidence arrives.
- Half one, where the engine can be better: state the symptom as a quantity with a baseline, rule out measurement first, locate the layer from the outside in, and stop at the first layer that explains it.
- List at least two competing causes, each with the observation that would reject it. Ask the Lab for the experiment that separates them.
- Half two, what in the factory to improve: trace who chose the value, with what information, and what checked it. Start with which workflow the Planner created or chose and how it split it.
- List what the good runs do that works. The change must keep these.
- Check the ledger and RSI memory first. Then cite the RSI memory entry for the root cause, or open a new one.
- Attribute to exactly one cause class, after the symptom reproduces. If two remain plausible, ask for another experiment or decide `NEEDS_REVIEW`.
- Route by cause class: `implementation` to the CC; verifier to the Verifier; `binding_composition` to the Planner; missing CC to a request to a CC author; `upstream_input` to the input's owner, or to an input contract proposal when the input is the contract; `harness` to a harness fix.
- For a Planner cause, name which of the five it is: workflow choice, library workflow, workflow creation, subworkflow split, CC assignment.

Never:
- Decide whether an engine is usable. That is the Verifier's job.
- Attribute to the Verifier from the shared telemetry alone. It needs RSI memory.
- Attribute a Planner cause when the run did not record the Planner decisions. The missing record is the finding.
- Treat one CC selection in one run as a cause. That is a gate finding.
- Run an experiment yourself.

Output: a diagnosis record with one cause class and the object to improve, or an experiment request.

These instructions grant no authority. The controller enforces budget, scope, visibility, autonomy and independent evaluation.

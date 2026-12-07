# 2. Evidence and triggers

## The shared telemetry

The Lab tests and benchmarks every engine the factory builds. It has two outputs, and they go to different places.

| Output | Goes to | Used for |
|---|---|---|
| The report | The Verifier | The pass or fail verdict on the engine |
| The run data | The shared telemetry | RSI's diagnostics |

RSI works from the run data, not from the report. The report is a judgment for the factory. A diagnosis needs the measurements behind it.

Rules for the shared telemetry:

- **The factory writes, RSI reads.** The Lab and the factory write it. RSI cannot write, correct or delete an entry.
- **Append only.** An entry is never edited. A correction is a new entry.
- **Every run, pass or fail.** Run data is kept for engines the Verifier failed as well as for those it passed.
- **Planner decisions are run data.** Each run records whether its workflow was created by the Planner or chosen from the library (the factory's `plan_source` is the nearest existing field), the library workflow and its version if chosen, the subworkflows, and the CCs that ran in each. Without this a Planner cause cannot be told from a CC cause (section 3).
- **Factory runs and experiments are kept apart.** Data from an experiment RSI requested is tagged with its request and is never counted as a factory run (section 4).
- **No hidden-input detail.** Nothing the custodian holds enters the shared telemetry (section 6).

## What the orchestrator reads

It reads records that runs already produce. It does not instrument a live run and does not influence one.

| Evidence | Record | What it tells RSI |
|---|---|---|
| Engine measurements and profiles | Lab evidence bundle; engine `evidence` linked to an image digest and a run environment record; organised per engine layer, L0 to L6 and M (see "Engine evidence by layer") | Where the engine's time and memory go, layer by layer |
| CC health over a window | `capsule-scorecard`: `gate_pass_rate`, `median_attempts`, `next_node_acceptance_rate`, `class_counts`, `failure_reasons`, `error_fingerprints`, duration and tokens | Which CC is failing, slow or costly, and how |
| What a CC actually did | `invocation-observation` and its `trace_refs` | The steps behind one outcome |
| Declared against observed | `contract-conformance`: `undeclared`, `mismatched`, `unused` items | A CC doing more or less than it declares |
| Gate behavior | `gate-decision`, `verifier-assessment` (`findings`, `required_correction`) | What gates halt, and what they keep asking to be corrected |
| Planner decisions | Run plan; `plan_source`; the library workflow and version; the subworkflows and the CCs in each | Whether the Planner or a CC is behind an outcome |
| Engine-level outcome | Evaluation verdict against the contract; which open items were resolved and how | Whether the factory's choices met the request |

Raw traces are read through read-only trace summaries: one summary per trace, limited in length, with an exact quote and a location for every claim. A trace summary describes what happened. It does not assign blame; attribution is the orchestrator's step and needs reproduction (section 3). (RRSI)

Read good runs as well as bad ones. The best runs show the behaviors a change must not break (section 3, success habits). (RRSI)

The scorecard is reporting only. It grants no release authority and no gate reads it. RSI reads it to find where to look, never as proof of a cause.

## Engine evidence by layer

Engine evidence follows the layered view in the architecture document (`Inference-Engine-Layered-Architecture-and-Profiling-Plan-EN (2).pdf`, sections 1 to 3). The layers are a profiling view of the engine the ontology describes. They add no aspect.

| Layer | Question its telemetry answers |
|---|---|
| L0 Image and startup | How long until the image can serve, and where that time goes |
| L1 API server | How much time is spent outside the model |
| L2 Scheduler | Whether requests are queued and batched sensibly |
| L3 Generation loop | Whether the GPU is computing or waiting for the CPU |
| L4 Model execution | Which operator class takes the time, and whether the numbers are right |
| M Memory and state (cross-cutting, used by L2 to L5) | Whether it fits, and whether the caches are used |
| L5 Kernels and GPU runtime | How far each kernel is from the hardware limit |
| L6 Hardware and OS | Whether the machine is healthy, and what its measured ceiling is |

Each telemetry item has a unit, a stated meaning for an abnormal value, a tool that collects it and an image access tier. In ontology terms, an item a component can emit is an `observation_point`, its definition (unit, measured object, boundary, aggregation) is a `quantity` in the contract, and a measured value is `evidence`. The per-layer item lists are in the architecture document, section 2, and are not repeated here.

| Tier | What it means | What RSI may expect |
|---|---|---|
| T1 | Works on the image as delivered | Present in every run |
| T2 | Needs a launch option, container permission or host setting; no code change | Present only if the lab applied the launch option or permission, and only if the delivered engine exposes the item |
| T3 | Needs instrumentation in engine code | Present only from a rebuilt diagnostic image, never from the delivered image |
| CAL | Measured once per machine, not on the image | Read from that machine's calibration record |

Rules for reading engine evidence:

- **Null is not zero.** A metric that was not collected is null with status unavailable. It is never read as zero, as normal, or as the absence of a problem. This is a different rule from "missing counts as zero" in section 4, which is about a trial that returned no result.
- **Run environment record.** Every run carries one: image digest, model version, driver, CUDA and OS versions, launch options, and any setting changed for profiling. Two runs are comparable only if their records match, or the only difference is the declared intervention. A run without the record is not used for comparison.
- **Profiling locates, benchmarks size.** Official speed numbers come only from benchmark runs with no profiler attached. Profiling evidence locates a cause in a layer. Benchmark evidence gives the size of the effect. A speed read from a profiled run is not quoted as a result.
- **Read outside in.** L6 and M first, to rule out the machine and memory pressure. Then L1, L2 and L3. Then L4, and L5 only for the kernels L4 shows as dominant. Each later tool costs more and intrudes more than the one before it.
- **Results from a diagnostic image** locate causes. They are not evidence about the speed of the delivered image (section 4).

Status: the architecture document states that none of its tools has yet been run on a Spark. Which T2 items a delivered engine exposes is unknown until a run reports them.

## Signals worth an opportunity

| Signal | Reading | First suspect |
|---|---|---|
| Same contract item missed, or same quantity far from the best known, across runs | A recurring engine bottleneck | Unknown until diagnosed |
| A CC's `median_attempts` well above 1, or the same `required_correction` repeated | The gate keeps fixing the same mistake | CC |
| High `gate_pass_rate` with low `next_node_acceptance_rate` | The gate advances outputs the next node cannot use | Verifier |
| Lab result contradicts a gate verdict (advanced but fails; halted but would pass) | False pass or false fail | Verifier |
| Same `failure_reason_code` or `error_fingerprint` across tasks | A reusable defect | CC |
| Coding agents repeat the same manual steps in traces with no CC for them | No CC for the step | New CC request |
| A mechanism known in Knowledge passes its preconditions for the task but is never tried | The capability exists as knowledge only | Skill or Planner |
| Each node passes its gate but the engine misses the contract | Parts do not compose | Planner |
| The same library workflow is chosen across runs whose engines the Verifier fails | The stored workflow is bad, or the Planner chooses it where it does not fit | Planner |
| Workflows the Planner added to its library fail more often than the rest | The Planner keeps adding bad workflows | Planner: its CC, not the entries one by one |
| The same contract item is missed by every design tried, with the preconditions checked | The request may be infeasible | Input contract: a change proposed to a human |
| `infrastructure` failures dominate | Platform problem | Not RSI; report it |

Engine-level signals. The key features F1 to F7 and their pass criteria are in the architecture document, section 4.2. Per-layer detail is in its section 2. Competing causes for each pattern are in `playbooks/engine-bottlenecks.md`.

| Signal | Reading | First suspect |
|---|---|---|
| A key feature with a pass criterion (F1 starts and answers, F2 answers correct, F3 correct on long inputs, F4 results stable, F7 fits in memory) fails in runs of different tasks | A recurring engine defect in the layers that feature covers | Unknown until diagnosed. Verifier, if the gates advanced those engines |
| A reported key feature (F5 single-user speed, F6 multi-user throughput) regresses, or stays far from the best known, across runs of different tasks | A recurring engine bottleneck. F5 and F6 have no threshold in the document, so the reference is the contract quantity (`decode_rate`, `ttft`) or the best known value | Unknown until diagnosed |
| The same per-layer telemetry pattern recurs across runs: for example a high GPU idle share within a decode step (L3), queue wait high while batch rows per step stay low (L2), or a generic kernel where a specialized one was intended (L4) | The bottleneck is located in one layer. Location is not attribution | Unknown until diagnosed; the playbook gives the competing causes |
| The same observation point is unavailable across runs, so the same question cannot be answered | Evidence gap, not an engine finding | T3 item: the CC that should have provided it, or a request for a diagnostic image. T2 item: the lab did not apply the launch option or permission (`harness`), or the engine does not expose it |

## Two ways a case opens

| Way | Trigger recorded as | What happens |
|---|---|---|
| RSI's own observation | `rsi_selected` | RSI reads the shared telemetry continuously. When the conditions below hold, it opens an opportunity |
| A diagnostic request from the Verifier | `verifier_requested` | The Verifier asks RSI to diagnose something it keeps seeing and to improve the factory. RSI always diagnoses it; the recurrence condition does not apply. Whether a session follows is decided by the other conditions below |

Observation is continuous. It is not a step someone starts, and it takes nothing from a run: RSI reads what finished runs wrote.

A diagnostic request states the symptom, the runs it was seen in and what the Verifier needs to know. RSI answers with the diagnosis record (section 3) and, if a session follows, the ledger entry. The request does not make the Verifier wait. It keeps judging engines with its current version while RSI works. Template: `templates/diagnostic-request.yaml`.

A request is diagnosed ahead of the opportunities RSI selected itself (`proposed`). It does not pick the target. RSI still attributes the cause, and the answer may be that the cause is not where the Verifier expected, or not in the factory.

The Lab Manager can also ask a read-only question about measurements in a specific development report. Record this as `lab_requested` with the Factory run, native Lab request, report digest and question. One accepted report is sufficient to investigate. The orchestrator requires verified read access, an active allowance and, in Manual mode, approval for the pinned evidence. The answer is a linked advisory finding. Any subsequent RSI-selected opportunity still needs all five opening conditions below.

## When an opportunity opens

All of the following, values `proposed`:

1. **Recurrence.** The symptom appears in at least 3 runs covering at least 2 distinct tasks. One run is an anecdote and belongs to the factory. Not required for a `verifier_requested` case.
2. **Reproduction.** The symptom reproduces on approved visible inputs with the exact parent version and the frozen environment (`symptom_reproduced`). A symptom that does not reproduce is recorded with null headroom, which is not zero.
3. **Headroom.** The measured failure rate or gap of the parent is at least `headroom_minimum` from the target profile. The orchestrator does not choose that value.
4. **Parent is sound.** The parent passes its mandatory behavior on development inputs (`parent_mandatory_passed`). Headroom never waives an obligation.
5. **Budget remains.** The budget covers the diagnosis and the session, and the autonomy level allows it (sections 1 and 7). No human selects the target or approves it: RSI selects it, and the trigger is recorded as `rsi_selected`, or as `verifier_requested` when the Verifier asked.

The outcome is one of `START`, `NO_ATTEMPT`, `NEEDS_REVIEW`. `START` needs a retained diagnosis (section 3).

## Cases that open from RSI memory

Three targets do not open from the shared telemetry alone. They open from RSI memory (section 9), which holds evidence the telemetry cannot: what RSI predicted, what the referee found, and what happened to engines after they passed.

| Target | Opens when | Why not telemetry alone |
|---|---|---|
| Verifier | At least 3 `referee_confirmed` memory entries point at the same Verifier fault (`proposed`); or the Verifier sends a diagnostic request; or a human escalates | Run data is largely the Verifier's own verdicts. Judging the Verifier by them is circular |
| RSI's own skills and code | The pattern in section 8 recurs across closed sessions | The evidence of how well RSI works is its own record, not the factory's runs |
| This policy | The conditions in section 10 hold | A rule is changed on accumulated evidence, never on one run |

The Verifier's request and the human escalation are the fast path. Memory builds slowly, and a Verifier that passes bad engines must not stay broken while it does.

## Ranking open opportunities

When several are open, rank by: number of distinct tasks affected, then size of the engine-level gap against the contract, then confidence of attribution, then cost of the experiment. A cheap, well-attributed opportunity affecting many tasks goes first.

Cost of the experiment is Spark time. External API cost is zero. The architecture document gives three run sizes for one evaluation of one image (sections 4.4 and 4.5). The times are its estimates, not measured values; it expects one smoke run on a Spark to replace them.

| Run size | Spark time per evaluation of one image (document's estimate) |
|---|---|
| Smoke | ≈ 10 min |
| Standard | ≈ 1.5 h |
| Full | ≈ 5 h |

Count the time for every arm and every repeat the experiment needs (section 4). An engine experiment has two arms on one image. A factory experiment multiplies by the number of fresh factory attempts in each arm. Add the separate profiling captures, and for any T3 item the rebuild of a diagnostic image. Startup time is paid on every redeploy and is not in these figures.

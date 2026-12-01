# 3. Diagnosis: how the software factory can be improved to produce better engines

Diagnosis asks an improvement question. Deciding whether an engine is wrong is the Verifier's job (section 1). RSI asks where the factory's engines could be better, and what in the factory, once changed, would make the next engines better. An engine the Verifier passed is as much a subject of diagnosis as one it failed.

A bottleneck alone does not say what to improve. Diagnosis has two halves, and they are kept separate.

## Half one: where the engine can be better

The engine is located by layer, following `Inference-Engine-Layered-Architecture-and-Profiling-Plan` (the architecture document). The layers are L0 Image and startup, L1 API server, L2 Scheduler, L3 Generation loop, L4 Model execution, M Memory and state (cross-cutting, used by L2 to L5), L5 Kernels and GPU runtime, L6 Hardware and OS. The orchestrator does not run the tools. It reads the telemetry that finished runs left in their evidence, and asks the lab for what is missing.

1. **State the symptom as a quantity.** Unit, measured object, accounting boundary, workload, baseline. A gain or loss without a baseline cannot be used. For `ttft`, state whether it is measured at the client or inside the engine from queue entry.
2. **Rule out measurement first.** Warm caches, different output lengths, a changed memory budget, background load and profiler overhead explain many apparent effects. Every diagnosis lists at least one measurement explanation as a competing cause. The rules are in the "Measurement first" table of `playbooks/engine-bottlenecks.md`.
3. **Locate the layer, outside in.** Follow the order below. Each step costs more and intrudes more than the one before it.

   | Step | Question | Layers | Telemetry read | Tools | Tier |
   |---|---|---|---|---|---|
   | 1 | Is the machine healthy, and is memory under pressure? | L6, M | GPU clock, temperature and utilization; per-core CPU utilization; available memory | nvidia-smi, sar, pidstat, `/proc/meminfo` | T1 |
   | 2 | Is the time spent outside the model, in the queue, or in generation? | L1, L2, L3 | Client `ttft` and total time; API overhead; queue wait; requests running and waiting; batch rows per step; engine-side `ttft`; decode throughput and inter-token latency | AIPerf, engine `/metrics` | T1, T2 |
   | 3 | Is the GPU computing, or waiting for the CPU-side loop? | L3 against L4 and L5 | GPU busy and idle time within a step; then GPU time by operator class and the kernels actually executed | Nsight Systems | T2 |
   | 4 | How far is the dominant kernel from the measured ceiling? | L5 | Kernel memory throughput and compute rate, each divided by the ceiling measured on this machine | Nsight Compute; ceilings from calibration | T2, CAL |

   **Stop at the first layer that explains the symptom.** In the document's worked example ("decode is only 20 tok/s") L6 and M are normal, L2 shows no waiting requests, and L3 shows the GPU idle for 60% of a step. The CPU-side loop is the bottleneck and the diagnosis stops there; kernel work would not help. Step 4 is reached only if step 3 shows the GPU busy, and then only for the kernels L4 identifies as dominant.

   The document's order does not place L0. Locate in L0 when the symptom is time to ready or the first request after ready. Its first-request ratio also gives the number of warm-up requests every measurement must discard (item 2).

4. **Translate the layer into ontology aspects.** The layers are a profiling view of the engine the ontology describes. The table gives the aspects whose resolved items half two will trace.

   | Layer | Ontology aspect and concepts |
   |---|---|
   | L0 Image and startup | `artifact`; Given `software_env` |
   | L1 API server | `interface`: `endpoint`, `lifecycle` |
   | L2 Scheduler | `policy` (scheduling, batching) on a `component` |
   | L3 Generation loop | `execution`: `stage`, `handoff` |
   | L4 Model execution | Model `operation`, `selection`; `assignment` |
   | M Memory and state | `state`, `validity`; `residency`; `memory_pool` |
   | L5 Kernels and GPU runtime | `binding`: `implementation`, `layout` |
   | L6 Hardware and OS | Given: `compute_unit`, `memory_pool`, `access_path`, `capability`, `allocatable` |

   The ontology's remark that most differences between engines sit in `policy` and `binding` still holds. It no longer sets the order of looking; the outside-in order does.

5. **Check that the telemetry exists.** Every telemetry item in the document carries an image access tier.

   | Tier | Meaning | What the orchestrator does |
   |---|---|---|
   | T1 | Works on the image as delivered | Request it from the lab |
   | T2 | Needs a launch option, container permission or host setting; no code change | Request it from the lab; the request names the option or permission |
   | T3 | Needs instrumentation in engine code | Not available on the delivered image. It arrives only in a rebuilt diagnostic image, which the document assigns to an Instrumenter CC on the factory side |
   | CAL | Measured once per machine, not on the image | Read the machine's calibration record; if there is none, the L5 ratios cannot be computed |

   - A metric the engine does not expose is recorded as null with status `unavailable`. It is never zero.
   - If the diagnosis cannot proceed without a T3 item, the experiment request says so and names the item (section 4).
   - A diagnostic image has its own image digest. Its telemetry locates the cause. The symptom quantity is still measured on the delivered image, with no profiler attached.
   - If the same observation point is missing across runs, that is itself a finding: the mechanism's `needs` observation points were not provided. It is traced in half two like any other resolved item.

6. **List competing causes.** At least two, each with the observation that would reject it. `playbooks/engine-bottlenecks.md` gives starting lists per layer.
7. **Ask the lab** for the experiment that separates them (section 4).

## Half two: what in the factory to improve

Once the engine cause is supported, trace it back to the reusable object whose improvement would carry to the next engines. The question for each resolved item involved is: who chose this value, with what information, and what checked it?

The layer found in half one says which resolved items to trace. The entries are taken from the document's components, its table of typical optimizations and its section 5.1; they are starting points, not a complete list.

| Layer | Resolved item or decision to trace |
|---|---|
| L0 | `artifact` and startup: run configuration and launch options, weight loading, the startup memory plan, which first-time work is done before the engine reports ready |
| L1 | `interface`: chat template and tokenizer in the image, streaming, request `lifecycle` |
| L2 | Scheduling and batching `policy` parameters: slot count, admission limits, batching policy, preemption rules |
| L3 | `execution`: the `stage` structure (prefill, decode, draft and verify), where sampling runs, synchronization points in the loop, the speculation `policy` |
| L4 | `assignment`: kernel dispatch, that is which kernel implements each `operation` for a given shape and precision; operator fusion |
| M | `residency` and budgets from the startup memory plan (weights, KV cache, expert cache); KV precision and quantization; the expert placement `policy`; prefix cache reuse and its `validity` rules |
| L5 | `implementation` and `layout` of the dominant kernels; the launch path (separate launches or a CUDA Graph) |
| L6 | Not a resolved item. It is the Given part. A wrong or missing statement about the machine is `upstream_input`; an unhealthy machine during the run is `harness` |

| Question | Where to look |
|---|---|
| Which workflow did the Planner create or choose, and how did it split it? | Run plan, `plan_source`, the library workflow and version, the subworkflows |
| Which node and CC resolved this open item? | Run plan, `invocation-observation` |
| What did the CC know? | Its inputs, its skill text, the Knowledge entries it was given |
| Did the CC follow its own procedure? | Trace against the skill; conformance items |
| Did a tool give it wrong or missing data? | Tool outputs in the trace |
| Did the verifier examine this property at all? | Check bundle, `verifier-assessment` |
| Was the item fixed upstream before the CC ran? | Target spec, Given, plan policy |

## Success habits (RRSI)

Before proposing a direction, list what the good runs of the same CC, verifier or Planner version do that works: the checks they make, the order they work in, the measurements they take. Each becomes a preservation requirement on the change and a prediction the referee can test. A diagnosis with failure modes only invites a fix that breaks what was working.

## Cause classes and where each one goes

The factory's `rsi-opportunity.attribution` has four values. This policy needs two more outcomes; they are flagged in `OPEN-QUESTIONS.md`.

| Cause class | Meaning | Evidence that supports it | Route |
|---|---|---|---|
| `implementation` | The CC body can do better: the skill lacks a procedure, or the tool is weak or gives incorrect data | The CC had correct inputs, was the right CC, and still chose poorly; the gap reproduces on visible inputs | RSI session on the CC. The only class that leads to `START` today |
| `harness` | The measurement or lab setup produced the symptom | A-against-A noise covers the effect; controls fail | Fix the harness. No CC change |
| `upstream_input` | The CC was given a wrong or missing input: target spec, Given, Knowledge | A corrected input removes the symptom with the CC unchanged | Report to the input's owner. When the input is the contract, RSI proposes a change to it (section 5) |
| `binding_composition` | Each part is sound; the combination is not | Every node passes its gate, the engine fails; swapping order or wiring changes the outcome | RSI session on the Planner. See "Planner causes" |
| verifier (not yet a value) | The check passed something bad or halted something good | Lab evidence contradicts verdicts on labelled outputs, and RSI memory supports it (section 2, "Cases that open from RSI memory") | RSI session on the verifier |
| missing CC (not yet a value) | No CC covers the step | Repeated ad hoc work in traces; no library entry whose ports fit | Request to a CC author |

## Planner causes

The system runs as Planner, workflow, subworkflows, CCs. When the improvement lies in how the work was arranged and not in a CC, it is a Planner cause, one of five. Each is named for the Planner decision that can be improved, and each leads to a different change (section 5).

| Planner cause | Evidence | Improve |
|---|---|---|
| Workflow choice | A library workflow that fits the task better exists and another was chosen; the same task with the better-fitting workflow produces a better engine | The Planner's skill, or the plan policy |
| Library workflow | Runs that chose it underperform across tasks it should fit; the same tasks do better with another workflow | That library workflow: revise it or retire it |
| Workflow creation | Workflows the Planner created underperform where a library workflow does well | The Planner's skill |
| Subworkflow split | Each CC passes its gate; a different split of the same workflow produces a better engine | The Planner's skill |
| CC assignment, across runs | The gate keeps correcting the same assignment | The Planner's skill, or the CC `summary` and ports it reads |

A Planner cause and a CC cause are told apart by the Planner decisions in the shared telemetry (section 2). If the run did not record them, the attribution cannot be made, and the missing record is the finding.

## Rules

- The controller sets attribution after visible reproduction. A heuristic label or a CC's self-report is never enough.
- Attribute to one class. If two remain plausible, the diagnosis is not finished; request another experiment or decide `NEEDS_REVIEW`.
- **Cite or open.** (SIM) Every diagnosis cites the RSI memory entry for its root cause, or opens a new one under its cause class (section 9). A root cause already in memory is not diagnosed as if it were new.
- Check the ledger and RSI memory first (sections 6 and 9). A mechanism already tried and rejected on this target is not proposed again unchanged, and a tested direction is revisited only with new justification. (RRSI, SIM)
- A Verifier cause needs RSI memory. The shared telemetry alone never attributes to the Verifier (section 2).
- "Wrong CC selected" in a single run is not a cause class for RSI. It is a gate finding. See section 1 for when a recurring pattern becomes RSI's concern.

## The diagnosis record

Required for `START`: observed symptom, mechanism, alternative causes, authorized component, proposed direction and falsification checks (`diagnosis_ref`). This policy adds the success habits to preserve. It also adds the engine location (layer and aspect) and the telemetry read, each item with its tier and status. The third draft adds the RSI memory entry cited or opened, and for a Planner cause which of the five it is. Template: `templates/opportunity.yaml`.

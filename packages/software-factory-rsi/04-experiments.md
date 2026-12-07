# 4. Experiments

RSI proposes. The lab executes. RSI never runs the measurement that will judge its own idea.

**Demo scope.** The demo uses a simple harness. Automatic experiment design, error recovery and checkpoint/resume belong to the eventual Lab Agent. A request states which of these it needs, and the bundle marks any that were unavailable or done by hand.

## The Lab's two jobs

Cross-run planner admission v2 uses one applied scheduler correction to open a compiler edit. Evaluate the resulting task graphs locally against a distinct workload frozen before proposal. The Factory host performs static checks and TLC. This route consumes zero Lab submissions.

| Job | For | Output |
|---|---|---|
| Factory tests and benchmarks | Every engine the factory builds | The report, to the Verifier. The run data, to the shared telemetry (section 2) |
| RSI experiments | A frozen request from RSI | One evidence bundle, to RSI |

- **Factory tests come first.** An RSI experiment never delays a factory test or benchmark and never blocks the factory. It uses Spark time from RSI's budget, when the lab is free.
- **Kept apart.** Experiment data is tagged with its request and is never counted as a factory run.
- **The Lab does not interpret.** It reports to the Verifier and records run data. What a result means for an engine is the Verifier's decision. What it means for the reusable objects is RSI's.

The rest of this section is about RSI experiments.

## Two kinds of experiment

| Kind | Question | Compares | Shows |
|---|---|---|---|
| Engine experiment | Is the suspected cause real? | Two engine configurations on one pinned image | An engineering fact. Not RSI |
| Factory experiment | Does the reusable change help? | Fresh factory attempts with the baseline CC, verifier or Planner against the revised one, equal budgets | Evidence toward RSI |

An engine experiment may justify a change. Qualifying the changed object itself is the referee's job (section 6, component qualification). Only a factory experiment can confirm that the change improves the factory (section 6, factory confirmation).

## Run sizes

The architecture document (`Inference-Engine-Layered-Architecture-and-Profiling-Plan-EN (2).pdf`, section 4.5) defines three sizes of one evaluation of one image. Five benchmarks test the delivered image: llama-benchy, AIPerf, GSM8K, RULER and infer-check. The times are the document's estimates, and the sizes are not yet agreed with the Lab Agent owner (its open item 3).

| Run size | Time (document's estimate) | RSI use | Scored |
|---|---|---|---|
| Smoke | ≈ 10 min | Liveness; pilots (A against A, controls, collector overhead) | Never |
| Standard | ≈ 1.5 h | Engine experiments; a candidate worth a closer look | Yes, as an engineering fact or a preliminary reading. Not for qualification |
| Full | ≈ 5 h | Anything used to qualify or promote | Yes |

Repeat rules from the document, and how they combine with paired blocks:

- **Speed is noisy.** Speed benchmarks (llama-benchy, AIPerf) need three repeats. In an experiment these repeats are arranged as paired blocks in alternating order, so a speed quantity has at least three blocks. The count may be raised after the pilot and is frozen before scoring.
- **Correctness needs one run.** Correctness at temperature 0 (GSM8K, RULER, infer-check) is run once per arm. It is not repeated in every block.
- **Startup is separate.** Time to ready (L0) is measured on its own, cold and warm, and is excluded from speed results.
- **Warm-up is measured.** The number of warm-up requests to discard is the number measured by L0's item "first request vs steady state": the count of requests until latency settles. It is measured in the pilot on the same image and configuration, recorded in the request and applied to both arms. It is not a guess.

## What a request contains

1. The engine problem, as a quantity with its baseline.
2. Competing causes, each with the result that would reject it.
3. The relevant factory traces.
4. One intervention. Exactly one thing differs between the arms.
5. What must be held equal: image digest, model, tokenizer, quantization, budgets, generation settings, warm-up.
6. Workloads: development cases, plus a separate unseen set reserved for confirmation. Anything used to train or tune stays out of measurement.
7. Guard quantities: what must not get worse (another workload, p95 time to first token, memory peak, output correctness and quality).
8. Budget and stop rules, with Spark time for each arm (see "Budget in Spark time").
9. The layer the question sits in (L0 to L6 or M), and the run size.
10. The telemetry items the lab must return, named by layer, each with its tier (`required_returns`). A T2 item lists the launch option or permission it needs. A T3 item needs a rebuilt diagnostic image. An item that cannot be collected comes back null with status unavailable; it is never filled in and never read as zero.
11. The run environment record, required for every run: image digest, model version, driver, CUDA and OS versions, launch options, and any setting changed for profiling.
12. The machine calibration record, when any result is a share of a ceiling.
13. The RSI memory entry the experiment belongs to, and the prediction registered against it before the run (section 9).

Template: `templates/experiment-request.yaml`.

## Tiers and the diagnostic image

Tiers are defined in section 2. They decide what a request can ask of which image.

| Tier | What the request states | Where the item comes from |
|---|---|---|
| T1 | The item | Any run of the delivered image |
| T2 | The item and the launch option, container permission or host setting | The delivered image, started with that option or permission. Applied to both arms and written in the run environment record |
| T3 | The item and the instrumentation needed | A diagnostic image rebuilt with instrumentation in engine code |
| CAL | The calibration record | The machine, not the image |

A diagnostic image is a different artifact from the delivered image and has its own image digest. Results from it locate causes. They are never used as official speed evidence for the delivered image, and a diagnostic image is never an arm of a scored comparison against a delivered image.

## Profiling and scoring are separate

- A profiler is never attached during a scored run. Official speed numbers come only from benchmark runs with no profiler attached.
- Captures are separate short runs on the same image and the same configuration as the arm they explain. The document gives tens of seconds to a few minutes for an Nsight Systems capture. Nsight Compute is slow and is limited to the kernels L4 shows as dominant.
- A capture is linked to the arm by the run environment record. The setting changed for profiling is the only permitted difference.
- T1 sampling (nvidia-smi, sar, pidstat) runs throughout every run, scored or not. Its overhead is measured in the pilot.
- Whether an engine metrics switch (a T2 launch option) may be on during a scored run is not stated in the document. Assumption, `proposed`: allowed if it is on in both arms, recorded, and its overhead was measured in the pilot.

## Machine calibration and health

- **Ceilings are measured, not taken from the specification.** Memory bandwidth and compute per precision are measured once per Spark, and again after a driver update (BabelStream, CUTLASS Profiler, nvfp4bench). These three benchmarks measure the machine and do not touch the image.
- **Cite the record.** Any result expressed as a share of a ceiling cites the calibration record of the machine it ran on. Without it the result is unavailable.
- **Health before scoring.** Before any scored run the machine health items (L6) are checked: GPU clock first, then power, temperature, per-core CPU load and available memory. A lower clock lowers every speed result. A run on a machine that fails the check is a failed measurement, not a failed candidate.
- **One machine per comparison.** Both arms of a paired block run on the same Spark.

## What makes a result usable

- **Pilot first.** Check valid, wrong and partial-fix controls. Run A against A to measure noise and monitoring overhead. Pilot results are preliminary and are never scored.
- **Freeze before scoring.** Versions, thresholds, workloads, repetition count and paired run order are fixed and independently reviewed. The judge is not relaxed after a failure is seen.
- **Pair and alternate.** Paired blocks, alternating which arm runs first, same warm-up, first-request and warmed measurements recorded separately.
- **Effect above noise.** The pilot must show the target margin is measurable before scoring begins.
- **Mechanism needs outcome.** A better intermediate signal (a higher expert hit rate, say) supports a mechanism only if the required engine outcome also improves.
- **Keep everything.** Interrupted attempts, their costs and their errors are retained under new attempt IDs. A partial or duplicate run is never counted as a repetition.
- **Failed candidate is not failed measurement.** The bundle says which.
- **Missing counts as zero.** A trial that crashed or produced no result scores zero and stays in the denominator. An arm cannot look better by losing the trials it finds hard. (RRSI)
- **Count over all requests sent.** Throughput and accuracy are computed over all requests sent, failed ones included. This is the request-level form of the rule above: an engine cannot look faster by dropping work.
- **Our token counts decide.** Prompts and answers are tokenized with the model's own tokenizer and compared with the counts the engine reports. If the output counts disagree, speeds are computed from our counts. If the input counts disagree, the chat template or tokenizer in the image differs from the reference, and that is recorded as a finding.
- **Unavailable is not missing.** A telemetry item that could not be collected is null with status unavailable. It does not score zero and does not enter the missing limit below. If the item was needed to answer the question, the result is inconclusive.
- **A candidate's failure is not a lab failure.** A crash or missing output caused by the arm under test is a failure and counts as zero. A lab outage or a broken collector is a failed measurement: it is invalid, not zero, and may be rerun under the frozen retry rule. When the cause is unknown the trial stays unresolved; it is not quietly dropped or counted either way.
- **Too much missing voids the evaluation.** If more than 10% (`proposed`; RRSI uses 10 to 20%) of an arm's trials are missing, the evaluation is invalid: run it once more, and if it is still invalid record that no measurement exists. An invalid evaluation is neither a pass nor a fail. (RRSI)

## The evidence bundle

One bundle per experiment: specification; image, configuration and test identities; raw measurements and profiling artifacts; uncertainty; correctness and quality results; failure and cleanup records; checkpoint/resume history; resource use. It links to the factory attempt and patch, shows completed, failed and pending work, and marks unavailable fields explicitly.

For each run the bundle also holds the run environment record, the returned telemetry items by layer with their tier and status, the measured warm-up count, and the calibration record cited. Benchmark results and profiling captures are kept apart and labelled as such.

## Lab pieces a request addresses

The architecture document (section 5.3) places its plan in a proposed Lab interface. The names below come from that proposal, not from an implemented system. The document states that none of the tools has yet been run on a Spark. In the demo the harness does this work, and the bundle marks what was unavailable or done by hand.

| Lab piece | What it covers | What a request asks of it |
|---|---|---|
| Trial Runner | The five image benchmarks and the three run sizes | Run size, workloads, block count, alternating order, warm-up discard |
| Resource Watch | T1 tools: nvidia-smi, sar, pidstat, meminfo | T1 items for every run; the machine health check before scoring |
| Capture Kit | T2 tools: Nsight Systems and Nsight Compute, with the launch and permission changes they need | The `captures` list: items, layer, launch option or permission. Separate short runs |
| Correctness Kit | The correctness criterion and the logprobs comparison script | Correctness guards: F2 to F4, and per-position token probabilities against the reference implementation |
| Experiment Judge | The policy that applies the correctness criterion | The frozen criterion, set before scoring. It does not replace the referee |
| Instrumenter CC (factory side) | T3 telemetry: NVTX phase ranges, expert residency counters | A rebuilt diagnostic image carrying the named T3 items. This is a request to the factory, not to the lab |

Machine calibration is run when a Spark is registered with the lab and is stored as that machine's record.

## Budget in Spark time

External API cost is zero. The cost of an experiment is Spark time, and the request states it for each arm.

- **Engine experiment.** Two arms, each at the chosen run size, with speed benchmarks repeated per block. Add captures.
- **Factory experiment.** Each arm costs its number of fresh factory attempts times the evaluation size. The request states Spark time for both arms. Factory build time is separate and stated beside it.
- **RULER dominates.** At default size it takes many hours. The document subsamples it (4 tasks, 50 samples, three context lengths at Full). A request uses the document's subsample and does not enlarge one arm only.
- **Estimates.** All times are the document's estimates for one worked case of prefill and decode speed. A reasoning model emits more output tokens and takes several times longer. One smoke run on the Spark with the real model replaces the estimate before the budget is frozen.

## After the result

| Result | Next |
|---|---|
| Suspected cause rejected | Record it. Try the next competing cause or close as `NO_ATTEMPT` |
| Measurement explanation holds | Attribute `harness`. Fix the lab setup |
| Cause supported | Continue to half two of diagnosis, then section 5 |
| Inconclusive | Do not round up. Either a larger frozen experiment or `NEEDS_REVIEW` |

A confirmed engine finding is also written back to Knowledge as evidence, with its conditions and baseline, whether or not any factory change follows.

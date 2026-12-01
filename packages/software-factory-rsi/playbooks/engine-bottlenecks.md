# Playbook: engine bottlenecks

Starting points for diagnosis, not conclusions. Each row is a hypothesis to test. Nothing here has been measured by us.

Sources, and what each can support:

- The layers, telemetry items, tools, tiers and typical optimizations come from `Inference-Engine-Layered-Architecture-and-Profiling-Plan` (the architecture document, revision 2). That document states that none of its tools has yet been run on a Spark; its Spark status comes from NVIDIA documentation and community reports, and its time figures are estimates.
- The mechanisms come from the ontology document's analysis of Strata and the five reference engines. Their claimed gains state no baseline and are therefore hypotheses, not facts.

Every symptom has the same first competing cause: **measurement**. Rule it out with the "Measurement first" table and A against A before anything else.

## Terms used in this file

| Term | Use here |
|---|---|
| Layer | L0 Image and startup, L1 API server, L2 Scheduler, L3 Generation loop, L4 Model execution, M Memory and state (cross-cutting), L5 Kernels and GPU runtime, L6 Hardware and OS |
| Tier | T1 works on the image as delivered. T2 needs a launch option, container permission or host setting. T3 needs instrumentation in engine code and arrives only in a rebuilt diagnostic image. CAL is measured once per machine |
| Slot | Scheduler-owned state container for one in-flight sequence (the architecture document's proposed dictionary entry). Used here only in this sense |
| Expert cache size | The number of experts the expert cache keeps resident. The ontology's Strata example calls this `slot_count` and calls a cache entry a slot. That clashes with the scheduler sense, so this file says "expert cache size" and "expert cache entry" |
| `decode_rate` | The contract quantity. "Decode throughput" is used only as the name of the document's telemetry item |

## Outside-in order

Locate the layer in this order (`03-diagnosis.md`, half one). Each step costs more and intrudes more than the one before it. Stop at the first layer that explains the symptom.

| Step | Purpose | Tools |
|---|---|---|
| 1 | Rule out L6 and M | nvidia-smi and sar running throughout |
| 2 | Locate the problem in L1, L2 or L3 | AIPerf plus engine metrics |
| 3 | Decide between the CPU-side loop (L3) and GPU work (L4, L5) | Nsight Systems |
| 4 | Dominant kernels only | Nsight Compute |

The document's worked example, "decode is only 20 tok/s":

| Layer | Check | Reading | Conclusion |
|---|---|---|---|
| L6 | GPU clock and temperature normal? | Normal | The machine is fine |
| M | Available memory low, paging? | No | Not memory pressure |
| L2 | Requests waiting? Batch rows per step? | 0 waiting, 1 row | Not a queueing problem |
| L3 | GPU idle share within a step? | 60% idle | The CPU-side loop is the bottleneck. Stop here; kernel work would not help |

Had L3 shown the GPU busy 95% of the time, the next step would be L4 (which operator class) and then L5 (is that kernel near its ceiling).

## Measurement first (all layers)

| Artefact | How it appears | Rule | Likely factory target |
|---|---|---|---|
| Warm-up | A gain appears only on the second run; the first request is far slower than later ones | Measure first request against steady state (L0, T1) and discard the measured number of warm-up requests. Restart each arm from its frozen profile; same warm-up; alternate order | Harness. Verifier: require paired alternating blocks |
| Profiler attached | Speeds differ between profiled and unprofiled runs | Official speed numbers come only from benchmark runs with no profiler attached. Profiling captures are separate runs | Harness |
| Token counts | Engine-reported tok/s disagrees with the client's | Tokenize prompts and answers with the model's own tokenizer and compute speeds from our own counts (L1, T1) | Harness |
| Dropped work | An arm looks faster while requests fail | Failed requests stay in the denominator. Throughput and accuracy are computed over all requests sent | Harness. Verifier: reject a rate computed over completed requests only |
| GPU clock | Every speed result is lower than expected | Record the GPU clock first (L6, T1). The document reports that Spark has been seen at a reduced clock with no throttle reason shown | Harness |
| Prefix cache hits | Prefill looks fast on repeated prompts | Prefill throughput excludes tokens served from the prefix cache | Harness |
| `ttft` boundary | Client and engine values differ | State which: at the client, or inside the engine from queue entry | Upstream input if the boundary is unset |
| Environment change | Two runs disagree with no engine change | Compare the run environment records (L0, T1): image digest, model version, driver, CUDA and OS versions, launch options, profiling settings | Harness |
| Noise | A small speed difference in one run | The document asks for three repeats of the speed benchmarks. Run A against A to size the noise | Harness |
| Rated ceiling | Every kernel looks far from the limit | Use the ceiling measured on this machine (CAL), not the specification figure | Harness. Upstream input if Given holds only a `vendor_stated` value |
| Memory reading | Memory looks free or full when it is not | Read memory from the OS, not nvidia-smi. Read the page cache held by model files separately | Harness |
| Fitted to the tuning workload | A gain on the tuning workload disappears on another | Unseen prompts of the same kind and of another kind | Skill: held-out step. Verifier: reject a gain shown only on tuning inputs |

## Layer tables

Columns: the symptom as the document's telemetry shows it; competing causes; the check that separates them (telemetry item, tool, tier); the typical optimization from the document's table of layers; the likely factory target if confirmed. The last column is a suggestion.

### L0 Image and startup

The document's optimization table has no row for L0.

| Symptom | Competing causes | Discriminating check | Typical optimization | Likely factory target |
|---|---|---|---|---|
| Time to ready is long; cold and warm starts differ widely | The SSD is at its limit. The loader is slow (decoding, checksumming or converting the weight format). Cold file pages | Time to ready, cold and warm (run script, T1). Weight load time and bytes read (startup log, `pidstat -d`, T1), compared with the L6 disk read rate (`sar -d`, T1) | None listed | Skill: weight loading and startup procedure |
| First request far slower than steady state; `ttft` high on the first request | First-time work not done during startup (KV cache allocation, CUDA Graph capture, first run of each kernel). Load and warm-up counted inside the timing boundary | First request against steady state (llama-benchy or AIPerf, T1). First-occurrence costs (Nsight Systems around the launch command, T2) | None listed. The document's reading: the first-time work belongs in startup | Skill: startup placement. Upstream input if the timing boundary is unset |
| Never ready | The image is broken | Run script polling the health endpoint (T1) | None | Verifier: key feature F1, starts and answers |

### L1 API server

| Symptom | Competing causes | Discriminating check | Typical optimization | Likely factory target |
|---|---|---|---|---|
| API overhead is tens of milliseconds or grows with prompt length | Slow tokenizer. Chat template application. Per-token Python work. Unbatched stream writes | API overhead = client `ttft` minus engine-side `ttft` (AIPerf plus engine `/metrics`, T2). Server process CPU use per core (pidstat, T1); hot functions (perf, T2) | Faster tokenizer, less per-token Python work, batched stream writes | Skill: server procedure. Tool: per-core and hot-function report |
| One core at 100% while GPU utilization is low | A single-threaded part of the server (tokenizing, streaming). The CPU-side generation loop (L3) | Server process CPU use per core (pidstat, T1; perf, T2). GPU idle share within a step (L3, T2) separates L1 from L3 | As above | Skill. Tool as above |
| Engine-reported token counts differ from ours | Input count differs: the chat template or tokenizer in the image differs from the reference. Output count differs: the engine's own tok/s cannot be trusted | Token counts, engine-reported against counted by us (AIPerf with own tokenizer, T1) | None listed | Verifier: compare template and tokenizer with the reference. Upstream input if the reference is not stated |
| Failed requests | HTTP error. Response cannot be parsed. Stream stops before the finish marker | Failed request count and share (AIPerf, T1) | None listed | Verifier: key feature F1, including streaming |

### L2 Scheduler

"Slot" in this table is the scheduler's state container.

| Symptom | Competing causes | Discriminating check | Typical optimization | Likely factory target |
|---|---|---|---|---|
| Queue wait high while batch rows per step stay low | Admission too cautious: wait grows while slots are idle or memory is free. Free slots not filled: running below the slot count with requests waiting. Requests take turns instead of sharing a batch. At capacity: all slots busy | Queue wait time; requests running and waiting; slots by state; batch rows per step (engine `/metrics`, sampled by AIPerf, T2). Batch rows per step is null if the engine does not report it | Admission limits, slot count, batching policy | Skill: procedure that sets slot count and admission limits from the startup memory plan. Verifier: require the concurrency sweep (key feature F6) |
| Many slots in the reading state | Long prompts block generation for others | Slots by state (T2). Inter-token latency distribution (L3) | Batching policy | Skill: batching policy |
| Preemptions rise steadily | The KV cache is too small for the admitted load. It shows as latency spikes in L3 | Preemptions (engine `/metrics`, T2). KV cache utilization (M, T2) | Admission limits. KV precision (M) | Skill: admission limit tied to the KV budget |
| Rejected, timed-out and disconnected requests do not sum to the failures the client saw | Requests are lost without being counted | The three counters (engine `/metrics`, T2) against failed requests (AIPerf, T1) | None listed | Verifier. Harness |

### L3 Generation loop

| Symptom | Competing causes | Discriminating check | Typical optimization | Likely factory target |
|---|---|---|---|---|
| Decode throughput low and GPU idle share high within a step. Some `compute_unit`s idle while others saturate | Sampling on the CPU. Extra synchronization points. Kernels launched one at a time. A serial `handoff` between stages. `assignment` pins work to one unit. I/O wait | GPU busy and idle time within a step (Nsight Systems, T2). Synchronization points and synchronous copies (L5, T2). Per-core CPU utilization (L6, T1). Step split by phase: schedule, GPU compute, sample, emit (Nsight Systems with NVTX ranges, T3) | Move sampling to the GPU, remove sync points, CUDA Graphs, speculation | Skill: generation loop and assignment procedure. Tool: timeline summary that reports GPU idle share per step. Planner if no node owns assignment. The phase split needs the Instrumenter CC |
| Median inter-token latency good, 99th percentile many times larger | Preemption (L2). Memory paging (M). Another request's prefill taking the GPU | Inter-token latency distribution (AIPerf, T1; engine `/metrics`, T2). Preemptions (L2, T2). Available memory (M, T1). Slots by state (L2, T2) | Depends on the layer found | Decided by the layer found |
| Prefill throughput falls sharply as the prompt grows | Attention cost (L4). Memory pressure (M). Cache hits counted as reading | Prefill throughput, cache hits excluded, at several prompt lengths (engine `/metrics`, T2; llama-benchy, T1). GPU time by operator class for prefill (L4, T2). Available memory (M, T1) | Depends on the layer found | Decided by the layer found |
| Prefill slow on a model with a `selection` (MoE) and non-resident experts | Too much work sent to the CPU for non-resident experts. Split ratio fixed instead of adjusted from timings. Small per-expert batches | Vary the split ratio. Expert selection counts per layer (L4, T2). Time per path is not a telemetry item in the document; it would need engine counters (T3) | None listed | Skill: split rule based on measured cost. Tool: per-operation timing by implementation |
| Speculative decoding no faster, or slower | Draft acceptance below the break-even point for the draft cost. Window length wrong. Verification dominates | Draft acceptance = accepted / proposed tokens (engine `/metrics`, T2). Time per round and tokens accepted per round, policy on against off, by workload | Speculation is listed as an L3 optimization; below break-even it slows generation | Skill: decide from time per round and accepted tokens, not acceptance rate alone. Verifier: require the off baseline |

### L4 Model execution

| Symptom | Competing causes | Discriminating check | Typical optimization | Likely factory target |
|---|---|---|---|---|
| One operator class dominates GPU time | Kernel choice poor for the shape or precision. Operators not fused. The mix is expected for this workload (prefill and decode differ) | GPU time by operator class: attention, matmul, MoE, other; separately for prefill and decode (Nsight Systems `cuda_gpu_kern_sum` plus the kernel-name map, T2) | Better kernel choice per shape and precision, operator fusion | Skill: dispatch procedure |
| Fallback kernels appear: a generic kernel where a specialized one was intended, with no error | Silent fallback to a slower path | Kernels actually executed and their counts, compared with the kernels the engine was designed to use (Nsight Systems, T2) | Better kernel choice per shape and precision | Verifier: compare the executed kernel list with the resolved `assignment`. Skill |
| Kernel slower than the cost model predicts | Wrong `implementation` chosen for the work amount. Precision path. `layout` not prepacked for the kernel (L5) | Time each available implementation at the observed work amount. Kernels actually executed (T2) | Better kernel choice per shape and precision | Tool: cost table per implementation and work amount. Skill: choose from it |
| Large "other" share of GPU time | Many small unclassified kernels | GPU time by operator class (T2). Kernel launch count (L5, T2) | Operator fusion | Skill. Tool: extend the kernel-name map |
| Quality gate fails after an optimization, or token probabilities drift while answers are still correct | Quantization or approximation outside the allowed transformations. Equivalence not declared. A wrong kernel. A wrong chat template (L1) | Per-position top-k token probabilities against the reference implementation: mean KL divergence and top-1 match (logprobs comparison script, T1). Same workload at the previous precision. Allowed transformations in the contract. GSM8K and RULER (key features F2, F3) | None; a correctness finding | Verifier: check transformations against the contract before measuring speed |

### M Memory and state

"Expert cache size" in this table is the cache's capacity, not a scheduler slot.

| Symptom | Competing causes | Discriminating check | Typical optimization | Likely factory target |
|---|---|---|---|---|
| KV cache utilization near 100% while the GPU is not fully busy | Memory, not compute, limits admission. Weights take most of the startup memory plan. KV precision. Slot count or context length too high for the KV budget | KV cache utilization (engine `/metrics`, T2). Startup memory plan: weights, KV, expert cache (startup log, T1). GPU utilization (L6, T1) | Quantization, KV precision | Skill: memory plan procedure |
| Low available memory with a large page cache | The model occupies memory twice: file pages plus the engine's own copy of the weights | Page cache held by model files (`/proc/meminfo`, T1). Process peak memory and system available memory (`pidstat -r`, `sar -r`, T1) | Avoiding a second copy of weights | Skill: weight loading and residency procedure |
| `peak_memory` over budget | Budget and accounting boundary confused (nominal, allocatable, budget, measured peak). Residency over pool. Transient copies during a swap | Process peak memory with the contract's boundary, read from the OS (T1); host memory, not only the container limit. Key feature F7 | Quantization, KV precision, avoiding a second copy of weights | Verifier: memory check uses the contract's boundary. Upstream input if the boundary is unset |
| Prefix cache hit rate low in a multi-turn conversation | Every turn re-reads the whole conversation | Prefix cache hit rate = hits / queries (engine `/metrics`, T2). llama-benchy prefix-cache test | None listed | Skill: prefix cache reuse. Verifier: require the multi-turn case |
| `decode_rate` low on a model with a `selection` (MoE) that exceeds the fast pool | Poor expert placement: hot experts not resident. Swap thrash: threshold or budget too loose. Expert cache size wrong for the pool | Expert residency hit rate; swap-ins and swap-outs per step (engine counters, T3). Expert reads from disk (`pidstat -d`, T1, an approximation: volume, not which experts). Expert selection counts per layer (L4, T2). Frozen baseline profile against a workload-trained profile, unseen prompts, matched budgets | Expert placement | Skill: placement procedure (size from measured selection frequency and allocatable pool). Tool: profiler that reports per-expert selection counts. The T3 counters need the Instrumenter CC |
| Hot/cold expert `residency` policy applied where all weights fit | Precondition not checked: weights do not exceed the fast pool; CPU and GPU share one pool | Run the precondition check for the task; compare policy on against off | None; the mechanism does not apply | Planner: precondition-check node before mechanism selection. Skill: check `because` items against Given |
| Output changes when a cache or speculation policy is on, or under concurrency | A state rule violated: a copy read before it is readable, a rejected suffix read, an expert cache entry overwritten while it still has readers | Output consistency against policy off. infer-check determinism and stress (key feature F4). Inject the specific violation as a control | None; a correctness finding | Verifier: equivalence check. Skill: add the invariants the mechanism `needs` |
| Every design misses the same contract item | The request is infeasible on this hardware | Feasibility check: data placed against pool and budget at every allowed precision | None | Infeasibility report to the contract owner |

### L5 Kernels and GPU runtime

Use Nsight Compute only on the few kernels L4 identifies as dominant. The document notes that no benchmark for this layer works on an image; SOL-ExecBench applies only if kernel sources are delivered.

| Symptom | Competing causes | Discriminating check | Typical optimization | Likely factory target |
|---|---|---|---|---|
| Hundreds of small kernels per decode step; launching takes a real share of the step | Kernels not fused. Launches not recorded as a CUDA Graph | Kernel launch count and per-launch overhead (Nsight Systems `cuda_api_sum`, `cuda_kern_exec_sum`, T2) | Fuse kernels or record them as a CUDA Graph | Skill: launch path procedure |
| Extra synchronization points or synchronous copies inside a step | Unneeded waits. Some are required, for example reading back the sampled token | Synchronization points and synchronous copies (Nsight Systems `cuda_api_sync`, `cuda_memcpy_sync`, T2). They show as idle gaps in L3 | Remove sync points | Skill |
| Dominant kernel far below the measured bandwidth ceiling | The kernel can be improved. `layout` not prepacked for the kernel. The ceiling was taken from the specification | Kernel memory throughput divided by the measured bandwidth ceiling (Nsight Compute, T2; ceiling from BabelStream, CAL). A high percentage means the kernel is at the limit and only moving fewer bytes helps, for example smaller weights (M) | Kernel tuning toward the bandwidth ceiling | Skill: kernel `implementation` and `layout`. Tool: cost table |
| Dominant kernel far below the measured compute ceiling (mainly large matrix multiplies in prefill) | Tensor Cores not used well. The kernel waits on memory | Kernel compute rate divided by the measured compute ceiling for the same number format (Nsight Compute, T2; ceiling from CUTLASS Profiler or nvfp4bench, CAL) | Kernel tuning toward the compute ceiling | Skill. Tool |

### L6 Hardware and OS

L6 is the Given part. Nothing here is resolved by the factory, so a finding goes to the harness or to the owner of the Given statement.

| Symptom | Competing causes | Discriminating check | Typical optimization | Likely factory target |
|---|---|---|---|---|
| Every speed result is low | Reduced GPU clock. Temperature or power | GPU clock, power, temperature, utilization, sampled every second (nvidia-smi, T1). Utilization shows the GPU was occupied, not that it was used efficiently | None | Harness. No CC change |
| Average CPU utilization low, generation slow | One core at 100% and the rest idle: a single-threaded bottleneck in L1 to L3 | Per-core CPU utilization (`sar -P ALL`, T1) | See L1 and L3 | See L1 and L3 |
| Disk reads at the drive's limit during loading or generation | The SSD is the bottleneck for L0, or for expert reads in M | Disk read rate for the device and the engine process (`sar -d`, `pidstat -d`, T1) | See L0 and M | See L0 and M |
| No measured ceiling for this machine | Calibration not run, or not repeated after a driver update | The machine's calibration record (BabelStream, CUTLASS Profiler, nvfp4bench, CAL) | None | Harness. Upstream input: the Given statement stays `vendor_stated` until measured |

## Spark-specific points

- CPU and GPU share one memory pool. The split between fast VRAM and slow host RAM does not exist. The distinction that remains is pinned memory against reclaimable file pages, with SSD below. The ontology document records this as a gap in its schema.
- A mechanism whose `because` items assume two pools must have its preconditions checked against Given before any row in M is used.
- Per the document: nvidia-smi gives no GPU memory reading on Spark; unified-memory tracing in Nsight Systems is not supported on GB10; which Nsight Compute counters are readable on GB10, and AIPerf on arm64, are still to be verified. A check in this file that depends on one of these may return status `unavailable`.
- Per the document: community measurements of memory bandwidth on Spark are about 205 to 207 GB/s against a rated 273. These are reports, not our measurements.

## Using a row

1. Locate the layer first (`03-diagnosis.md`, half one), then open that layer's table.
2. Take the competing causes as the starting list and add any the traces suggest.
3. Turn the discriminating check into an experiment request (`04-experiments.md`). State the tier of each telemetry item. A T3 item needs a diagnostic image and the request says so. An item the engine does not expose comes back null with status `unavailable`, not zero.
4. Treat the last column as a suggestion. The factory target is decided by half two of diagnosis: who chose the value, with what information, and what checked it.

## Maintaining this file

A row is added or corrected only from a confirmed engine experiment, with a reference to its evidence bundle. Rows that are still paper hypotheses stay marked as such. This file is itself a reusable object: changes to it follow section 5.

| Row | Status | Evidence |
|---|---|---|
| All rows above | Paper hypothesis | None yet |
| Tool behavior on Spark | Not verified; the architecture document has not run the tools on a Spark | None yet |

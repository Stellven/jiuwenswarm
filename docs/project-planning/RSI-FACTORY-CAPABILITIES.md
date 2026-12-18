# RSI as a testbed for Factory capabilities

**AI4Research | Systems report | Updated 18 December 2026**

## How a scheduling idea becomes a Factory decision

The Factory already combines compute implementations, data formats and runtime settings in a C × D × R matrix. Can it learn which combinations deserve scarce GPU time?

Recursive self-improvement (RSI) gives the Factory a place to answer that question. The Scheduler provides a narrow decision point. A prediction method scores the available options using only evidence released so far. The Scheduler decides what to send to the Lab. Each measured result becomes evidence for the next decision and for evaluating the method itself.

### Abstract

In an isolated Bluezone study on 17–18 December, Jiuwen DeepAgent created a prediction CC that the Factory Scheduler used to rank complete Granite recipes. After human approval for a private trial, the Scheduler chose a different engine build, weight pack and runtime from the native Roofline recommendation. The Lab measured **983.28 tok/s** on repeated prompts and **507.28 tok/s** on first-seen prompts. The next scheduling decision used that report. [12–14]

In a separate [standard two-GPU Lab measurement](#standard-two-gpu-lab-confirmation), the RSI-selected Level 7 recipe delivered a **3.01× speedup over stock**. With the same Granite Q2_K weights, it averaged **922.18 tok/s** per GPU across four workloads. The stock engine averaged **306.43 tok/s**. All 20 timed outputs matched stock exactly. [15]

The new study builds on two earlier results. In a 32-configuration replay, adaptive prediction found the fastest correct recipe 8 to 12 picks earlier than queue order in three starting orders. In two others, the winner appeared during warm-up. In 30 live Level 7 waves, prediction ranked runtime settings for one build and one Q4_K_M pack, reaching **849.22 tok/s**. The new peak used Q2_K. Each pack had its own reference outputs.

### Main finding

**RSI can propose a scoring rule, qualify it for a trial and trace its use through a real Factory dispatch.** On the same Q2_K pack, two repeats per selected recipe averaged **966.54 tok/s** for the RSI selection and **960.96 tok/s** for the default selection. The observed difference of **0.58%** describes those two recipes. Measuring how much search time a policy saves requires independent campaigns.

*Evidence status. All live cases used isolated infrastructure. The December study qualified the integration and explored a bounded menu. The controlled publication studies remain prospective and their worksheet is blank.*

[How the CC entered the Scheduler](#from-the-default-predictor-to-a-live-rsi-generated-cc) · [Two consecutive dispatches](#two-consecutive-dispatches) · [Bluezone measurements](#what-the-new-bluezone-runs-measured) · [Remaining M2 work](#what-remains-open-in-the-m2-build-plan)

---

## Two decisions, two timescales

Every wave asks which recipe to measure next. A capability review asks which method the Factory should trust to make that choice in future campaigns. Keeping those decisions separate lets RSI explore new ideas without changing a running plan. [1, 2]

```mermaid
flowchart TD
    A["RSI reads a verified Lab report and case history"] --> B{"Enough evidence?"}
    B -->|No| C["Request the missing observation"]
    C -->|Resume this case| A
    B -->|Yes| D["RSI diagnosis agent proposes a change and explains why"]
    D --> E["Factory builds an eligible menu"]
    E --> F["Scheduler reserves one choice and checks matrix admission"]
    F --> G["Lab measures speed and checks outputs"]
    G -->|Verified result| A
    A -.-> H["RSI identifies a recurring limitation"]
    H --> I["Develop a candidate capsule and replay decisions"]
    I --> J{"Qualify and authorize?"}
    J -->|Yes| K["Activate the revision for a future plan"]
    K -.-> F
    J -->|No| L["Keep the incumbent and record why"]
```

### The unit of change

A **Capability Capsule (CC)** is a versioned Factory capability with declared inputs, outputs and checks. A prediction CC answers a narrow question about a supplied menu. Changing its scoring method does not require permission to alter the objective, the eligibility rules, the reference outputs or the Lab.

A **recipe** describes an engine experiment. It may include the build, weight format and runtime settings. A **wave** is one managed trip from a proposal through a measured result and its review. A **pick** is one selection in an ordered search, including warm-up choices. A replay pick consumes an archived result. A live wave consumes Lab capacity.

### When a case stalls

The original failure was a case stuck at `needs_evidence`. A usable standalone report can support diagnosis. If a field is missing, the recovery path identifies the evidence source and requests the observation against the existing case. A mismatched report digest remains a rejection. The 30 successful Level 7 handoffs establish the normal return path. The later joint study recovered a pending QA request across a restart. Recovery from deliberately lost measurement evidence remains a separate question. [5, 14]

An early instrumentation trial showed why a request must match the available sensor. RSI kept asking for the cost of a function that request-level timers could not isolate. After wave 5 an operator stopped the controller and added a coverage check. RSI resumed the case with a source experiment. That run required intervention. The later 30-wave campaign ran unattended.

---

## The original C × D × R matrix

The Factory already had a way to propose and prioritize whole engine recipes. In the Scheduler, **C × D × R** means **Compute × Data × Runtime**. Each position in the matrix represents one combination of choices. Quantization is one of the data choices. [10]

| Axis | What can vary | Example of an interaction |
| --- | --- | --- |
| C · Compute | The implementation of an operation, such as a CUDA kernel or a fused graph. | A kernel may require a particular weight layout. |
| D · Data | How the weights are represented or placed, including quantization and offload. | A smaller weight pack may leave more GPU memory for runtime buffers. |
| R · Runtime | Execution settings such as speculative decoding mode, batch size and lookup length. | A larger draft batch may help one kernel and slow another. |

### From possible combinations to a Lab wave

For illustration, two compute variants, two weight formats and three runtime presets give **2 × 2 × 3 = 12** possible recipes before filtering. A kernel that works with only one format rules out all three runtime combinations for the incompatible pairing. The Lab never needs to build those three.

The Scheduler can narrow each dimension before combining choices. Its joint mode, called `post_cartesian`, scores complete combinations from a bounded pool. A cap limits how much of a large product it explores. Compatibility rules, prior failures, relevant measurement history and any applicable memory limits determine eligibility.

### How the original Scheduler ranked recipes

The standard wave selector uses `DefaultRooflinePredictor` to estimate throughput from the target hardware's compute and memory limits. Profile evidence can take priority over that score. The Scheduler retains the eligible parent as an anchor and can diversify the remaining selections so a wave covers several promising approaches.

**What counts as an improvement?** Stock order takes the next eligible recipe in the queue. The native matrix selector already ranks combinations. Beating stock order in a replay leaves open whether a learned scorer can outperform the native selector.

---

## How the prediction CC chooses a recipe

Suppose a Lab slot opens with 93 eligible settings. In the Level 7 prediction path, the Scheduler checks the budget and supplies the predictor with training features, observed speeds, untested feature vectors, a seed and queue ranks. It validates the returned index against that menu before dispatch. [2, 3]

### Representation and prediction

The Level 7 adapter records flash attention, speculation mode, batch size, lookup length, exact matching and supported runtime controls. It scales batch and lookup by 8 and 32 respectively. It rejects history tied to a different executable. The later joint study explicitly enrolled two builds and tracked their identities alongside the weight packs and runtime settings.

| Policy | Decision rule | Role in the Granite work |
| --- | --- | --- |
| Stock order | Take the first eligible item in the declared queue. | Cold start or approved fallback. |
| Additive Ridge | Fit a regularized linear model to passing observations. Choose the highest predicted throughput. | Selected in all 30 Level 7 waves. |
| Quadratic Ridge | Add squared and interaction effects so one setting can depend on another. | Approved challenger in Level 7. |
| BoTorch | Score potential improvement using predictive uncertainty. | Earlier offline replay. |
| TabPFN | Rank with a pretrained tabular model and pinned weights. | Earlier offline replay. |
| Tree ensemble | Average predictions from a bounded set of decision trees. | RSI-generated candidate evaluated on archives only. |
| Native Roofline | Rank whole recipes using the hardware model and native selection rules. | Default in the joint study. Its records call this policy `stock`, distinct from the replay queue. |
| RSI-calibrated Additive | Add the same learned correction to each Additive forecast. | Selected for live requests 11 and 12 in the joint study. |

### Choosing the model and choosing the job

For the live controller, each predictor forecasts up to three recent passing results in chronological order. Each forecast uses only earlier observations. With at least two comparisons and a valid incumbent forecast, a challenger must win a majority and lower mean symmetric relative error by at least **two percentage points**. Ties keep the incumbent. When training data are insufficient or an approved forecast is unavailable, the Level 7 fallback preserves queue order. The joint study's fallback uses native matrix ranking.

For positive measured speed `y` and forecast `p`, the comparison error is `2 × |p - y| / (|p| + y)`. A model can predict the average accurately while missing the exceptional configuration. This is why the later evaluation also measures actual choices.

The Scheduler records the chosen ID, policy revision, forecast and reason before dispatch. It accepts one verified outcome for that reservation. A retry reuses the decision. The next fit excludes parity failures, while the experiment history still records their cost.

---

## When prediction saved experiments

The earlier Q2_K replay asks a question that a single live trajectory cannot answer. Given the same measured archive and the same starting observations, which policy reaches the fastest correct recipe in fewer picks? [4]

### The 32-recipe experiment

The archive pools repeats of the same launch settings, averages speed and requires every repeat to pass output parity. The winner was `ngram-mod-b8-n4` at **620.23 tok/s**. The evaluator knew that value for scoring. The predictor learned a recipe's outcome only after selecting it.

Each order supplied the same first eight observations to every arm. Stock continued down that queue. The archived adaptive controller reviewed after picks 8 and 22, using eight rotated splits of the available data and the parity-first rank of one held-out choice. This scoring rule differs from the live controller's chronological forecast comparison.

| Starting order | Adaptive method at first hit | Adaptive pick | Stock pick | Fixed BoTorch pick | Saved vs stock |
| --- | --- | ---: | ---: | ---: | ---: |
| Archive | During warm-up | 6 | 6 | 6 | 0 |
| Seed 6 | BoTorch | 12 | 24 | 12 | 12 |
| Seed 7 | During warm-up | 4 | 4 | 4 | 0 |
| Seed 8 | Additive Ridge | 9 | 17 | 13 | 8 |
| Seed 9 | TabPFN | 11 | 19 | 13 | 8 |

*Read across a row. Pick numbers include warm-up. Stock positions were reconstructed from the original queue order. Fixed BoTorch received the identical prefix. The archive row combines repeats of one starting order.*

### What the comparison supports

In seed 8, Additive selected the winner on the first decision after warm-up. It saved eight measurements against the seeded queue and four against fixed BoTorch. In seed 9, TabPFN saved eight and two respectively. In seed 6, the adaptive controller simply chose BoTorch. The original archive order was already effective.

These five orders reuse the same measurements. They test sensitivity to order within one matrix. The comparison measures picks. The evidence covers queue order. The native C × D × R scorer was outside this comparison.

---

## The original Level 7 Granite campaign

The engineering question was whether evidence from one completed Lab job could change the next Factory decision without an operator carrying results between systems. Level 7 exercised that path on Bluezone using a private Factory checkout, the Lab Loop Manager, Lab Agent and live Cockpit. [5, 6]

| Element | Historical configuration |
| --- | --- |
| Workload and engine | Granite 4.0 H Tiny, Q4_K_M weights, f16 KV cache and one unchanged engine executable. |
| Platform | One leased RTX 4080 SUPER on Bluezone, CUDA 13.2, Python 3.12 and Node 24. |
| Starting evidence | 53 prior measurements and an eligible 842.05 tok/s parent from Level 6. |
| Objective | Standard Tier 2 client streaming throughput with correct, stable output. |
| Workloads | Code generation, long-context retrieval, long reasoning and structured JSON. |
| Policy scope | Human approval covered Additive Ridge, quadratic Ridge and stock order for this campaign. |

### Which agents actually ran?

**RSI diagnosis agent.** After each Lab result, the agent reviewed earlier attempts, throughput, draft-token acceptance and available CPU and GPU profiles. It proposed what to change next and why. The agent completed 30 diagnoses, one per wave. The Scheduler chose the configuration in all 28 prediction-led waves and both profiling waves.

**Factory and Scheduler.** The Factory varied permitted settings around an eligible parent. Four waves needed an alternate eligible menu when the initial generator could not supply a choice. Additive Ridge remained the selected predictor in every wave. The campaign used no new optimization capsule, Planner rewrite or engine source edit.

**Quality assurance.** The Lab automatically checked greedy tokens, text, stopping behavior and repeat stability against the reference. This campaign used no separate Factory QA or critic agent. The event history shows 30 unique jobs, 30 native Lab receipts, 30 passing quality checks and 30 UC6 passes.

**UC6.** This end-to-end check ties a Lab request and report to a fresh RSI observation and proposal visible in Cockpit. It verifies that the loop carried the evidence. A failed engine can still produce a valid UC6 result.

---

## Where prediction entered Level 7

Level 7 inserted a statistical choice **before the native matrix admission step**. The prediction CC chose one runtime recipe. The existing matrix planner then checked that exact recipe against its parent and exclusions. The normal Factory scorer remained available to ordinary waves. [6, 10, 11]

```mermaid
flowchart TD
    A["RSI diagnosis agent proposes which runtime settings to vary"] --> B["Factory generates eligible untested recipes"]
    B --> C["Additive Ridge forecasts throughput and selects one"]
    C --> D["Scheduler reserves the recipe and checks parent plus candidate"]
    D --> E["Lab measures one new job"]
    E -->|Verified result on the same case| A
```

### Why a menu of 93 became a 1 × 1 × 2 check

The recorded campaign used a single executable with flash attention on throughout (**C**) and one Granite Q4_K_M weight pack (**D**). The adapter grouped speculation and its tuning settings into a single runtime choice (**R**). Adding hybrid memory splitting changed that runtime choice.

| Decision point | Wave 14 | Wave 15 |
| --- | --- | --- |
| Eligible recipes before prediction | One variant of the 842.05 parent | 93 variants of the 849.22 parent |
| Ridge selection | The only option, with hybrid memory splitting enabled | The last option in queue order, with lookup 31 and minimum draft length 3 |
| Native matrix check | 1 C × 1 D × 2 R | 1 C × 1 D × 2 R |
| New Lab jobs | One | One |

The two runtime entries were the existing parent and the reserved challenger. Inside `admit_engine_experiment`, the Scheduler assigned a score of 1 to the reserved combination and 0 to alternatives. It required the matrix to return exactly the parent and that challenger. It reused the parent's recorded result and sent only the challenger to the Lab.

**What Ridge changed.** On wave 15, Ridge moved a recipe from the back of the queue to the front. On wave 14, RSI proposed the setting that produced the peak and the Factory generated just one eligible recipe. Any ordering policy would have chosen it.

---

## What happened at 849 tok/s

Ridge departed from the first eligible recipe in **10 of the 13 waves before the peak**. Across the entire campaign it did so in 19 of the 24 waves with a choice. Each comparison uses the head of that wave’s frozen queue. The winning wave itself had only one option. [5, 6]

| Wave | What moved the search | Standard tok/s |
| --- | --- | ---: |
| 13 | A slower result left the 842.05 parent in place. An earlier trial had varied two settings together. The RSI diagnosis agent proposed testing hybrid memory splitting alone. | 830.48 |
| 14 | The Factory enabled hybrid memory splitting alone. Flash attention, ngram-mod, lookup 32, batch 8 and minimum draft length 4 stayed fixed. Ridge used 66 observations and forecast 826.64. | **849.22** |
| 15 | The new parent supplied 93 variants. Ridge picked the last recipe in stock order, with lookup 31 and minimum draft length 3. RSI retained the slowdown as evidence and kept the wave 14 parent. | 812.16 |

### Why the prompt history matters

The standard panel ran a completion before repeated streaming. The first-seen panel used a separate process and streamed each prompt once without priming. On the repeated prompts the winning recipe accepted all 1,326 drafted tokens. On first-seen prompts it proposed none. High acceptance describes the tokens the system could propose. It says nothing about how often new text supplies an opportunity to draft.

| Reported client rate | Standard tok/s | First-seen tok/s |
| --- | ---: | ---: |
| Median across 30 waves | 823.38 | 381.79 |
| Wave 14, standard winner | 849.22 | 380.85 |
| Highest in each panel | 849.22 (wave 14) | 387.88 (wave 20) |
| Later two-device mean for wave 14 recipe | 802.24 | 374.49 |

The later standard checks measured 816.96 and 787.52 tok/s. The original peak exceeded its parent by 7.17 tok/s, about 0.85%. The device results alone span 29.44 tok/s. They illustrate the sensitivity of a single peak, without estimating its sampling error.

**Would stock have reached 849 sooner?** Given wave 14's menu, stock would have chosen the same recipe. Earlier choices could have changed the diagnosis agent's proposals and the resulting menus. There was no matched stock-only run or native full-matrix comparison.

---

## An earlier RSI-generated prediction CC in replay

An improvement system needs a way to turn an observed weakness into an executable candidate. The tree-policy experiment provides a concrete example. Its outcome also explains why better prediction on development data is insufficient for activation. [7]

### 1. Detect a limitation

The Run 6 replay started with eight released observations, seven of which passed parity. On the eighth, Additive Ridge predicted 414.85 tok/s against 440.22 measured. The 5.76% relative error exceeded the discovery trigger. Conditional effects between settings were a plausible explanation. The miss alone could not establish the cause.

### 2. Generate and seal the candidate

RSI evaluated four permitted tree definitions on three chronological development splits. The chosen ensemble used eight trees, maximum depth two, minimum leaf size one and access to all features at a split. Mean absolute percentage error was 2.67% versus 3.88% for Additive on those splits.

The generated artifact was a bounded tree definition executed by a versioned interpreter. RSI sealed its definition, evidence, feature schema, hypothesis and revision. A separate worker checked cold-start behavior and repeated fitted selection. This path adds a policy without letting generated code rewrite Scheduler dispatch.

### 3. Evaluate the decisions

Both policies received the same eight warm-up observations. Each then saw only the results it selected. The comparison used best parity-passing throughput by pick 16 and the first pick to reach each archive's target. Run 6 used seed 6 and Q2_K used seed 8.

| Archive and policy | Best at 16, tok/s | Target pick | Parity failures over full budget |
| --- | ---: | ---: | ---: |
| Run 6, Additive | 453.58 | 39 | 11 of 40 |
| Run 6, tree | **492.83** | **16** | 9 of 40 |
| Q2_K, Additive | 620.23 | **9** | 0 of 32 |
| Q2_K, same tree | 620.23 | 11 | 0 of 32 |

**The evaluator recommended keeping Additive.** The tree reached the Run 6 target 23 picks earlier. With its definition frozen, it reached the Q2_K target two picks later. Both archives had already informed development work. Neither served as an independently reserved validation campaign. The tree qualified for further evaluation and received no live activation.

---

## When the Factory should reject a change

A system that can generate code also needs to recognize when the proposed fix belongs elsewhere or makes the product worse. Two subsequent investigations tested those boundaries. [8, 9]

### Locate the owner before making a patch

In separate Level 9 diagnostic cases, RSI's component investigators examined accepted plans, execution evidence and repository context without seeing the injected fault labels. The visible symptom was similar. The repair routes differed.

| Evidence from the investigation | Factory response |
| --- | --- |
| A required batch disappeared after the capsule returned its result. A follow-up inspection identified the missing third batch. | One Scheduler request and one verified candidate. The isolated probe preserved batch identity and order at capacity four. No capsule repair was requested. |
| The delivery-batch capsule itself returned two batches for nine records at capacity four. | One capsule repair request was admitted even after redelivery. The isolated provider was unconfigured, so child implementation remained pending. No Scheduler change followed. |

### Test the capability in its consumer

Level 10 took a different route. The earlier 1,326 accepted drafts suggested a question. If the engine could propose more tokens per step, could it spend less time on verification? RSI used CC Factory to create `optimization.acceptance_width_step`. It passed its fixture checks and proposed increasing width from 8 to 10.

The real workload measured **673.22 tok/s**. It accepted 729 of 780 drafts, produced unstable output and failed parity on all four workloads. Counters showed expansion beyond eight, although exact per-step widths were unavailable. The final review required a separately authorized recovery after the review process failed. No duplicate Lab job was submitted.

The receipt reached RSI, UC6 passed and the change was rejected. A separate width-8 check on the same binary passed all four workloads on both devices, averaging 807.07 tok/s. That check was outside the managed campaign.

### What the failure taught us

Acceptance rate cannot substitute for output equivalence. A capsule needs checks on its declared behavior, its execution inside the consumer and the resulting product quality. A broader width can satisfy the first two while failing the third.

---

## A path into the Factory

The most useful product of the experiment is a reusable way to evaluate a new decision rule. The following pattern combines the controls exercised in the Scheduler study with proposed criteria for future adoption. It does not imply a shared deployment. [1, 2, 7]

| Stage | What RSI and the owner must establish | Evidence to retain |
| --- | --- | --- |
| Identify | Find a recurring, measurable failure or missed opportunity. Determine who owns the decision. | Case, comparable receipts, missing evidence and an alternative explanation. |
| Specify | State what the candidate can change and what must remain fixed. Define a falsifiable benefit. | Input schema, allowed output, objective, constraints and budget. |
| Implement | Build an adapter or capsule behind that contract. Route a genuine orchestration change to its owner. | Source, method reference, revision, dependencies and checkpoint if applicable. |
| Qualify | Check bounded execution, cold start, malformed responses, repeatability and failure behavior. | Candidate identity, test inputs, timeouts and fallback records. |
| Compare | Hide unselected outcomes. Use identical starting evidence, budgets and constraints. Test on new campaigns. | Per-choice history, passing throughput, failures, cost and uncertainty. |
| Activate | Present the recommendation for human admission and scoped activation at a future boundary. | Approved revision, scope, expiration, previous policy and rollback conditions. |
| Observe | Trace actual use in the consumer. Reassess benefit as workloads change. | Reservation, implementation used, verified result, rejection or continuation reason. |

### An example beyond prediction

Suppose the Planner repeatedly decomposes a build into tasks that compete for the same GPU. RSI could propose a new decomposition heuristic. The Planner would own legality, dependencies and resource constraints. The candidate would return a proposed decomposition. An independent check would reject missing outputs and invalid edges before scheduling.

The relevant endpoints would be time to a valid build, failed work, peak resource demand and final engine quality. A faster inner task would have little value if the whole plan finished later. This is a proposed extension. The Granite peak involved no Planner change.

**Operating boundary.** Allow RSI to propose and evaluate a capability. Keep the referee, reference outputs, budget authority and activation controls outside the candidate. Roll back by selecting the previously admitted revision for future plans. Preserve running plans and their evidence.

---

## Extending prediction to the full matrix

**On 17–18 December, the isolated Factory scored complete recipes inside its native `combine_cdr` step.** In Level 7, the matrix received a challenger that prediction had already chosen. In the new study, the Scheduler first froze the eligible combinations, recorded what Roofline would choose and used the active policy to rank that same menu. It retained the measured anchor and sent one new recipe to the Lab. [11–13]

| Axis | Initial study | Q2_K follow-up |
| --- | --- | --- |
| C · Compute | Level 7 and Level 10, each with a distinct executable digest | Both builds remained available. |
| D · Data | Q4_K_M and Q2_K weight packs, each with its own reference | Q2_K stayed fixed. |
| R · Runtime | Six presets varying thread count and tuning flags | Eight more presets expanded the menu to 14. |

The initial **2 × 2 × 6 = 24** combinations yielded 21 eligible recipes including the anchor at the first default decision. By request 19, the Lab had measured 13 distinct combinations from that panel, comprising all 12 Q2_K recipes and the Q4_K_M reference. Expanding the runtime menu for Q2_K opened 16 new combinations across the two builds. The Lab measured three of them.

### From the default predictor to a live RSI-generated CC

Engineers connected the matrix scorer to the Scheduler and supplied the bounded menu, measurement rules and activation controls. Jiuwen DeepAgent investigated the case, retrieved evidence, consulted Factory and Lab QA and chose to create a prediction CC. Its author used the last three forecast errors to propose a calibration rule. [12]

**Generated forecast = Additive Ridge forecast + 23.89 tok/s.** This is a correction to predicted speed. Adding the same constant to every candidate preserves Additive's ordering. In the development replay both methods picked the same recipe and the measured gain was zero. The evaluator recommended keeping Additive and qualified the candidate for an isolated trial. The earlier tree ensemble remained offline.

A human approved the exact revision for future decisions in the private study. The Factory admitted it alongside Additive and the native fallback. The adaptive controller initially retained Additive. At request 11 the correction won all three chronological forecast comparisons, reducing mean symmetric relative error from 4.75% to 2.19%. That cleared the two-percentage-point rule. The controller used the generated method on requests 11 and 12.

```mermaid
flowchart TD
    A["Default Roofline waves and verified Lab reports"] --> B["Jiuwen investigates and authors a forecast correction"]
    B --> C["Independent replay and qualification"]
    C --> D["Human approves the isolated trial"]
    D --> E["Factory freezes the eligible C × D × R menu"]
    E --> F["Record Roofline choice and rank with the active method"]
    F --> G["Scheduler reuses the anchor and dispatches one recipe"]
    G --> H["Lab Manager and Agent measure speed and check output"]
    H --> I["RSI ingests the report and Cockpit shows the next proposal"]
    I -->|Updated evidence| E
```

### Two consecutive dispatches

| Lab request | Eligible recipes scored, including anchor | Roofline recommendation | Actual dispatch with the generated CC | Repeated tok/s | First-seen tok/s |
| --- | ---: | --- | --- | ---: | ---: |
| 11 | 14 of 14 | Level 10 · Q4_K_M · runtime 2 | Level 7 · Q2_K · stock runtime, 8 threads | **983.28** | 507.28 |
| 12 | 13 of 13 | Level 10 · Q4_K_M · runtime 2 | Level 7 · Q2_K · runtime 3, 6 threads | 956.22 | 507.32 |

Request 11 changed all three choices relative to Roofline. Request 12 named request 11's report as its parent and used it in the next forecast comparison. The released observation count rose from 11 to 12. The Lab measured only the selected recipe at each decision, so the recorded Roofline alternative has no matching speed measurement at that point. [13]

Across the study, **seven measured selections differed from Roofline**. Additive made five of those selections and the generated method made two. These records show where statistical ranking changed dispatch. The constant correction alone cannot explain a different choice from Additive.

---

## What the new Bluezone runs measured

The private Lab Manager and Lab Agent ran the Factory's `factory.engine-experiment` workload on one leased Bluezone RTX 4080 SUPER. Each measured job used the same four standard Tier 2 prompts as the Lab benchmark, with separate repeated and first-seen streams. [13, 14] The subsequent two-GPU confirmation used the standard Tier 1 and Tier 2 benchmark. [15]

The single-GPU tables below cover requests 1–22. A [six-request continuation](../../packages/software-factory-rsi/specs/rsi-m2-reproduction/tasks.md#ac6-and-ac7--continuing-the-approved-q2-search-december-18) used the same Q2_K menu and predictor. All six passed output parity, repeat stability and UC6. The combined record contains **27 measured jobs from 28 requests**. The first three continuation jobs coincided with high CPU contention, which limits comparisons across the six.

### Controls and search

| Physical requests | Stage | Repeated tok/s in request order | First-seen tok/s in request order |
| --- | --- | --- | --- |
| 1–2 | Historical Level 7 Q4_K_M recipe rechecked | 832.23, 810.77 | 383.07, 381.30 |
| 3–5 | Default Roofline, Q2_K | **958.44**, 954.41, 948.57 | 509.70, 508.79, 501.34 |
| 7–10 | Additive Ridge, Q2_K | 950.50, 957.48, 979.38, 959.52 | 505.32, 504.25, 504.07, 502.73 |
| 11–12 | RSI-calibrated Additive, Q2_K | **983.28**, 956.22 | 507.28, 507.32 |
| 17–19 | Remaining initial Q2_K recipes, Additive | 951.00, 970.96, 953.82 | 506.88, 505.29, 503.53 |
| 20–22 | Expanded Q2_K runtime menu, Additive | 963.17, 951.39, 943.27 | **512.58**, 503.39, 349.25 |

The fresh Q4_K_M controls averaged **821.50 tok/s** on repeated prompts and **382.18 tok/s** on first-seen prompts. They provide context for the historical 849.22 result. Changing to Q2_K changes the weights and can change the output. Passing each pack's own reference checks leaves the question of equivalent model quality open.

Request 6 stopped before measurement because its case wave number was already in use. Request 7 reused the frozen decision under a fresh wave number. Both consumed a request slot. Requests 13–16 repeated fixed selections as shown below.

In requests 20–22 the Factory selected Level 10 with lookup length 24, minimum draft length 3 and CUDA graph optimization respectively. **The two panels favored different recipes.** Request 20 led the first-seen panel at 512.58 tok/s. Request 11 led the repeated panel at 983.28 tok/s.

### Confirming the two selected Q2_K recipes

The operator approved four same-pack runs on the same GPU and workloads. The Lab repeated the best default selection from request 3 and the best generated-CC selection from request 11 in **default → RSI → RSI → default** order. The original search peaks are excluded from both means.

| Q2_K recipe | Requests | Repeated tok/s | Repeated mean | First-seen tok/s | First-seen mean |
| --- | --- | --- | ---: | --- | ---: |
| Default selection · Level 10, runtime 2 | 13, 16 | 965.58, 956.34 | 960.96 | 505.53, 504.02 | 504.77 |
| RSI selection · Level 7, stock runtime | 14, 15 | 969.78, 963.30 | 966.54 | 507.48, 507.23 | 507.35 |

The observed difference was **+5.58 tok/s (+0.58%)** on repeated prompts. Means and differences use the unrounded samples. Both recipes passed parity and stability. With two repeats each, these measurements describe two selected configurations on one GPU. A comparison of search policies would give each policy its own campaign and equal budget.

### Standard two-GPU Lab confirmation

On 18 December, the Lab ran the recipe from request 11 and the stock engine on each of two Bluezone RTX 4080 SUPER GPUs. Both used the same Granite Q2_K weights and f16 KV cache. The Level 7 recipe averaged **922.18 tok/s** per GPU across Tier 2, a **3.01× speedup over stock** (306.43 tok/s). The table reports client-stream throughput in tok/s. [15]

| Tier 2 workload | Level 7 GPU 0 | Level 7 GPU 1 | Level 7 mean | Stock mean |
| --- | ---: | ---: | ---: | ---: |
| Code generation | 974.44 | 937.97 | 956.20 | 305.74 |
| Long-context retrieval | 868.04 | 852.63 | 860.33 | 305.61 |
| Systems reasoning | 962.70 | 907.96 | 935.33 | 307.56 |
| Structured JSON | 934.93 | 938.75 | 936.84 | 306.81 |
| **All four workloads** | **935.03** | **909.33** | **922.18** | **306.43** |

The stock engine averaged 310.19 tok/s on GPU 0 and 302.67 tok/s on GPU 1. Both GPUs passed Tier 1 and Tier 2. All 20 timed Level 7 outputs matched both the stock output on the same GPU and the archived request 11 output in token IDs, text and stop reason. The paired mean was 6.21% below the single-GPU search peak of 983.28 tok/s.

**Which baseline matters?** The 3.01× ratio compares the complete Level 7 configuration with the Lab's stock engine. In request 11, `stock` names a runtime option on the Level 7 build. The earlier 0.58% difference compares the two recipes that the Factory Scheduler selected under its default and RSI policies on one GPU. Neither comparison isolates the predictor's contribution.

### What the autonomous loop demonstrated through request 22

- **Lab and Cockpit.** Of 22 physical requests, 21 produced measurements across 16 distinct recipes. All 21 passed output parity, repeat stability and a fresh UC6 check linking the Lab report to RSI and Cockpit. [13]
- **Evidence and QA.** Jiuwen retrieved seven verified case records. Factory QA returned six replies and Lab QA returned five. A stored Factory question survived a daemon restart and resumed the same case. A separate instruction-file encoding fault required a repair before QA could answer the pending question. [14]
- **Learning and source investigation.** Later rounds reused the case history. Requests 20–22 used 16, 17 and 18 released observations. Jiuwen traced a timed CUDA matrix multiplication to four possible source locations. The timer identified the operation and shape but left the executed kernel unresolved. No new engine build qualified from that investigation.
- **Model accounting.** Jiuwen used the PC's authenticated Codex adapter with `gpt-6.1-sol`. The controller reconciled all 85 provider calls across 72 logical invocations. Input totaled 1,975,975 tokens, including 379,008 cached tokens. Output totaled 52,499, bringing the study to **2,028,474 tokens**. An earlier call with unknown usage remains recorded under its separately retired allowance. [14]

### What remains open in the M2 build plan

This study supplied a one-node `operations.matrix` plan to the native Scheduler. Operators approved the menu expansions and policy scope. Further work includes autonomous proposal and qualification of new options, a measured source or Planner change in its actual consumer, and evidence that lessons transfer to independent campaigns. Human activation remains a separate decision for future plans.

---

## How to test the speed of discovery

**Prospective publication protocol.** The three studies below would distinguish the order of experiments from the performance of the full Factory. The isolated Granite results above leave these comparisons open.

### A. Does the policy order experiments better?

Freeze a finite, fully measured menu for each independent evaluation campaign. Keep outcomes outside the policy process. Reserve campaigns before method development. Within each starting order, give stock, fixed Additive, the frozen adaptive controller and any separately qualified challenger the same eight observations. Release one selected outcome at a time. Keep the eligibility rules, original tie order and budget identical.

Use best parity-passing client tok/s at pick 16 as the primary endpoint. Report cumulative best at 8, 12, 16 and the final budget. Record first pick to a predeclared target, failures, fallback use and selection cost. A target reached during warm-up earns no credit for model selection. A miss stays visible as a miss at budget.

### B. Does the full system reach the target earlier?

Start isolated stock and predictive campaigns from copies of the same case and compatible evidence. Freeze the generator code, initial recipe, diagnosis instructions, reference, model, hardware class and total budget. Let each campaign produce its own future menus from its own results. This measures the consequence of changing the policy throughout the loop.

Allow up to 30 new waves per arm. Track first and independently confirmed crossings of 849 tok/s on repeated prompts. Alternate devices and run order across campaigns. Record queue, model, build and Lab time plus GPU-seconds. Keep first-seen results separate.

### C. Can a learned scorer improve a full matrix wave?

Give the native and learned scorers identical compute, data and runtime options. Freeze the cap, compatibility rules, device profile, history, parent, diversity policy and budget for new deliveries. Log the eligible set and selected recipes. Compare the best passing rate after the same number of new deliveries. Count rejected builds, parity failures, fallback use and GPU time. Exclude reused anchors from the new-delivery count.

### Interpretation and adoption

Report hits, misses and time spent. Cap picks at the budget for misses and show hit rates alongside this measure. Estimate differences within each campaign before aggregating. If enough campaigns are available, resample entire campaigns to construct 95% bootstrap intervals. Keep all orders and device repeats from the same campaign together.

Set the minimum useful benefit, overhead limit, confirmation rule and campaign count in advance. Report inconclusive outcomes.

---

## Rerun record

*Pending. Use one copy per campaign group and attach per-pick records.*

### Freeze before the first pick

| Field | Value |
| --- | --- |
| Campaign IDs and independent unit | |
| Revisions, archive digest and hardware | |
| Workload, reference and parity rules | |
| Warm-up IDs, order, seeds and budget | |
| Target, minimum benefit and overhead limit | |
| Confirmation rule and sample size | |

### A. Fixed-menu search

| Policy | Best at 16, tok/s | Hit / total | First pick | Parity fails | Cost, s |
| --- | ---: | ---: | ---: | ---: | ---: |
| Stock order | | | | | |
| Additive Ridge | | | | | |
| Adaptive | | | | | |
| Challenger | | | | | |

### B. End-to-end search

| Policy | First hit, wave | Confirmed wave | Best tok/s | GPU-s | UC6 passes / jobs |
| --- | ---: | ---: | ---: | ---: | ---: |
| Stock order | | | | | |
| Predictive | | | | | |

### C. Full C × D × R comparison

| Scorer | Eligible | New jobs | Best tok/s | Parity fails | GPU-s | Fallbacks |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Native joint | | | | | | |
| Learned joint | | | | | | |

### Interpretation and disposition

| Field | Value |
| --- | --- |
| Misses, warm-up hits and failed attempts | |
| Effect estimate and uncertainty | |
| Wall time, overhead and device details | |
| Recommendation and scope | |
| Decision record and evidence location | |

---

## Methods and evidence guide

### Metric definitions

**Single-GPU study throughput.** For each streaming sample, divide the number of inter-token intervals by the elapsed seconds from the first token to the last. Average sample rates within each workload and then average the four workload rates equally. The standard panel used two repetitions per workload. This rate excludes time to first token. A median across waves describes the campaign, while the maximum identifies one selected recipe.

**Paired Lab throughput.** Each GPU runs both configurations independently. Tier 1 checks two workloads once each. Tier 2 measures all four workloads twice. Across both GPUs, that gives 4 Tier 1 and 16 Tier 2 timed outputs per configuration. The client counts tokens arriving after the first streamed chunk and divides by the elapsed time from the first to the last chunk. For each GPU, the Lab takes the median of the two rates for each workload and averages the four medians equally. The paired score is the mean of the two GPU scores. The speedup divides the unrounded Level 7 score by the unrounded stock score. [15]

**Archive objectives.** Run 6 used a three-prompt fresh-decode mean with same-format output parity. Its first eight releases came from Run 5. Run 6 entries became eligible at pick 9. The historical replay interleaved GPU queues, with Q4_K_M on one GPU and Q2_K on the other. Quantization and device are confounded. The separate Q2_K matrix used pooled observations. Comparing absolute rates across these protocols would conflate engine, data and measurement changes.

**Selection efficiency.** At budget `b`, take the largest measured throughput among eligible, passing selections through `b`. Record no passing result when that set is empty. For a common target, subtract the adaptive first-hit pick from the stock first-hit pick only where both hit. Report misses and warm-up hits separately. A pick is a unit of search effort and has no fixed duration.

**Matrix accounting.** Count distinct viable combinations after screening, then count the new jobs dispatched. Record any reused parent separately. The size of a runtime menu and the size of its later admission check refer to different stages.

### What an independent reader can verify

The implementation record identifies the decision rules and includes a sealed tree proposal and two single-choice examples. The full archive files, campaign journals and raw prompts are access-controlled. Readers with access can follow the reproduction commands in the pinned task record. A reader without the restricted archives can inspect the algorithms and examples but cannot reproduce all hardware findings independently.

| Record | Identifier for matching evidence |
| --- | --- |
| Scheduler implementation | `813522794663d632eca37fbf5f49516d89145c77` |
| Original Level 7 M2 base, with local extensions | `ffbeda61be656bdadfa8ed57c2b608d2ae92092c` |
| Original Level 7 Q4_K_M peak | Wave 14, case wave 68 |
| Tree definition | Eight trees, maximum depth 2, minimum leaf 1, all features. |
| Joint Granite study | Bluezone, 17–18 December 2026 |
| Joint study M2 base, with isolated extensions | `9062394cc99d2eb8bdd7c4f788d912d15fa2ec06` |
| Jiuwen prediction CC revision | `37d346dd8784b35c3eb56f5b77a2ba297c2a33f00830f89e24d224ca4b324dd5` |
| Default Q2_K selection, request 3 | Level 10, runtime 2 |
| Generated CC selections, requests 11 and 12 | Level 7, stock and runtime 3 |

*The later Scheduler revision reproduced the decisions in all 30 Level 7 waves and 10 Level 9 waves. The original campaign used the earlier M2 base and its isolated extensions.*

---

## Source notes and reproducibility

The references identify the implementation and contemporaneous evidence. Repository access may be required. The archive tables use historical results.

### Factory and policy sources

**[1] RSI workbench.** The [maintained workbench design](https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/813522794663d632eca37fbf5f49516d89145c77/docs/architecture/design-package/side-systems/rsi-workbench.md) describes the separation of proposal, independent checks and human activation. The [capsule design](https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/813522794663d632eca37fbf5f49516d89145c77/docs/architecture/design-package/2-capability-capsules.md) defines the unit of change.

**[2] Scheduler integration.** [Prediction specification](https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/813522794663d632eca37fbf5f49516d89145c77/packages/software-factory-rsi/specs/rsi-prediction/spec.md) and [implementation proposal 470](https://github.com/Stellven/Inferece-Engine-SW-Factory/pull/470). These describe the candidate interface, reservations, admission and replay scope.

**[3] Decision rules.** [Live feature adapter](https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/813522794663d632eca37fbf5f49516d89145c77/jiuwenswarm/factory/engine_prediction.py), [adaptive review](https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/813522794663d632eca37fbf5f49516d89145c77/jiuwenswarm/factory/prediction_adaptive.py), [model adapters](https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/813522794663d632eca37fbf5f49516d89145c77/jiuwenswarm/factory/prediction_models.py) and [quadratic Ridge](https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/813522794663d632eca37fbf5f49516d89145c77/jiuwenswarm/factory/prediction_ridge.py). These distinguish model selection from recipe selection.

**[4] Q2_K.** [Archive loader](https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/813522794663d632eca37fbf5f49516d89145c77/jiuwenswarm/factory/prediction_archives.py) and [verification record](https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/813522794663d632eca37fbf5f49516d89145c77/packages/software-factory-rsi/specs/rsi-prediction/tasks.md). The source matrix is `dec14-granite-three-model-replay.json`. In seeded order, start with stock and shuffle the remaining sorted IDs using Python's random generator seeded with 60,000 plus the listed seed. The matched trajectories are in `dec14-q2-adaptive-vs-botorch.json`.

### Campaign and discovery evidence

**[5] Receipt handoff.** [Implementation proposal 468](https://github.com/Stellven/Inferece-Engine-SW-Factory/pull/468) and isolated RSI-M2-REPRODUCTION AC 18. The earlier instrumentation intervention is described in the same private task history. Level 7 waves 1 through 30 correspond to case waves 55 through 84. Wave 14 is case wave 68.

**[6] Hardware confirmation.** [Granite replay and device results, V07](https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/813522794663d632eca37fbf5f49516d89145c77/packages/software-factory-rsi/specs/rsi-prediction/tasks.md#v07-granite-replay-and-hardware-confirmation). The standard recheck used a private Lab harness. It did not start another diagnosis campaign.

**[7] Candidate discovery.** [Tree discovery, V06](https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/813522794663d632eca37fbf5f49516d89145c77/packages/software-factory-rsi/specs/rsi-prediction/tasks.md#v06-autonomous-prediction-cc-discovery), [sealed proposal](https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/813522794663d632eca37fbf5f49516d89145c77/packages/software-factory-rsi/specs/rsi-prediction/evidence/tree-proposal.json) and [candidate generator](https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/813522794663d632eca37fbf5f49516d89145c77/jiuwenswarm/factory/prediction_discovery.py). V06 records archive digests, policy revisions, qualification commands and separate pick reproductions.

**[8] Owner attribution.** [Implementation proposal 469](https://github.com/Stellven/Inferece-Engine-SW-Factory/pull/469) and isolated RSI-PLANNER-ADMISSION AC5 cover the blind routing cases. The Scheduler repair and capsule request have different completion states.

**[9] Optimization CC.** Isolated RSI-M2-REPRODUCTION AC 21, qualification record, managed samples, UC6 record and fallback confirmation. The width-10 trial was a recovered run. Raw evidence remains private.

**[10] Original matrix.** The [C × D × R wave selector](https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/813522794663d632eca37fbf5f49516d89145c77/jiuwenswarm/factory/ccs/cdr_wave_selector/run.py#L48-L94) supplies the existing hardware scorer. The [matrix planner](https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/813522794663d632eca37fbf5f49516d89145c77/jiuwenswarm/factory/variant_matrix.py#L872-L1020) bounds the product, filters combinations and selects a wave.

**[11] Original integration points.** The [managed wave](https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/813522794663d632eca37fbf5f49516d89145c77/packages/software-factory-rsi/operations/prediction-wave.mjs#L38-L93) reserves one recipe before [native admission](https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/813522794663d632eca37fbf5f49516d89145c77/jiuwenswarm/factory/scheduler.py#L320-L361). That revision also exposes a [joint scoring interface](https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/813522794663d632eca37fbf5f49516d89145c77/jiuwenswarm/factory/rsi_predictor_bridge.py#L16-L42) and [Scheduler ranking hook](https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/813522794663d632eca37fbf5f49516d89145c77/jiuwenswarm/factory/scheduler.py#L199-L226). The later study used the isolated implementation identified below.

### Joint Granite study, 17–18 December

**[12] Authorship and activation.** The private study's `evidence` directory retains `prediction-candidate.json`, `prediction-review.json` and `prediction-activation.json`. Follow the candidate revision through its development replay, human approval and enrollment. The isolated `operations/qualify-engine.mjs` supervisor used `operations/qualify_matrix.py` and the Factory's `matrix_prediction.py` to dispatch the native `combine_cdr` node.

**[13] Lab and Scheduler evidence.** Match each physical request in the study ledger to its numbered folder in the native evidence archive. For requests 11 and 12, compare the frozen menu and score keys in `factory-selection.json` with the selected IDs, Lab report, raw timing samples and `uc6.xml`. Request 11's report digest appears in both the parent field and the chronological comparison records for request 12.

**[14] Recovery and accounting.** The ledger records QA requests and replies, the daemon restart, source lookups and per-invocation usage. Match provider calls by wire ID and count cached tokens within input. The following SHA-256 digests identify the restricted study files.

| Private artifact | SHA-256 |
| --- | --- |
| `threshold-final-results.json` · cumulative ledger | `14cc1fecf4fef8658ddf43043f8909dfc1e705da13a63f436f6eb31333829b56` |
| `native-threshold-job-proofs.zip` · Factory, Lab and UC6 evidence | `0df799864de0e4c5ddd8110e60fc400a4ed7dae3ed5db00183b8435de819e0d5` |
| `threshold-final-source.zip` · isolated source and manifests | `ab83585589aaa2ffab4ef4d71bb2fd799e3c2c3b91c3b6fb79541ed0e9f36c53` |

**[15] Standard paired Lab measurement.** This standalone confirmation ran outside the single-GPU study. It called the [paired benchmark](https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/9062394cc99d2eb8bdd7c4f788d912d15fa2ec06/jiuwenswarm/factory/gui_wave_lab.py#L307-L548) directly in the isolated study checkout. A private launcher reproduced the tuning settings that the standard runtime parser could not express. The executable, libraries, model and workloads matched request 11. The Lab controlled GPU leases, isolation, warmup, [client timing](https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/9062394cc99d2eb8bdd7c4f788d912d15fa2ec06/jiuwenswarm/factory/bluezone_screen.py#L145-L195), parity and scoring.

To verify the result, compare each GPU's Tier 1 and Tier 2 samples against its stock control, then recompute the Tier 2 means and compare them with `leaderboard.json`. The restricted archive `paired-lab-evidence.tar.gz` has SHA-256 `79b153ad117fcb70340a3b21192db8f7f595bb726949c48a655305911b043b39`.

**Publication scope.** The evidence supports an isolated implementation and a reproducible policy decision. Claims of improved time to target on live hardware or broad gains across models require the prospective evaluation.

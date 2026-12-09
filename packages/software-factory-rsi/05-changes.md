# 5. Changes

## Rules for every change

1. **One change per session, to one object.** Otherwise the result cannot be attributed.
2. **Reusable, not task-specific.** A change must be stated without naming the task that exposed it. "Use an expert cache of 200 entries for model X on Spark" is a patch. "Size the cache from measured selection frequency and the allocatable pool" is a capability.
3. **Inside what the author allowed.** Only paths in `mutable_paths`, which sit inside the CC's `evolution.may_change`. Missing or empty means nothing may change. A touched path outside the list is a security violation and ends the session.
4. **Interface frozen.** Name, ports and the interface contract do not change (`frozen_contract_ref`). A change that needs a new interface is a new CC.
5. **A new version, never an edit.** The child gets its own identity and a lineage back to the parent. The packager writes lineage, never the proposer.
6. **Never change a thing and its judge together.** A CC and its check bundle are not changed in the same session, or in overlapping sessions.
7. **State what would disprove it** before any hidden evaluation.
8. **Declare predictions.** (RRSI) Every change states: the condition under which it takes effect; the runs or tasks it expects to change; why the success habits are preserved; why it should hold on tasks it has not seen; and its regression risk. The prediction is registered in RSI memory before the lab runs anything (section 9). (SIM) Predictions are scored after evaluation (section 6).
9. **The declared part must show in the diff.** (RRSI) A change declared as a skill change that only edits a tool is re-labelled from the diff, so the ledger records what was really tried.
10. **Do not repeat a rejected mechanism unchanged.** (RRSI) The ledger and RSI memory are read before proposing. A tested direction is revisited only with new justification. (SIM)
11. **Apply standing changes at run boundaries.** A new default takes effect in a later run. A pending Scheduler request can select a qualified CC for a newly finalized dispatch under the existing task policy. A release never rewrites an existing dispatch pin or a prior Verifier verdict.

## Critic review before the lab (RRSI)

Evaluation is expensive and hidden queries are limited, so every diff is reviewed by a critic before either is spent. The review is a veto, not a score, and it is not the referee.

First a deterministic check rejects a diff that contains: task, benchmark or fixture names; grader or scoring paths and terms; credentials; paths outside `mutable_paths`; network installs.

Then a critic reviews the diff against six reject classes:

| Class | Example in the factory |
|---|---|
| Task specialisation or leakage | A skill that names a model, a machine or a value that only fits the task that exposed the problem |
| No-op, or safety disabled | A change that has no effect on behavior, or removes a check, a limit or a fallback without replacing it |
| Gaming the judge | Output shaped to satisfy a verifier's wording instead of the property it checks |
| Undeclared bundling | More than the one declared change |
| Run-time leakage | Results from one task carried into another through memory or cached files |
| Unbounded work | A new loop, retry or search with no limit |

The proposer may repair and resubmit at most 5 times (`proposed`, from RRSI). A review that cannot be parsed is a reject. A reject is recorded in the ledger with its class.

The critic should not be the proposer. RRSI uses one model for both, which this policy does not copy; see `OPEN-QUESTIONS.md`.

## By target

CCs, verifiers and the Planner are RSI targets. The RSI improvement lifecycle includes a session, critic review, independent qualification and admission to the RSI sandbox. On M2, RSI can also hand a specific capsule change to the Scheduler and CC Factory as described below. A verifier change that loosens the Verifier needs human approval. RSI's own skills and code are in section 8.

### Capability capsules

RSI may submit three forms of capsule proposal. Each cites a development finding in the RSI journal and a Factory observation for the receiving task and node.

| Mode | Evidence and requested change |
|---|---|
| `new` | Identify the missing operation, its intended consumer, required inputs and outputs, and the observed gap. |
| `indirect` | Name the existing CC and describe its observed and expected behavior. Factory authors the candidate. |
| `direct` | Supply the exact diff against a sealed parent, including the version increase. Name the Factory-owned check profile for that parent and operation. Factory checks the patch and qualifies the resulting child independently. |

When diagnosis identifies the operation but lacks its capsule ID, the orchestrator retains the finding and asks a read-only QA agent to resolve the name against the receiving Factory catalog and the releases selected for the node. For an existing CC, QA must cite evidence linking the operation to the capsule. For a new CC, the name is a proposal and the host checks its availability. Ambiguity leaves the lookup pending. A temporary host failure schedules a retry. Other findings continue during lookup and retry. Scheduler checks the resolved request against its own current state at admission.

Submitting a proposal leaves admission to Scheduler. A qualified release is eligible for the requesting task's next eligible dispatch. Existing dispatch pins and historical verdicts retain their meaning. A default for future tasks follows the separate promotion policy. The proposing agent cannot authorize tests, choose test commands or establish qualification by reporting its own success.

| Part | Typical change | Triggered by |
|---|---|---|
| Skill | Add or correct a procedure, a decision rule, a precondition check, a required measurement step | The CC had the right inputs and chose poorly |
| Tool | Fix a wrong output, add a missing measurement, make a cost visible | The skill reasoned correctly from wrong or missing tool data |
| MCP | Same as tool, within its pinned remote interface | Same |
| Declaration claims | Tighten `summary`, `needs.when`, `failure_modes`, `undeclared_notes` to match observed behavior | Conformance shows `mismatched` or `undeclared` items; the Planner keeps misreading the CC |

Skill changes carry the optimization knowledge. Where a lesson is about engines in general, it also goes to Knowledge as a hypothesis in the five-part form (because, do, needs, expect/cost, verify), so it can be checked against the model and hardware of a later task instead of being applied blindly.

### Verifiers

A verifier is improved against outputs whose true quality is known from lab evidence, not against how many candidates pass.

| Failure | Change | Evaluated on |
|---|---|---|
| False pass: advanced an output the lab shows is bad | Add or sharpen a check | Labelled bad outputs must now halt; labelled good outputs must still advance |
| False fail: halted an output the lab shows meets the contract | Correct the check | Same labelled set, both directions |
| Property never examined | New check | Same |

A verifier change that only raises the pass rate is rejected. A verifier child that qualifies is admitted by RSI like any other child (section 6); it is not handed to the verifier owner as a proposal.

The Verifier is the factory's judge, so a change to it carries more than any other. Four rules apply only to it.

| Rule | Meaning |
|---|---|
| Memory, not telemetry | A Verifier session starts only from `referee_confirmed` RSI memory entries, a diagnostic request from the Verifier, or a human escalation (section 2). RSI's own unconfirmed hypotheses are not evidence against the Verifier |
| Tightening and loosening differ | A change after which the Verifier fails something it passed is tightening. A change after which it passes something it failed is loosening. Loosening needs twice the memory evidence of tightening (`proposed`) and a human's approval before admission. A change that does both is treated as loosening |
| Always the referee | Every Verifier change is qualified by the referee on labelled outputs, in both directions. This holds when the Verifier itself asked for the change |
| Later runs only | An admitted Verifier version judges engines from the next run. It never re-judges an engine or changes a verdict already given |

### The Planner

The Planner creates a workflow for a run or chooses one from its workflow library, splits it into subworkflows and assigns one or more CCs to each. RSI does not change a workflow. It changes the Planner, and the library counts as part of the Planner.

| Part of the Planner | Typical change | Triggered by (section 3, "Planner causes") |
|---|---|---|
| The Planner's CC: skill, prompt | Add or correct a rule for choosing a workflow, creating one, splitting it, or assigning CCs | Workflow choice; workflow creation; subworkflow split; CC assignment |
| Plan policy | Tighten or correct a limit the Planner stays inside | The Planner keeps making a choice the policy should exclude |
| A library workflow: static template, composite wiring | Revise it as a new version, or retire it | Library workflow |

| Symptom | Change |
|---|---|
| Tuning starts before noise is known | Library workflow, or the Planner's skill: a calibration node before any tuning node |
| An applicable mechanism is never tried | The Planner's skill: a precondition-check step that lists candidate mechanisms for the task |
| Sound nodes, failing engine | Library workflow: reorder nodes, add a check between nodes, or rewire a composite. If the workflow was created, the Planner's skill |
| A step is always repeated by hand | The Planner's skill makes it a node, with a CC |

Rules:

- **Instance and library.** A workflow inside a run is never touched. A workflow stored in the library is a reusable object and may be changed as a Planner change.
- **The Planner may add to its library.** It needs no admission from RSI to store a workflow. Each entry records who added it (the Planner, with its version, or RSI) and carries its own version.
- **RSI may retire an entry.** Correcting the Planner stops new bad workflows. The ones already stored keep being chosen until they are retired. Retirement follows "Retirement" below.
- **A Planner that keeps adding bad workflows is the target.** When at least 3 workflows the Planner added fail the Verifier within their first 5 uses (`proposed`), the opportunity is on the Planner's CC, not on the entries one by one.
- **One change per session** still holds: the Planner's CC, the plan policy, or one library workflow.

For a defect observable in the generated task graph, use local planner admission v1. The Factory's accepted input and scheduler correction freeze the expected change. Run the parent and candidate compiler on the same model-produced Plan IR, TaskInput, catalog and selection. The host performs the normal static checks and TLC proof. The candidate must correct the specified node and preserve the other node contracts and a distinct control graph. A passing local receipt authorizes the Factory to activate that compiler for new planning runs. This is evidence of graph correctness. Claims about engine performance still require a Factory experiment.

### Observation points

Some telemetry cannot be read from a delivered image. The architecture document calls this tier T3: it needs instrumentation in engine code and arrives only in a rebuilt diagnostic image, which it assigns to an Instrumenter CC. In the ontology these are the `observation_point`s a mechanism lists under `needs`.

| Finding | Change |
|---|---|
| A mechanism was adopted but the observation points it `needs` are absent, so its effect cannot be seen (for example an expert cache with no hit and swap counts) | Skill: adopting a mechanism includes providing its observation points. Verifier: check they exist |
| A diagnosis is blocked on a T3 item | Request a diagnostic image through the experiment request. Not an RSI change |
| The same T3 item is requested again and again | Planner: its workflows provide it in a diagnostic image as a matter of course |
| The engine exposes no metrics endpoint or startup memory plan, so T2 items return null | Skill or verifier, as above |

Kernel-level work has a limit set by what the factory delivers. The architecture document's kernel benchmark needs kernel source, which an image does not contain. Until the factory delivers kernel sources, kernel findings come from L5 profiling of the image only.

### New CC

When no library entry's ports fit a step that traces show is done repeatedly by hand, RSI sends the CC author a `new` proposal through Scheduler. Include the step, its inputs and outputs, the traces where it appeared, the engine quantity it affects, and the checks an acceptable CC must pass. CC Factory builds and qualifies the candidate.

### The input contract

The input contract is the contract in the target spec that a task comes in with: what the engine must meet. RSI may change it, and every change needs a human's approval. A CC's interface contract is a different thing and stays frozen (rule 4).

| Finding | Change proposed |
|---|---|
| Every design tried misses the same contract item, and the precondition and feasibility checks agree | Set the item to the nearest feasible value |
| A diagnosis attributes `upstream_input` to the contract: an item is missing, ambiguous, or stated so that it cannot be measured | Correct or complete the item |

The proposal states the item, its text before and after, the designs tried, the evidence bundles, the limiting constraint (for example, weights exceed the allocatable pool at any allowed precision) and the RSI memory entries the attempts are recorded under.

Rules:

- **A human approves.** RSI proposes. Nothing changes until a human approves, and until then the item stands.
- **The critic reviews first.** It vetoes a change that only lowers what an engine must meet so that more engines pass, without evidence that the item cannot be met.
- **A new version, for later runs.** The approved contract is a new version and applies to runs that start afterwards. It never changes a run in progress or a verdict the Verifier has given.
- **The Verifier still decides.** It judges each engine against the contract version in force for that run.
- **One item per proposal.**
- **Kept either way.** The proposal is recorded in the ledger, approved or declined.

## Retirement (RRSI)

Improvement includes removal. A skill procedure, tool, check, library workflow or workflow step becomes a removal candidate when the sessions and factory runs that exercised it show no positive measured effect over the last 4 sessions on that object (`proposed`; RRSI uses 4 to 5). Removal is a change like any other: one per session, reviewed by the critic, qualified, and it must not lower the pass count or cross a guard. The usual gain from a removal is cost.

## Never changed by RSI

Hidden splits and anything in `protected_refs`; scoring adapters and qualification values; a CC's interface contract; the ontology; session limits; its own proposer policy during a session (`improver_ref` is fixed).

Also never changed by RSI: a workflow inside a run; a verdict the Verifier has given; the shared telemetry; past entries of the ledger and of RSI memory; the budget; the fixed tier of this policy (section 10). The operating tier of this policy changes only by the amendment process in section 10, never inside a session. The input contract changes only with a human's approval ("The input contract" above).

Template: `templates/change-proposal.yaml`.

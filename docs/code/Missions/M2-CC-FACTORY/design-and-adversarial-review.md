# CC Factory design and adversarial review

## #289 Canonical CCv2 inventory and profile bindings

Use `jiuwenswarm/factory/ccs` as the discovery and physical bundle root. The original review considered keeping the directory aliases. The published #289 scope explicitly calls for removing them. Move the six bundles byte-for-byte, and retain the legacy module namespace and a Factory path resolver for saved roots and native pin checks. Inventory checks for dangling aliases and duplicate IDs. Keep `atlas-names.json` in place. An opted-in profile binding belongs to a new sealed declaration. The Cockpit catalog displays the declaration’s hardware targets in its existing string-list field. The external-repository intake retains its operator gate and existing preview receipt contract.

Validate optional `profile_bindings` in the CCv2 schema and the lightweight catalog parser. It requires four nonempty sets of typed identifiers. Match an operation, the bottleneck and the hardware profile together. Use an explicit `any` quant scope for quant-independent methods. Specific quant scopes require known matching quant evidence. Retain Tier-3 legacy priority for slots without a binding. Match profile priority to the exact sealed revision for pinned slots. A declaration with a binding can earn profile priority only through that binding. A scope mismatch gives zero profile priority. Dispatch eligibility still comes from the node contract and the Scheduler's existing checks.

| Failure attempted | Host behavior |
| --- | --- |
| Dangling link, an external link in the canonical inventory, or a competing source for a capsule ID | Reject the ambiguous inventory. Explicit Planner overlays can reference whole capsule directories and the Atlas metadata. Multiple aliases to the same real directory collapse to one source. The CCv2 sealer continues to reject links inside a bundle. |
| YAML duplicate, misspelled field, empty or mixed-type set | Reject the declaration before routing. |
| Profile recommendation names a bound capsule outside its hardware or quant scope | Suppress its legacy profile priority. |
| Existing Atlas or #176 pin is reopened | Resolve the original bytes with the original native runner rules. |

## #288 Profile-triggered synthesis

Aggregate observed kernel rows by operation with a default trigger strictly greater than 10% of decode time. A group such as `QUANTIZE+RMS_NORM` can sum non-overlapping shares across its members. Reject duplicate and inconsistent timing rows and withhold nominations when the reported kernel shares overlap beyond the decode window. Classify verified Tier 3 timing as launch-bound when measured launch time warrants it, use a measured roofline ratio when it is available, and use the hybrid class for the remaining kernel timelines. Unknown symbols and timing estimates cannot trigger a nomination. Compatible scored Lab report attachments retain their source, candidate-arm, workload, measured-rate and quant checks at Factory collection.

The managed executor uses one Factory evidence store per campaign. Each batch retains its own task, checkout and Planner handoff. The optional host configuration file named by `FACTORY_CAMPAIGN_PROFILE_GAPS` holds `cc_factory` and `profile_gaps` controls. Enrollment defaults to Tier 3a when the campaign supplies no profiling policy. Explicit profiling options use the existing M2 policy and capture path. The host reopens the winner’s sealed diagnostic against the certified Tier 2 token prefix, GPU, executable, model and workload pins. It checks quant against the pinned GGUF and verifies the enrolled source bytes in the winner’s tree. It keeps the original diagnostic bytes in Factory custody and derives routing inputs from them. Existing diagnostic references still drive Cockpit and RSI feedback. A diagnostic failure leaves the certified score intact.

The executor routes verified evidence to an enrolled qualification task before the next wave plans. The Scheduler agent decides whether to submit an ordinary, turn-authorized `cc_request`. Attempt admission uses a source-and-target budget. Canonical measured timing identity deduplicates reports across IDs and classification changes. A pending attempt, a qualified release, cooldown and the attempt cap restrict further admissions.

The existing Factory worker owns native qualification, including independent held-out cases and negative controls. A passing registration stays linked to its original task and request. The next compatible Planner catalog can offer its sealed fixture operations as a helper. A Scheduler final can choose those operations under the new task's grants and verification criteria. The qualification covers enrolled fixture behavior. Engine implementation and Lab performance require their existing independent acceptance evidence.

| Failure attempted | Host behavior |
| --- | --- |
| Replay the same profile or race two workers | Deduplicate inside the same SQLite write transaction. A worker crash consumes its admission and existing timeout rules reconcile it. |
| Submit a new profile in every wave, or churn source pins | Apply the same cooldown and attempt cap to every overlapping nomination for an enrolled source and target. Require trustworthy source, kernel evidence and explicit intake enrollment for each lineage. |
| Provide an invalid binding, another source or a training-only candidate | Refuse the intake or reject qualification. A quarantined bundle cannot become a registered release. |
| Try to trigger a direct RSI patch with profile evidence | Preserve #109/#176 proposal and exact-patch validation. Profile triggers request fresh capsules through the ordinary request format. |

## #290 Per-release scorecard and future lane selection

Compute `cc-scorecard.json` from host observations linked to sealed releases and attributable failures or paired measurements. A campaign commit in the same Factory ledger identifies reusable comparisons after winner certification and source retention. A failed wave can commit attributable build or parity findings without performance comparisons. A later wave rechecks the committed dispatch hash, each finding and each sealed release. The JSON copies support inspection. The managed Planner uses the ledger projection. The #291 Cockpit catalog keeps its display aggregates and external intake receipts.

Pair control and treatment by GPU in both tiers. Tier 1 ranks on the weaker device's paired effect with a 1% measurement tolerance. Scorecard promotion begins at six independent waves and requires a nonnegative lower confidence bound and a positive median after removing the strongest wave. One positive draw does not prevent an otherwise flat lane from archiving. Parent-derived candidates measured against stock retain gate and build evidence. Repeated failures nominate the exact historical release. An explicitly enrolled active task can import the nomination with `python -m jiuwenswarm.factory.rsi_cc_requests HOME TASK NODE --nomination SOURCE_TASK NOMINATION_ID`. Its output supplies the local finding and pinned direct repair route to the existing RSI case workflow. The exact patch, check profile, runner policy and consumer criteria stay in that workflow.

The Planner reserves cold offers using durable campaign offer counts. Exhausted open-means pools stop in `awaiting_lifecycle` with their exact unavailable releases. The Planner can resume with refreshed lifecycle evidence. A managed campaign retries the same iteration through the existing start endpoint with `resume_campaign_id`. A managed graph budgets up to six deliveries and still proves the independent TaskGraph bounds in TLC. The Scheduler matrix budgets alternate options and variant deliveries. It accounts for the stock and pinned-parent controls separately.

| Failure attempted | Host behavior |
| --- | --- |
| A zero-dispatch release competes with mature winners | Retain experimental status. Bound simultaneous exploration independently from archival. |
| One spectacular win or multiple same-wave replays | Require independent waves and a lower confidence bound. Replay cannot inflate the sample count. |
| Another release reuses the same name, or a different target is faster | Scope evaluation to release and target. |
| A completed run is referenced as repair evidence | Preserve the original run and use its exact release and finding as diagnosis input. The existing RSI trace exposes the nomination with its exact node and failing release. The RSI and Scheduler admission path selects any repair. |
| Hundreds of qualified variants or an archived parent pin | Cap new active lanes before expanding the matrix and preserve the parent control and any already dispatched work. |

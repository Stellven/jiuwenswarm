# Scheduler capsule selection

The CCv2 Host prepares and verifies immutable releases in
`FACTORY_HOME/ccstore/releases/<release-digest>/`. The pool can hold multiple
releases of a capsule. The scheduler names the capsule in a host-recorded
`cc_request` and uses the qualified release returned for that task and node
when finalizing. The host freezes the release digest in the dispatch binding.

The scheduler can send the request as JSON on stdin to the configured
`FACTORY_CC_FACTORY` command or queue a built-in Factory intake pinned by the
task. Requests with neither route go to `FACTORY_HOME/CC_REQUESTS.md` for the
operator. The trusted selection command can register an existing sealed
release under a frozen task policy. It takes the dispatch JSON with
`task_id` and `request_id` on stdin.

```bash
python -m jiuwenswarm.factory.cc_selection "$FACTORY_HOME" POLICY_ID VERIFICATION_ID < dispatch.json
```

Registration checks the request's target capsule, qualification evidence and
role kits. A fix or revision requires a new version and release. The command
writes the task-scoped `cc_request_registration` observation
`cc-registration:<request_id>`. The scheduler polls that receipt, rechecks
qualification and records `cc_request_resolved` with the selected release
and registration ID. The held node can then be finalized again with the
selected release.

```bash
jiuwenswarm-factory show TASK_ID REQUEST_ID
jiuwenswarm-factory show TASK_ID "cc-registration:REQUEST_ID"
```

Use the resolution entry under `record.actions` in the
[run record](CONTROLLER.md#read-the-run-record) to trace the selection back to
its registration. The receipt is scoped to that request in that task.

## Built-in Factory

Enable the task with `constraints.cc_factory.component_map` and include
`process.exec` in the task's effects for local native fixture calls. The map
lists the component IDs the task can target. The optional `max_seconds`
defaults to 300 and caps the entire job. For scheduler dispatch, put
`{"path":"/operator/intake.json","sha256":"<64 hex digits>"}` under
`constraints.cc_factory.request_intakes.<capsule-id>`. The path is on the
scheduler host. `FACTORY_CC_FACTORY` takes precedence for existing integrations.

An operator can run a batch or a particular scheduler request against the same
store. Configure the Jiuwen model using `FACTORY_AGENT_OPENAI_BASE_URL`,
`FACTORY_AGENT_API_KEY` or `FACTORY_AGENT_API_KEY_FILE`, and
`FACTORY_CC_FACTORY_MODEL` or `FACTORY_ACTOR_MODEL`.

```bash
python -m jiuwenswarm.factory.cc_factory "$FACTORY_HOME" TASK_ID run intake.json
python -m jiuwenswarm.factory.cc_factory "$FACTORY_HOME" TASK_ID run repair.json --request-id REQUEST_ID
python -m jiuwenswarm.factory.cc_factory "$FACTORY_HOME" TASK_ID status --request-id REQUEST_ID
```

The intake JSON contains `source` and up to eight `targets`. The operator
provides the fixture contract and source reuse decision.

- `source` supplies `kind`, `locator`, `local_path`, `revision`, `file`,
  `sha256`, `license`, and `reuse_approved`. A `repository` references a file
  at a full commit in a local Git repository. A `paper` references a local
  UTF-8 extract pinned by DOI and digest. Reuse requires
  `reuse_approved: true`. The Factory reads the pinned source without fetching
  it or executing the upstream source.
- Each target supplies `target`, `cc`, `version`, `scope` (`mapped` or
  `out_of_scope`), `symbol`, `changes`, `preserves`, `operations`,
  `reference_programs`, `stock_fixture`, `training`, and `held_out`.
  `operations` maps two to four operation IDs to descriptions.
  `stock_fixture` describes the separate fixture interface for the fresh
  builder. Each case has `id`, `operation`, `argument`, and `expected`. The
  two case sets must use distinct inputs, cover every operation, and agree
  with the enrolled reference expressions. Unmapped targets produce an atlas
  proposal. Out-of-scope mechanisms are skipped.
- `reference_programs` use a finite JSON expression interpreter. For example,
  `{"max":[{"get":["tokens"]},{"value":0}]}` clamps a token count at zero.
  The bounded qualification exercises JSON data transforms on local native
  fixtures. Model performance and engine integration require separate evidence.
- A target may supply `mutants` to describe known faulty implementations.
  For the clamp example, `[{"id":"drops-clamp","operation":"reserve","program":{"get":["tokens"]}}]`
  models returning the input unchanged. Include a negative token count in a
  held-out case. Each enrolled mutant must produce a wrong value on at least
  one held-out input to its operation. The Factory retains the native call
  receipt, and selection checks that receipt against the enrolled inputs.
- Repair supplies a higher version and a new `defect_case` ID in the held-out
  set. The previous release must have a passing Factory fixture qualification
  in the task. The old sealed native tool must fail the new case and the
  replacement must pass the old cases and the new case. A mechanically
  reproduced defect removes the old release from future task selections.
  Historical release digests and frozen dispatch records remain available.

After reproducing the enrolled expectations, the Factory starts three
separate Jiuwen sessions. The checker author receives the trace and training
fixtures first and supplies the comparison rules and planted faults. The
actor author receives the source and training data and supplies the skill,
operation descriptions and bounded tool expressions. The fresh builder
receives the skill, citations, operation descriptions and stock fixture
interface. Its separate implementation is tested alongside the actor tools
through the CCv2 Host. The checker evaluates both against deterministic
training and held-out expectations and confirms rejection of the planted
faults. The sealed actor material includes the method and helper expressions.
The held-out cases and fresh build programs stay in the qualification
observation.

`cc_factory_job` pins the target set, intake digest and deadline.
`cc_factory_stage` records the distinct session IDs and trace, reproduction
and defect results. `cc_factory_qualification` links the exact release to the
fixture results, the role evidence, and the native CCv2 call keys that the
selection gate checks. `cc_factory_result` records the outcome and any task
registration. A passing on-demand result publishes its experimental
registration atomically. A batch records eligible experimental candidates
without creating a scheduler registration or changing the global catalog.
Failed or expired jobs do not produce selectable releases.

The Factory result and selected capsule's scheduler brief expose
`actor_kit_transfer`. For each operation it reports held-out passes by the
fresh builder and the sealed helper, and how many enrolled behavioral
mutants the checks rejected. The fresh builder did not receive the helper
expressions. The expression-match field compares canonical JSON. A different
expression can still implement the same method, and there is no source-only
comparison. Use the counts to distinguish a kit that supported the bounded
builder exercise from a helper that worked on its own. Real engine benefit
requires separate evidence.

## RSI delay

The trusted RSI caller can claim one delay against an open capsule request.
It supplies the active work's owner and session ID. The host caps the delay
at the request deadline, the Factory job's deadline if it exists, the job
budget and optional `constraints.cc_factory.max_rsi_wait_seconds`.

```bash
python -m jiuwenswarm.factory.cc_factory "$FACTORY_HOME" TASK_ID claim-rsi-wait REQUEST_ID OWNER SESSION_ID SECONDS
```

The scheduler records `cc_factory_wait` and lets the request wait while that
claim is pending. Ready sibling nodes can still run. Qualified registration
ends the wait. On timeout, the
scheduler can launch the pinned intake if the original request still has time.
The claim is single use, and eligibility still requires the normal checked
registration. A process interruption leaves a durable job record which the
scheduler expires at its original deadline.

## From repository observations to a node binding

Open Capsules → Capsule Swarm to submit a repository. Each reviewer compares
a cited source mechanism against existing operations, their actor/checker roles,
and their declared inputs and outputs. Reviewers can reuse an actor operation,
upgrade a capsule with a named gap, propose a new independently checkable job,
or defer until a specific test supplies the missing evidence. The review shows
the repository revision and related discoveries from other projects. Historical
discoveries help locate a strategy. Admission still requires release-specific
qualification through the existing Factory intake.

When selecting for a node, compare the required output, authority, execution
environment and workload with the available operations and their evidence.
A cross-project measurement is useful when its applicability can be established.
Where the target differs, record the difference and run the cheapest probe
that would change the binding decision.

### Performance-driven choice

Use the primary KPI in the frozen measurement contract, with its direction and
unit. Read the target profile, engine revision, model, launch configuration and
request shapes alongside it. Inspect a same-target profile or baseline receipt
for the stage limiting the KPI. A CPU expert repacker can be relevant on a
GPU-equipped Spark when the workload actually dispatches those experts on the
CPU. Show the active path and its contribution to the KPI before choosing it on
performance grounds.

Use Atlas and the component specification to distinguish what each capsule
actually supplies. A correctness prerequisite can belong in the plan because
the task needs its output. A profiler or benchmark tool can locate the
bottleneck. A builder can supply one treatment. Discovery reviews describe a
performance opportunity as a hypothesis until the applicable measurements
exist. Record the missing KPI, workload, active path or bottleneck in the
finding's gap or next test.

For a performance treatment, write a falsifiable prediction about one
mechanism and the KPI. Pin the model, input shape, target runtime, test
protocol and stock or declared parent arm. Compare one treatment, confirm
activation on the tested arm and pass the contracted correctness checks. Use
a single-factor ablation before attributing a combined result to an individual
capsule. Keep no-gain and failed results in the evidence.

Estimate the opportunity before building. If the targeted stage accounts for
5% of request latency, eliminating that entire stage can save at most 5% on
that workload. Start with the best applicable stock configuration and hold the
memory budget, prompt-cache policy and GPU offload fixed. Counterbalance arm
order and report the spread of paired differences. Record cold startup, warm
prefill and decode separately when only one of them changes. Keep a working
prerequisite in the capability library even when its benchmark is neutral.

The scheduler brief's `performance_context` reads existing LabManager
observations. A checked pair requires the same frozen contract and target
profile, a known workload request, one metric row per arm with matched
sample counts, a declared control arm, and passing checks declared for the
treatment and its control. A yardstick is comparative context. A treatment
with no declared check remains unresolved. Missing,
duplicated, out-of-scope and ambiguous results remain evidence gaps. Baseline
signals and checked pairs name their report IDs and arms. Bind the exact
capsule, candidate and release to a measured treatment before attributing
an effect. The brief is advisory and registration still uses the existing
qualification path.

On the Spark GB10, stock llama.cpp at `9048bad8` already reused 1,022 of
1,024 prompt tokens on a repeated-prefix Gemma 3 270M Q4_K_M workload.
Toggling only the request's `cache_prompt` flag reduced median request time
from 38.51 to 11.87 ms. Twelve counterbalanced pairs produced 144 measured
responses per arm, with identical greedy text, tokens and stop reason and
19/19 layers offloaded. Median decode time was 2.83 vs 2.81 ms.
This changes the baseline for a proposed prefix-cache builder: compare it
with stock caching enabled, and choose a workload where stock loses reuse
(for example eviction under pressure). Count additional restored tokens and
measure the effect on prefill latency and retained memory. If the intent
only requires a generated token count, preserve that acceptance test and
record any speed experiment separately.

A second Spark experiment illustrates why the scheduler needs an end-user
metric alongside an activation counter. With stock ngram speculation enabled,
an adaptive-depth candidate reduced the number of drafted tokens on eight
held-out Gemma prompts. It preserved greedy outputs across 96 measured
requests per arm. Median request latency nevertheless rose from 92.14 to
129.97 ms. Across six counterbalanced blocks the paired median difference was
+36.36 ms, with a 95% bootstrap interval of +29.76 to +46.27 ms. Keep this
workload-specific regression attached to the candidate when selecting a CC
for latency. A functional source verdict and measured target performance
answer different questions.

[Stock cache measurements](../../../ops/spark/capsule-selection-20261203/stock-cache-ab.json)
and [held-out speculative decoding measurements](../../../ops/spark/capsule-selection-20261203/speculative-gemma-heldout.json)
include arm order, per-block medians, model identity and original evidence digests.

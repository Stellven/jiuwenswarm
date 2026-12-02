# Lab Manager v0.4: local control layer (Step 1)

This additive package wraps M2 `LabManager`, `release`, `lab_mailbox`,
`lab_http`, and `LabAgent`. It does not register host routes or modify the
Scheduler, Controller, capsules, existing schemas, or benchmark branch.
Scope and interface ownership: [LAB-CONTROL-V04](../../../docs/code/Missions/LAB-CONTROL-V04/TASK.md).

## Local entry point

Construct `service.LabControl(managers, registry, planner, history,
shared_roots=[...])` in the shared Factory process. `managers` maps physical
Spark IDs to existing `LabManager(store, mailbox, route='mailbox')` instances
sharing the same Factory Store. The host registers trusted catalog/plan,
lineage, release inputs, and baseline subjects. RSI cannot submit shell commands.

All public facade methods return `ack`, `error_code`, and `detail`.
`CodeReadySignal`, `LoopTestRequest`, `CandidateLifecycleSignal`, and
`LabFeedback` are strict Python/JSON interfaces in `interfaces.py`.

1. Scheduler calls `code_ready(signal, release_options=...)`. `source_ref` is
   `{checkout, commit, recipe, base?, repository?}` with full immutable Git IDs;
   `contract_ref` is `{id, sha256}`. The checkout must be under a registered
   shared root. A private bare Git repository freezes the named commit; dirty
   worktree files and later HEAD changes do not enter the bundle. Existing
   `source_bundle()` and `release()` seal source/recipe/pack/image bytes.
2. RSI calls `submit(code_id, request, lineage=..., arm_subjects=...,
   subjects=..., available_hooks=...)`. The candidate subject comes only from
   code-ready; supplied baseline subjects must match recorded baseline identity.
   The three purposes are independently callable. Acceptance selects the agreed
   catalog, freezes contract thresholds, and separates scored and profiled passes.
3. Host calls `dispatch_next()`. The registry reserves one physical target,
   verifies baseline compatibility, records canonical lineage, then delegates
   to `LabManager.compose()` and `send()`. `retry_send(run_id)` reuses the same
   package/idempotency key after ambiguous transport failures, retaining the lease.
4. Agent runs the existing `CommandAdapter`; host uses `status`, `ask`, `reply`,
   and `cancel`. `collect(run_id)` verifies the real report/admission and hashes
   ingested evidence, returns feedback, then emits container teardown. A failed
   command without a report uses `finish_failure(run_id, failure_class)` with
   explicit host attribution. This persists invalid-report failure feedback and
   verifies any terminal log attachments; it cannot produce acceptance success.
   A confirmed cancelled request uses `failure_class='none'` and is inconclusive;
   it still needs teardown ACK. Editing returned JSON cannot mutate host state.
5. Agent `lifecycle.consume_directives()` calls a host-provided idempotent executor
   for `teardown_container` / `gc_image`. `complete_cleanup()` verifies the
   matching ACK before releasing the target. A completed teardown with `infra_failed`
   feedback leaves the target quarantined. RSI `candidate_lifecycle()` handles keep/promote/discard; promote
   requires verified acceptance `pass`.

For the native Spark adapter, an attempt cancelled or rejected before execution
can return a verified `not_started` teardown answer. If the Agent cannot establish
cleanup, its run-bound `uncertain` reply makes `complete_cleanup(run_id)` return
`state='quarantined'`. The target retains that run's lease and its candidate
image remains protected. The host operator must inspect and reconcile the Spark
and verify its readiness. The trusted host can then call
`reconcile_cleanup(run_id, readiness_verified=True, reason=...)` with the inspection
result. The Manager records a separate reconciliation artifact and releases that
specific lease. The original failure report and feedback remain available.

## Policy and evidence

`PlanBuilder(catalog, agreed_plan, telemetry_catalog)` accepts catalog entries
`{test: <upstream test row>, phase: smoke|benchmark|profile, profiled: bool}`.
The agreed plan names `plan_version`, `required_tests`, `smoke_tests`,
`thresholds`, and `phase_caps` (`admit_build_s`, `smoke_s`, `benchmark_s`,
`profile_s`). Required contract gates cannot disappear. Thresholds match
`contract.extensions['factory.lab-control'].thresholds` exactly; acceptance
requires `thresholds_frozen: true`. Values are `{min?, max?, min_speedup?}` per
declared metric. Historical screening checks the selected measurements against
their absolute bounds and reports the change from the pinned baseline. A
regression within those bounds can receive `screening_pass`. The
`min_speedup` threshold applies to paired acceptance measurements. Production
Muse thresholds must come from the pinned contract.

`lab_task.extensions['factory.lab-control']` carries phase caps, smoke early
abort, passes, expected telemetry, policy hash, and bound execution context.
The adapter must honor those caps and early abort. Step 1 verifies the contract
and offline execution; remote GPU enforcement is a Step 2 integration obligation.

Reports retain `factory.lab-report/1`. An ordinary SHA-256 attachment,
`control-evidence.json`, carries `factory.lab-control-evidence/1`, `version_id`, `run_id`,
`target_id`, `proposal_id`, `plan_sha256`, `telemetry`, `failure_class`,
`readiness`, and acceptance `paired_samples`. Use
`verification.evidence_plan_digest(plan)`; `context` and `plan_sha256` itself
are excluded from hashing. Evidence must copy the sealed `context.run_id` so
evidence from an earlier run cannot authorize a new request for the same candidate
and proposal. The Agent must provide `failure_class`, `readiness` and
`telemetry` explicitly. An empty telemetry object is valid when the plan
requests no telemetry. Missing or invalid evidence produces inconclusive feedback.

Telemetry is explicit `ok` with finite non-null JSON, or `unavailable` /
`not_applicable` with `value: null` and a reason. Missing T3 hooks either produce
expected unavailable metrics or `NEEDS_DIAGNOSTIC_BUILD` with required hooks.

Acceptance paired rows bind baseline version/release, test/metric/request,
base/candidate arms, repeat, distinct execution IDs, numeric samples, and
`profiled: false`. Execution order follows the frozen contract protocol: `AB`
repeats use A then B each time; `ABBA` alternates `AB` and `BA` pairs. Samples must
match every test/request/arm cell in the report. Delta keys are
`metric/request/test_id/candidate_arm`, for example `speed/p/speed/B`, so two
tests measuring the same metric cannot overwrite each other's evidence.
Same physical target, model/checkpoint/template/dtype, contract, workload/tools,
target profile and cache class are checked. Historical screening can only emit
`screening_pass`; diagnostic passes cannot supply scored speed evidence.
The baseline version/release is pinned at dispatch; changing a baseline alias
after dispatch cannot change the comparison of an in-flight run. Catalog repeat
counts and comparison rounds cannot be lowered below the frozen protocol.

`HistoryStore` is replaceable; `SQLiteHistoryStore` uses WAL and atomic immutable
records as a local default. `acknowledge_artifact` hashes Factory bytes before
permitting evidence eviction. Image retention is independent from evidence
retention. Shared base/CUDA resources, warm slots, model packs, pinned baselines,
active runs and active RSI frontier are protected from candidate LRU eviction.
Verified source-only `builds.candidate.image_id` receipts register the resulting
image when admission has no prebuilt image. Image associations and baseline
protection survive coordinator recreation, including different versions sharing
the same digest. A history backend exposes `get_image`, atomically binds one
digest per version with `record_image`, and protects retained images via
`is_pinned_image`. Older SQLite histories can contain conflicting bindings.
The Manager rejects the affected version and protects each of its recorded
images from eviction until the host reconciles that version. Other versions
remain available.
Native/source-only acceptance can pin a version without a Docker image. If the
same version later reports a different image, feedback is invalid/inconclusive,
its container is still torn down, and the image discrepancy requires host build
or lineage diagnosis. Invalid evidence alone never means a failed-image verdict.
Explicit discard of the known image is sent to the request that actually bound
that image, even when a newer request reported an inconsistent build.

## Step 2 connection and outstanding decisions

- **Muk / Scheduler:** emit pinned commit + contract digest after the existing
  deliver node is ready; agree host lineage/plan revisions and model shard refs.
  Production staged delivery still requires existing M2 accepted-stage evidence.
- **Saurav / RSI:** call submit/lifecycle and consume four independent verdict
  fields. Confirm JSON names, T3 hook catalog, frozen test plan/threshold ownership,
  storage backend and whether optional idle spillover is enabled.
- **Lab Agent / ifbench:** preserve
  `python -m benchmarks.ifbench.lab_adapter {package} {output} {payloads}` and
  its existing `report.json` / `files/` layout. Add control evidence, execute
  separate phases and genuine same-Spark paired runs, then consume typed cleanup
  directives carried in existing question/answer messages. The reference adapter
  at `Benchmark-M2@de22c50` mirrors extracted values across requested arms and
  lacks paired provenance; it remains wire-compatible but must not yield a
  v0.4 acceptance pass unchanged. That branch is not merged here.

This is a single-host coordinator, not a distributed scheduler. History and
source intake and verified image identities survive restart, while the queue,
target leases and in-progress cleanup or eviction need host recovery
before replay; the facade rejects blind replay with `HOST_RECOVERY_REQUIRED`.
An executor is required for actual container/image deletion; this package never
starts Docker cleanup implicitly. Offline tests do not constitute a Spark run
or owner sign-off. No UI, SSH/SFTP layer, production DB decision or remote run
is included.

## Connected Spark Agent screening fixture

The host can pass `spark_plan` to `LabControl.submit` to seal the native Spark
execution plan alongside `factory.lab-control`. The registered CPU probe runs
through the Spark supervisor and reports its observed output bytes over the
HTTP mailbox. The first observation can be pinned in history for a second
screening run. Both runs require independent grants, receipts and teardown
answers. [Run the local integration](../../../deploy/lab_agent/factory.md#test-the-lab-manager-v04-branch-with-the-spark-agent).

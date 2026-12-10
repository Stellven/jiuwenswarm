# LAB-CONTROL-V04 work and evidence

## Spark Agent connection

On 2026-12-01 the working tree based on `lab-manager-v04@e811ed40b`
exercised LAB-IF-003 with `LabControl`, the role-authenticated HTTP
mailbox and the separate Spark Agent service process. The host supplied
the registered native probe through the optional `spark_plan` argument.
Only Docker calls were simulated. Two independent requests from one
coordinator returned nine attachments apiece, matching native custody
receipts and positive teardown answers. The first valid probe established
a 23-byte observation with no comparison. The second received
`screening_pass` using that observation as its historical baseline. Both
leases returned to `ready`. Separate tests verified a failed smoke test,
an inconclusive cancelled run and rejection of altered admission data.

The five control suites plus the factory Manager, HTTP, release and
protocol-schema suites passed all 248 tests. Agent test discovery
passed 140 of 141 with the operator-only real Docker test skipped.
The earlier pinned Muk compatibility runner also passed its 12 checks.
These are local infrastructure results. Cross-host deployment, actual
Docker execution and paired model acceptance remain open.
[Reproduce the integration](../../deploy/lab_agent/factory.md#test-the-lab-manager-v04-branch-with-the-spark-agent).

### Verification after the cleanup fixes

The Agent now records a durable fence for a request cancelled or rejected
before work starts. The Manager releases Spark after it verifies that reply.
Uncertain cleanup keeps the target quarantined and preserves the original
failure report. Recovery checks the recorded container IDs and names and
requires operator confirmation for the held run before the Manager releases it.

The `tests/factory/test_lab*.py` suite passed all 372 tests. Discovery under
`tests/unit_tests/lab_agent` passed 148 tests and skipped the opt-in real
Docker test. The six joined tests in that suite exercised the HTTP exchange
with a separate supervisor process and simulated Docker. Two fresh probes
each returned nine attachments. All 18 Manager-side files matched their
reported digests, and both leases returned to `ready`.
[Joined regression cases](../../tests/unit_tests/lab_agent/test_control_roundtrip.py).

### Browser verification on port 5175

`python -B -m deploy.lab_agent.serve_mailbox_demo --control --port 5175` starts
the local two-request fixture from this checkout. On 2026-12-01 a Firefox
click produced eight observed stages and nine verified attachments for each
request. Both requests returned 23 output bytes. The second received
`screening_pass` with a zero-byte difference, and the target returned to
`ready` after each request. Refreshing during and after execution retained the same test ID.
The browser API regression also checks that concurrent submissions receive
HTTP 409 and that the public data excludes the fixture credentials. This
verification used authenticated local HTTP and simulated Docker.
[Browser regression](../../tests/unit_tests/lab_agent/test_control_browser.py).

A separate local checkout based on `e811ed40b` with the working-tree source
and fixtures passed 372 factory Lab tests, 149 Agent tests and all 12 pinned
Muk compatibility checks. Agent discovery skipped the opt-in real-container
test. Optional benchmark client dependencies and the pinned GSM8K test data
came from the local verification environment.

### HTTP, container and adapter qualification review

On 2026-12-01 a fresh v0.4 browser test (`403d7ff53f124da2a2f94b9d177a9e7c`)
completed both CPU probe requests after the delivery and recovery changes.
The Manager verified nine attachments for each request and released both
leases. Actual HTTP connected separate local processes. Docker was simulated.

- Missing or damaged sealed evidence causes a visible terminal delivery failure.
  Temporary SQLite contention during custody acknowledgement retries the same
  attempt. The original native attempt stays recorded in both cases.
- Cancellation stays effective after a Docker subprocess closes its output
  streams. Model containers disable inherited image health checks. Cleanup
  now persists a rediscovered owned container or network ID before removal,
  allowing recovery if the removal reply is lost.
- The ordinary model mailbox projects GSM8K and infer-check native fractions
  into the factory's `ratio` statistic. The v0.4 verifier rejects a completed
  raw-sample report that supplies fewer than the prescribed repeats.
- The v0.4 real-Docker CPU qualification command checks the local immutable
  image pin and uses the same physical lock as the deployed Agent. The shared
  lock and leftover-container regressions prevented a second qualification
  from initializing its journal. [Operator procedure](../../deploy/lab_agent/factory.md#qualify-the-same-v04-requests-with-real-docker).

Factory Lab pytest discovery (`tests/factory/test_lab*.py`) passed 373 tests.
Agent unittest discovery (`tests/unit_tests/lab_agent`) passed 157 of 158, with
the opt-in real-container test skipped. The pinned Muk compatibility script
passed all 15 tests. In a fresh CPython 3.12 ARM64 virtual environment, all 55
locked client wheels passed hash checks, installed offline and passed `pip
check`. Six GSM8K and native client tests passed there with controlled model
responses and the pinned GSM8K split. Local verification logs are under
`/tmp/lab-verification-iB7fqswt/` on the test host.

The six upstream factory pipeline tests also passed on this host using
the repository-pinned FastAPI, Starlette and httpx versions, Java, and
TLC v1.7.4. Two ordinary sealed Muk mailbox exchanges used synthetic model
responses, native scoring, and real receipt delivery. Infer-check returned
`1.0/pass`, and deliberately incorrect GSM8K answers returned `0.0/fail`.
Both Agent receipt hashes matched the Manager's. Their retained local
evidence is `/tmp/lab-model-http-qualification-734twkJV/results.json`.

The installed Docker client could not access the local daemon as this user.
The template `spark-lab` account and `spark-agent.service` were absent. Live
image contents, Docker cleanup on physical Spark, GPU/model execution and
the private server-to-Spark route require operator qualification. In-flight
v0.4 Manager leases and queue state are held in memory by the host coordinator.

### Repeated transport, Docker and scoring verification

Two fresh rounds through the ordinary authenticated Muk mailbox exercised
GSM8K and infer-check with two distinct fixture model manifests and controlled
model responses. All 16 attempts returned matching receipt hashes. Scoring
kept a 50% accuracy result intact and applied the requested 50% or 100%
threshold to produce different verdicts. A TTFT-only llama-benchy case now
retains its measurement on one-token responses. The changed scorer digest
requires a newly bound policy approval for future live requests.

The model Docker backend checks the configured image reference, image ID and
startup command before launch. A failed runtime preflight suppresses
advertised adapters. Interrupted exports retain partial evidence and identify
the promised file as missing. The host supervisor retains its journal,
verified assets and report spool across disposable container attempts.

The Spark collection path verifies downloaded files before passing them to
Muk’s immutable Store. A damaged local download cache can be repaired from the
mailbox. A temporary transfer failure can retry the original attempt while
the Manager holds its lease. These checks cover both native Spark receipt
collection and v0.4 collection. Control also compares the reported factory
measurements with the native evidence before they can enter a screening
baseline. Inconsistent measurements receive invalid, inconclusive feedback.
Existing historical records stay immutable.
A separate same-host HTTPS exercise also validated certificate trust, role
authentication and two completed v0.4 probe exchanges. The production
server-to-Spark route and real Docker/GPU execution still await qualification.
The v0.4 Spark plan currently binds only the registered CPU screening probe.

### December 2 pre-PR checks

The Spark model scorer requires integers for native llama-benchy request IDs,
workload sizes and token counts, and a boolean for the prefill flag. Corrected
offline policy and receipt examples include the new scorer digest. The seeded
check rejected 312 malformed field substitutions while retaining the valid
one-token TTFT case. Twenty-four fresh GSM8K and infer-check fixture exchanges
returned the expected pass and fail results and matching custody receipts.
These checks used controlled model outputs. On the CPU screening path, both
HTTP and HTTPS exchanges preserved the nine attachments per request and
released the target. On gn100-730a the Agent could access the Docker daemon,
but the local image inventory was empty and the NVIDIA runtime was absent.

The Docker command byte limit now includes stderr even when the caller only
collects stdout. Tests reproduced the overflow before the fix and cover the
exact limit, a one-byte combined overflow, stderr-only overflow and ordinary
command errors. A supervisor regression removes the owned network and scratch
directory when model setup fails, and verifies the resulting failure report.
Two CPU probe attempts over HTTP and two over HTTPS used a simulated Docker
CLI. Each delivered nine hash-verified attachments and a matching custody
receipt, and the target returned to ready.

The scorer also checks the tokens actually generated before accepting a decode
rate. In llama-benchy 0.4.0, a one-token completion supplies a TTFT sample
and no decode interval. A fixture mixing one-token and three-token responses
retained both TTFT samples and rejected a claimed two-sample decode result.
Infer-check summary counts and the recorded smoke and diagnostic token limits
must be integers. The seven shipped examples reproduced with updated hashes
and the original expired fixture grant.

On the corrected checkout, 168 Agent tests passed with one opt-in physical
container test skipped, all 404 selected factory Lab tests passed, and all
17 pinned mailbox checks passed. The Manager stored both passing and failing
model-fixture reports across 24 exchanges. Replaying a receipt kept the
original attempt. The v0.4 browser fixture showed both CPU requests and their
receipts after refresh. The ARM64 client dependencies installed from the
locked wheels and passed `pip check`. Cross-host transport, live container
cleanup under the service account, and GPU benchmarking remain unqualified.

Full factory discovery (`tests/factory`) with Node and TLC available gave
2,284 passes, two failures and three skips. The expert-scale wiring and Muse
NVFP4 reader tests both expect capsule version 1.2.0. Their declarations
specify 1.2.1. Both assertions also failed on the clean Manager base
`e811ed40b`.

### PR 32 sync with M2

The first Manager–Agent round trip after merging M2 commit `54dcb2864`
failed at admission. M2 now seals the factory run record in the release.
The Agent accepts its descriptor, binds it to the approved package, and
verifies the file through the existing input transfer. The older pinned Muk
Manager can still send a release without a run record.

After the fix, two CPU probe requests over authenticated HTTP and two over
HTTPS completed with nine verified output attachments per request. The factory
store, mailbox and Agent cache contained the same 511-byte input run record.
All four custody receipts matched the Agent journal and the target returned to
ready. Docker was simulated. A separate cache check changed one byte in a
run record and confirmed rejection before execution.

### PR 32 review fixes

Starting from `db50aeeb7`, the request-bound mailbox follower stops and logs
permanent binding or authorization errors. A temporary transport failure or
SQLite lock can still be retried. A message-post conflict gets one chance to
read the updated mailbox state.

For model requests, a case with invalid output can return a reason alongside
its retained evidence. Independent cases continue. A required case error
makes an otherwise finished attempt partial. Cancellation, expired deadlines
and Docker infrastructure failures still stop the attempt. The Docker access
diagnostic can display numeric user and group IDs when the host lacks names.

Two CPU probe requests over HTTP and two over HTTPS ran with a simulated
Docker CLI. Each returned nine verified attachments and a custody receipt
matching the Agent journal. Each target returned to ready. A separate HTTP
regression returned an unscorable model response and its reason to the
Manager and confirmed custody of the original bytes. In a two-case HTTP
fixture, the Manager returned `partial` with the first case in `not_run`,
a passing check and three measurements for the second case, and an
acknowledged custody receipt.

The Agent suite passed 184 tests and skipped the opt-in live Docker test.
All 414 selected factory Lab tests passed. The older pinned Muk runtime
also passed 21 mailbox integration tests and three Docker probe exchange
tests. A read-only diagnostic reached the host Docker daemon. Numeric
UID/GID fallback used simulated missing account records.

### PR 32 merge validation against M2

The local branch includes M2 `372c4cbf0`, which adds the RSI reproduction
handoff. Relative to that base the only edit to an existing M2 file is an
extra package-data entry for the Lab Control README. The Agent, Lab Control
implementation and their tests are additions.

The Manager requires explicit readiness, failure class and telemetry before
accepting control evidence. An empty retry stays in history and preserves the
last measured baseline for the same version. The Spark receipt verifier also
checks a successful artifact-only model case against its saved bytes. Model
capture reserves space for the report and charges telemetry as it is written.
Requests with insufficient evidence budgets are rejected before execution.

The image admission regressions use the real HTTP mailbox and simulated
Docker metadata. An optional OCI index must select the approved child
manifest and configuration on the requested platform. The tests cover both
matching and mismatched child digests. Physical image selection, container
cleanup under the service identity, and a cross-host GPU run require separate
deployment qualification.

| Verification | Observed result |
| --- | --- |
| Agent suite | 193 passed. The opt-in physical Docker test was skipped. |
| Factory Lab and Manager suites | 419 passed. |
| Compatibility with Muk's pinned runtime | 24 mailbox tests and three probe exchanges passed. |
| Current Manager–Agent handoff | Two CPU fixture requests over HTTP and two over HTTPS. All four returned nine hash-verified attachments, a matching custody receipt and a ready target. |
| Model scoring and retry | 24 HTTP exchanges with synthetic model responses, including 13 expected passes and 11 expected failures. All 240 stored objects verified. Replaying each receipt preserved the original execution. |
| RSI on the new M2 base | 133 JavaScript tests and 15 Python integration tests passed. The JavaScript inspection tests required Git supporting `--no-lazy-fetch` on this host. |

The v0.4 browser fixture preserved its run ID and receipts when refreshed
during execution and after completion. The built wheel matched 39 checked
Lab modules, schemas and other runtime files byte for byte.

In the first complete Factory run on the locally merged branch, 3,103 tests
passed, 24 failed, 15 had setup errors and three were skipped. All 39
failures and setup errors reproduced on clean M2 `372c4cbf0`. Five passed
when rerun with the pinned llama.cpp source or OpenJiuwen runtime. The
other 34 comprised 31 cases requiring external capsule patch files and
three existing Planner or Studio test expectations.

### Rejected reports and image identity after restart

For AC-003 through AC-005, the reviewed base was `6efccf77d`. On that
commit a contradictory report left the Manager in `cleaning`; an
over-budget report left it in `collecting`. In the corrected CPU fixture,
both reports produced invalid, inconclusive feedback. The Manager withheld
custody, requested teardown and kept the original lease until host
reconciliation. A new request on the same target then completed with nine
verified attachments. The contradictory report used authenticated loopback
HTTP and the over-budget report used HTTPS. The Docker CLI was simulated.

In three fresh Manager processes using the same SQLite file, a command
adapter reported image A, image B and image A in that order for one source
version. The first and third runs were valid. The second was invalid and
inconclusive. Each run reached teardown, and its target returned to ready.
The image IDs were fixture values. Two concurrent writers also exercised
the first-binding rule. A legacy database with multiple image bindings
retained its conflicting rows for reconciliation and accepted an independent
healthy version.

The Manager and Agent use the same UTF-8 directive key. Historical version
IDs retain their existing encoding. The two browser modes both default to
port 5175.

The final Linux run passed 198 Agent tests from
`tests/unit_tests/lab_agent` and 425 Factory tests matching
`tests/factory/test_lab*.py` or `tests/factory/test_*_lab.py`, including
all eight Lab build tests with CMake installed. The pinned Muk compatibility
script passed 24 mailbox tests and three probe exchanges. The Agent checks
also covered an omitted telemetry attachment, a mismatched final teardown
answer and a transient download that succeeded on retry. One opt-in physical
Docker test was skipped. The ARM64 host's daemon was reachable and had zero
local images; no test image was selected for physical qualification.

## Final acceptance — 2026-12-01

**Step 1 is COMPLETE and ACCEPTED under the user's explicit final acceptance
instruction of 2026-12-01.** The complete regression on the latest fetched M2
base produced 367 passed, 1 failed, 0 skipped. All 198 new control tests and all
164 original Lab tests passed; the only failure is the unchanged upstream HTTP
pipeline test's known five-second environment timeout.

The user explicitly accepts this single upstream timeout and prohibits changing
any existing M2 file, applying the proposed wait patch, or adding skip/xfail.
This final instruction supersedes the earlier strict-all-green and no-commit
wording in the preserved Step 1 TASK/spec/plan. The pytest failure remains
reported as a failure; acceptance does not relabel it as a passing test.

Three independent review tracks and adversarial reproducers repaired the earlier
boundary defects. The final full run below covers the unchanged Python/test
candidate on the latest base. No new implementation fix was needed after sync.

| Work | AC → block → verification | State |
|---|---|---|
| Local interfaces and deterministic policy | AC-001/002 → B01 → V01 | PASS; 62 policy cases |
| Durable lineage, evidence, comparator | AC-003/005 → B02 → V02 | PASS; 56 history cases |
| Two-target scheduling and GC | AC-004/005 → B03 → V03 | PASS; 30 target/lifecycle cases |
| Source freeze and connected loops | AC-001/003/004/005 → B02–04 → V04/V05 | PASS; 42 service + 8 E2E cases, real mailbox and HTTP |
| Upstream regressions and zero-conflict diff | AC-006 → B01–04 → V06 | ACCEPTED under the explicit known-timeout exception: 367 passed / 1 known upstream failure / 0 skipped; no upstream edits |

Delivery branch: `lab-manager-v04`; latest `origin/M2` baseline after
`git fetch origin M2` = `1eccb491886814c53bd9f7d784de0a32b20577ea`.
The branch was fast-forwarded from original base `24425556f5995df167d1704d1cfbeb1e2f8647ae`.
All 20 additions were backed up and verified byte-for-byte unchanged during the
fast-forward; only this evidence document was subsequently updated for closure.
The other 19 files remain unchanged. The archive is one local commit containing
exactly these 20 additions above the latest M2 base, created after the full run.
No original M2 file is changed, including `test_e2e_factory_pipeline.py`.
`Benchmark-M2` remains `de22c50ae020b0e43f5ffa7ec2d6509b87db6078`.
Local `M2` remains `780acb251eb90577e3285450ea38dafa3f143c9d`.
No push, PR, merge into M2, or Spark operation.

Tested Python/test-file manifest SHA-256:
`05b437f47cdf25e54ca79f14f71f6e5286438f29c2911addf74880fec9dc3820`.
This hashes sorted repo-relative paths and SHA-256 of the nine package Python
files and five new test files, serialized by `json.dumps(..., sort_keys=True)`.

## Verification environment and limitations

Local Linux Docker, ordinary UID 10001, outbound networking disabled during
tests. The repository is mounted read-only. `git archive HEAD` supplies exact
upstream bytes and executable modes to a disposable writable copy; only the new
package/test files are overlaid. Test harness and image Dockerfile are retained
outside this repository at workspace `tmp/lab-control-test-env/`.
Exact final image `lab-control-v04-tests:local` (Python 3.11, linux/amd64):
`sha256:def861502b83fd8ad231b2dd3cc132c83f83639d64228e37501c303c8ec10d6e`.
The alternate Python 3.12 image used for the pure-upstream reproduction is
`sha256:94e11680c1b222f88f9f7916220f3b1712aa47d03d8b0c34d27356954cba83cb`.

Setup diagnostics are not passes: Windows Python lacks upstream `fcntl`; direct
Windows mounts change contract-pinned LF bytes and script modes; root bypasses
the upstream read-only pack-view assertion. These were corrected in the local
test environment without modifying any upstream files or test assertions.

The remaining upstream HTTP failure is
`tests/factory/test_e2e_factory_pipeline.py:436` on the final M2 base: the original test polls only
50 times at 0.1 seconds, then expects the ontology preset to have completed.
Unchanged `materialize_preset` succeeded in 8.623s and 8.549s, with real zero
findings; repeated ontology YAML parsing dominates. The same assertion failed
on a pure origin/M2 Git archive with **no new control package or tests**.
Normal Python caching and tmpfs did not remove the timeout. No wait limit,
assertion, validation, or upstream implementation was weakened to make it pass.
The same pure-upstream failure was also reproduced on the exact Python 3.12
base image pinned in `deploy/factory/Dockerfile` (21.61s test duration).

## Final commands and observed results

Final combined command (latest M2 base, Linux Python 3.11, UID 10001, all requested suites):

```sh
/usr/local/bin/python -m pytest -o addopts= -p no:cacheprovider -q -o log_cli=false --tb=short --show-capture=no tests/factory/test_lab.py tests/factory/test_lab_analysis_job_package.py tests/factory/test_lab_build.py tests/factory/test_lab_control_e2e.py tests/factory/test_lab_control_history.py tests/factory/test_lab_control_policy.py tests/factory/test_lab_control_service.py tests/factory/test_lab_control_targets.py tests/factory/test_lab_evidence.py tests/factory/test_lab_guidance.py tests/factory/test_lab_http.py tests/factory/test_lab_lifecycle.py tests/factory/test_lab_manager.py tests/factory/test_lab_protocol_schemas.py tests/factory/test_lab_recorder.py tests/factory/test_lab_release.py tests/factory/test_e2e_factory_pipeline.py --junitxml=/tmp/lab-control-results.xml
```

Observed: **367 passed, 1 failed, 0 skipped; 260.03s**, pytest exit code 1. New tests: **198 passed**
(policy 62, history 56, targets 30, service 42, end-to-end 8). Existing lab
tests: **164 passed**. Existing pipeline tests: **5 passed, 1 failed**.
Failure: `test_http_e2e_unified_software_factory_pipeline`, upstream line 436,
`running != succeeded` after the unchanged 50 × 0.1-second polling loop.
Raw final log:
`D:/Intent/inference-engine-software-factory/tmp/lab-control-test-env/step1-final-latest-m2.log`.
The log records the actual base commit, execution manifest, full pytest command,
failure traceback, and JUnit-derived per-suite counts: new control 198 passed;
upstream Lab 164 passed; upstream pipeline 5 passed / 1 failed. No cases skipped.
The harness ran before commit, so `git archive HEAD` supplied only latest M2
and `copytree` overlaid the new control package without a destination conflict.
The final checkout's 14-file execution manifest was recomputed after the run
and exactly matches the manifest printed inside the tested container.

Historical focused all-new command before latest-M2 synchronization:

```sh
/usr/local/bin/python -m pytest -o addopts= -p no:cacheprovider -q -o log_cli=false --tb=short --show-capture=no tests/factory/test_lab_control_policy.py tests/factory/test_lab_control_history.py tests/factory/test_lab_control_targets.py tests/factory/test_lab_control_service.py tests/factory/test_lab_control_e2e.py
```

Observed **198 passed, 0 failed, 0 skipped; 75.90s**, execution manifest
`8086223eb04d31a7bde1e3fa6a218fc23c6c1e965102873a8ffd6f4f0a0a0353`;
log `tmp/lab-control-test-env/audit-new-regression.log`. The later full run
supersedes this intermediate candidate: it also covers removal of an unused
helper argument and corrected CPU fixture profiling boundaries. Profiling is
enabled only for a profile pass or a bounded memory check; scored timings run
with tracing disabled and raw execution records report their actual state.

Historical pure upstream reproduction command, applied to `git archive 24425556f5995df167d1704d1cfbeb1e2f8647ae` with
no overlay of this package or its tests:

```sh
/usr/local/bin/python -m pytest -o addopts= -p no:cacheprovider -q -o log_cli=false --tb=short --show-capture=no tests/factory/test_e2e_factory_pipeline.py::test_http_e2e_unified_software_factory_pipeline
```

Observed: **0 passed, 1 failed** on both Python 3.11 and the repository-pinned
Python 3.12 image. The prior full candidate produced **273 passed, 1 failed**
in 227.64s (manifest `7052e50fc569aee150eb26c09d40acbf31a94acb1aa13356fe38498191a0472d`,
log `tmp/lab-control-test-env/final-regression.log`); this audit added 94
regressions and supersedes that snapshot. Earlier focused runs are historical.
The intervening full run on original base `24425556` produced 367 passed /
1 failed in 260.25s (`tmp/lab-control-test-env/audit-full-regression.log`);
the final latest-M2 run above supersedes that earlier base's result.
Setup collection errors, an early fixture AB-order mismatch, and the root-user
permission mismatch were diagnosed and resolved before this final candidate.

Final archive checks: `git diff --check`;
`git diff --name-status origin/M2..HEAD` must contain exactly the 20 `A` entries
below and no M/D/R entries; `git rev-list --count origin/M2..HEAD` must be 1;
the local commit's parent must equal the baseline above; `git status --porcelain`
must be empty. M2 and Benchmark-M2 refs must retain their recorded values.

Implementation and local control boundaries are verified. AC-006 is accepted
under the user's final single-timeout exception. The upstream timeout remains
an explicitly reported environment issue; no old test, assertion, wait limit,
skip or xfail was changed to obtain acceptance.

## Standards review

Two documented gaps were resolved: plan.md now defines V01–V06 with level,
AC/block/interface mapping, fixtures, expected outcomes, threshold sources and
commands (Code SOP / VERIFICATION §3); README now describes AB versus ABBA
correctly. No core/scope violation was found. One heuristic (duplicated telemetry
checks) is not a hard violation: local message parsing checks JSON shape, while
report verification additionally requires evidence reasons and sealed expected
states. Both reject unavailable numeric values. No unresolved hard standards
finding remains.

## Spec and adversarial review

The initial independent spec findings were wrong-run teardown, baseline images
in the GC allowlist, and prior-run SHA ACKs leaking into current feedback. All
were repaired and exercised through real local validation/delivery boundaries.
Subsequent review rounds also repaired:

- Mutable returned data rewriting pinned source or saved run state.
- Too few paired repeats; dropped catalog comparison rounds; cross-test or
  cross-arm metric pooling; incomplete historical comparison coverage.
- Replayed control evidence; mismatched execution context; mutable baseline
  aliases changing an already dispatched comparison.
- Malformed catalog/policy data, consumed T3 hook iterators, overflowed evidence
  values and invalid or conflicting image identities escaping fail-closed paths.
- String-valued spillover configuration, lost persistent shared-image baseline
  protection, cancellation wrongly requiring an engine-failure label, source-only
  image GC, and promotion unnecessarily requiring a Docker image.
- Terminal image conflicts blocking teardown; GC addressed to a newer request
  that did not bind the retained image. Invalid evidence alone now retains the
  image; an explicit discard uses the request that actually identified it.

Red-capable evidence included 4 failing source-isolation/repeat/metric cases,
5 failing directive-context cases, 4 failing cancellation/source-GC cases,
4 failing context/baseline-alias cases, a missing historical-cell false pass,
and 9 failing persistent-pin/spillover cases. The fixes did not weaken these
assertions. The final full run executes every regression. Offline image-build
receipts and deletion executors are explicitly labelled stand-ins; source
reconstruction, CPU calculations, HTTP/mailbox, report/admission checks and
Factory SHA ingestion are real. No live Docker/GPU/Spark outcome is claimed.

Historical timeout diagnosis: a concrete patch
was tested in a temporary **pure-upstream** copy: change the first HTTP preset
poll from 50 × 0.1 seconds to a 30-second monotonic deadline, keeping all success
assertions and returning as soon as the actual compiler completes. The same
single-test command above then produced **1 passed in 23.77s**. Exact diff and
output: `tmp/lab-control-test-env/proposed-wait-test.log`; reproducer:
`tmp/lab-control-test-env/review_pipeline_wait.py`. This proposed patch is **not
applied to the repository and is not counted as a pass for the current candidate**.
That proposal is closed without application: the user's 2026-12-01 final
instruction explicitly prohibits it and accepts the known upstream timeout.
There is no outstanding approval request or Step 1 blocker for this timeout.

## Historical unchanged retry — 2026-11-30

On the user's preceding request to try again, reran the exact failing pytest selection
above without modifying the test, polling limit or production implementation:

| Input | Result | Raw log under workspace `tmp/lab-control-test-env/` |
|---|---|---|
| Then-current `lab-manager-v04`: base `24425556` + additive manifest `05b437f47cdf25e54ca79f14f71f6e5286438f29c2911addf74880fec9dc3820` | 1 failed, 14.73s; original line 427, `running != succeeded` | `retry-current-http.log` |
| GitHub M2 `1eccb491886814c53bd9f7d784de0a32b20577ea`, pure Git archive, no additive overlay | 1 failed, 14.63s; line 436, same assertion | `retry-latest-m2-http.log` |

The GitHub tip was confirmed with `git ls-remote --heads origin M2` before
the comparison. The existing external harness now accepts
`LAB_CONTROL_GIT_REF=<full commit>` and resolves/prints the actual archived
commit; `LAB_CONTROL_BASELINE_ONLY=1` disables all new package/test overlays.
Both runs used the same isolated ordinary-user, network-disabled Linux image.
Independent source review confirms the HTTP test function and `_run_cli`
remain unchanged; upstream inserted earlier provenance assertions, moving the
failure's line number. That targeted retry proved the same local failure on M2;
it did not establish a full-suite result. The final 2026-12-01 run above now
provides the full latest-M2 regression evidence. No branch advancement or commit
was performed during that earlier retry. The proposed wait patch remains unapplied.

## Exact added-file manifest

All entries are additions; modified/deleted upstream files: **none**.

```text
docs/code/Missions/LAB-CONTROL-V04/TASK.md
docs/code/Missions/LAB-CONTROL-V04/TASKS.md
jiuwenswarm/factory/lab_control/README.md
jiuwenswarm/factory/lab_control/__init__.py
jiuwenswarm/factory/lab_control/history.py
jiuwenswarm/factory/lab_control/interfaces.py
jiuwenswarm/factory/lab_control/lifecycle.py
jiuwenswarm/factory/lab_control/planning.py
jiuwenswarm/factory/lab_control/service.py
jiuwenswarm/factory/lab_control/source.py
jiuwenswarm/factory/lab_control/targets.py
jiuwenswarm/factory/lab_control/verification.py
specs/lab-control-v04/plan.md
specs/lab-control-v04/spec.md
specs/lab-control-v04/tasks.md
tests/factory/test_lab_control_e2e.py
tests/factory/test_lab_control_history.py
tests/factory/test_lab_control_policy.py
tests/factory/test_lab_control_service.py
tests/factory/test_lab_control_targets.py
```

Step 2 connections and owner decisions are in
[the package README](../../jiuwenswarm/factory/lab_control/README.md#step-2-connection-and-outstanding-decisions).
Saurav's backend/host recovery choice and Muk's source/shard handoff and final
interface agreement remain PENDING_SOURCE; no production thresholds are assumed.

## December 9 native x86-64 Lab execution

B05 → LAB-IF-003 → AC-007 → V07. Verified the branch change on base
`37f991076` under x86_64 Linux and Python 3.12.16. The fixture seals a
`factory.lab-package/2` archive, assembles and admits the AMD64 release, and
returns the paired report through Lab Agent validation. Local mock executables
exercise the launched process, logs, peak RSS, three cached prefix pairs,
digest mismatch before launch, and teardown after success and HTTP failure.

```bash
/home/tcpuser01/jiuwenswarm-m2/.venv/bin/pytest --no-cov \
  tests/unit_tests/lab_agent/test_x86_local_lab_adapter.py \
  tests/unit_tests/lab_agent/test_warmed_promotion_206.py \
  tests/unit_tests/lab_agent/test_activation_parity_prefix_141.py \
  tests/factory/test_e2e_single_pass_reliability.py
```

Expected all selected tests to pass. Observed 43 passed, zero skipped. The
fixture uses mock inference responses. Production model performance and
production service integration were outside this verification.

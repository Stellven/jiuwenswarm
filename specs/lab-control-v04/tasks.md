# LAB-CONTROL-V04 work and evidence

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

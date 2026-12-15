# NC-327 verification

[TASK](TASK.md) · [Plan](plan.md) · Revision 1 · 2026-12-15

| Task | Acceptance | Block and check | Evidence |
| --- | --- | --- | --- |
| T001 | AC-001 | B01/V01 | M2 invoked both scripted specialists before rejecting six of nine references. The patch identifies all six without calling either reviewer or modifying the submission. |
| T002 | AC-002 | B02/V02 | A native Inspector receipt identifies the parent even when it was omitted. Ambiguous, foreign and untrusted links yield no suggestion. Chromium shows the rejection in the corresponding Scheduler row. |
| T003 | AC-003 | B03/V03 | Resubmitting the three observations reaches both specialists and a separate whole-node verdict. All three packets contain the six attachments. A revised dispatch requires fresh evidence and both sign-offs. |

## Candidate and inputs

M2 `a7338e3ce488f099482dfe00f65be9c813d51623` plus the local code and tests.
The SHA-256 of `git diff --cached --binary --full-index` in a temporary index
containing the eleven changed source and test files is
`dcd1b239aa7121ce9067963aa879cde79769023c546b9c8313f6418c43c29410`.

The offline fixture reconstructs the reference structure reported for
`crun-d010ed02d399`, iteration 1, batch 1. It uses the shipped Engine Inspector
and Source Workbench declarations, scripted reviewers, the Factory store,
dispatch bindings and the node closure gate. The original campaign store was
unavailable. No live Bluezone run, paid review or hosted CI was performed.

Linux arm64, Python 3.12.3, pytest 9.2.0, Node 22.24.0 and Playwright 1.66.0
with Chromium. The expanded Python suite used the available OpenJiuwen 0.1.19
wheel because the project's Git pin was unavailable.

## Commands and results

From the repository root in Bash, with the Factory dependencies and local
`jiuwenbox/src` on the Python path, run these suites. Copying only the new
`test_node_evidence_roots.py` into a clean M2 export made all six cases fail.

```bash
python -m pytest -o addopts='' -o log_cli=false -q --tb=short -ra tests/factory/test_{cc_node_v2,node_check_binding,node_verdict_integrity,node_check_integration,inspector_evidence_scope,node_evidence_roots,scheduler_review_fixes,scheduler_failloud}.py
python -m pytest -o addopts='' -o log_cli=false -q --tb=short -ra tests/factory/test_{node_check,node_check_pinned,node_check_review_fixes,node_contracts,node_finalize,node_finalize_typed,node_review_packet,node_verifier_retry,scheduler_dispatch,scheduler_evidence_feasibility,scheduler_revise,scheduler_runtime_v2}.py
(
  cd jiuwenswarm/channels/web/frontend
  npm ci
  npm run build
  for suite in day2 day3 day4 day5 trackb; do npm run "test:cockpit-$suite"; done
)
COCKPIT_TEST_BUILT_SPA=1 python -m pytest -o addopts='' -o log_cli=false -q --tb=short -ra tests/factory/test_{cockpit_evidence_rejection,cockpit_tailnet_server,cockpit_delivery_origin,cockpit_benchmark_provenance,factory_cockpit_http,cockpit_ux_e2e}.py
```

- The local test step from [.github/workflows/factory-ci.yml](../../../../../.github/workflows/factory-ci.yml) passed 196 tests in its own environment.
- The frontend built successfully. All 24 JavaScript tests and 74 Cockpit Python tests passed, including browser coverage.
- All 154 tests in the first Python group passed, including all six new root tests, native Inspector attribution, retry and closure.
- The second Python group had 280 passes, nine failures and two skips. All nine failing cases also failed on clean M2. The diff input test expects a verdict for an input the host already refuses at submission. Eight scripted controller cases expect manual finalization when the scheduler defaults to automatic finalization. The two skipped revision cases require an x86-64 C++ toolchain.

To reproduce the existing failures on the base commit, run
`python -m pytest -o addopts='' -o log_cli=false -q --tb=short -ra tests/factory/test_node_contracts.py::test_check_inputs_scope_and_timing tests/factory/test_scheduler_runtime_v2.py::test_controller_turns_repair_and_rerun`.

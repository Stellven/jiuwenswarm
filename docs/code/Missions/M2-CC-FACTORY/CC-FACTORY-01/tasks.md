# Work and evidence

| AC | Block and executable evidence |
| --- | --- |
| AC-001 | B01, `test_cc_289_canonical_bindings.py`, `test_evolution_capsules.py`, and M2’s `test_kernel_profile.py` |
| AC-002 | B02, `test_cc_288_profile_gap_synthesis.py`, `test_cc_factory*.py`, `test_rsi_cc_requests.py`, `test_rsi_cc_flow.py`, `test_cc_exact_patch.py`, and `test_native_patch_runner.py` |
| AC-003 | B03, `test_cc_290_roi_scorecard_lifecycle.py`, `test_variant_matrix.py`, `test_planner_open_means_and_presets.py`, and `test_bluezone_user_case_e2e.py` |

- [x] Run the user-specified pytest command against all three suites before production edits. The red run exited 1 with 10 failed and 9 passed.
- [x] Compare the six sealed CCv2 SHA-256 values against bundles from `git archive 869019e1a`. All six matched. The Atlas file also matched byte-for-byte.

## Integration verification

The private remediation run records red and green results in its sibling `remediation-report.md` and `evidence/`. The focused tests are `test_cc_factory_review_replan.py`, `test_cc_factory_review_edges.py` and `test_cc_factory_review_resume.py`. The historical results below describe the original transplant and source branch.

`tests/factory/test_cc_factory_publication.py` extends B01 with the managed next Planner and Scheduler on a published exact release and competing sources, B02 with a legacy-measurement replay followed by a fresh offer in one managed Scheduler turn, and B03 with replay of a rejected lifecycle reply followed by the same TLC-proved graph. The publication remediation run records the exact reviewed red and fixed candidate commits in its sibling `remediation-report.md`.

The isolated transplant compares the candidate with M2 `36b18906529a9f6ab53b70c79c5140044010060f`. Current test results, limitations and exact candidate identity are in the run directory’s `integration-report.md` and `evidence/`. M2 coverage uses the current `test_kernel_profile.py`, `test_kernel_delivery.py` and `test_cc_factory_cockpit.py` suites alongside the three transplant suites. The managed regression runs from the Tier 3 finalist collection path with deterministic capture data. RSI exercises the real enrolled receiver, proposal, native fixture and consumer checks with in-process delivery to the receiver.

## Historical source-branch verification

The original isolated worktree used the requested virtualenv executable. The red command was

```sh
/home/tcpuser01/jiuwenswarm-m2/.venv/bin/pytest -o addopts="" -v \
  tests/factory/test_cc_289_canonical_bindings.py \
  tests/factory/test_cc_288_profile_gap_synthesis.py \
  tests/factory/test_cc_290_roi_scorecard_lifecycle.py
```

The expanded command used the local Temurin 17.0.21.1 runtime and TLC jar.

```sh
env -u BLUEZONE_LIVE -u FACTORY_CC_PATCH_TEST_IMAGE \
  FACTORY_JAVA=/tmp/scheduler-m2-toolchain/jre/bin/java \
  FACTORY_TLA2TOOLS=/tmp/scheduler-m2-toolchain/tla2tools.jar \
  /home/tcpuser01/jiuwenswarm-m2/.venv/bin/pytest -o addopts="" -v -rs \
  tests/factory/test_cc_289_canonical_bindings.py \
  tests/factory/test_cc_288_profile_gap_synthesis.py \
  tests/factory/test_cc_290_roi_scorecard_lifecycle.py \
  tests/factory/test_cc_factory*.py tests/factory/test_tier3_kernel_profiler.py \
  tests/factory/test_evolution_capsules.py tests/factory/test_bluezone_user_case_e2e.py \
  tests/factory/test_rsi_cc_requests.py tests/factory/test_rsi_cc_flow.py \
  tests/factory/test_rsi_cc_lookup.py tests/factory/test_rsi_repair_case.py \
  tests/factory/test_cc_exact_patch.py tests/factory/test_native_patch_runner.py \
  tests/factory/test_variant_matrix.py tests/factory/test_planner_open_means_and_presets.py \
  tests/factory/test_scheduler_brief.py tests/factory/test_scheduler_revise.py \
  tests/factory/test_issue_278_batched_spec_parity.py tests/factory/test_cc_roster_bluezone.py \
  tests/ccv2/test_ccv2.py
```

An offline scorecard fixture pinned two promoted MiMo builders of the shipped open-means contract and carried six offered lanes through both TLC checks and the Scheduler handoff in 1.99 seconds. Model replies were deterministic fixtures.

- [x] The expanded run finished with 236 passed and 12 skipped, with zero failures. All 21 cases in the three new suites passed.
- [x] Rerun `test_rsi_cc_flow.py` with isolated Node 24.13.0. Seven passed and one image case skipped. This verified the new, indirect and direct CLI cases skipped on system Node 22.
- [ ] The five live Bluezone/CUDA cases and four native-image cases remain unverified. The worktree run avoided the live campaign. Local Docker socket permissions prevented image verification.

## Adversarial follow-up on `e441ff5d9`

| Finding | Change and executable evidence |
| --- | --- |
| P0 1, #288 | Keep campaign queue history in one Factory store and qualify before the next plan. `test_managed_scheduler_qualifies_collected_gap_before_next_plan` exercises the managed entry point. `test_profile_gap_flows_through_existing_request_and_native_qualification` collects a Lab report, uses an authenticated request, proves the subsequent Planner graph with TLC, freezes the offered release and calls it as the consumer. |
| P0 2, #290 | Report `awaiting_lifecycle` with the unavailable pins. `test_exhausted_catalog_is_a_lifecycle_stop` covers archived-only and repair-only pools, then resumes to a nonempty handoff with both TLC proofs. `test_managed_campaign_resumes_same_exhausted_iteration` checks the campaign controller. |
| P0 3, #290 | Route an immutable historical failure into an explicitly enrolled active task with the same parent and check profile. `test_rsi_cli_to_selected_operation[roi]` opens a diagnosis case, uses the actual RSI handoff receiver and closes after a pinned consumer MCP call. `test_completed_owner_nomination_requires_an_enrolled_active_route` refuses an unrelated task. |
| P1 4, #288 | Use normalized measured timing identity and one transactional attempt budget per source and target. `test_relabelled_reports_share_attempt_budget`, `test_separate_wave_tasks_serialize_source_overlap_after_restart` and `test_gap_retry_requires_fresh_evidence_cooldown_and_attempt_budget` exercise replay, classifier drift, concurrency and retries. |
| P1 5, #288 | Bind the profile to the collected candidate source bytes, exact arm, quant and decode timing. `test_bad_measured_rows_are_rejected_at_load` and `test_collected_profile_requires_matching_source_and_quant` exercise legacy report attachment data, missing quant, duplicate rows and source mismatch. The integration regression exercises the current sealed finalist profile. |
| P1 6, #289 | Resolve sealed revisions independently and use shared duplicate-source checks. `test_same_cc_with_two_sealed_releases_keeps_per_slot_priority`, `test_catalog_has_versioned_bindings`, `test_placeholder_is_not_a_profile_binding` and `test_planner_rejects_duplicate_capsule_sources` exercise declared and legacy ranking. A declared mismatch receives zero profile priority. |
| P1 7, #290 | Rank candidates by the weaker paired GPU effect with 1% tolerance. Promotion needs a positive median after dropping the strongest wave. `test_tier_one_ranks_paired_wins_over_a_single_gpu_spike`, `test_one_deciding_outlier_cannot_promote` and `test_lifecycle_requires_independent_waves_and_routes_exact_repair` cover anomalous devices and wave independence. |
| P1 8, #290 | Persist cold offers and bound the matrix by alternate options and output variants, with explicit controls. `test_cold_offers_progress_without_dispatches` covers three waves of a twelve-release pool. `test_lane_budget_caps_alternatives_in_one_slot` covers stock plus a single admitted variant. The provisioned Planner/TLC graph check is exercised separately by the parked-plan resume. |
| P1 9, #290 | Recompute lifecycle history from the campaign commit, host findings and sealed releases. `test_managed_wave_projects_real_receipt_shape_and_persists_exact_pin` covers tampered JSON, atomic rollback and replay. `test_uncommitted_wave_receipt_copy_is_ignored` covers an interrupted copy. `test_wave_owner_comes_from_accepted_sealed_source_diff` checks the completed consumer lineage. |
| P2 | `test_gap_threshold_is_strict` rejects exactly 10%. The six frozen pre-move digests are asserted in `test_canonical_inventory_and_legacy_release_paths` and checked again in an installed wheel. Failed qualification verifies no registration, hold release and successful subsequent finalization. |

The initial test-only run used Python 3.12 and all three review suites against the reviewed production tree. It recorded 19 failures and 20 passes in `/tmp/cc-review-red2.log`. The first red run exposed two fixture issues in addition to the product failures. The final regressions use real Factory graph observations and the Planner's `state` field.

Offline verification used Python 3.12.16, Node 24.13.0, Temurin 17.0.21.1 and the local TLC jar. The three review suites passed 46 tests. The expanded acceptance subset passed 437 with 11 opt-in skips. The post-publication regression run passed 82 with 4 live-service skips. The RSI repair JavaScript tests passed 13. The installed wheel preserved the six pre-move digests, both import namespaces and bundled `METHOD.md` files.

Live Tier-2 testing passed on both RTX 4080 SUPER GPUs. All 10 tests in `test_issue_278_batched_spec_parity.py` passed with `BLUEZONE_LIVE=1`. The three live Cockpit checks returned HTTP 500 at `127.0.0.1:5175`. The remaining six cases in that suite passed. Native-image qualification and Docker-backed demos remain unverified because the Docker socket denies this account access.

The Intent Compiler runtime drives passed. The independent intent-pipeline model held eight invariants and reproduced the existing `DeliveryObligationConsistent` counterexample. The new Planner cases proved both TaskGraph properties with the fixture model.

The full verification invocation retained the repository's `--asyncio-mode=auto` and grouped the requested tests by CCv2 and Factory, Scheduler, Planner, RSI, and Bluezone with Tier-3 profiling. The resolved invocations and observed results are in `/tmp/cc-review-exact-{cc,scheduler,planner,rsi,bluezone}.log`. A detached checkout at `e441ff5d9` reran the broad-suite failure set under the same Python, Node and TLC settings. Its result is retained in `/tmp/cc-review-baseline-async.log`. Live parity and Cockpit results are in `/tmp/cc-review-bluezone-cuda.log` and `/tmp/cc-review-bluezone-live-final.log`.

The five groups recorded 837 passes, 16 skips, 30 failures and 3 setup errors. CCv2 and Factory recorded 344 passes and 2 skips. Scheduler recorded 245 passes and 15 failures. Planner recorded 102 passes, 1 skip and 15 failures. RSI recorded 43 passes, 7 skips and 3 setup errors. Bluezone and Tier-3 profiling recorded 103 passes and 6 skips. All 33 failing or erroring test cases reproduced on the reviewed commit under the same settings. Full-suite acceptance remains open.

The final #288 publication tests extend B02 and AC-002 from draft #311 at `641c4241713098003ec7845b374438065ea1bf85`. `test_scheduler_reclassification_replays_and_only_new_timing_retries` checks the authenticated Scheduler brief and queue across a restart with both published and current measurement receipts. `test_campaign_planner_and_scheduler_preserve_qualified_pin` covers two exact installed copies through the managed Planner and Scheduler dispatch, with competing bytes, unscoped copies and stale pins refused.

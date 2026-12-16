# Work record

The GB10 runs used M2 `6ff8b69c2` with the local implementation. The final Factory and #391 integration checks used M2 `4ae7f482f` after #399 landed. The [operator guide](../../../../../deploy/lab_agent/resident-decode.md) gives the build, inputs and launch procedure. [GB10 results](gb10.json) records the image, driver, weights, prompts, attempt IDs and manifest hashes. Metrics were recomputed by replaying each retained manifest and its SHA-256-verified artifacts through the Manager. The full logs stay in the local Lab Store.

| Acceptance | Block | Observed evidence |
| --- | --- | --- |
| AC-001 | B01, B02 | The resident job executed eight visits in one process. All visits used a fresh context and observed 28 CUDA attention operations per decoded token. The isolated control used eight processes. All corresponding token streams matched across modes. |
| AC-002 | B01, B03 | Both modes passed the control and rejected the arithmetic prompt on a flash token mismatch. Admission tests reject incompatible requests before queue submission. Replay tests cover timing drift, return-to-control failures, missing activation and incomplete logs. |
| AC-003 | B02, B03 | Live queued and running cancellations, a three-second timeout and a driver failure after model load all produced inconclusive results. The GPU was idle and the lease available afterward. A linked retry passed with the cancelled run's bytes unchanged. Offline tests cover a truncated switch, process leaks, concurrent jobs, lost submission acknowledgement and terminal bridge recovery. |
| AC-004 | B03, B04 | Ordinary A/B tests passed. The Manager refused screening evidence for component acceptance, reference freeze, baseline registration and promotion. A separate checkout with #391 exercised retained-report verification, including a mismatched context size. |

## Local GB10 run

The operator built the image locally from the matching llama.cpp `ba3c05f` libraries and recorded its image ID and build log in an isolated test Store. The live test used Python 3.12, Docker with CUDA 13, Qwen2.5 1.5B Instruct Q8_0, the task-scoped `lab.ab_submit` dispatch, `jobq worker --once` and Manager collection. The experiment used a single ABBA round at 512 and 1024 slots with 32 output tokens per visit, a 120-second limit and a preselected 0.25 maximum within-arm variation. This threshold is specific to the fixture.

| Control | Loads | Summed load time | Summed driver time | Elapsed after dequeue |
| --- | ---: | ---: | ---: | ---: |
| Resident | 1 | 365.046 ms | 4,823.475 ms | 6,404.380 ms |
| Isolated | 8 | 3,048.298 ms | 16,863.808 ms | 22,557.292 ms |

This compares the same driver under two process lifetimes. The measured turnaround difference includes startup, CUDA warm-up and cleanup. It establishes no kernel performance or acceptance claim. During development a cold first visit distorted timing, so each process now warms every selected kernel before collecting samples. The arithmetic prompt remained a separate negative control in both modes. The deliberate driver failure set the first context to 32 slots for a 32-token continuation, exceeding the available space after tokenization.

## Verification after retry and telemetry fixes

- AC-002 and AC-003 now cover a rejected submission without a job ID, missing queue environment, stale contract or image, conflicting retry parent, retired spool and corrupted #284 attachment. Repeating the same retry key reuses the linked attempt. With #391 present, an intact prerequisite allowed retry and an altered attachment blocked a new launch. Evidence lost after admission also blocked screening at collection.
- The Manager rejected missing memory counters, an out-of-memory group kill, invalid process IDs, invalid exit codes, changed memory guards and contradictory cleanup receipts. Local and bridge recovery tests exercised a failed removal, checked container ownership and preserved all original sealed files.
- The live repeat on the same GB10 returned identical tokens across all eight visits and both modes. Resident elapsed time was 6,372.987 ms with one load. Isolated elapsed time was 23,412.173 ms with eight loads. A running cancellation followed by a fresh retry preserved the original logs, linked the new attempt and passed screening in 6,403.800 ms. See `retry_fix_verification` in [the measured results](gb10.json).

## Regression checks

- Both commands in [Factory CI](../../../../../.github/workflows/factory-ci.yml) ran locally with the listed dependencies. Factory passed 196 tests. The workflow does not select the new resident tests, so the separate command `PYTHONPATH=. pytest -o addopts="" -q tests/factory/test_resident_*.py` ran all 120 cases and passed. The Cockpit build and four browser replay checks passed. The paid Bluezone gate stayed disabled as in CI.
- With the Python changes from #391 at `569b633aa` applied only in a temporary snapshot, `python -m pytest -o addopts="" -q tests/factory/test_resident_*.py tests/unit_tests/lab_agent/test_decode_screen_284.py` passed 149 tests. These are fixture checks. The live GB10 run used the built-in parity gate without the optional #284 reference.
- The broader regression run on `6ff8b69c2` passed 409 tests. One patch application test skipped because no local llama.cpp checkout contains `cf34d3113`. The same 18 failures reproduced on an unmodified M2 export with the three affected modules. One concerns the capsule roster, two concern package versions and 15 concern fixture digest checks.
- On `4ae7f482f` the focused rerun, including the newly changed host profile test file, yielded 192 passes, the same checkout skip and two failures in `test_node_check_host_profile_evidence.py`. Both also failed against that revision without #285. The two unlinked profile cases expected `EvidenceLinkError` and saw no exception. A final comparison of the 20 failing test IDs reproduced the same 20 failures on clean `4ae7f482f` and with #285 applied.

```bash
python -m pytest -o addopts="" -q -ra tests/factory/test_{evolve,jobs,lab_recorder,lab_lifecycle,lab_manager,lab_control_policy,lab_control_history,lab_control_targets,scoped_acceptance,broad_acceptance,capsules,integration_job_packages,job_package_boundaries,job_fixture_digest,job_verifier_stages,scheduler_dispatch}.py
python -m pytest -o addopts="" -q -ra tests/factory/test_{node_check_host_profile_evidence,jobs,lab_lifecycle,lab_recorder,evolve}.py tests/factory/test_resident_*.py
```

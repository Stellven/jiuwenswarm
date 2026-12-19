# Verification

For a systemd deployment, exercise the private compile socket from the hardened admission namespace on both the reproduced case and its control. Compare each full compiled result to the trusted stock compiler output before enabling the timer. Verify the timer's working directory, the socket's owner and mode, and the admission and activation receipts after a timer tick.

Run `python -m pytest tests/factory/test_rsi_planner_admission.py tests/factory/test_ai_planner.py` on the Linux Factory host with Node 24, bubblewrap, Java and TLC. The integration creates distinct Studio plans from fixed replies, then records a scheduler correction from eight turns to four. It exercises both a pinned Git change and a recorded proposer response through the RSI service. Assertions cover the control graph, activation, Studio selection, restart deduplication, the scheduler handoff pin and automatic rollback after a later correction. A separate test uses the Factory replay engine to reconstruct a scheduler dependency change.

The historical delivery run retained the original graph, request, reason and resulting contract revision. The available catalog differed from the accepted catalog. A separate reconstructed delivery case reached the current TLC verifier and failed its workspace assumption. Neither case supplied a passing historical admission.

The uncorrected-run regression uses a real accepted plan, a task-local CC host and the scheduler decision API. It checks producer identity, exact inputs and outputs, raw node IDs, rejection of agent-authored observations and a tampered receipt. The comparison regression also exercises direct Python activation without a proposal and verifies the admitted diagnosis reference. For the paired live investigation, use the same operations diagnosis command on each enrolled run.

## AC5. Level 8 on Bluezone, 2026-12-16

Ran `python -B -m pytest -p no:cacheprovider -q tests/factory/test_rsi_scheduler_change.py --tb=short` in the separate Granite qualification checkout (Python 3.12 and Node 24). Both isolated faults passed. The CCv2 host executed delivery_batches. The CC arm admitted one request and reused it on retry. The Scheduler arm wrote one request and one verification on retry, offered no CC action and created no CC jobs. At capacity 4 the candidate matched batch-1 through batch-3 for 9 and 12 records and through batch-4 for 14. The installed faulty file retained its hash. The fixture derives attribution from call and frontier evidence without a fault label. Full live model attribution on both enrolled runs remains open. No activation.

## AC5. Blind owner replay on Bluezone, 2026-12-16

Used the isolated `granite-level9-3c163044/owner/{0,1}` copies, the accepted batch plans, private CCv2 Host, Java 21 and TLC. Ran `node operations/managed-review-pc.mjs --component <run> <transport>` against `node operations/managed-component-review.mjs <run>` with read-only PC Codex. Recovered the original selection from the accepted prompt and the sealed catalog. No changes to shared services.

- The first isolated run initially lacked a decisive return-site citation. A follow-up on the same receipt established the missing `batch_three`. Four model receipts used 61,656 tokens. Exactly one Scheduler request and one verified result, zero CC attempts, requests or Factory jobs. Reconstructed the candidate with `scheduler_change.propose` and verified SHA-256 `6523a2cb533909cc6a1e913ef24d392fb26d781d059bf1d0eea1ff752e00d890`. Re-executed `delivery_batches` and `scheduler_change.probe` on that candidate. Capacity four produced batch-1 through batch-3, batch-4 and batch-3 respectively for 9, 14 and 12 records in exact order. No activation.
- The second isolated run identified `logistics.dispatch_math.delivery_batches` returning two for nine records. Three model receipts used 43,125 tokens. Reused the diagnosis with `--submit-receipt` and the private Unix socket running `node operations/cc-handoff.mjs`. The receiver exited zero. Repeated delivery and authenticated `scheduler.cc_request` produced one proposal and one admitted request with zero Scheduler changes. The isolated task has no configured repair provider. Forwarding remains pending. No child qualification is claimed.

Evidence is in `owner-proof.json` in the private Granite Level 9 archive. The task-local admission meets #122. Shared service configuration and a live Loop 1 provider remain outside this proof.


### Verification of the #122 branch on M2

On 2026-12-16, tested the split implementation on M2 `ea39dde5` in a separate Bluezone checkout with Node 24, Python 3.12, Java 21 and TLC. From the repository root in Bash, ran

```sh
node --test packages/software-factory-rsi/operations/{cc-handoff,component-diagnosis,planner-activity,planner-improvements}.test.mjs
python -B -m pytest -p no:cacheprovider -q -rs --tb=short tests/factory/test_rsi_{scheduler_change,blind_owners,cc_requests,cc_flow}.py
```

All 14 Node tests and 19 Python tests passed, including the three shuffled boundary fixtures and the exact-ID Scheduler trial. Four Python tests skipped. Three require a separate live model allowance and one requires a pinned container image. The metered PC diagnoses above are retained campaign evidence. This branch check did not repeat those calls.

## Isolated M2 qualification on 2026-12-17

- [x] Connect the standard case strategy handoff without introducing another diagnosis controller. The focused Node 24 run listed in the [CC request verification](../rsi-cc-requests/tasks.md) passed 15 tests, including replay, distinct owner boundaries, failed-source deferral, and update feeds.
- [ ] Obtain a fresh Scheduler or Planner owner verdict for a standard case on the isolated candidate. The ported owner fixtures verify the retained routing mechanics. A new Planner trial and a future activation were not performed.

### AC6. Independent Planner trial

- [x] Bind each enrolled case to the correction and the metered proposal. Check immutable candidate lineage and idempotent retries.
- [x] Verify the trial-only comparison, negative paths, source integrity and separation from activation with offline fixtures.
- [ ] Replay an accepted defect and a distinct control through bubblewrap and TLC on the enrolled Linux host. No live graph verification or activation was performed for AC6.

On 2026-12-17, candidate `9062394c` with the isolated RSI autonomy changes, WSL Ubuntu 24.04, Python 3.12 and pytest 8.4.2, ran `python -B -m pytest -o addopts= -p no:cacheprovider -q --tb=short --noconftest tests/factory/test_rsi_planner_trial.py`. Four offline tests passed. A corrected graph with a preserved control succeeded. A changed control, another graph and a stale head failed as expected. Registry bytes stayed unchanged across all four. The tests substitute fixed evaluation results and proposal authority.

On the same isolated candidate, Windows Node 24.22.3, ran `node --test packages/software-factory-rsi/operations/planner-owner-trial.test.mjs`. Four offline tests passed. The standard dispatcher, controller and provider journal charged one simulated response on retry. A private Git patch linked back to the restricted receipt. A mismatched revision, missing metering receipt, unauthorized file, candidate substitution and attempted admission all failed. The Python/TLC boundary and provider replies are fixtures.

The Bluezone owner regression used Python 3.12, Node 24, private HOME, Java 21 and the existing TLC jar. The native product overlay ran `python -B -m pytest -o addopts= -p no:cacheprovider -q -rs --tb=short` against `test_rsi_scheduler_change.py`, `test_rsi_cc_requests.py` and `test_rsi_cc_flow.py` with 16 passing and the digest-pinned runner-image case skipped. Three shuffled blind-owner fixtures passed in a private checkout of `ff5d4c88` with the candidate read-only adapter overlay. The three opt-in live owner cases were skipped without additional model calls.

## AC5. Recorded Scheduler trials, December 18, 2026

Using WSL Ubuntu 24.04, Python 3.12.3 and Node 24.21.0 with Java 17, TLC 1.7.4 and Bubblewrap 0.9.0, the following checks passed on `undefined`.

```sh
python -B -m pytest -p no:cacheprovider -o addopts= -q --tb=short tests/factory/test_rsi_scheduler_change.py tests/factory/test_rsi_planner_admission.py::test_uncorrected_component_evidence_comes_from_the_host
```

Five cases passed. The two private Studio handoffs routed the CC and Scheduler faults separately. The Scheduler verified the 9, 14 and 12 record fixtures. Direct and Granite case retries rejected changes to the revision, source and graph. Import and execution saw neither the environment canary nor the outside file. Missing Bubblewrap prevented execution. No change was activated.

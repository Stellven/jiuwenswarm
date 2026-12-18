# RSI-PREDICTION work and evidence

**TASK** [RSI-PREDICTION](../../docs/RSI-PREDICTION/TASK.md)
**Spec / plan** [r4](spec.md) / [r4](plan.md)
**Feature directory** packages/software-factory-rsi/specs/rsi-prediction

## Work items

- [x] T001 Implement B01 registry, built-in policies, validation and Scheduler selection.
- [x] T002 Implement B03 bounded reservations, immutable campaign pins and idempotent receipt release.
- [x] T003 Execute V01 and V02 for the local candidate. Preserve remaining model limitations.
- [ ] T004 Complete V03 with the exact archived reference and qualified optional statistical environments.
- [x] T005 Execute V04 against a pinned and separately authorized isolated Lab campaign.

- [x] T006 Extend engine prediction with the approved adaptive boundary and independent strategy replay.
- [x] T007 Join the isolated Granite adaptive waves to their native UC6 receipts.
- [x] T008 Generate a bounded candidate CC from the released prefix, qualify its adapter, and independently compare the exact pin on the Run 6 and Q2_K archives.

- [x] T009 Connect comparability, runtime planning, reservations, restart and verified feedback.

## Acceptance and evidence matrix

| AC | Block / agreement | Work | Required verification | Current result | Evidence and invalidation |
| --- | --- | --- | --- | --- | --- |
| AC-001 | B01 / RSI-IF-PREDICTION@r1 | T001, T003 | V01 and V03 | PARTIAL | V01 local checks pass. V03 reproduced Stock and Additive and real BoTorch Q2_K picks. TabPFN remains pending. |
| AC-002 | B02 / RSI-IF-PREDICTION@r1 | T004 | V03 | PARTIAL | Archived comparison kept the incumbent. TabPFN and all-policy review reproduction remain pending. |
| AC-003 | B02–B03 / RSI-IF-PREDICTION@r1 | T002–T004 | V02 and V03 | PASS (local boundary) | Isolated approval and activation, restart, stale boundary rejection, exact decision replay and terminal receipt binding passed. |
| AC-004 | B03 / RSI-IF-PREDICTION@r1 | T005 | V04 | PASS (isolated Additive) | Four native reservations and releases, then one source job. All decisions replayed and restart added zero jobs. |
| AC-005 | B01–B03 / RSI-IF-PREDICTION@r2 | T006–T007 | V05 | PASS (isolated) | 28 focused checks passed. All seven adaptive reservations joined native UC6 and replayed in the autonomous campaign. |
| AC-006 | B04 / RSI-IF-PREDICTION@r1 adapter contract | T008 | V06 | PASS (archived evaluation) | 18 focused checks passed. RSI generated the bounded tree CC, then the separate evaluator ran both matched archives and reconstructed both challenger decisions from frozen snapshots. Production promotion remains pending an independent campaign and operator action. |
| AC-007 | B04 / RSI-IF-PREDICTION@r2 | T009 | V07 | Isolated verification | [Granite replay and hardware confirmation](#v07-granite-replay-and-hardware-confirmation) |

## Local evidence and remaining work

Candidate is the local codex/rsi-predictive-scheduling worktree over M2 ea39dde5d690bb9f91e71f1dcb48fa485984d597. In that checkout on WSL, the command below passed 15 tests using synthetic campaign settings, a separate SQLite database with real isolated qualification and activation, and the existing post-Cartesian fixture.

```sh
PYTHONPATH=. ~/.cache/bluezone-239-runtime/bin/python -m pytest -o addopts="" -q tests/factory/test_scheduler_prediction.py tests/factory/test_prediction_replay.py tests/factory/test_post_cartesian_predictor.py
```

Observed Stock selected the first eligible queue entry, Additive selected the highest fitted forecast, invalid and timed-out replies took the explicit Stock fallback, and concurrent duplicate reservation plus restart returned one decision and one terminal receipt. The installed WSL environment has NumPy and lacks Torch, BoTorch and TabPFN. The wrong-checkpoint check verifies the failure path. The disposable environment below verified native BoTorch inference. TabPFN inference and the Bluezone journey remain pending.

Continue V03 with pinned archives before evaluating a promotion. Changes to the snapshot contract, adapter implementation, fixture or environment require the affected checks to be rerun. Overall verification remains in progress.


## Archived replay evidence

The native evaluator used WSL Python 3.12.3 and NumPy 2.4.4. Paths below name the inputs from the companion M2 RSI V2 workspace.

| Input | SHA-256 | Observed |
| --- | --- | --- |
| granite-run6-one-start-replay-2026-12-11.zip | f9e4545bf90e543ba212d17f6e66f6c869bdb62dae3770b0b7a6fef8d3e76cc5 | Seed 6 exact match on all 40 Stock and all 40 Additive choices, speed and parity. Target first reached at picks 38 and 36. All 200 recorded measurements across five saved trajectories agree with the archive. |
| granite-run6-eight-start-replay-2026-12-11.zip | 95e5c53be9a7b3252c7a9a7cb943f2ae83cbd681efd7d17323cf0f31c4dd2741 | Seed 6 matched eight-pick prefix. At pick 16 Additive reached 452.1367303417301 tok/s and quadratic ridge reached 453.57742145262847 tok/s. First target picks were 37 and 36 with 10 and 11 parity failures over their trajectories. Both ran without fallback. |
| dec14-granite-three-model-replay.json | 180197e3870afe73fc0b721e7c784288c39acaea67030be3a791bb7832d3d3f6 | Seeds 6–9 matched all eight warm-up IDs in archive and seeded order and reproduced available Stock and Additive first-review folds. Recorded seeded adaptive and matched BoTorch first hits were 12/12, 4/4, 9/13 and 11/13. A seed 8 Additive versus quadratic ridge comparison reached 620.2256078797027 tok/s on both arms by pick 16 with first hits at picks 9 and 10. Both ran without parity failures or fallback. |

The quadratic ridge revision was 2a6a61a9c75209d88a378780c5c35787e98a2ae0dda0fca77d929215d522f7ee. The evaluation kept Additive in both comparisons because independently held-out campaigns were unavailable. Clean processes reproduced Run 6 pick 9 as `6/bj10_lmhead_opt_gqa_rope_opt_moe_fuse_v2__q2_k__r2_fa_kv_q8` and Q2_K pick 9 as `ngram-mod-b7-n4`.

```sh
python -B -m jiuwenswarm.factory.prediction_evaluate archive run6 "$RUN6_ARCHIVE" 95e5c53be9a7b3252c7a9a7cb943f2ae83cbd681efd7d17323cf0f31c4dd2741 --seed 6 --method additive --compare quadratic_ridge --compare-at 16 --overhead-limit 30
python -B -m jiuwenswarm.factory.prediction_evaluate archive q2 "$Q2_ARCHIVE" 180197e3870afe73fc0b721e7c784288c39acaea67030be3a791bb7832d3d3f6 --seed 8 --method additive --compare quadratic_ridge --compare-at 16 --overhead-limit 30
python -B -m jiuwenswarm.factory.prediction_evaluate reproduce "$REPORT" 9 --arm challenger
```

### BoTorch CPU verification

A disposable WSL Python 3.12.3 environment used Torch 2.8.0+cpu, BoTorch 0.15.1, GPyTorch 1.14, NumPy 2.4.4 and SciPy 1.16.3. The tested policy pin was bbc40e9c14f7ffba3864b52b86a1461bda879a54e0318422d9b1911e2fd4fe6a. The verifier ran as `/tmp/granite-botorch-verify/bin/python -u /tmp/granite-botorch-verify/verify.py` in the M2 checkout with its normal non-statistical libraries on PYTHONPATH. It loaded the Q2_K archive using the digest above, released the eight seeded warm-up observations, then called `scheduler.select_prediction` with archival fitting, categorical column 0, seed 800 plus pick number and a 45-second per-worker timeout. It released each selected outcome before the next fit and checked the returned ID, finite forecast and separate acquisition, parity, and absence of fallback against the saved seed 8 sequence.

Picks 9–13 matched `ngram-mod-b3-n4`, `ngram-mod-b5-n4`, `ngram-mod-b6-n4`, `ngram-mod-b7-n4` and `ngram-mod-b8-n4`. All five passed parity. The first target hit was pick 13 at 620.2256078797027 tok/s. A fresh worker reproduced the complete pick 9 decision with forecast 479.5739737384039 tok/s and log expected improvement −0.08564927763826624. TabPFN inference, full all-policy reference reproduction and isolated UC6 remain pending.

### TabPFN CPU verification on Bluezone

The private source directory also held read-only replay fixtures and `verify_tab.py`. The verification ran with networking disabled, using the existing `tabpfn-run3/.venv/bin/python -B ../verify_tab.py`, CPU Torch 2.8.0, TabPFN 2.2.1 and NumPy 2.5.5. The checkpoint `tabpfn-v2-regressor.ckpt` matched SHA-256 `2ab5a07d5c41dfe6db9aa7ae106fc6de898326c2765be66505a07e2868c10736`. The policy revision was `0db57b77c6029c3d86ef509137eb82808f05ca0e92c1cdbad98573848e2cfef3`.

The seed 9 Q2_K replay released eight warm-up observations and called `scheduler.select_prediction` with archival fitting, seed 900 plus the pick number and a 45-second worker timeout. Each pick released one measurement. Picks 9–11 matched the original `ngram-mod-b5-n4`, `ngram-mod-b6-n4` and `ngram-mod-b8-n4`, reaching 620.2256078797027 tok/s at pick 11. A second fresh worker reproduced the full pick 9 decision. The expected events came from `dec14-q2-adaptive-vs-botorch.json` with SHA-256 `92a26709d461fe6ecd4797b021aff7315b6389534632c60c73f245d73c4134ad`. No fallback was used.

These checks exercise all four original methods and the quadratic ridge extension. They do not qualify a new policy for production. Full replay of all policies on every seed and independent held-out promotion remain open. The first source experiment used the unchanged historical parent recipe.

## Engine CLI boundary

The opted-in engine loop calls `python -B -m jiuwenswarm.factory.engine_prediction` with one JSON document on standard input. Enrollment records the exact case, plan, executable, candidate menu, opening measurements and budget for new Lab jobs. The approval binds the case, campaign, plan digest, Additive method and new-job budget. A reservation persists the original input and policy decision, carries the request ID to the consumer, and accepts one terminal receipt for that exact recipe and decision. The engine adapter converts the available runtime settings to a pinned feature schema. Existing Lab and engine authority remains with the caller and Lab.

```sh
PYTHONPATH=. ~/.cache/bluezone-239-runtime/bin/python -m pytest -o addopts="" -q tests/factory/test_engine_prediction.py tests/factory/test_scheduler_prediction.py tests/factory/test_prediction_replay.py tests/factory/test_post_cartesian_predictor.py
```

The focused CLI fixture enrolled with an explicit isolated grant and used three eligible recipes and two opening measurements. The model chose the second recipe in the menu by a fitted forecast of 166.66666666667 tok/s. A submitted parity failure did not enter the passing-speed fit. Subsequent invocations reopened the same SQLite campaign and verified the exact original decision digest after its terminal receipt. Conflicting receipts, stale input, unknown request IDs, altered approvals and overspending were rejected. Lab execution and receipt authenticity rely on the connected managed route and remain part of V04.

## V04 live Scheduler selection

The operator authorized Additive Ridge revision `89edb1d6eaecf619ad2e4683829e3ed2fa3b91a97f624bc431c23d20615d17b6` for four reservations in private campaign `granite-five-d9a971b`. Four historical measurements matched the original executable. Three of their recipes were in the 45-entry menu, leaving 42 eligible. The live fits used 4, 5, 6 and 7 observations. Each proposed an untested configuration. The connected evidence records the forecasts and exact request IDs. The independent verifier reconstructed each snapshot, reran selection and matched all four decision digests, including the recipe and rationale. The final source candidate changed executable and consumed no prediction slot. This grant applies only to the named campaign.

## V05 adaptive engine prediction boundary

The isolated `granite-230` worktree used M2 base `ea39dde5d690bb9f91e71f1dcb48fa485984d597` with adaptive selector SHA-256 `7972830b034972dd5230fc4fed035ca523d46fb5e94f5b3227fd5a622d9e0ab2`. WSL Python 3.12.3 with NumPy 2.4.4 ran the following focused checks.

```sh
PYTHONPATH=. ~/.cache/bluezone-239-runtime/bin/python -B -m pytest -o addopts= -q \
  tests/factory/test_engine_prediction.py tests/factory/test_scheduler_prediction.py \
  tests/factory/test_prediction_replay.py tests/factory/test_post_cartesian_predictor.py \
  tests/factory/test_verify_engine_campaign.py
```

All 28 checks passed in 37.42 seconds. The adaptive fixture switched from Additive to quadratic ridge on three rolling folds, excluded a parity-failing speed from fit, exposed optional runtime unavailability, and preserved the observed receipt order. Stale and mismatched approvals and strategy digests were rejected. The original recipe, strategy and decision replayed from the saved snapshot after recording the terminal fixture receipt. A later recommendation used the newly released result exactly once and excluded the already attempted recipe. A single-observation prefix used the approved Stock order. Local fixtures did not exercise live optional-model inference or physical UC6 dispatch.

The human approval for `granite-ten-9aa67df` allowed exactly three revisions on this isolated controller. The controller SHA-256 was `ae16ffe7c318ac01fe94cf753c2b28d70d05f26aac64d4300b2dd9526f90b4a7`. The native pins were Additive `89edb1d6eaecf619ad2e4683829e3ed2fa3b91a97f624bc431c23d20615d17b6`, quadratic Ridge `856e83f98628eed6858c02e5e2e89af96c220fd5862966404d9c4f9df12465cc` and Stock `90bb8d2c5a957423a181bb9752b4a547ba2aa3c99bc57ee0cb38a1ebf609417d`. Stock preserves order when forecasting is unavailable. No optional model was activated.

| Wave | Prior observations | Additive mean error | Quadratic mean error | Selected method |
| --- | ---: | ---: | ---: | --- |
| 1 | 8 | 0.05768 | 0.11226 | Additive |
| 2 | 9 | 0.04205 | 0.06301 | Additive |
| 3 | 10 | 0.03436 | 0.04716 | Additive |
| 4 | 11 | 0.03779 | 0.02792 | Additive |
| 5 | 12 | 0.04565 | 0.04177 | Additive |
| 8 | 13 | 0.14571 | 0.12790 | Additive |
| 9 | 14 | 0.13901 | 0.12411 | Additive |

The isolated rule used the latest three chronological held-out passing observations, fitting each forecast only on earlier observations. A switch requires winning a majority of those forecasts and reducing mean symmetric relative absolute error by at least 0.02. The last four comparisons favored quadratic Ridge by less than the threshold. All seven live choices retained Additive. The fixture demonstrates a switch. This run demonstrates retention and independent replay. Forecast accuracy alone does not establish which method reaches the best engine in the fewest picks. No additional GPU jobs were used for model comparison.

## V06 autonomous prediction CC discovery

Candidate ran in the isolated `granite-230` worktree at M2 base `ea39dde5d690bb9f91e71f1dcb48fa485984d597`, with WSL Python 3.12.3 and NumPy 2.4.4. The local Additive passing-only pin was `d500558d8f76ba384140944217f954fd721edd25dde24afebecdbebe59560e09`. Its archive replay runtime differs from the live campaign runtime. The live controller, Scheduler implementation and three approved live pins were left in place.

Run 6 supplied eight warm-up receipts with seven parity passes. On chronological fold 8 Additive predicted 414.85 tok/s for `5/bj10_lmhead_opt__q2_k__r1_fa_on`, which measured 440.22 tok/s, a 5.76% error. This identifies a released-prefix underprediction. It does not establish a cause. RSI compared four bounded definitions on three folds. It chose eight trees, depth two, minimum leaf one and all features available to each split. The selected tree's mean relative error was 2.67% versus Additive's 3.88% on those development folds. The tree rules are generated data interpreted by pinned Python code, following independently implemented bagged regression tree methods. [Breiman, Random Forests (2001)](https://doi.org/10.1023/A:1010933404324)

The proposal digest is `03fa7e28626e4dc1d559223a77c79a2ea8039c13e04b0216919f971705169506`. The tree policy revision is `f79d0528032d4782a665f984972ae53f0e1cb12b13c50b846746e81d7646fcb2` and the interpreter source SHA-256 is `ed01033bfac628ed0283d7b6fbfc6c80ae6b58f34993e253c153c50a33d3ad5f`. The evaluator qualified Stock-order cold start and a repeated fitted choice in separate workers with a five-second timeout. Both replay arms used the same eight warm-ups, their own sequentially released observations and their archive's original total budget. Both used passing-only fits and reported zero fallbacks, invalid builds and missing measurements. No development receipt was released again after warm-up in either replay.

| Archive, seed and budget | Best passing tok/s by pick 16, Additive / tree | First target pick, Additive / tree | Parity failures, Additive / tree | Selection overhead in seconds, Additive / tree | Decision |
| --- | ---: | ---: | ---: | ---: | --- |
| Run 6 raw measurements, seed 6, 40 picks | 453.58 / 492.83 | 39 / 16 | 11 / 9 | 0.144 / 0.051 | Keep Additive. The tree gained 39.26 tok/s in a developmental comparison. |
| Q2_K, seed 8, 32 picks | 620.23 / 620.23 | 9 / 11 | 0 / 0 | 0.137 / 0.057 | Keep Additive. Throughput tied at the scoring budget and Additive hit the target sooner. |

The Q2_K transfer replay used the same frozen Run 6 definition with no Q2_K tuning. Both archives were previously known Granite data and neither is an independently reserved validation campaign. The replay therefore qualifies the candidate for evaluation and cannot support production promotion. The reported selection time measures in-process archived replay. The separate bounded worker tests verify the adapter boundary. No new GPU jobs or production activation were performed.

| Receipt | File SHA-256 / recorded decision |
| --- | --- |
| [Sealed proposal](evidence/tree-proposal.json) | `3c236690c73d3e8fe8920338a8fe111c36087b51d3154ecbbc88a5f8e211dd1c` |
| Run 6 fixed-policy trajectories (private archive, `tree-run6-replay.json.gz`) | `f905c5cafb9149e8c76efb2f16c41b4ab4d76689e7869eb7d90707a270c07c45`. Evaluation manifest `4daf3cdd334f3af3dabcb7857448ba1c2a0958eccb95764582f17892d8a248bb`. |
| Q2_K fixed-policy trajectories (private archive, `tree-q2-replay.json.gz`) | `fc2bce9c5d2cf360e075c855a88ad3100737763505451da56fd787e50a2d54cb`. Evaluation manifest `fe912bb2ad94ac3cd1f2c6def967113076f8e70fffa35f802db5004170888eaf`. |
| [Run 6 fresh-process pick 9](evidence/tree-run6-pick9.json) | `763605831ec39487dd48f6394bffa56fd43b7c35849ccf7c25eafb0710c3fc6c`. Chose `6/bj10_gqa_rope_opt_moe_fuse_v2__q2_k__r7_fa_cache256`. |
| [Q2_K fresh-process pick 9](evidence/tree-q2-pick9.json) | `828f796ed3cddd8c186d42bcb532249531400795efb6f0a7c7ce468f34bdf81b`. Chose `ngram-mod-b5-n4`. |

Run these commands from the M2 worktree under WSL. `RUN6` identifies the raw measurement bundle, which includes the configuration CSV and the two leaderboards. The historical eight-start archive above contains saved replay trajectories.

```sh
runtime="$HOME/.cache/bluezone-239-runtime/bin/python"
run6="$archive/granite-engine-build-diffs-2026-12-11.zip"
q2="$archive/dec14-granite-three-model-replay.json"
run6_sha=9bee500c70f76ecdfb77d158c5868a4bce60a6be983eb5e595482580a05c87bb
q2_sha=180197e3870afe73fc0b721e7c784288c39acaea67030be3a791bb7832d3d3f6
proposal_sha=03fa7e28626e4dc1d559223a77c79a2ea8039c13e04b0216919f971705169506
evidence=$(mktemp -d)
"$runtime" -B -m jiuwenswarm.factory.prediction_discovery run6 "$run6" "$run6_sha" \
  --seed 6 --warmup 8 > "$evidence/tree-proposal.json"
"$runtime" -B -m jiuwenswarm.factory.prediction_evaluate qualify run6 "$run6" "$run6_sha" \
  "$evidence/tree-proposal.json" "$proposal_sha" --seed 6 --warmup 8 --compare-at 16 --overhead-limit 30 \
  | gzip -n > "$evidence/tree-run6-replay.json.gz"
"$runtime" -B -m jiuwenswarm.factory.prediction_evaluate qualify q2 "$q2" "$q2_sha" \
  "$evidence/tree-proposal.json" "$proposal_sha" --seed 8 --warmup 8 --compare-at 16 --overhead-limit 30 \
  | gzip -n > "$evidence/tree-q2-replay.json.gz"
for archive in run6 q2; do
  "$runtime" -B -m jiuwenswarm.factory.prediction_evaluate reproduce \
    <(gzip -dc "$evidence/tree-$archive-replay.json.gz") 9 --arm challenger
done
"$runtime" -B -m pytest -o addopts= -q tests/factory/test_prediction_discovery.py \
  tests/factory/test_prediction_replay.py tests/factory/test_scheduler_prediction.py tests/factory/test_engine_prediction.py
```

All 18 focused checks passed in 34.19 seconds. They cover proposal sealing, invalid definitions, cold and fitted bounds, unchanged generation and first decision when unreleased outcomes change, admission authority, stale and concurrent reservation behavior, and the existing adaptive controller. Wall-clock selection time can vary across reproductions.


## V07 Granite replay and hardware confirmation

On December 16, 2026, tested the isolated split from M2 `ea39dde5` on Bluezone. The controller and policy journal supplied the pre-decision observations. Each archived choice was replayed before inspecting its measured outcome. The private campaign archives and raw device logs remain on Bluezone.

| Verification | Observed |
| --- | --- |
| Level 7, Granite, 30 waves | All 30 forecasts, candidate IDs, dispatch IDs, Scheduler admissions, release sequences and UC6 receipts matched. |
| Level 9, Granite, 10 waves | All 10 matched under the same checks. |
| Controller restart | The real Scheduler worker returned one reservation. An unreleased result blocked planning. After the matching UC6 event, the next wave used the verified parent. This fixture simulates the Lab. |
| Live Cockpit readback | The unchanged UC6 test passed against private copies of the Level 7 stores for final request `labreq-0a1f430deda3dfde9ea9214f`. JUnit SHA-256 `435ab2b08c93c6ed47ee158bad871c02eb4b39f60719cec2093aec68e5c1209d`. |
| Fresh Granite confirmation | On two RTX 4080 SUPER GPUs, the regenerated recipe measured 816.96 and 787.52 client tok/s, mean 802.24. Both passed reference parity and stability. First-seen mean was 374.49 tok/s. |

Level 7 wave 14 (case wave 68) measured **849.22 tok/s** on the standard repeated Tier 2 workloads and 380.85 tok/s on first-seen prompts. Its parent measured 842.05 tok/s. The PC's Codex requested the hybrid memory setting. The generator emitted one eligible variant. Additive Ridge used 66 prior observations and forecast 826.64 tok/s. The Scheduler reserved that variant. The next wave used its report as parent and had 93 eligible choices. This demonstrates how a result affected a later decision. The single peak cannot establish a causal throughput improvement from the prediction model.

The earlier report had aged out of the twelve most recent Cockpit deliveries. The original pinned UC6 XML and the live Lab detail verified the winning request independently. The live UC6 readback used the final delivery within the original campaign window. The hardware recheck used the private Lab harness, the unchanged executable, Granite Q4_K_M, f16 KV, four workloads and two repetitions with the original reference. The Scheduler and reconstruction code came from this branch. The isolated campaign host supplied the Lab runner and Cockpit. No new prediction policy was activated. No new PC Codex campaign or production rollout is claimed.

| Evidence | Identifier or SHA-256 |
| --- | --- |
| Winning request | `labreq-5a211d09920a31eb8a89e442` |
| Manager report | `1dd9f42df6d320bfeb1b9f149cf6d7f106fc6016fe3c30f32b13282363d097ee` |
| Original UC6 JUnit | `b3532c1dbf089f0a815ea8362d1e54ec584fd35ff42becdfd07424a79d133040` |
| Reconstructed recipe document | `9c8e490d1a31825775e96d48656f2ae9816fc6b64a0c17f9c44aa17d04494a3f` |
| Fresh two-device confirmation | `f5e9820e8f5f171c7175776232ba776d0965a3d37dc5f873cd9e5aec80870146` |

### Reproduction

Use Node 24, Python 3.12 and the original NumPy environment. From the repository root, set `RSI_GRANITE_ARCHIVE` to the private campaign directory containing the original prediction database, controller journal, verified replay and UC6 files. The retained-campaign test opens those databases read-only. It skips without this input. Repeat the retained test with the second archive.

```sh
(cd packages/software-factory-rsi && node --test operations/*.test.mjs)
python -B -m pytest -p no:cacheprovider -o addopts= -q -rs --tb=short tests/factory/test_{prediction_discovery,prediction_replay,scheduler_prediction,engine_generation,engine_prediction,post_cartesian_predictor}.py
python -B -m pytest -p no:cacheprovider -o addopts= -q --tb=short tests/factory/test_engine_prediction.py::test_retained_granite_campaign
```

The full operations suite passed 63 tests. Two opt-in case-store tests skipped. The Python slice passed 44 checks with the Level 7 archive. Level 9 passed the retained-campaign check separately. An initial checkout changed the approved model bytes via newline conversion and replay rejected the revision. The branch preserves the pinned source bytes in Git. Qualification of optional predictors on held-out campaigns remains separate.

### V07 local generator regressions for AC-007

On December 18, 2026, the working tree over `813522794663d632eca37fbf5f49516d89145c77` used WSL Ubuntu 24.04, Python 3.12.3 and Node 24.21.0. The generator SHA-256 was `95dffd3b24c23cb088966dbdfb8d813584acf3efd5a7ff3e676febddd006054d`. The Python slice in [Reproduction](#reproduction) passed 51 checks. The retained campaign skipped because `RSI_GRANITE_ARCHIVE` was unset. From the RSI package, `node --test operations/engine-planning.test.mjs operations/prediction-wave.test.mjs` passed all six checks with `RSI_MANAGED_PYTHON` set to the same interpreter.

Eight generator cases checked the standard lookup cap before fallback and broadening, failure exclusions within the measured configuration, and both ends of the first-seen search after standard runs exhausted the preferred lookups. A local `compilePlan` call reproduced the same 23 eligible combinations from six alternative batches, four lookups and one failed pair. With lookups 1 and 2 exhausted, it returned four unseen drafts at lookup 3. These fixtures issued no Lab jobs. The earlier hardware and archived results apply to the original candidate.

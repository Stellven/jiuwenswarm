# Spark scheduler recovery and delivery replay

Configure the scheduler, actor and reviewer model APIs as described in [M2 operator runbook](../../../deploy/factory/operator-runbook.md). Prefer the original task home and reconcile its evidence before retrying. Keep operator holds and workload limits in force.

## Recover a verified node

The controller can publish a verified node's graph completion after the actor has left the turn. Replay the graph and check that the scheduler event cites the exact current whole-node verdict and all current capsule sign-offs. Verify the candidate, final-contract and dispatch identities in the run record. A subsequent failed, stale or missing verdict does not qualify. A held node, an active attempt, a dependency gap or an open operator pause prevents automatic completion. A node that needs a fresh verifier invocation still follows its existing closure path. A provider or login failure before work preserves the actor's work budget and records the pause. A recoverable transport failure after work uses a fresh session and leaves prior evidence available.

The original Spark recovery fixture used Codex CLI as a temporary stand-in for the model service. Jiuwen issued the capsule check and node verifier requests separately and recorded distinct sessions and receipts. Both reviews passed for the patch with SHA-256
`1d3dc2c3f2940e3e48930ab1975bb14b641c4f8ccf7b69da75165a4d83d4720c`.
With the actor absent, the controller advanced graph revision 4 to 5 using the
two recorded receipt IDs. It used zero actor turns. A second run kept revision
5 and left the downstream checkpoint held. The fixture exercised source closure
only and did not claim a delivered runtime release.

If a newer lab request replaces the one cited by a passing verdict, the closing gate keeps the node open for the current request and the scheduler can recover other verified nodes. At startup, the scheduler publishes eligible completed work even when the actor profile is unavailable. Capped-run failure streaks still pause the run with their evidence before automated closure.

Run targeted recovery, binding and delivery coverage on Spark with the repository's Linux Python environment and installed TLC jar.

```sh
FACTORY_TLA2TOOLS=/path/to/tla2tools.jar \
python -m pytest -o addopts='' -q \
  tests/factory/test_scheduler_runtime_v2.py \
  tests/factory/test_scheduler_failloud.py \
  tests/factory/test_node_check_binding.py \
  tests/factory/test_lab_release.py \
  tests/factory/test_e2e_factory_pipeline.py
```

## Run the retained images

Export `bounded-four/verified-delivery-matrix.json` below a local evidence directory. Keep the four images already admitted on the Spark Docker daemon. The replay resolves each local index, requires its ARM64 child to match the sealed manifest, and runs the immutable index with pulling disabled.

```sh
python scripts/factory/replay_delivered_images.py /path/to/evidence
```

The script verifies the Stories260K fixture hash, launches each exact image in an isolated container, and requires two matching 12-token greedy completions. The fixture is about 1.2 MB. The container receives the NVIDIA runtime libraries while inference uses CPU layers. Save the matrix, `integration-replay/actual-inference.json` and corresponding engine logs together. The retained Spark replay completed both calls on each of the Preload, Q2, Compose and Star images. These calls exercise image startup, tokenizer and inference paths with a common fixture. Official model-specific performance, quality and full-workload acceptance require separate results.

The four-contract Stage 3 fixture exercises delivery to the LabManager through the scheduler and lab stand-ins. For the planner-generated Q2 path it checks the compiler's sealed manifest and exact shard identities, the accepted candidate source, and the measured OCI manifest, config and executable. Negative cases include a pack-only release, a stock engine assigned to a candidate arm, an unbound compiler and an image replaced after measurement. This fixture uses synthetic lab timings.

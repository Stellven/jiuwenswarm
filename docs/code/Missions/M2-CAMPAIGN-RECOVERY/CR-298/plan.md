# CR-298 plan and operator runbook

[TASK](TASK.md) · [Spec](spec.md)

| Block | Implementation | Verification |
| --- | --- | --- |
| B01 | Validate the frozen Compiler, Planner and Factory lineage. Read SQLite and WAL in home-backed scratch. | V01. Legacy graph ID, different verified ID, changed graph and corrupt artifact fixtures. |
| B02 | Reuse normal Controller admission, lock and staged wave execution. Apply certified completion through the existing campaign update. | V02. CPU resume, existing result adoption, remaining batch budget, interrupted iteration boundary and original schedule. |
| B03 | Preserve dry-run and blocked states. Fence stage ownership and ambiguity. | V03. File hashes, rollback preview, Factory pause, three lock classes and partial stage refusal. |

## Exact retained wave

| Field | Retained value |
| --- | --- |
| Root | `/home/tcpuser01/studio-runs/climb-5x128-2026-12-14` |
| Campaign | `crun-d010ed02d399`, iteration 1 of 5, 128 deliveries per iteration |
| Wave | `gui-wave-crun-d010ed02d399-iter1` |
| Factory batch | `factory-1` and `gui-wave-crun-d010ed02d399-iter1-batch1` |
| Verified input | `intent-20261214T182209Z-bca5c2` and `plan-20261214T182452Z-af3008` |
| Effective first-wave parent | The retained `seed-source` Git commit and tree match the accepted Intent and Planner provenance. Remaining first-wave batches reuse that parent. Later waves carry the prior certified winner according to the persisted campaign schedule. |
| Current continuation gate | 4 admitted deliveries and 124 remaining. The live Lab inputs pin `Q4_K_M`, f16 KV and `bluezone-varied-decode-v1`. Pre-existing stock, seed and tuned-seed measurements use that suite. The checked-out worker uses Q2_K and a different workload definition. |

## Read-only preflight and approved execution

1. Run both diagnostics with the approved candidate Python, the same launcher environment that would perform apply, and a home-backed `TMPDIR`. The worker task ran these diagnostics with an empty provider environment. Compare the IDs, admission and action with the table above.

   ```bash
   python -B -m jiuwenswarm.factory.gui_wave_executor recover \
     --root /home/tcpuser01/studio-runs/climb-5x128-2026-12-14 \
     --campaign crun-d010ed02d399 --iteration 1 --batch 1

   python -B -m jiuwenswarm.factory.gui_wave_executor recover \
     --root /home/tcpuser01/studio-runs/climb-5x128-2026-12-14 \
     --campaign crun-d010ed02d399 --iteration 1 --continue-campaign
   ```

2. Obtain separate approval for worker handover and physical GPU use. Confirm the originating campaign launcher and wave worker are quiescent, the original root and Factory lock inodes still exist, and no detached jobs or reviews own the task. Confirm both original physical GPU UUIDs and their provisioned shared leases. Record liveness states, lock outcomes, graph revision and decision revision. A free advisory lock qualifies only when the originating launcher obeys that same lock. Use the established operator procedure for any authorized quiescence action.
3. Qualify approved #295 and #296 together. Confirm fresh and retained execution resolve the same `worker_environment` and `reviewer_settings`. Record setting-presence flags and the scoped review reservation and verdict. The historical live obstacle was a missing reviewer model. The Factory's original admission, node checks and grants remain the authority.
4. Following approval, a batch-only diagnostic with `action=resume_batch` can be repeated with `--apply CHECKPOINT` from that diagnostic to resume the exact Factory task. Check the result, original task and graph identity, and custody receipts. A returned Factory partial, pause or unresolved owner requires investigation through the normal Factory lifecycle. The campaign stays on its original iteration until there is certified wave completion.
5. Full continuation requires an approved Lab adapter for the retained Q4_K_M suite. Record deterministic workload identity, stock/model digests, physical GPU pair, existing stock and seed receipt digests, and the adapter's ability to use those receipts as the parity basis. Until then, `lab_compatibility_blocked` is the expected full-continuation action. Once a combined release passes those checks, use a new `--continue-campaign` dry-run checkpoint and append `--apply CHECKPOINT` only for the authorized candidate. If the original runner has already published completion, use the diagnostic's `consume_completion` action to adopt it. Verify the original ledger advances by exactly one completed iteration and any next wave has its expected ID and parent.

## Approved rollback

Run the same diagnostic with `--rollback-dry-run`. The output identifies the retained state and proposes quiescing the recovery runner while preserving checkpoints. Fixture byte hashes prove the preview leaves evidence unchanged. In an authorized rollback, stop admitting new work through the recovery launcher, let in-flight side effects settle through their owners, confirm the relevant locks are free, and revert the launcher through the approved release procedure. Leave the campaign record, wave request, Factory graph, job and check receipts, source custody, and any Lab evidence in place. Capture the last accepted result, ledger counter, and settled ownership with read-only checks. If files show an ambiguous partial build, benchmark or admission, reconcile against the owning receipt before any retry. A certified completion already transacted into the campaign remains valid.

## Cross-PR integration

- #295/#296 overlap with `gui_wave_executor.worker_environment` and `worker_preflight`. Keep one shared adapter implementation and pass its complete resolved environment to both entry points. Use #296 reviewer settings for preflight and the actual reviewer. On a CPU combined fixture, give the parent and worker conflicting test-only settings, verify the same resolved presence and precedence on fresh and retained paths, and verify that missing reviewer settings leave the retained store untouched.
- #303 at `b9fe23152fcdbc7ac8a323daaab2ca90adb8069c` overlaps the executor's custody helper, sized batch loop, build validation and pipeline receipts. This branch uses the same `_delivery_sources(ctrl, task_id)` boundary and the same Planner/proof sizing expression for fresh and retained progress. The combined executor needs the #303 typed failure behavior and lineage fields in its one staged admission path. Add a combined fixture with a first admitted batch followed by a typed timeout split, distinct attempt IDs and an interrupted checkpoint. Prove that replay uses the retained budget and custody while refusing an ambiguous unadmitted stage. The orchestrator owns that combination and its release qualification.
- #297 consumes the existing campaign record and snapshot. A combined read-only Cockpit replay should confirm iteration progress and the certified winner under the original ID, including the pending-next-iteration checkpoint and graceful stop. Backend observation uses the existing campaign schema.

## #319 follow-up

Use the last native pause, release and re-pause to verify the same exhausted reservation across the first browser release. The retained Q4 launcher used `Authorized Cockpit checkpoint recovery` in that release record. The generic base uses `Cockpit recovery`. Bind either native record to the exact first receipt ID and preserve the Q4 runtime, request, worker and physical lease checks already in the browser path. Source Workbench citation validation and the frozen CUDA profile are separate Q4 branch changes.

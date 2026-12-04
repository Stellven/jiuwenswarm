# DS4 capsule creation and admission

CC Factory created and qualified an experimental external-repository capsule for the snapshot capacity check in Issue #42. The source was the MIT-licensed function at the pinned DS4 revision. The run independently rebuilt a C oracle from the Git blobs and matched its outputs on 20 qualification cases plus two held-back calls. [Issue #42](https://github.com/Stellven/jiuwenswarm/issues/42) · [Pinned DS4 source](https://github.com/antirez/ds4/blob/b3f50180ec2c7324892be1f50bc83555ccb8d5e7/ds4_kvstore.c#L777-L818)

| Stage | Evidence |
| --- | --- |
| Create | A host scheduler recorded a NEW request while the component was absent from the catalog. Three independent Jiuwen sessions authored the checker and actor kit and built the qualification program. |
| Qualify | The same sealed release ran 46 native fixture and negative-control checks. The reference requires 53 bytes for an empty snapshot. Rounding the headroom down produced 52. Rejecting equality returned 0 where the independent oracle returned 1. |
| Admit | The v2 fixture policy registered release 524e60987c1c459075af544e9b1191c266a2931df95bbee18cf5626b94009a80 for that request only. A separate scheduler resolution removed the original node hold. |
| Dispatch | The operator submitted the final through the host scheduler. The frozen binding exposed fits_budget and required_bytes from the registered release to the node's actor catalog. The same catalog ran both operations on the extra equality case and refused the checker-only replay capability. |
| Observe | A snapshot with 248 payload bytes required 303 bytes including headroom. The exact-budget check returned integer 1, matching the stock C oracle. |

[Creation, qualification and admission receipt](ds4-new-capsule.json) · [Frozen dispatch and bound calls](ds4-dispatch.json) · [Canonical CCv2 release manifest](ds4-release-manifest.json)

The [earlier batch history](ds4-capsule-history.json) retains the initial link failure, an experimental batch qualification, and rejection of a separate continued-watermark capsule. Only the request-scoped run above registered the release. The result covers CPU snapshot-size arithmetic and task-scoped capability admission. Engine integration, SSD behavior, runtime performance and promotion remain unverified.

Run `python docs/architecture/factory/evidence/issue-42/verify_ds4_release.py` from the repository root to check the portable evidence and seal identity. Pass `--capsule` to repeat the two native calls from the [portable sealed release](ds4-kv-snapshot-budget-1.0.1.zip). Pass `--source /path/to/ds4` to verify the source and excerpt against that repository's Git objects.

### Does the capsule skill improve a fresh actor's result?

Four fresh Jiuwen actors each received the same pinned DS4 C excerpt. Two also received the public capsule skill. Each actor implemented both budget operations without seeing the sealed helper or the test inputs. A separately compiled stock C oracle scored twelve inputs per actor. Both arms scored 48/48, including 40/40 on the ten inputs absent from qualification. The source excerpt alone sufficed for this arithmetic task. This control provides no basis for promoting the release or claiming an engine speedup. [Frozen inputs, oracle outputs and per-session results](ds4-skill-control.json)

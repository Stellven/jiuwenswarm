# CC Factory acceptance for issue 42

| Issue criterion | What was demonstrated | Evidence |
| --- | --- | --- |
| Factory page | In **Capsules → CC Factory**, **Build CC** builds a standalone candidate directly from a reviewed source finding. A live SGLang build produced a v1 expert-pack header parser with a packaged checker. It passed 13 fixture cases and 12 independent replay cases after download. The release remains unadmitted. An enrolled scheduler request can also launch manufacture from the same page. | [SGLang source, release and check receipts](sglang-button-build.json), [HTTP integration tests](../../../../../tests/factory/test_swarm_manufacture.py) |
| External source | Six live Jiuwen reviews of pinned DS4 source yielded three proposed upgrades and three deferrals. A separate DS4 intake produced a new snapshot-budget capsule. | [Discovery decisions and source lines](discovery.json), [creation run](ds4-release.md) |
| Qualification and admission | Three live Jiuwen sessions authored and checked a release. It passed 46 native fixture checks, exposed two known faulty implementations, and was registered for one task and node. | [Native qualification](ds4-new-capsule.json), [portable sealed bundle](ds4-kv-snapshot-budget-1.0.1.zip) |
| Planner and scheduler selection | Both live agents recommended the same admitted operation for the budget equality case. An operator submitted the scheduler final. Its frozen dispatch exposed the exact release, and the bound actor returned 303 bytes and accepted an equal budget. | [Role and dispatch boundaries](selection.md), [frozen binding](ds4-dispatch.json) |
| History and lifecycle | The recorded history includes an earlier unreleased batch result and a rejected alternative. A regression test reproduces an existing release defect, qualifies its replacement, and checks future selection. | [Capsule history](ds4-capsule-history.json), [repair and admission tests](../../../../../tests/factory/test_cc_factory.py) |
| RSI telemetry | The M2 trace reader verified and joined the actual job, qualification, registration, planner advice and bound dispatch in the same task snapshot. | [Trace and selection evidence](selection-evidence.json) |

Replay the two native operations from the repository root with:

```sh
python docs/architecture/factory/evidence/issue-42/verify_ds4_release.py --capsule docs/architecture/factory/evidence/issue-42/ds4-kv-snapshot-budget-1.0.1.zip
```

The supported authoring path uses operator-enrolled source, reference expressions and held-out fixtures. The demonstrated capability computes snapshot sizes and budget decisions. Engine integration and inference-speed claims require target-specific evidence.

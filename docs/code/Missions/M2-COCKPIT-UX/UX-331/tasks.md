# UX-331 work and evidence

[Specification](spec.md) · [Plan](plan.md) · [Issue #331](https://github.com/Stellven/Inferece-Engine-SW-Factory/issues/331)

| Work | Verification |
| --- | --- |
| Join closure and native batch custody | Run the completed, pending, foreign, duplicate and replay cases in tests/factory/test_cockpit_joined_completion.py. |
| Verify provenance across both measured tiers | The isolated tests use real Factory and Lab receipts with deterministic builds and simulated GPU observations. |
| Show accurate handoff and starting-point state | Run the two built Cockpit Chromium paths with COCKPIT_TEST_BUILT_SPA=1 and an isolated read-only network namespace. |

Historical Run 5.20 and 5.39 paired measurements are independent observations. Live completion on the operational Q4 campaign requires its own retained chain.

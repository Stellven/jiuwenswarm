# OPS-295 · Factory operator entrypoint

| Field | Value |
| --- | --- |
| TASK ID and revision | OPS-295, r1, 2026-12-14 |
| Parent and executor | [M2 Factory operations](../TASKS.md), Codex |
| Source and scope | [#295](https://github.com/Stellven/Inferece-Engine-SW-Factory/issues/295) under [#248](https://github.com/Stellven/Inferece-Engine-SW-Factory/issues/248), shared entrypoint, worker launch, sanitized checks, bounded smoke and SOP |
| Exclusions | Sibling reviewer deployment/preflight and campaign resume repair, host changes, GPU spend and other accounts' acceptance |
| Checkout | `fix/295-standard-codex-operator`, provisioned base `3f4c70d38` |
| Paths | Factory runtime and operator CLI, `deploy/factory/`, active Factory docs and focused tests |
| Native registry | [Specification](spec.md), [plan](plan.md), [tasks and evidence](tasks.md) |

## Dependencies

Consume the existing Factory role configuration and managed Studio and Cockpit read routes. The sibling's reviewer deployment/preflight and campaign resume work retain their current call boundaries.

## OPS-IF-295 at r1

The operator CLI provides `factory.operator-receipt/1` JSON to the invoking operator. `check` validates locally resolved configuration. `smoke` explicitly requests a bounded read or model probe. Both return a receipt with selected environment, role, adapter, local revision provenance, capability and outcome. They exit 0 on success or 69 for unavailable or failed checks. A failed model tool probe must never imply tool support. No credentials, raw provider response, or prompts are part of the receipt. The launch command delegates the existing Factory CLI and uses its output and exit behavior. There are no probe retries or campaign mutations. See [the verification matrix](tasks.md).

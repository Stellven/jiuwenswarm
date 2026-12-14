# OPS-295 · Factory operator entrypoint

| Field | Value |
| --- | --- |
| TASK ID and revision | OPS-295, r2, 2026-12-14 |
| Parent and executor | [M2 Factory operations](../TASKS.md), Codex |
| Source and scope | [#295](https://github.com/Stellven/Inferece-Engine-SW-Factory/issues/295) under [#248](https://github.com/Stellven/Inferece-Engine-SW-Factory/issues/248), shared entrypoint, governed worker readiness, Cockpit auth, sanitized and attributed bounded smoke, and SOP. The requested changes apply findings 1–9 to the implementing checkout. |
| Exclusions | Sibling #296 deployment and launch contract changes, campaign resume repair, host changes, GPU spend and other accounts' acceptance |
| Checkout | `fix/295-standard-codex-operator` at `3814019f75b5458eba6d28eaab221bfee0666150` before remediation |
| Paths | Factory runtime and operator CLI, `deploy/factory/`, active Factory docs and focused tests |
| Native registry | [Specification](spec.md), [plan](plan.md), [tasks and evidence](tasks.md) |

## Dependencies

Consume the existing Factory role configuration, the native CLI parser and the managed Studio and Cockpit read routes. An external model bridge can supply its own release identity in response metadata. Sibling #296 continues to own its deployment configuration and launch contract.

## OPS-IF-295 at r2

The operator CLI provides `factory.operator-receipt/1` JSON on stdout. `check` validates configuration. `smoke` reads a service or submits a bounded model challenge. A model probe validates the returned model or an explicit alias. Scheduler and actor receipts distinguish wire function proposals from a correlated DeepAgent echo execution when required. The responding service can publish `X-Factory-Revision`, `X-Factory-Revision-Source` and, for Studio or Cockpit access, `X-Factory-Service`. The client can require a known revision. Metadata-absent routes have unavailable provenance.

Checks exit 0 on success and 69 for an unavailable or failed requirement. Receipts redact credentials and exclude raw provider responses and prompts. Probes have bounded request deadlines and zero retries. Launch forwards arguments to the native CLI. The built-in wave and Bluezone controller launch check required configuration before discovery or dispatch. Native task reads, pause-only resume, missing-task errors and direct native CLI callers retain their behavior. See [the verification matrix](tasks.md).

# Feature-scoped amendment: iterative inference-engine software factory using CCs

Status: authorized by the operator on 2026-11-12. On M2 it applies to the factory feature only; the M1 research runtime keeps its own rules.

## What changes
`AGENTS.md` rule 3 and `docs/architecture/README.md` forbid a planner. For the **inference software factory feature only**, the operator authorizes an *iterative, evidence-driven controller*:

- JiuwenSwarm agents make scheduling and execution decisions. The scheduler admits work through its scoped tools, and the actor queries the Factory evidence store, records versioned decisions, and invokes Capability Capsules. Separate Jiuwen agents assess capsule work and the node contract. See [M2 operator runbook](../../../deploy/factory/operator-runbook.md) for model API configuration.
- A plan is a revisable working decision with evidence references. It is **not** a frozen graph and not the M1 intent compiler.
- The host (`jiuwenswarm/factory/`) enforces authority, durable state, identity and job lifecycle. It does not choose actions.
- Planning belongs to the planner component. The factory takes its plan through `planner.py` (`factory.plan/1`), checks it against the contract's node contracts and seeds the task graph from it; a stand-in planner that orders the node contracts is supplied until the planner is connected. The factory builds no planner, registry or intent compiler of its own ([INTEGRATION.md](INTEGRATION.md)).

## What does not change
- The factory does not import or drive the M1 intent compiler, capsule pipeline (`capsule_runtime`), `jiuwenswarm/research*`, the RSI console, ccbench/harbor or `deploy/m1`. Those remain M1's and are unchanged.
- Grants come only from the operator (`--grant`, `--workspace`, factory task `allowed_effects`). Replanning never widens authority and never changes a scored evaluation contract; a changed contract is a new revision with a new comparable run set.
- CC protocol, schemas, receipts, key replay and the eight agent tools are unchanged. Native CCs remain `trusted_local`, not an isolation boundary.
- Provenance, credential and port rules are unchanged.

## Scope boundary
The amendment covers `jiuwenswarm/factory/`, its capsules under `jiuwenswarm/factory/ccs/`, the `jiuwenswarm-factory` CLI, the Factory runs web routes and page and the docs under `docs/architecture/factory/`. Everything else follows `AGENTS.md` as written.

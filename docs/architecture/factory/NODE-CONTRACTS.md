# Node contracts

A format-2 task contract carries a `factory.node-contracts/2` document under `extensions["factory.node-contracts"]`. The schema is `jiuwenswarm/factory/schemas/node-contract-2.schema.json`. The planner orders nodes by predecessor and input edges. Finalization fixes the outputs, bound CCs, check policies and node review before dispatch.

```json
{
  "node_id": "wire_scales",
  "kind": "integrate",
  "objective": "Apply the scale wiring to the candidate checkout.",
  "outputs": [{"name": "change", "kind": "diff", "criteria": ["The gate preserves stock behavior when disabled."]}],
  "ccs": [{
    "cc": "weights.build_expert_scale_wiring",
    "outputs": ["change"],
    "checker": {"tools": [{
      "tool": "weights.build_expert_scale_wiring.verify",
      "outputs": ["change"],
      "stage": "runtime acceptance"
    }]}
  }],
  "verifier": {"review": true},
  "hands_to": "build"
}
```

Each CC appears once and names one or more declared outputs. Every tool row belongs to that CC, uses a checker-only capability and names the outputs it checks. With an empty tool list, the checker agent judges its part directly. A bound CC needs a checker-only `CHECKER.md` or `VALIDATION.md`. Each tool row carries its own pinned inputs, optional seal and stage floor. A seal can name a declared JSON evidence port explicitly or use `true` when there is exactly one. Slots and bounds address inputs by `ccs.<capsule-id>.checker.tools.<output>.<capability>.inputs.<port>`. A preliminary node can defer binding to a `ccs` slot with eligible capsules.

Each node declares one verifier. A diff requires review. Other output kinds retain their host checks. The verifier judges the whole candidate against the node's objective, criteria, requirements and limits. The scheduler may add CCs and increase a stage. It must retain every admitted CC, its outputs, every checker tool and stage floor, and blocking review. Helpful CCs remain advice.

The archived Muse format-1 contracts stay immutable and are superseded for admission. Earlier planner contracts retain their per-output verification and stage rules. To convert a file, run `python scripts/factory/convert_node_contracts.py SOURCE DESTINATION --task TASK`. The converter verifies the original task pin and computes the new SHA-256 from the exact serialized bytes. Give published revisions a new destination. Use `--bind NODE=CC` to assign a responsible CC to a host-only node with several eligible capsules.

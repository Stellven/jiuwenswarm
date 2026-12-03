# Node contracts

A format-2 task contract carries a `factory.node-contracts/2` document under `extensions["factory.node-contracts"]`. The schema is `jiuwenswarm/factory/schemas/node-contract-2.schema.json`. The planner orders nodes by predecessor and input edges. The scheduler writes the final node contract before dispatch, binding the responsible CCs and their output assignments. The host admits the final and freezes the selected release digests, inputs, accepted predecessor outputs and source identity in a dispatch binding. See [integration](INTEGRATION.md#the-hand-offs-in-order).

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

Each CC appears once and names one or more declared outputs. Every tool row belongs to that CC, uses a checker-only capability and names the outputs it checks. With an empty tool list, the capsule checker judges its part directly. A bound CC needs a checker-only `CHECKER.md` or `VALIDATION.md`. Each tool row carries its own pinned inputs, optional seal and stage floor. A seal can name a declared JSON evidence port explicitly or use `true` when there is exactly one. Slots and bounds address inputs by `ccs.<capsule-id>.checker.tools.<output>.<capability>.inputs.<port>`. A preliminary node can defer binding to a `ccs` slot with eligible capsules.

Each node declares one node verifier. A diff requires `verifier.review: true`. Every format-2 node needs a passing node verifier agent verdict at closure. Host checks still apply to the corresponding output kinds. The node verifier judges the whole candidate against the node's objective, criteria, requirements and limits.

On the pinned native planner handoff, a preliminary binding slot makes its eligible shortlist and tool-free CC suggestions advisory. Hand-authored eligibility and bindings remain task restrictions. A new scheduler attempt may reassign previously checked outputs to other admitted CCs. It can substitute a scheduler-selected tool with no explicit stage, seal or pinned input with another checker tool on the same output. Task-declared tools and prior stage, seal and input floors remain binding. Closure requires fresh sign-offs and a fresh node verdict for the new binding and candidate.

After a failed check, a revision preserves every prior criterion verbatim. The scheduler can change how the worker collects evidence in the worker brief, using evidence the bound tools can produce and the reviewers can inspect. A criterion that explicitly requires a specific test or record still requires it. The revision records the exact edits alongside the failed check.

The archived Muse format-1 contracts stay immutable and are superseded for admission. Earlier planner contracts retain their per-output verification and stage rules. To migrate a task pinned to a format-1 contract, use a new destination in a registered contracts directory for the format-2 revision and pass a copy of the task JSON to the converter:

```bash
python scripts/factory/convert_node_contracts.py SOURCE DESTINATION --task TASK
```

The converter moves per-output tools, pins and stage floors into their owning CCs and updates the supplied task file in place. It checks the old contract ID and SHA-256 before setting `constraints.contract_revision` to the destination filename stem and `constraints.contract_sha256` to the digest of the new bytes. Use `--bind NODE=CC` when the converter needs an explicit responsible CC. Validate the new task with `jiuwenswarm-factory init TASK`. Keep the original contract and evidence with their original identities.

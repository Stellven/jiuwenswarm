# `intent.contract/2` -> Stage 2 Planner Consumption Seam

This document specifies the deterministic consumption policy between Stage 1 (`intent.contract/2` YAML) and the Stage 2 Formal TaskGraph Planner (`jiuwenswarm/factory/{requirements,plan_select,plan_ir,plan_compile,plan_checks,ai_planner}.py`), including how every upstream field maps into `factory.contract/2`, `factory.node-contracts/1`, static verification, and downstream Stage 3 handoff.

---

## 1. Field Classification & Consumption Policy

### A. Mandatory TaskGraph Gating & Node Criteria (Never Silently Dropped)

| `intent.contract/2` Field | Extractor (`requirements.py`) | TaskGraph / Node Contract Projection (`plan_compile.py`) | `factory.contract/2` & Static Verification (`plan_checks.py`) |
|---|---|---|---|
| `scope.parts[*].stays` (plus optional `stays` invariants) | `stays_info(doc)` | Projected onto `integrate` (matching component parts), `merge` (all boundary invariants), `inspect`/`accept` invariant-review steps, and `deliver` (`[stays:<part>] ...`). | Projected into `contract.scope.excludes`, `contract.acceptance.rules`, and `extensions["factory.intent-seam"].stays`. |
| `obligations[*].verdict.withheld` | `withheld_verdicts(doc)` | Projected onto `decide`, `accept`, `report`, and `deliver` as explicit `[<O-id>] (withheld-><U-id>, until_then=<mode>)` gating/reporting items. | Projected into `contract.acceptance.rules`; `plan_checks.seam_warnings` emits non-silent `withheld_verdict` warnings surfaced in `verification.static_checks.warnings`. |
| `open.needs` (`N-*` calibration, ranking, description, instrument prerequisites) | `open_info(doc)['needs']` | Matched to dependent `inspect`, `investigate`, `integrate`, `build`, and `measure` steps (`[<N-id>] (need:<kind>, met=<met>)`), and preserved **100%** on `deliver` via lossless `_pack_criteria` grouping. | Projected into `contract.acceptance.rules`; unmet/unknown needs emit `open_needs` warnings in `plan_checks.seam_warnings`. |
| `open.target_defects` (baseline / target measurement or harness defects) | `open_info(doc)['target_defects']` | Surfaced on root `inspect_engine` (`[defect:<about>] ...`) and `deliver` so baseline/instrument defects are inspected upfront and accounted for before delivery. | Non-empty `target_defects` emit explicit `target_defects` warnings in `plan_checks.seam_warnings`. |
| `obligations[*]` & `measurement.observed` | `obligations_list(doc)`, `measurement_info(doc)` | Differentiated per step (`_step_specific_eval_items`) by `kind`, `parts`, `needs`, `arms`, `observed` metrics, and objective tokens; **100%** of obligation IDs and metric IDs preserved on `deliver` within `maxItems <= 12`, `maxLength <= 600`. | Checked for complete ownership by `plan_checks.coverage` and M1 `m1_verifier_bridge`. |

### B. Contextual & Provenance Fields (Preserved Without Over-Gating Every Node)

| `intent.contract/2` Field | Extractor (`requirements.py`) | Planner Provenance & Targeted Surfacing |
|---|---|---|
| `subject.engine.description_status` | `engine_info(doc)['description_status']`, `is_stale_description_status(...)` | Recorded in `selection`, `derivation.json` (`intent_seam`), `footage.jsonl` (`planner.completed`), and `contract.provenance.notes`. When stale/mismatched/unverified, `inspect_engine` adds an explicit `[description_status]` criterion requiring direct source-anchor verification against the pinned commit, and `plan_checks.seam_warnings` emits an `engine_description_status` warning. |
| `scope.parts[role="acted_through"]` & `scope.acted_through_status` | `acted_through_info(doc)` | Treated as unchanged boundary parts in `plan_ir._match_primary_for_step` (never mistaken for code-integration targets); `acted_through_status` is surfaced on `inspect_engine` and recorded in `selection`, `derivation.json`, and `extensions["factory.intent-seam"]`. |
| `open.undecided` (`U-*`) | `open_info(doc)['undecided']` | Preserved in `selection.open.undecided`, `derivation.json`, and `extensions["factory.intent-seam"].open.undecided`; surfaced explicitly on `decide` nodes alongside any `verdict.withheld` obligations referencing those `U-*` IDs. |
| `subject.misfit` (`M*` capacity misfits) | `misfit_info(doc)` | Preserved in `selection.misfit`, `derivation.json`, and `extensions["factory.intent-seam"].misfit` for planner capacity context without hard-gating unrelated nodes. |
| `hints` (`must_include`, `excludes`, `realizes`) | Ignored for CC selection | Recorded as `hints_ignored: true` in `cc_resolution.json`; CC selection is strictly driven by task semantics (`scope.parts`, `objective`, `obligations`, `measurement`, `open.needs`). |

---

## 2. Schema-Valid Lossless Criteria Packing (`node-contract-1.schema.json`)

`jiuwenswarm/factory/schemas/node-contract-1.schema.json` enforces:
- `outputs[*].criteria`: `maxItems: 12`, each item `minLength: 1, maxLength: 600` (`additionalProperties: false`).

`plan_compile._pack_criteria(priority_items, detail_items)` guarantees zero silent truncation:
1. Step-authored criteria (`step['criteria']` and `ir['criteria'][step_id]`) and the step's lead objective occupy priority slots at the head of `criteria` and are never sliced off the tail.
2. When total items exceed 12 (e.g. `6-compose-ttft-features` with 28 obligations, 6 metrics, 8 `open.needs`, 3 `stays`, 4 `withheld`, and 5 `target_defects`), trailing prose is deterministically compacted while keeping every leading `[ID]` tag (`[O1]..[O28]`, `[c-ttft]..[c-peak]`, `[N-*]`, `[stays:*]`, `[defect:*]`) intact inside `<= 12` semicolon-delimited strings of `<= 600` characters.

---

## 3. Backward-Compatible Extension Hook: `workspace_resources` / `local_workspace`

Both `contract-2.schema.json` and `node-contract-1.schema.json` enforce `additionalProperties: false` on core objects, while `contract-2.schema.json` explicitly provides `extensions.<namespace>` (`^[a-z][a-z0-9_-]*(\.[a-z0-9_-]+)*$`) and `node-contract-1.schema.json` allows `inputs[*].from` matching `^contract:[A-Za-z0-9_.-]+$`.

To attach local calibration artifacts, offline rankings, or staged workspace resources without breaking either schema or leaking host paths (`/Users/...`, `/home/...`):

1. **Logical Resource Catalog (`extensions["factory.workspace-resources"]` in `factory.contract/2`)**:
   - `requirements.workspace_resources_info(doc)` normalizes optional `workspace_resources` / `local_workspace` entries into host-path-free descriptors (`{id, kind, description, media_type, mutable, repo_path?, sha256?, size?, for_need?}`).
   - Stored under `contract.extensions["factory.workspace-resources"] = {"format": "factory.workspace-resources/1", "resources": [...]}`.
   - Any immutable resource carrying a pinned 64-hex `sha256` and `size` is also projected into `contract.inputs[id]` so `contract_v2.resolve(contract, lab_binding)` binds `{input:<id>}` placeholders natively.
2. **Node-Level Consumption (`contract:<resource_id>` in `factory.node-contracts/1`)**:
   - Steps whose `needs` (e.g. `N-ranking`), `id`, or `objective` match a declared workspace resource (`for_need` or `id`) receive an explicit `{"name": "<resource_id>", "from": "contract:<resource_id>"}` input in `plan_compile._attach_workspace_resources`.
   - `node_contract.problems()` and `m1_verifier_bridge.build_m1_inputs()` accept `contract:<resource_id>` whenever `<resource_id>` is declared in either `contract.inputs` or `contract.extensions["factory.workspace-resources"].resources`.
3. **Lab / Host Binding Boundary**:
   - Physical host filesystem locations belong exclusively to the runtime lab binding (`binding["inputs"][resource_id]`) or factory task workspace, never inside `contract.json`, `graph.json`, or `node['inputs']`.

---
name: intent-contract-pipeline
description: "Formally verify the end-to-end Intent Compiler pipeline (Stage-0 / HTTP / Python API / CLI ground -> assemble / check -> status.json -> M2 Planner admission) against 9 pipeline safety and consistency invariants using TLA+/TLC. Use when editing entry routes, Stage-0 confirmation/lowering, target/pack binding, contract assembly/checking, status persistence, or Planner contract admission."
---

# Intent Contract Pipeline — Formal Verification

This skill models and model-checks the end-to-end contract pipeline from initial user input across all four entry points (`gui_stage0`, `http_direct`, `python_api`, `cli_ground`), through deterministic grounding (`intent_compile.py ground`), LLM decision authoring (`compile_intent`), contract assembly and independent checking (`intent_compile.py verify`), status persistence (`status.json`), and `M2` Planner admission (`ai_planner.admit_contract()` + `requirements.to_contract()`).

We chose **TLA+ / TLC** (bounded finite-state model checking) because the hardest failures here are cross-stage handoff drops, gate disagreements between independently implemented Python/JSON-Schema validators, and status/admission state mismatches across entry modes.

## Current model result

`run_tlc.py --all` explores 127 distinct states on each complete pass with deadlock checking enabled.
Eight invariants hold, including `EntryParamPreservation`, `BaselineEvidenceConsistent`,
`ResolvedStateConsistent`, `SucceededImpliesPlannerCompatible`, and `CompilerPlannerAgreement`.
A conflicting parent revision terminates during grounding. Either intake check can fail after
compiler verification, leaving the run failed and its contract unpublished.

`DeliveryObligationConsistent` still fails. TLC reaches the Run 1 counterexample after 94 distinct
states, via `EnterHttpDirect -> GroundSuccess -> AuthorDecision -> VerifyAndEmitStatus`. The emitted
source-only contract has a build obligation. In the Python handoff regression its ID is `O2`, and
Planner projection omits `scope.source_only`. The combined check therefore exits 1.

## Properties and pre-fix baseline

Every rule below is stated in plain language with its user harm and verified baseline status:

| Property | Promise (1 sentence) | User Harm if Broken | Baseline Verdict |
|---|---|---|---|
| `NoSilentMisbinding` | Explicit or ambiguous model, pack, or target requests never silently resolve to the wrong catalog target. | Work runs against the wrong model weights or machine profile without warning. | **PASS** (95 states) |
| `ClarificationStopsBeforeLLM` | Any fail-closed binding or Stage-0 gate clarification terminates before invoking the LLM or emitting a contract. | Wastes LLM quota and risks generating an invalid contract from ambiguous input. | **PASS** (95 states) |
| `DigestMatchesAtAdmission` | Planner never admits a contract whose supplied handoff digest disagrees with the actual YAML/canonical contract bytes. | A tampered or stale contract could silently execute downstream in the lab. | **PASS** (95 states) |
| `EntryParamPreservation` | Grounding, delivery, pack, and parent provenance parameters supplied at any accepted entry point survive intact into `ground.yaml`. | Operator-chosen `source_only`, `stock_report_ref`, `parent_*`, or pack `arm` bindings silently vanish. | **VIOLATED** (2 steps) |
| `ResolvedStateConsistent` | A grounded contract marked `contract.disposition: resolved` does not simultaneously claim `contract.state: draft`. | Operators and downstream tooling see contradictory lifecycle states on a finalized contract. | **VIOLATED** (4 steps) |
| `BaselineEvidenceConsistent` | Supplying an explicit `stock_report_ref` does not leave `N-baseline` marked `met: false` blocking verification obligations. | Runs stall behind an unmet baseline evidence prerequisite despite providing the stock report reference. | **VIOLATED** (4 steps) |
| `DeliveryObligationConsistent` | Declaring `delivery.mode: source_only` forbids a `deliverable.kind: build` obligation and projects `scope.source_only: true` in Planner's `factory.contract/2`. | Lab receives a build/benchmark obligation instead of a custody source-only handoff. | **VIOLATED** (4 / 5 steps) |
| `SucceededImpliesPlannerCompatible` | `status.json` never reports `state: succeeded` and `outcome: accepted` when Planner admission checks report `planner_compatible: false`. | Callers poll `status.json`, see `succeeded`, and fail only later inside Planner admission. | **VIOLATED** (4 steps) |
| `CompilerPlannerAgreement` | Every untampered contract passed by `intent_compile.py verify` is also admitted by `ai_planner.admit_contract()`. | Compiler accepts contracts (e.g., short `parent.commit` prefix) that Planner immediately refuses. | **VIOLATED** (5 steps) |
| `NoDeadlock` | Every non-terminal pipeline state has at least one outgoing transition, and terminal states (`clarified`, `admitted`, `refused`) stutter cleanly. | Runs hang mid-pipeline without reaching clarification, admission, or refusal. | **PASS** (95 states) |

### Counterexamples reproduced before the compiler fixes

1. **`EntryParamPreservation` (2 steps: `Init -> EnterHttpDirect -> GroundSuccess`, or `EnterGuiStage0` / `EnterPythonApi`)**
   - `POST /api/factory/intent/runs` (`factory_intent_http.py:481-548`) and Stage-0 (`stage0.py:316-398`, `so_lower.py:323-358`, `factory_intent_http.py:381-386`) drop `delivery_mode`, `delivery_count`, `stock_report_ref`, `shared_stock_policy`, `parent_*`, `packs`, and `reference_pack`.
   - `intent_compiler.compile_intent()` (`intent_compiler.py:429-436, 1210-1214`) flattens dict `packs`/`reference_pack` entries via `_pack_label_arg`, silently stripping `arm` and custom `label`.
2. **`ResolvedStateConsistent` (4 steps: `... -> AuthorDecision -> VerifyAndEmitStatus`)**
   - `assemble_core.py:728-730` hardcodes `contract.state: 'draft'` alongside `contract.disposition: 'resolved'` for every grounded contract, and `sheet_core.py:43` displays only `state`.
3. **`BaselineEvidenceConsistent` (4 steps: `Init -> EnterPythonApi/CliGround -> GroundSuccess -> AuthorDecision -> VerifyAndEmitStatus`)**
   - When `stock_report_ref` is supplied without `shared_stock_policy` (as in Run 1), `assemble_core.py:546-565, 600` still emits `reference_evidence: "none comparable (...)"` and `N-baseline.met: false`, and `check_core.py:449, 566-569` requires `shared_stock_policy` to waive `N-baseline`, forcing `O3`/`O5`/`O6`/`O7` to depend on unmet `N-baseline`.
4. **`DeliveryObligationConsistent` (4 steps Compiler / 5 steps Planner)**
   - Compiler side: `checks.yaml:37` + `check_core.py:713, 739-740` waive missing `BUILD` under `source_only` without forbidding `deliverable.kind: build`, and force `O3` to depend on `O2` when `O2` is emitted.
   - Planner side: `requirements.py:61-62` (`_is_source_only`) checks `not doc.get('measurement')` and ignores `delivery.mode: 'source_only'`, so `requirements.to_contract()` (`:2060, 2071, 2236`) omits `scope.source_only` and injects `workload` + `measurement` + `equivalence: bit_exact_tokens`.
5. **`SucceededImpliesPlannerCompatible` (4 steps) & `CompilerPlannerAgreement` (5 steps)**
   - On Run 2 with an 8-char `parent_commit` prefix of a 40-char `subject.engine.revision` (distinct from `stock_revision`), `grounding_checks.py:57-62, 713` (`rev_matches`) passes `check_core.py` (exit 0), whereas `requirements.py:1650` (`eng['revision'] != p_commit`) refuses with `contradictory_provenance_binding`.
   - `intent_compiler.py:1692-1785` records `planner_compatible: False` yet still persists `status.json` with `state: 'succeeded'` and `outcome: 'accepted'`.

## How to Run the Check

Use the pstack `/statechart` skill on `model/IntentPipeline.tla`, `model/IntentPipeline.cfg`, and `model/view.mjs` (writing results into a scratch folder outside the repo) to visualize the full Mermaid statechart and read shortest counterexample paths in plain words.

For a quick headless TLC check across every invariant individually (without modifying tracked files), run from the repository root:

```powershell
python -B .agents/skills/intent-contract-pipeline/run_tlc.py --all
```

Optional overrides: pass `--invariant <Name>` to check a single rule, or set `FACTORY_JAVA` / `--java` and `FACTORY_TLA2TOOLS` / `--jar` when `java` is not on `PATH` or `tla2tools.jar` is outside `third_party/tlaplus/tla2tools.jar` (consistent with `jiuwenswarm/factory/tla_check.py`). Exit `0` means all checked rules hold; exit `1` means at least one invariant broke; exit `2` means TLC/Java was unavailable or errored.

To re-prove the check can fail (`able to fail`) after code edits or model updates, temporarily weaken a guard in a scratch copy of the model (e.g., allow `FailsBinding(req_case)` in `GroundSuccess` or allow `~digest_valid` in `PlannerAdmit`) and verify TLC catches `NoSilentMisbinding` or `DigestMatchesAtAdmission` with a concrete counterexample before discarding the scratch edit.

## Scope, Bounds, and Out-of-Scope Limits

- **Original finite bounds:** 4 entry paths (`gui_stage0`, `http_direct`, `python_api`, `cli_ground`), 7 representative request profiles (`run1_iq2xs`, `run2_short_parent`, `run3_multipack_dict`, `ambig_mimo`, `misbind_muse`, `misbind_pro`, `digest_tamper`), single-run lifecycle up to admission/refusal. The pre-fix model had **95 distinct states, 120 transitions**. The current model also exercises independent schema-intake and grounding-intake findings.
- **Left out of this model:**
  - Multi-request HTTP/filesystem concurrency races (`FactoryIntentService.active` reservation vs `mark_compiled` rollback in `factory_intent_http.py:346-392`, TOCTOU after `prepare_compile_handoff` lock release in `stage0.py:665-697`).
  - Iterative LLM repair rounds (`1..ROUNDS=3`) and tool calls (`inspect_types`, `read_doc`, `check_digest`) inside `compile_intent`.
  - Round-0 host-path validation of nested grounding payloads (covered by CLI regressions) and non-target `ws.objects` bypass (`intent_compile.py:334-335`).
  - `materialize_preset` (`intent_compiler.py:736-889`), `DEFAULT_TARGET` Muse fallback on bare model-free prompts (`intent_compile.py:31, 351`), and downstream `ai_planner.synthesize()` TLC TaskGraph synthesis.

## Distinguishing Real Bugs from Modeling Errors

When TLC reports a counterexample:

1. **Replay every step verbatim against the real Python code** (starting from the entry function through `ground`, `assemble_core`, `check_core`, `compile_intent`, and `admit_contract` / `to_contract`).
2. **Real code bug:** The real code executes the exact sequence and exhibits the same drop, contradiction, or refusal. **Keep the finding** and report the counterexample in code terms (`file:line` + reproduced artifacts); never weaken the invariant or patch product code silently just to turn TLC green.
3. **Modeling error:** The real code actually blocks, transforms, or rejects a transition differently than `IntentPipeline.tla` claims. Fix `model/IntentPipeline.tla` (and `model/view.mjs` if labels changed) to match the real code, and re-run `/statechart` + `run_tlc.py --all`.

## Coverage Record and Sync Maintenance

- **Sync base commit:** `0f66958132a4cdc63dd1787fb0bfbbe273e696e6` (working-tree anchor: branch `feat/intent-mimo-grounding-134`, Issues `#134` & `#146`)
- **Covered files and functions:**

| File | Covered Symbols / Sections |
|---|---|
| `jiuwenswarm/gateway/channel_manager/web/factory_intent_http.py` | `FactoryIntentService` (`stage0_plan`, `stage0_confirm`, `stage0_compile`, `start`, `_launch_compile`, `detail`, `_contract_view`, `_status`), `attach_intent_routes` |
| `jiuwenswarm/factory/stage0.py` | `Stage0SessionStore` (`create_plan`, `confirm`, `prepare_compile_handoff`, `mark_compiled`, `_parse_request`) |
| `system-ontology/tools/so_stage0.py` | `build_stage0_plan`, `lock_and_materialize`, `_collect_questions` |
| `system-ontology/tools/so_lower.py` | `build_v061_target`, `build_task_input` |
| `system-ontology/tools/so_binding.py` | `resolve_target_binding`, `_packs_match_target`, `TargetResolution.to_clarification` |
| `system-ontology/tools/so_packs.py` | `load_pack_catalog`, `resolve_pack`, `resolve_pack_routes` |
| `system-ontology/compiler/intent_compile.py` | `cmd_doctor`, `cmd_ground`, `cmd_verify`, `_prepare_pack_grounding`, `_resolve_target_binding`, `_build_grounding_payload`, `DEFAULT_TARGET` |
| `system-ontology/compiler/scripts/ground_core.py` | `normalize_request`, `build_packet`, `screen_evidence`, `check_request_prose` |
| `system-ontology/compiler/scripts/assemble_core.py` | `assemble_contract` |
| `system-ontology/compiler/scripts/check_core.py` | `main` (16 checks + grounded delivery/baseline rules) |
| `system-ontology/compiler/scripts/grounding_checks.py` | `check_grounding`, `check_arms_block`, `extract_grounding_facts`, `rev_matches` |
| `system-ontology/compiler/scripts/sheet_core.py` | `render_sheet` |
| `system-ontology/compiler/references/checks.yaml` | `kinds`, `arm_texts`, `owes` (`BUILD` / `OPT-ON` / `OPT-OFF`) |
| `system-ontology/compiler/references/contract.schema.json` | `intent.contract/2` compiler schema |
| `system-ontology/compiler/references/decision.schema.json` | `intent.decision/1` schema |
| `jiuwenswarm/factory/intent_compiler.py` | `compile_intent`, `_append_ground_run_flags`, `_pack_label_arg`, `build_past_run_context`, `default_model_invoke` |
| `jiuwenswarm/factory/requirements.py` | `_is_source_only`, `delivery_info`, `pack_info`, `provenance_info`, `problems`, `grounding_problems`, `to_contract`, `contract_digest` |
| `jiuwenswarm/factory/ai_planner.py` | `admit_contract`, `synthesize`, `_task_bundle` |
| `jiuwenswarm/factory/schemas/intent-contract-2.schema.json` | `intent.contract/2` planner admission schema |

### Checking Drift and Updating

Before trusting a cached result, check whether any covered file changed since the sync commit:

```powershell
git diff 0f66958132a4cdc63dd1787fb0bfbbe273e696e6 -- jiuwenswarm/gateway/channel_manager/web/factory_intent_http.py jiuwenswarm/factory/stage0.py jiuwenswarm/factory/intent_compiler.py jiuwenswarm/factory/requirements.py jiuwenswarm/factory/ai_planner.py jiuwenswarm/factory/schemas/intent-contract-2.schema.json system-ontology/compiler system-ontology/tools/so_stage0.py system-ontology/tools/so_lower.py system-ontology/tools/so_binding.py system-ontology/tools/so_packs.py
```

When an intended code change fixes one of the violated findings or changes entry/grounding/admission semantics, use `/maintain-formal-verification-skill` to reconcile `model/IntentPipeline.tla` and `model/view.mjs` against the updated code, re-run `/statechart` + `run_tlc.py --all`, replay any remaining failures on real code, and move the sync commit SHA forward **only after confirming** the model accurately describes the code at that new commit.

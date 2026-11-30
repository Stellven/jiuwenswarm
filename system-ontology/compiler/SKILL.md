---
name: compile-intent
description: Compile a natural-language request, factory.task-input/1 JSON, or legacy planner JSON against the pinned System Ontology into a self-contained, planner-ready Contract IR (`intent.contract/2`) and human review sheet. Stateless, zero LLM SDK dependency; deterministic scripts handle grounding, assembly, and 16-check verification while the agent focuses strictly on semantic engineering decisions.
---

# Compile Intent to Contract IR (`intent.contract/2`)

This skill is the lightweight Intent Compiler for the inference software factory. Every compilation is **stateless** and lives inside one `<work-dir>`:

```text
<request> + pinned system-ontology
   --[ground]--> request.json + ground.yaml
   --[agent]---> decision.yaml   (compact semantic decision: intent.decision/1)
   --[verify]--> contract.yaml   (self-contained Contract IR: intent.contract/2)
                 check.txt       (independent 16-check verdict, 0 findings required)
                 sheet.txt       (ontology-free human review summary)
```

You do **not** hand-copy ontology hashes, model profiles, platform specs, target boundaries, node-type meanings, workload/metric definitions, misfits, evidence screening, factory constraints, or verbatim `must` rules. Deterministic scripts inject all of those at zero reasoning cost so `contract.yaml` is 100% self-contained for downstream `planner` (which reads ONLY `contract.yaml`).

---

## Workflow (4 Steps)

Invoke from the repository root with `python -B system-ontology/compiler/intent_compile.py ...` (or `python -B compiler/intent_compile.py ...` from inside `system-ontology/`).

### Step 1 — Ground the request
Run once (accepts `--input <file.json>` for `factory.task-input/1` or native JSON, OR `--text "<plain English request>"`):
```bash
python -B system-ontology/compiler/intent_compile.py ground --input <request.json> --out-dir <work-dir>
# or:
python -B system-ontology/compiler/intent_compile.py ground --text "<request>" --id <slug> --out-dir <work-dir>
```
Read `<work-dir>/ground.yaml` (and `references/checks.yaml` + `references/decision.schema.json` if not yet in context). Notice any `[WARN]` printed (e.g. model mismatch between request and pinned target).

### Step 2 — Inspect ONLY candidate node types
From `node_types_menu` in `ground.yaml`, pick the 2–8 candidate node types relevant to the request and inspect their exact definitions:
```bash
python -B system-ontology/compiler/intent_compile.py type <node_type_id> [<id> ...]
```
Keep each call to 4–6 IDs if needed so output is never truncated.

### Step 3 — Author `<work-dir>/decision.yaml`
Write a compact `intent.decision/1` YAML file following the rules below.

### Step 4 — Assemble, Verify, and Render (`verify`)
Run one command:
```bash
python -B system-ontology/compiler/intent_compile.py verify --work-dir <work-dir>
```
- If exit code is non-zero: read every finding, fix `<work-dir>/decision.yaml`, and re-run `verify` until **0 findings** (typically 1–2 rounds).
- If exit code is 0: `<work-dir>/contract.yaml` (for planner) and `<work-dir>/sheet.txt` (for human review) are ready.
- For high-stakes contracts, optionally run `python -B system-ontology/compiler/intent_compile.py review-brief --work-dir <work-dir>` and hand only `request.json` + `contract.yaml` to a stronger model for an independent blind review.

---

## Decision Rules (What the Agent Must Get Right)

### 1. Five Kinds & Canonical Obligation DAG
Pick the `objective.kind` (`references/checks.yaml`) whose owed result matches the request:
- `characterize`: `CHAR-COMPLETES & prepared_model_files -> EVIDENCE -> CHAR-REPORT & CHAR-REPEAT`
- `enable` / `improve` (`means: open`): `DECLARE (description, depends on N-desc) -> IMPLEMENT (source_change) -> BUILD -> [ENABLE-RUN] -> EVIDENCE -> VERIFY`
- `change` (`means: named`): `O1 (inspect description, settles N-desc) -> SOURCE (source_change) -> BUILD -> EVIDENCE -> VERIFY`
- `deliver`: `container / final build -> EVIDENCE -> report / replayable artifacts / absolute gates` (`clean_rebuild` independent)
- **No self-settling:** If `O1` settles `N-desc` (or `N-cache-in-build`), `O1` MUST NOT list that need in its own `depends_on`; downstream obligations list `O1` and/or the need.

### 2. Scope Roles & Verbatim Ontology Strings
- **`changed`** (`change` only): Only node types whose own `forms`, `takes`, `gives`, `owns_state`, or `rules` change.
  - **CRITICAL:** Values in `change.form_added`, `change.takes`, `change.gives`, `change.owns_state`, `stays.forms`, and `stays.choices` **MUST be exact verbatim strings (or substrings) copied from `<CLI> type` output** — never paraphrases! If a node type (e.g. `telemetry`) has no new `form_added` or new ontology ports, describe the addition in `why` and keep `stays` only.
  - Put `stays` ONLY on `changed` parts (never on `relied_on`), with `because_quote` matching a verbatim phrase of `request.description`.
- **`relied_on`**: Parts used as-is whose `must` rules or settings are relied on (e.g. `expert-cache`, `expert-source`, `storage-reader`, `configuration`, `telemetry`). Under `means: open`, never lock primary change candidates (e.g. `memory-planning` for `memory_budget` improve) as `relied_on`.
- **`acted_through`**: Never write `acted_through` in `decision.yaml` (derived automatically only when engine inventory matches pinned revision; otherwise `N-desc` is auto-provided).
- **`scope.means_bounded_by`**: Takes a `U-*` ID (e.g. `U-allowed`), never prose.

### 3. Obligations, Direction, Instruments & Comparability
- **Observed `pass_fail` requirements** (`c-mem`, `c-context`, `c-quality`): On any non-`characterize` contract, every observed `pass_fail` requirement MUST have a `bound` obligation (never downgrade to `report`-only).
- **Direction & Basis:** Numeric requirements MUST use directional relations (`at_most`/`at_least`/`no_worse_than_ref`/`below_ref`/`above_ref`, NEVER `holds`). Check `_polarity` in `ground.yaml` (`c-context`/`c-decode`/`c-quality` are higher-is-better; `c-mem`/`c-peak`/`c-ttft` are lower-is-better). On `change`, ALL `target_requirement` bounds MUST be `basis: relative_to_ref`. On `improve` aiming at `c-mem`, withhold on BOTH `U-c-mem` and `U-c-context`.
- **Mandatory `output_level`:** Every `engine_changed: true` contract (including 1-arm `enable`) MUST have 1 `form: invariant`, `from: {origin: output_level}` obligation; while `allowed_transformations` is `UNSET`, use `verdict: {withheld: U-allowed, until_then: report, rule_once_decided: ..., instrument: ...}`.
- **Instruments & Baseline:** Every `verdict.rule` and every `withheld` with `until_then: report` names a concrete `instrument`. Any obligation observing or verifying `c-peak` (or `c-mem` measured by `c-peak`) MUST depend on `N-inst-c-peak`. Any obligation comparing to `reference` or target `baseline` when no comparable `reference_evidence` exists MUST depend on `N-baseline`.
- **Multi-arm `EVIDENCE`:** ALWAYS declare `arms` on every `EVIDENCE` obligation (you may split `EVIDENCE` so arms not needing `N-ranking` do not block on it), and include ALL observed requirements across `EVIDENCE.deliverable.verifies`.
- **Multi-change optional solo arms:** When a multi-change optional `change` request asks for independent/alone activation, declare `reference`, `"off"`, `"on"`, PLUS one solo `on-<feature>` arm per changed node type:
  - Map each `on-*` arm 1-to-1 to its changed node type in the positive clause (before `;`/`without`/`while`) of its `settings`/activation statement;
  - Check each `on-*` arm with an activation `bound` vs `"off"`, AND include all solo + `"on"` arms in relative guards (`c-mem`, `c-context`, `c-quality`) and `output_level`;
  - Never cite a new `telemetry` recorder as the instrument on arms where telemetry is OFF (split external wall-clock timers from recorder-only breakdown).
- **Auto-attached items (do not hand-copy):** `verify` automatically attaches canonical `N-baseline`, `N-desc` (when stale), `N-inst-c-peak`, `N-mech-*`, target `U-*` items, and verbatim `must`-rule `review` opinions for every `changed`/`relied_on` part (plus `MUST-DECLARED` on `means: open`). Only declare request-specific inputs/instruments/premises (e.g. `N-ranking`, `N-model-files`, `N-cache-in-build`) in `extra_needs` and contract/request undecided items in `extra_undecided`.
- **Report obligations:** `form: report` MUST use `verdict.none` (measurement reports) or `verdict.opinion` (`judged_by: review`), never `verdict.rule`.
- **Factory constraints & proposals:** `constraints` and `notes` from the request are passed automatically into top-level `execution_constraints` (never turn them into engine obligations). Put concrete mappings for undefined legacy fields (`required_outputs`, `catalog`, `only_requested_outputs`) in `proposals`.
- **YAML 1.1 & Forbidden detail:** Always quote `"off"` and `"on"` (and flow strings with commas). Never write CLI flags (`--...`), source/script/model filenames (`*.cpp`, `*.py`, `*.gguf`), host paths, non-repo URLs, or `file.cpp:123` lines.

---

## Headless Factory Invocation

When the factory pipeline invokes this skill automatically:
1. Run `<CLI> ground ... --out-dir <work-dir>`.
2. Run a stateless worker agent (e.g. Codex / Claude Code / Antigravity) scoped to `<work-dir>` with this `SKILL.md`.
3. Gate the handoff to `planner` by running `<CLI> verify --work-dir <work-dir>` from the host/harness (must exit `0`, guaranteeing independent 16-check verification before `contract.yaml` leaves the compiler).

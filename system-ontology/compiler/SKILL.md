---
name: compile-intent
description: Compile a structured intent.task-input/1 task directory (with optional documents, datasets, and local code_dir), natural-language request, factory.task-input/1 JSON, or legacy planner JSON against the pinned System Ontology into a self-contained, planner-ready Contract IR (`intent.contract/2`) and human review sheet. Stateless, zero LLM SDK dependency; deterministic scripts handle preflight, grounding, assembly, and independent verification while the agent focuses strictly on semantic engineering decisions.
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
Run once (accepts `--task-dir <dir>` with `task.json` matching `references/task-input.schema.json`, `--input <file.json>` for `intent.task-input/1` / `factory.task-input/1` / native JSON, OR `--text "<plain English request>"`; optionally attach resources with repeatable `--doc`, `--dataset`, `--code-dir`, `--pack`, `--reference-pack`, `--physical-target`, `--parent-commit`/`--parent-run`/`--parent-tree`/`--parent-engine-identity`/`--parent-report-ref`, `--stock-report-ref`, `--shared-stock-policy`, `--delivery-mode`, `--delivery-count`, `--min-deliveries`, `--max-deliveries`, `--dimension-shape`, `--parent-winner`):
```bash
python -B system-ontology/compiler/intent_compile.py ground --task-dir <task-dir> --out-dir <work-dir>
# or:
python -B system-ontology/compiler/intent_compile.py ground --input <request.json> --out-dir <work-dir>
# or with ad-hoc attachments:
python -B system-ontology/compiler/intent_compile.py ground --text "<request>" --id <slug> --revision <sha> \
  --doc design-note:design_spec=note.md --dataset ds-ranking:calibration_ranking:N-ranking=rank.json \
  --code-dir patched:patched_engine=/path/to/repo --out-dir <work-dir>
```
- **Deterministic preflight:** Validates `intent.task-input/1` (requiring either `anchors.engine.revision`+`repository` OR `code_dir`), auto-discovers `<task-dir>/docs/*` and `<task-dir>/datasets/*` when `resources` is omitted, extracts document text (`.txt`, `.md`, `.pdf`) in two tiers under `user_resources` (see below), validates dataset formats (`.jsonl`, `.json`, `.csv`, `.txt`), inspects `code_dir` git/manifest state, and keeps raw host paths strictly in `<work-dir>/meta.json` (`resource_bindings`) — **zero host paths** in `request.json`, `ground.yaml`, or `contract.yaml`.
- Read `<work-dir>/ground.yaml` (and `references/checks.yaml` + `references/decision.schema.json` if not yet in context). Notice any `[WARN]` printed (e.g. model mismatch or partial `quality_eval` subset scope warning).

#### Documents: Tier 0 inline vs Tier 1 chunked
- **Tier 0 (`tier: inline`, `needs_digest: false`):** a short document (at most 3,000 chars, 6,000 chars inline per task) is inlined losslessly in `ground.yaml`. Read it there; nothing else to do.
- **Tier 1 (`tier: chunked`, `needs_digest: true`):** a longer document is split into coarse chunks (`C1`, `C2`, ... about 10,000 chars each, by PDF pages or Markdown headings) in `<work-dir>/extracted_docs/<doc_id>.chunks.json`. `ground.yaml` keeps only a `preview`, the `chunks_index` (locator, size, `hard_signal_count`) and any `skipped_tail` (a `paper`'s trailing References / Bibliography / Acknowledgments, left out of the chunks and listed explicitly with its `char_range`; still readable with `read-doc --offset <char_range start>`).
- **Read on demand** (works for both tiers):
  ```bash
  python -B system-ontology/compiler/intent_compile.py read-doc --work-dir <work-dir> <doc_id>                # chunk index (or full inline text)
  python -B system-ontology/compiler/intent_compile.py read-doc --work-dir <work-dir> <doc_id> --chunk C1,C2  # exact chunk text
  python -B system-ontology/compiler/intent_compile.py read-doc --work-dir <work-dir> <doc_id> --offset 0 --limit 4000
  ```
- **Optional digest for Tier 1:** either read the chunks yourself, or fan out one lightweight extractor subagent per chunk (at most 3–4 at a time). Each writes an `intent.resource-digest/1` file (`references/resource-digest.schema.json`) using the document's `digest_template`: `spec_constraints` (`design_spec` / `policy_note` / `benchmark_spec`: hard constraints, numeric bounds, policy decisions, preconditions, affected components) or `paper_method` (`paper` / `reference`: method claims, preconditions, eval protocol, limitations). Every item carries a `verbatim_quote` (8–300 chars) copied from its chunk, and its `chunk_id` must be listed in `chunks_covered`; a wrong `template` or an unlisted `chunk_id` fails as `[DIGEST-SCHEMA]`. Then validate all digests in one call:
  ```bash
  python -B system-ontology/compiler/intent_compile.py check-digest --work-dir <work-dir> --digest <digest.yaml> [<digest2.yaml> ...]
  ```
  `[UNANCHORED_QUOTE]` (exit `1`) means the quote is not literally in the claimed chunk: **drop that item**, and `read-doc` the chunk if the point matters. `[WARN] UNCOVERED_HARD_SIGNALS` names a chunk with explicit bounds or normative phrases and no verified item: inspect it with `read-doc --chunk`. Do **not** build retry loops around failed quotes.
- **Ingestion guard:** `verify` exits `1` with `[INGESTION_GUARD]` while any Tier 1 document has neither a passing `check-digest` (which writes `extracted_docs/<doc_id>.receipt.json`) nor every chunk read through `read-doc --chunk` / `--offset` (recorded in `<doc_id>.read.json`) for the current `ground` snapshot; re-running `ground` on a changed document invalidates both. Removing the chunked document removes its receipt, read log and lock. Digest quotes tolerate hyphenated line breaks. Both `items` and `chunks_covered` require at least one entry (`minItems: 1`). A stale read lock is reclaimed.
- `verify --strict-docs` also fails while a digested document still has unread `UNCOVERED_HARD_SIGNALS` chunks; `--allow-undigested-docs` is a debug-only bypass.
- `document_type_hints` lists node types whose names occur in the full document texts (both tiers); treat it as a recall aid for Step 2, not a decision.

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
- `enable` / `improve` (`means: open`): `DECLARE (description; if stale inventory, depends on N-desc; if dirty/unversioned local checkout, N-local-diff) -> IMPLEMENT (source_change) -> BUILD -> [ENABLE-RUN] -> EVIDENCE -> VERIFY`
- `change` (`means: named`): `[O1 (inspect description, settles N-desc — only when inventory is stale; for dirty/unversioned local checkout on fresh inventory use N-local-diff instead)] -> SOURCE (source_change) -> BUILD -> EVIDENCE -> VERIFY`
- `deliver`: `container / final build -> EVIDENCE -> report / replayable artifacts / absolute gates` (`clean_rebuild` independent)
- **No self-settling:** If `O1` settles `N-desc` (or `N-cache-in-build`), `O1` MUST NOT list that need in its own `depends_on`; downstream obligations list `O1` and/or the need.

### 2. Scope Roles & Verbatim Ontology Strings
- **`changed`** (`change` only): Only node types whose own `forms`, `takes`, `gives`, `owns_state`, or `rules` change.
  - **CRITICAL:** Values in `change.form_added`, `stays.forms`, and `stays.choices` **MUST be exact full verbatim strings** copied from `<CLI> type` output; `change.takes`, `change.gives`, and `change.owns_state` may be exact verbatim strings or substrings — never paraphrases! If a node type (e.g. `telemetry`) has no new `form_added` or new ontology ports, describe the addition in `why` and keep `stays` only.
  - Put `stays` ONLY on `changed` parts (never on `relied_on`), with `because_quote` matching a verbatim phrase of `request.description`.
- **`relied_on`**: Parts used as-is whose `must` rules or settings are relied on (e.g. `expert-cache`, `expert-source`, `storage-reader`, `configuration`, `telemetry`). Under `means: open`, never lock primary change candidates (e.g. `memory-planning` for `memory_budget` or `peak_memory` improve) as `relied_on`. On `engine_changed: false` contracts (`characterize`, `deliver`), every `relied_on` part MUST be cited verbatim by its hyphenated `node_type` ID in `measurement.recorded_settings` or an obligation (otherwise omit it).
- **`acted_through`**: The compiler derives these parts when the inventory matches the pin and the local checkout is clean or absent. A stale inventory requires `N-desc`. A dirty or unversioned checkout requires `N-local-diff` even with matching inventory.
- **`scope.means_bounded_by`**: Takes a `U-*` ID (e.g. `U-allowed`), never prose.

### 3. Obligations, Direction, Instruments & Comparability
- Every observed `pass_fail` requirement needs a `bound` obligation on a non-`characterize` contract. For a build or delivery smoke, list unused target requirements in `not_observed` with their reasons.
- On `improve`, `objective.in_target_terms.requirements` lists only the requirements the request asks to move. When aiming at multiple requirements with opposing polarities (e.g. maximize `decode_rate` while minimizing `peak_memory`), list all aimed IDs in `requirements` and **omit** singular `relation`; bind each aimed requirement with its own `bound` obligation (`from: {origin: target_requirement, requirement: <id>, as: aim}` and polarity-appropriate relation such as `above_ref` vs `below_ref`). For a report-kind requirement the aim is a bound relative to the reference arm. Requirements the request only keeps (a memory budget, a context length, output parity/quality guards) stay out of `requirements` and are bound with `as: guard`. When `improve` requests opt-in / optional switches (`optional: true`), `checks.yaml` requires `OPT-OFF` (default-off parity) and `OPT-ON` (switch activation), matching `change`.
- Read `_polarity` and `_absolute_relation` for the target requirement in `ground.yaml`. Quantitative bounds use the registered numeric direction. A quantity-less behavior has polarity `none` and absolute relation `holds`. On `change`, target-requirement bounds use `relative_to_ref`. On a memory-budget improvement aim, withhold the target verdict on blocking memory-budget and context-length decisions.
- **Mandatory `output_level`:** Every `engine_changed: true` contract (including 1-arm `enable`) MUST have at least 1 `form: invariant`, `from: {origin: output_level}` obligation; while `allowed_transformations` is `UNSET`, use `verdict: {withheld: U-allowed, until_then: report, rule_once_decided: ..., instrument: ...}`. When a request specifies distinct correctness regimes (e.g. `level: bit_exact` greedy output parity on lossless f16 KV cache AND `level: approximate` output quality on quantized KV cache), emit one `output_level` invariant per distinct regime (distinguished by `level` and/or `from.item` / `from.requirement`) so downstream planner/verifier preserves each regime separately instead of flattening them into one rule.
- Every `verdict.rule` and every withheld verdict with `until_then: report` names a concrete instrument. `verify` automatically attaches canonical `N-baseline` and target instrument needs (`N-inst-*`) into `obligations[*].depends_on` when required.
- **Multi-arm `EVIDENCE`:** ALWAYS declare `arms` on every `EVIDENCE` obligation (you may split `EVIDENCE` so arms not needing `N-ranking` do not block on it), and include ALL observed requirements across `EVIDENCE.deliverable.verifies`.
- **Multi-change optional solo arms:** When a multi-change optional `change` request asks for independent/alone activation **and `ground.yaml` does NOT specify `grounding.delivery`**, declare `reference`, `"off"`, `"on"`, PLUS one solo `on-<feature>` arm per changed node type:
  - When `ground.yaml` specifies `grounding.delivery`, do **NOT** declare `"off"` or `on-<feature>` solo arms; use role-tagged arms per §4 instead.
  - Map each `on-*` arm 1-to-1 to its changed node type in the positive clause (before `;`/`without`/`while`) of its `settings`/activation statement;
  - Check each `on-*` arm with an activation bound against `"off"`. Include every solo arm and `"on"` in relative guards and `output_level`.
  - Never cite a new `telemetry` recorder as the instrument on arms where telemetry is OFF (split external wall-clock timers from recorder-only breakdown).
- **Auto-attached items & workspace resources (do not hand-copy):** `verify` automatically derives `obligations[*].bound.basis` from `bound.relation` (omit `bound.basis` in `decision.yaml`), automatically attaches canonical `N-baseline` and target instrument needs (`N-inst-*`) into `obligations[*].depends_on` (and `open.needs`) whenever an obligation compares against baseline or references an uncomputed/linked-uncomputed requirement, and automatically attaches `N-desc` (when stale), `N-mech-*`, target `U-*` items, verbatim `must`-rule `review` opinions for every `changed`/`relied_on` part (plus `MUST-DECLARED` on `means: open`), top-level `workspace_resources`, and `subject.engine.local_workspace`. Focus `decision.yaml` on semantic choices; do not hand-copy these deterministic fields. A git HEAD that differs from the explicit pin stops grounding. Dirty git appends `+ local uncommitted drift (unverified)`. A non-git directory appends `+ unversioned local snapshot (unverified)`. Both open `N-local-diff` and suspend derived `acted_through` parts.
- **Workspace inputs & undecided policy items.** A dataset can bind an input need through `satisfies_need`. Grounding records `usage_scope` from smoke markers, quality subset size and ranking layer coverage. At Stage 1 the need keeps `met: false` and records `supplied: {resource_id, status}`. Smoke and partial datasets retain those limits. A production candidate receives `needs_qualification` and one independent `O<k>` inspection for target dimensions, engine loading and provenance. Only declare request-specific inputs/instruments/premises (e.g. `N-ranking`, `N-model-files`, `N-cache-in-build`) in `extra_needs` and contract/request undecided items in `extra_undecided`. Whenever a request or policy leaves an approval, exception, or boundary undecided, declare a `U-*` item in `extra_undecided` and withhold the affected obligation via `verdict.withheld` (never embed an undeclared `U-*` or unresolved exception inside `verdict.rule`).
- **Report obligations:** `form: report` MUST use `verdict.none` (measurement reports) or `verdict.opinion` (`judged_by: review`), never `verdict.rule`.
- **Factory constraints & proposals:** `constraints` (including `dimension_shape` and `parent_winner` from CLI flags, `compile_options`, or `execution_constraints`) and `notes` from the request are passed automatically into top-level `execution_constraints` (never turn them into engine obligations). Put concrete mappings for undefined legacy fields (`required_outputs`, `catalog`, `only_requested_outputs`) in `proposals`.
- Copy provenance verbatim in request text, operational notes, obligation source quotes, `stays.because_quote`, and target-defect quotes. In authored statements, settings, observations, verdicts, and open items, translate CLI flags and filenames into the capability, artifact role, or observable behavior they describe. Use logical resource IDs throughout the contract. Local host paths are forbidden even in quotes.
- Quote YAML string values containing colons, key-value phrases, or special characters, including strings nested under `from` and `says`. Write `"wait_for_report false."`, `"off"`, and `"on"` as quoted strings.
- Reference an `N-*` or `U-*` ID only when it appears verbatim in `ground.yaml` or you declare it under `extra_needs` or `extra_undecided`. When the user supplies a concrete value for an undecided target requirement, quote the request and use that value for the request-specific arm setting or obligation. Keep any target-wide verdict that still requires an owner decision withheld on the canonical target ID.

### 4. Optional `delivery` (Multi-Delivery / Source-Only) & Grounded Campaign Arms
- Emit top-level `delivery` in `decision.yaml` **only** when the user explicitly asks for multiple deliveries, candidate distinctness, or a `source_only` handoff; omit it for ordinary single built deliveries (never fabricate a count or emit `delivery: {}`).
- Allowed fields: `min_deliveries` (`1..4096`), `max_deliveries` (`1..4096`, `min_deliveries <= max_deliveries`), `mode` (`source_only | built`), `distinct` (`boolean`). For "up to N deliveries" (e.g. up to 64 Compute/Data/Runtime combinations), set `min_deliveries: 1, max_deliveries: N` and declare 1 (or a few) representative `role: candidate` arm(s) in `arms.list` rather than enumerating 64 or 4096 arms; matrix fan-out is driven downstream by `execution_constraints.dimension_shape` (e.g. `4x4x4`) and optional `parent_winner`.
- Only when `delivery.mode: source_only` may `enable`/`change`/`improve` omit `BUILD`; then `EVIDENCE` depends directly on `SOURCE`/`IMPLEMENT`.
- Whenever `ground.yaml` carries `grounding.delivery` (`min_deliveries`/`max_deliveries` or `delivery_mode`/`delivery_count`), you **MUST** use role-tagged `arms.list` entries: `role: stock` (plus `role: parent` when following an accepted parent run, or `role: cross_quant_reference` for Run 3) alongside `min_deliveries..max_deliveries` `role: candidate` arm(s) (matching staged pack count in Run 3). Do **NOT** emit legacy un-role-tagged `reference`/`"off"`/`"on"` or solo `on-*` arms on grounded-delivery contracts (`"off"` and every `on-*` arm count as separate candidate deliveries and fail admission); instead, declare switches in `objective.features` — either opt-in (`default_on: false`, `opt_in: "--..."`) or opt-out (`default_on: true`, `opt_out: "--..."`) — and `arms.recorded_settings`, and bind optional `OPT-OFF` / `OPT-ON` checks over `arms: [<candidate>, <stock_or_parent>]`.
- Grounded multi-run campaigns (parent lineage, shared stock policies, or multi-pack comparisons) use `arms.list` with `role` (`stock | candidate | parent | cross_quant_reference`), `from` (lineage parent arm id), `pack` (staged/reference `pack_id`), and `is`, alongside optional `arms.stock_report_ref` / `arms.shared_stock_policy` and `objective.features` (`name`/`id`, `default_on`, `opt_in`/`opt_out`/`flag`, `optional`, `description`). Grounded shard digests, manifests, physical target, and parent provenance are projected deterministically from `ground.yaml`/`request.json` and `assemble_core.py` sets `contract.disposition: resolved`.

---

## Headless Factory Invocation

When the factory pipeline invokes this skill automatically:
1. Run `<CLI> ground ... --out-dir <work-dir>`.
2. Run a stateless worker agent (e.g. Codex / Claude Code / Antigravity) scoped to `<work-dir>` with this `SKILL.md`.
3. Gate the handoff to `planner` by running `<CLI> verify --work-dir <work-dir>` from the host/harness (must exit `0`, guaranteeing independent 16-check verification before `contract.yaml` leaves the compiler).

Use the project verification driver with `drive all --profile auto|runtime|full`. The default selects the available runtime or full checkout.

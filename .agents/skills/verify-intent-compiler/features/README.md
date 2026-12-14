# Intent Compiler verification map

This directory is the maintained source for verifying the user-facing behavior of the Intent Compiler (`system-ontology/compiler/`), task-input/workspace resources, `I1`–`I6` generalization invariants, Planner handoff readiness against `origin/M2`, and (in full standalone System Ontology checkouts via `--profile full`) the offline System Ontology upgrade and pinned `O1` held-out checks. Read this index before driving, then use the matching feature file as the recipe. All commands run from the repository root (`<repo-root>`).

`HELPER` below stands for `python -B .agents/skills/verify-intent-compiler/verify_compiler.py`.

## Baseline preconditions

- Python 3.10 or later with `PyYAML` and `jsonschema` installed (`python -c "import yaml, jsonschema"`). Install the optional `pypdf` package for `.pdf` inputs and `task-input-resources`.
- `HELPER doctor` exits `0` and ends with `WORTH DRIVING`.
- `system-ontology/ontology/node-types.draft.yaml` matches the frozen draft 0.9 SHA-256 (checked against `system-ontology/validation/criteria.yaml` when present).
- No other verification drive is active in this checkout (no `.claude/verify-evidence/verify-intent-compiler/RUNNING.lock`).
- Git remote ref `origin/M2` is available locally for the read-only Planner seam and `intent-contract-2.schema.json` validation check.

## Driving conventions

- Run every command literally from the repository root unless a recipe specifies `cwd=system-ontology`.
- Never import internal compiler or ontology functions to fabricate results; every check runs the real CLI command via subprocess.
- All write-producing compiler operations (`ground`, `verify`, fault tampers, isolated sheet renders) run in disposable temp directories (`verify-ic-*`) tracked in `.claude/verify-evidence/verify-intent-compiler/scratch.txt`. Never mutate committed files under `system-ontology/` to plant faults.
- Non-zero exit codes on negative fault checks and (in `--profile full` standalone ontology checkouts) on the unfinalised target check (`exit 1`) are expected results, not crashes; each recipe names its expected exit code.
- Always run `HELPER cleanup` after driving (including after failed attempts) to delete tracked scratch directories and the lock file without touching evidence.

## Proof and skip reporting

- Proof is stored per feature under `.claude/verify-evidence/verify-intent-compiler/<timestamp>-<feature>/`: `transcript.txt` (exact commands, stdout/stderr, exit codes, durations), `summary.json` (expectations, observed facts, and `open_items`), plus captured artifacts.
- Report a feature as `PROVED` only when every expectation in `summary.json` has `"held": true`. Quote the failing expectation and observed output otherwise.
- Every feature that validates a checker must also prove the checker can fail on a planted fault.
- Items classified as open (such as `target-muse` blocking/non-blocking issues in standalone `--profile full` runs, or an unavailable `origin/M2` Planner input schema if `origin/M2` is unfetched) must be reported honestly as open, never hidden as passes or faked.
- Do not report one feature as verified through another; each mapped feature proves its own entry points and fault paths.

## Feature entry contract

Each feature file starts with an H1 title and one paragraph describing the user-visible behavior. It then uses exactly four H2 sections in this order:

1. `Sub-features` lists short IDs with one line for each behavior.
2. `How to get to it (user POV)` lists every user entry point.
3. `Driving it with verify_compiler` starts with `Preconditions:` and pairs each user action with an exact command and observable result.
4. `Gotchas` lists traps that can waste or invalidate a verification run.

## Features

In the integrated `jiuwenswarm` runtime checkout (`origin/M2`), `HELPER drive all` (`--profile auto`) runs the four `runtime` features and skips the two `full` standalone-ontology-only features whose offline scripts/fixtures (`so_docs.py`, `so_selftest.py`, `tools/spark_kit/measure.py`, `validation/held-out/llama-cpp.yaml`, `validation/open-findings.yaml`) are absent.

| Feature | File | Profile | What a user does | Drive |
|---|---|---|---|---|
| Compiler pipeline | [compiler-pipeline.md](./compiler-pipeline.md) | `runtime` | Verify AST import isolation, duplicate YAML key rejection, `doctor`, `ground`, `type`, `verify` on a disposable example copy, and `check_core.py` catching a tampered contract | `HELPER drive compiler-pipeline` |
| Planner handoff | [planner-handoff.md](./planner-handoff.md) | `runtime` | Verify `muse-nvfp4-preload` handoff fields, prove zero-ontology standalone `sheet_core.py` CLI rendering, and validate contracts against the `origin/M2` Planner seam & `intent-contract-2.schema.json` | `HELPER drive planner-handoff` |
| Task input & workspace resources | [task-input-resources.md](./task-input-resources.md) | `runtime` | Ground & verify `--task-dir` with `.md`/`.pdf` docs and smoke datasets (`N-ranking` bound), test Tier 0/1 ingestion guard and clean/dirty `--code-dir`, run negative preflight & `check_core.py` tampers, and prove zero-resource backward compatibility | `HELPER drive task-input-resources` |
| Generalization invariants (I1–I6) | [06-generalization-invariants.md](./06-generalization-invariants.md) | `runtime` | Dynamically sweep every ontology target (`doctor` + `ground`), run static anti-overfitting scans, prove dirty provenance vs authored-field `[FORBIDDEN]`, and prove Round-0 host-path fail-fast | `HELPER drive generalization-invariants` |
| Ontology upgrades | [ontology-upgrades.md](./ontology-upgrades.md) | `full` (standalone ontology only) | Regenerate/check ontology docs (`so_docs.py`), validate descriptions, inspect the 5 `[risk]` target defects, check quantity polarity and `measure.py` flags, and run the 38-fault `so_selftest.py` | `HELPER drive ontology-upgrades` |
| Pinned engine O1 | [pinned-engine-o1.md](./pinned-engine-o1.md) | `full` (standalone ontology only) | Verify the 47-part `llama.cpp @ 9048bad8` inventory alongside the standalone `92192d3` held-out record, fresh grounding, and stale-revision `[SCOPE_HONESTY]` rejection | `HELPER drive pinned-engine-o1` |

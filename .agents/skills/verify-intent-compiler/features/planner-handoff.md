# Planner handoff

A verified `intent.contract/2` file (`system-ontology/compiler/examples/muse-nvfp4-preload/contract.yaml`) is self-contained for downstream planning: it embeds fresh `9048bad8` `in_engine` mappings, derived `acted_through` parts, bounded `levels.can_reach`, and an immediately executable `O1` obligation (`judgeable_now 1`), and can be rendered into its full human review sheet from `contract.yaml` alone via the standalone `sheet_core.py` CLI without reading any ontology file. Alongside local contract readiness, this feature inspects the read-only `origin/M2` planner seam (`factory.plan/1` in `jiuwenswarm/factory/planner.py`) and validates both `muse-nvfp4-preload` and `muse-nvfp4-task-input-demo` contracts against the live `origin/M2` Planner input schema (`jiuwenswarm/factory/schemas/intent-contract-2.schema.json`, consumed by `jiuwenswarm/factory/requirements.py` and `jiuwenswarm/factory/ai_planner.py`).

## Sub-features

- `handoff-contract-verify` verifies `muse-nvfp4-preload` cleanly (`0 findings`, `judgeable_now 1`, fresh `9048bad8` `in_engine`, `acted_through`, and `levels.can_reach`).
- `handoff-single-file-sheet` copies ONLY `contract.yaml` into an isolated temp directory with no ontology directory and proves `python -B system-ontology/compiler/scripts/sheet_core.py <contract> <out>` reproduces `muse-nvfp4-preload/sheet.txt` identically.
- `handoff-m2-seam` reads `origin/M2:jiuwenswarm/factory/planner.py` to confirm the `factory.plan/1` seam and validates both `muse-nvfp4-preload/contract.yaml` and `muse-nvfp4-task-input-demo/contract.yaml` against `origin/M2:jiuwenswarm/factory/schemas/intent-contract-2.schema.json` (recording an open item only if the schema cannot be read from `origin/M2`).

## How to get to it (user POV)

- Run `python -B system-ontology/compiler/intent_compile.py verify --work-dir <disposable-copy-of-muse-nvfp4-preload>`.
- Copy only `contract.yaml` into an empty temp directory (no `system-ontology/` inside) and run `python -B system-ontology/compiler/scripts/sheet_core.py <isolated_dir>/contract.yaml <isolated_dir>/isolated_sheet.txt`.
- Run `git show origin/M2:jiuwenswarm/factory/planner.py` and `git show origin/M2:jiuwenswarm/factory/schemas/intent-contract-2.schema.json` to inspect the upstream `factory.plan/1` seam and live `intent.contract/2` Planner input schema read-only.

## Driving it with verify_compiler

Preconditions:

- `python -B .agents/skills/verify-intent-compiler/verify_compiler.py doctor` exits `0` and ends with `WORTH DRIVING`.
- Remote tracking ref `origin/M2` is present in the local git repository.

Run `python -B .agents/skills/verify-intent-compiler/verify_compiler.py drive planner-handoff`. It executes these actions in order:

- **Verify contract handoff readiness.** Copies `request.json`, `decision.yaml`, and `meta.json` from `system-ontology/compiler/examples/muse-nvfp4-preload` into `<tmp_handoff>` and runs `python -B system-ontology/compiler/intent_compile.py verify --work-dir <tmp_handoff>`. Expect exit `0`, `0 findings`, `judgeable_now 1`, every part carrying non-empty `in_engine`, `acted_through` parts derived at `9048bad8`, `O12` carrying `levels.can_reach` at `9048bad8`, and `O1` having a `verdict.rule` with zero `depends_on`.
- **Single-file zero-ontology self-containment proof.** Copies ONLY `contract.yaml` into `<tmp_iso>` (empty directory with no ontology files) and runs `python -B system-ontology/compiler/scripts/sheet_core.py <tmp_iso>/contract.yaml <tmp_iso>/isolated_sheet.txt` with `cwd=<tmp_iso>`. Expect exit `0`, non-empty output, and LF-normalized SHA-256 identical to `system-ontology/compiler/examples/muse-nvfp4-preload/sheet.txt`.
- **Read-only `origin/M2` planner seam & schema validation.** Runs `git show origin/M2:jiuwenswarm/factory/planner.py` (expect exit `0` and `factory.plan/1` present in stdout) and `git show origin/M2:jiuwenswarm/factory/schemas/intent-contract-2.schema.json`. Validates both the freshly verified `muse-nvfp4-preload/contract.yaml` and `muse-nvfp4-task-input-demo/contract.yaml` against that JSON Schema with zero validation errors. If `origin/M2` does not expose the schema (e.g. an unfetched/stale ref), records `origin-M2-planner-adapter` under `open_items` in `summary.json`.
- **Proof.** `.claude/verify-evidence/verify-intent-compiler/<timestamp>-planner-handoff/` holds `transcript.txt`, `summary.json` (with `open_items` if any), `contract.yaml`, `check.txt`, `sheet.txt`, and `isolated-sheet.txt`.

## Gotchas

- `system-ontology/compiler/scripts/sheet_core.py` provides both `render_sheet(contract_path, out_path=None)` and a standalone CLI (`python -B sheet_core.py <contract.yaml> [out_sheet.txt]`) with zero ontology imports (`stdlib` + `PyYAML` only). Running it with `cwd=<tmp_iso>` containing only `contract.yaml` proves zero-ontology single-file rendering.
- `origin/M2` already carries the `intent.contract/2` Planner intake layer (`jiuwenswarm/factory/requirements.py`, `jiuwenswarm/factory/ai_planner.py`, and `jiuwenswarm/factory/schemas/intent-contract-2.schema.json`), while `jiuwenswarm/factory/planner.py` owns the downstream `factory.plan/1` seam. For full in-process Planner intake monotonicity checks beyond schema validation, also run `pytest tests/factory/test_intent_compiler_invariants.py`.
- If `origin/M2` is stale or unfetched in a fresh clone, run `git fetch origin M2` (read-only) before driving `planner-handoff`.

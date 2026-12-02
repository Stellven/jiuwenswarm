# Planner handoff

A verified `intent.contract/2` file (`system-ontology/compiler/examples/muse-nvfp4-preload/contract.yaml`) is self-contained for downstream planning: it embeds fresh `9048bad8` `in_engine` mappings, derived `acted_through` parts, bounded `levels.can_reach`, and an immediately executable `O1` obligation (`judgeable_now 1`), and can be rendered into its full human review sheet from `contract.yaml` alone without reading any ontology file. Alongside local contract readiness, this feature inspects the read-only `origin/M2` planner seam (`factory.plan/1`) and reports honestly whether the `intent.contract/2` adapter has been pushed yet.

## Sub-features

- `handoff-contract-verify` verifies `muse-nvfp4-preload` cleanly (`0 findings`, `judgeable_now 1`, fresh `9048bad8` `in_engine`, `acted_through`, and `levels.can_reach`).
- `handoff-single-file-sheet` copies ONLY `contract.yaml` into an isolated temp directory with no ontology directory and proves `sheet_core.render_sheet` reproduces `muse-nvfp4-preload/sheet.txt` identically.
- `handoff-m2-seam` inspects `origin/M2:jiuwenswarm/factory/planner.py` read-only, confirms `factory.plan/1`, and records honestly if the `intent.contract/2` planner adapter is still open/unpushed.

## How to get to it (user POV)

- Run `python -B system-ontology/compiler/intent_compile.py verify --work-dir <disposable-copy-of-muse-nvfp4-preload>`.
- Copy only `contract.yaml` into an empty temp directory (no `system-ontology/` inside) and render `sheet.txt` via `sheet_core.render_sheet` in a fresh Python subprocess.
- Run `git show origin/M2:jiuwenswarm/factory/planner.py` to inspect the upstream planner seam read-only.

## Driving it with verify_compiler

Preconditions:

- `python -B .agents/skills/verify-intent-compiler/verify_compiler.py doctor` exits `0` and ends with `WORTH DRIVING`.
- Remote tracking ref `origin/M2` is present in the local git repository.

Run `python -B .agents/skills/verify-intent-compiler/verify_compiler.py drive planner-handoff`. It executes these actions in order:

- **Verify contract handoff readiness.** Copies `request.json`, `decision.yaml`, and `meta.json` from `system-ontology/compiler/examples/muse-nvfp4-preload` into `<tmp_handoff>` and runs `python -B system-ontology/compiler/intent_compile.py verify --work-dir <tmp_handoff>`. Expect exit `0`, `0 findings`, `judgeable_now 1`, every part carrying non-empty `in_engine`, `acted_through` parts derived at `9048bad8`, `O12` carrying `levels.can_reach` at `9048bad8`, and `O1` having a `verdict.rule` with zero `depends_on`.
- **Single-file zero-ontology self-containment proof.** Copies ONLY `contract.yaml` into `<tmp_iso>` (empty directory with no ontology files) and runs a fresh Python subprocess (`cwd=<tmp_iso>`) invoking `sheet_core.render_sheet` to write `isolated_sheet.txt`. Expect exit `0`, non-empty output, and LF-normalized SHA-256 identical to `system-ontology/compiler/examples/muse-nvfp4-preload/sheet.txt`.
- **Read-only `origin/M2` planner seam check.** Runs `git show origin/M2:jiuwenswarm/factory/planner.py`. Expect exit `0` and `factory.plan/1` present in stdout. Checks whether `intent.contract/2` is referenced; if absent, records `origin-M2-planner-adapter` under `open_items` in `summary.json` as open/unpushed.
- **Proof.** `.claude/verify-evidence/verify-intent-compiler/<timestamp>-planner-handoff/` holds `transcript.txt`, `summary.json` (with `open_items`), `contract.yaml`, `check.txt`, `sheet.txt`, and `isolated-sheet.txt`.

## Gotchas

- `system-ontology/compiler/scripts/sheet_core.py` currently defines `render_sheet(contract_path, out_path=None)` as a library function without an `if __name__ == '__main__':` CLI block; running `python sheet_core.py <in> <out>` directly exits `0` without writing a file. `verify_compiler.py` therefore executes `sheet_core.render_sheet` inside a fresh `python -B -c` subprocess with `cwd=<isolated_dir>` containing ONLY `contract.yaml` so zero ontology files are accessible.
- Do not fake remote planner execution: until the planner colleague pushes the `intent.contract/2` adapter to `origin/M2`, `planner-handoff` verifies local contract self-containment plus the read-only `factory.plan/1` seam and reports the adapter as `open`.
- If `origin/M2` is stale or unfetched in a fresh clone, run `git fetch origin M2` (read-only) before driving `planner-handoff`.

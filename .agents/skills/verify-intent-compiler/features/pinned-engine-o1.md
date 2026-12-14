# Pinned engine O1

The pinned `O1` engine inventory (`system-ontology/validation/engines/llama-cpp-9048bad8.yaml`) and its node-type mapping (`check-llama-cpp-9048bad8.yaml`) describe all 47 parts of `llama.cpp @ 9048bad8`. In a full standalone System Ontology checkout (`--profile full`), this drive also verifies that the historical held-out record (`validation/held-out/llama-cpp.yaml`) remains untouched at `92192d3`. Grounding against `9048bad8` marks the inventory fresh and populates `in_engine` mappings, whereas grounding against an unknown/stale revision forces `N-desc` and causes `verify` to reject any decision that omits `N-desc` with `[SCOPE_HONESTY]`.

> **Scope note (`--profile full` only):** `validation/engines/llama-cpp-9048bad8.yaml` and `check-llama-cpp-9048bad8.yaml` ship in the integrated `jiuwenswarm` runtime checkout (`origin/M2`) and are exercised by `doctor`, `compiler-pipeline`, and `planner-handoff`. However, `validation/held-out/llama-cpp.yaml` (and the standalone offline scripts checked by `verify_compiler.py`) exists only in a full standalone System Ontology checkout, so `verify_compiler.py` classifies `pinned-engine-o1` as an offline `--profile full` feature (`SKIPPED` under `drive all --profile auto` on `jiuwenswarm`).

## Sub-features

- `o1-inventory-integrity` confirms `llama-cpp-9048bad8.yaml` and `check-llama-cpp-9048bad8.yaml` cover all 47 parts mapped to valid draft-0.9 node types (or `none`) while `validation/held-out/llama-cpp.yaml` remains at `92192d3`.
- `o1-fresh-ground` grounds a request at `--revision 9048bad8` and gets `inventory_matches_pinned: true`, `canonical_stale_need_id: null`, and `residency-policy -> [moe-expert-cache]`.
- `o1-stale-negative` grounds a request at a non-matching revision (`00000000...`), gets `inventory_matches_pinned: false` and `canonical_stale_need_id: N-desc`, and proves `verify` with a decision omitting `N-desc` fails (exit `1`) with `[SCOPE_HONESTY]`.

## How to get to it (user POV)

- Inspect `system-ontology/validation/engines/llama-cpp-9048bad8.yaml`, `check-llama-cpp-9048bad8.yaml`, and `system-ontology/validation/held-out/llama-cpp.yaml`.
- Run `python -B system-ontology/compiler/intent_compile.py ground --text "<request>" --id fresh-o1 --revision 9048bad8 --out-dir <tmp_fresh>`.
- Run `python -B system-ontology/compiler/intent_compile.py ground --input system-ontology/compiler/examples/muse-nvfp4-preload/request.json --id muse-nvfp4-preload --revision 0000000000000000000000000000000000000000 --out-dir <tmp_stale>`, copy `decision.yaml` (omitting `N-desc`) into `<tmp_stale>`, and run `python -B system-ontology/compiler/intent_compile.py verify --work-dir <tmp_stale>`.

## Driving it with verify_compiler

Preconditions:

- Full standalone System Ontology checkout containing `validation/held-out/llama-cpp.yaml` (and the other offline ontology files checked by `verify_compiler.py`). In the integrated `jiuwenswarm` runtime checkout (`origin/M2`), `validation/held-out/llama-cpp.yaml` is absent, though the manual `ground --revision ...` and `verify` CLI commands above still run against `validation/engines/llama-cpp-9048bad8.yaml`.
- `python -B .agents/skills/verify-intent-compiler/verify_compiler.py doctor` exits `0` and ends with `WORTH DRIVING`.

Run `python -B .agents/skills/verify-intent-compiler/verify_compiler.py drive pinned-engine-o1` (or `drive all --profile full`). It executes these actions in order:

- **Inventory and held-out check.** Parses `validation/engines/llama-cpp-9048bad8.yaml`, `check-llama-cpp-9048bad8.yaml`, `ontology/node-types.draft.yaml`, and `validation/held-out/llama-cpp.yaml`. Expects 47 parts at `9048bad8...`, zero unmapped parts, every assigned type in draft 0.9 or `none`, and held-out `llama-cpp.yaml` untouched at `92192d3`.
- **Fresh revision grounding.** Runs `python -B system-ontology/compiler/intent_compile.py ground --text "Add optional startup preloading of top-frequency MoE experts into GPU expert cache." --id fresh-o1 --revision 9048bad8 --out-dir <tmp_fresh>`. Expect exit `0`, `inventory_matches_pinned: true`, `canonical_stale_need_id: null`, and `node_types_menu` entry `residency-policy` carrying `in_engine: [moe-expert-cache]`.
- **Stale revision grounding and negative verify proof.** Runs `python -B system-ontology/compiler/intent_compile.py ground --input system-ontology/compiler/examples/muse-nvfp4-preload/request.json --id muse-nvfp4-preload --revision 0000000000000000000000000000000000000000 --out-dir <tmp_stale>`. Expect exit `0`, `inventory_matches_pinned: false`, and `canonical_stale_need_id: N-desc`. Copies `muse-nvfp4-preload/decision.yaml` (which omits `N-desc`) into `<tmp_stale>` and runs `python -B system-ontology/compiler/intent_compile.py verify --work-dir <tmp_stale>`. Expect exit `1` and `[SCOPE_HONESTY]` in stdout.
- **Proof.** `.claude/verify-evidence/verify-intent-compiler/<timestamp>-pinned-engine-o1/` holds `transcript.txt`, `summary.json`, `fresh-ground.yaml`, and `stale-ground.yaml`.

## Gotchas

- In the integrated `jiuwenswarm` runtime checkout (`origin/M2`), `validation/held-out/llama-cpp.yaml` is absent; `drive all` (`--profile auto`) skips `pinned-engine-o1`, `--profile runtime` excludes it, and `drive pinned-engine-o1` fails on missing offline files. In a full standalone System Ontology checkout, never edit `validation/held-out/llama-cpp.yaml` (`92192d3`) — it is a frozen historical held-out artifact (referenced by standalone `so_run_all.py` outside the integrated runtime repo). New revision inventories live under `validation/engines/`.
- Revision matching in `ground_core.py` compares lowercase hex SHA prefixes of length >= 7; short SHAs like `9048bad8` match full 40-char SHAs starting with `9048bad8`.
- When testing the stale-revision negative path, `--id` must match `decision.yaml`'s `request_id` (`muse-nvfp4-preload`) or `check_core.py` still flags `[SCOPE_HONESTY]` on missing `N-desc`.

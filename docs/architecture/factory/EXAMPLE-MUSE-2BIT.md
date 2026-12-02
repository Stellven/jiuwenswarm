# Example: Muse Spark Open, NVFP4 to mixed 2-bit with a prefill batch plan

A worked factory example on one DGX Spark (GB10, 128 GB unified memory). The factory starts from stock
llama.cpp (`9048bad8`) and the official Muse Spark Open 816B-A42B NVFP4 checkpoint, and builds an engine image
that runs a mixed 2-bit pack (IQ2_XXS for the routed gate and up projections, Q2_K for down) with a prefill batch
sized so a 2048-token prompt is prefilled in one micro-batch. A lab then measures the image once against the NVFP4
baseline.

| File | What it is |
|---|---|
| `jiuwenswarm/factory/contracts/muse-2bit-demo-r8-rev9.json` | The contract (`factory.contract/2`, revision 9 of this example, pinned by filename and SHA-256): arms, metrics, acceptance rules and eight preliminary node contracts |
| `jiuwenswarm/factory/tasks/muse-2bit-demo-r8.json` | The task: constraints, capsules, resources and operator inputs |
| `jiuwenswarm/factory/tasks/muse-2bit-demo-r8.plan.json` | The plan (`factory.plan/1`), one entry per node contract |
| `scripts/factory/make_muse_2bit_demo_r8.py` | Validates the authored contract and derives the pinned task and plan; `--check` exits 1 if any file would change |
| `ops/spark/prompts/muse/{512,2048}.txt`, `calibration.jsonl` | Prompt inputs pinned by size and SHA-256 in the contract (`.gitattributes` keeps their bytes) |
| `tests/factory/test_muse_2bit_example.py` | The generator reproduces the files; contract, node contracts, plan and task pass the factory validators |

## The contract

Eight nodes. Each one is preliminary in the contract; the scheduler agent finalizes it (fills its slots from
upstream evidence, binds capsules, may only make it stricter) right before it runs.

| Node | Kind | Does | Verified by |
|---|---|---|---|
| `pin_inputs` | inspect | Pins the stock tree, checkpoint, imatrix and prompts by digest; records disk grant and memory cap | Reader and engine inspector sign-offs |
| `ingest_nvfp4` | integrate | Checks the converter on a tiny checkpoint and replays the full conversion from its production receipt | Reader, source workbench and capped runner sign-offs |
| `wire_expert_scales` | integrate | Applies the per-expert NVFP4 global scales in the Muse graph | Scale wiring, source workbench and capped runner sign-offs |
| `build_base_engine` | build | Builds E0 and checks its capped NVFP4 smoke run | Capped runner build and smoke checks plus host source bundle validation |
| `requant_2bit` | build | Plans the mixed-precision recipe and checks the production replay and eight-request smoke | Weight pack compiler and capped runner sign-offs |
| `size_prefill_batch` | tune | Sizes the batch and MoE cache from a default-batch load log and one capped load | Prefill sizer and capped runner sign-offs |
| `build_image` | build | Checks startup without a model and prepares run configuration for the lab | Builder sign-off and host image check |
| `deliver_to_lab` | deliver | Ships the accepted image, run configuration and pack manifests to the lab manager | Lab manager sign-off and host delivery check |

Arms: **A** is the November 25 E0 measurement on NVFP4. **B** uses the image and 2-bit pack at the default batch. **P** uses the planned batch. Submit each bound CC with `factory.node_check.start` using `cc:<id>` and its candidate outputs. Submit `node` with the complete candidate after every sign-off passes. The tool policies and operator limits are recorded in the [Muse capsule audit](MUSE-CC-AUDIT.md).

## Inputs

The pinned prompts are in the repository. Everything else is an operator input on the host. The task names each
one as a `${FACTORY_*}` reference, which the factory resolves when it loads the task (`config.expand_sources`:
environment first, then `SOURCE_DEFAULTS`). Set these variables for your host.

| Variable | Must contain |
|---|---|
| `FACTORY_MODELS` | `muse-spark-open/NVFP4-st/` (the checkpoint with `model.safetensors.index.json`), `muse-spark-open/imatrix/imatrix-ggml-org.gguf` |
| `FACTORY_MUSE_DEMO` | `pins/pins.json` (checkpoint shard SHA-256s from the hub download metadata, plus index, config, tokenizer and imatrix digests); `graph-v4/packs/` (the produced NVFP4 and 2-bit packs, linked read-only); `replay-r8/convert.json` and `replay-r8/quantize.json` (host receipts of the two production jobs); `lab/report-abcde.json`, `lab/B.stderr.log`, `lab/Bub.stderr.log` (Nov 25 lab report and the two Q2_K load logs for the batch estimate); `graph-v4/runs/fd07412594dd4491864b5fddfbf37b2f/server.log` (historical default-batch load); `acc/data/` and `acc/run.log` (MMLU test split and the indicative accuracy timing) |
| `FACTORY_MUSE_CAPS` | `tiny/` (the tiny packs and the tiny NVFP4 checkpoint the reader and wiring verifiers run on) |
| `FACTORY_MUSE_SPIKES` | `spike-muse-tiny/.venv/bin/python` (a Python with torch, safetensors and gguf for the converter and the reader's runtime check) |
| `FACTORY_HOME` | The factory home of the run (work directories and linked packs are created under it) |

The two full weight production steps (conversion and quantization) are not rerun. Their original capped runner
attempts (`1a040f71...` and `b117d0f1...`, named in the contract) are replayed. The replay checks the recorded
manifest, shard sizes and header census. The recipe checker streams its source members to verify their pinned SHA-256 values. Regenerating or inspecting the example
needs none of these inputs. Executing it needs all of them.

## Regenerate and check

```sh
python scripts/factory/make_muse_2bit_demo_r8.py --check   # nothing printed, exit 0: committed files are current
python -m pytest tests/factory/test_muse_2bit_example.py
```

## Dry-run the scheduler (no model loads)

The scheduler agent can be rehearsed on the example without any GPU work. It needs Codex credentials for the
scheduler model (`FACTORY_SCHEDULER_MODEL`, default `gpt-6.2-astra`; `FACTORY_SCHEDULER_CODEX_BIN` names the
Codex binary).

`init` requires a clean llama.cpp checkout at the pinned commit in the home's `agent-workspace/llama.cpp-muse`.

```sh
export FACTORY_HOME=$(mktemp -d)            # scratch home, never the run's home
git clone -q https://github.com/ggml-org/llama.cpp "$FACTORY_HOME/agent-workspace/llama.cpp-muse"
git -C "$FACTORY_HOME/agent-workspace/llama.cpp-muse" checkout -q 9048bad8d6e3a0f9f1726e238e451181c7e02613
python -m jiuwenswarm.factory.cli init jiuwenswarm/factory/tasks/muse-2bit-demo-r8.json
python scripts/factory/rehearse_scheduler.py muse-2bit-demo-r8 pin_inputs ingest_nvfp4   # or no node ids: all nodes
```

For each node it writes `dry-run/<node>.brief.json` (what the scheduler saw), `<node>.agent.log` and
`<node>.proposals.json`. A node whose predecessors are not done runs in preview mode, so the proposal is recorded
and not admitted. Read each brief and proposal. Check that the slots are filled from evidence, the right capsules
are bound, and no refusal points at a gap in the contract. The script exits nonzero if a node got no proposal or a
refused one.

## Result of the real run (DGX Spark, Nov 26)

All 8 nodes done. The scheduler agent wrote 8 final contracts with 0 refusals. Reviews raised 23 findings, the
operator added 5 notes, and 3 repairs were made. The lab measured the delivered image (arm P) against the NVFP4
baseline (arm A), warm requests, 32 generated tokens:

| Metric | A: NVFP4 baseline | P: mixed 2-bit + prefill plan | Change |
|---|---:|---:|---:|
| Time to first token, 2048-token prompt | 606.7 s | 85.7 s | 7.1x faster |
| Time to first token, 512-token prompt | 201.6 s | 71.4 s | 2.8x faster |
| Decode | 0.33 tok/s | 1.59 tok/s | 4.8x faster |
| Request total, 2048-token prompt | 996.8 s | 105.2 s | 9.5x faster |

Metric definitions are the contract's `measurement` section: time to first token and request total on the
client clock, decode rate from the server's timings.

**Method note.** One host and one run. Arm A is the Nov 25 measurement, cited and not rerun. The lab is a test
utility that measures the delivered image. It is not part of the factory. The run's evidence records (graph
history, receipts, lab report) are not included in the repository. An independent baseline report on the same
Spark (Benchmark-M2, 2026-11-27) measured Muse NVFP4 with a different engine commit and launch configuration
(`--cpu-moe`, `-ub 512`, prompt cache off) and different metric definitions (engine prefill time, end-to-end
rate). Its numbers are not 1:1 comparable with A or P.

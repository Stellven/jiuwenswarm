# Inference Engine Software Factory

**English** · [简体中文](README_CN.md)  |  [Source code][source] · [Quick start](#quick-start) · [DGX Spark results](#dgx-spark-results)

**Build and test an LLM inference engine for a specific model, chip, and workload.** The factory turns a performance goal into a build plan, uses AI agents to modify an engine such as `llama.cpp`, and sends the candidate to a lab for measurement against a baseline.

Consider a mixture-of-experts (MoE) model that streams weights from storage. Packing the weights more tightly can free memory for a larger prefill batch. With fewer batches per prompt, the engine may need to read the same expert weights fewer times. The factory can test both changes together and trace each result to the code, weights, and launch settings.

> **Start on [`M2`][m2].** It contains the factory, examples, and lab tools. The repository opens on `AI4Research-Main`, which hosts the [AI4Research M1 release](releases/AI4Research-M1.md).

## How it works

```mermaid
flowchart LR
    P["Plan the task"] --> B["Build and verify"]
    B --> L["Test in the lab"]
    L --> R["Benchmark report"]
    R -.-> S["Optional RSI"]
    S -.->|Future plans| P
    S -.->|Improved capsules| B
```

1. **Define success.** The [Intent Compiler][intent] uses the [System Ontology][ontology] to turn a request into a contract specifying the model, engine, hardware, and constraints. The [Planner][planner] produces a task graph with dependencies, expected outputs, and acceptance criteria.
2. **Build and verify.** Before each node runs, the [Scheduler][nodes] selects versioned **Capability Capsules (CCs)** and finalizes the node contract. It can tighten the criteria but cannot relax them. [Checks][checks] can send a failed change back for repair.
3. **Measure on the target.** The [Lab Manager][lab] verifies the source bundle or engine image and test inputs. A Lab Agent runs the specified workload and returns measurements and logs. A delivery receipt confirms what arrived. The benchmark determines whether performance improved.
4. **Improve future runs.** Optional [Recursive Self-Improvement (RSI)][rsi] uses run history and lab reports to diagnose failures and propose changes to capsules or planning logic. Changes must pass qualification before use in later runs.

Each [capsule][ccs] packages an engineering method with its allowed actions, tools, and verification rules. For example, a single build can combine [quantized kernel selection][kernel] for compute, [weight packing][pack] for data layout, and [prefill batch sizing][prefill] for runtime configuration.

## Quick start

Use Git and Python 3.12 on Linux. Both examples run without a GPU, model weights, or API keys.

**Check the eight-node Muse example** using only the Python standard library.

```bash
git clone --depth 1 --branch M2 https://github.com/Stellven/Inferece-Engine-SW-Factory.git
cd Inferece-Engine-SW-Factory
python3 scripts/factory/make_muse_2bit_demo_r8.py --check && echo "Muse contract OK"
```

The script verifies the [contract][contract] and input hashes, then checks that the [task][task] and [plan][plan] match the contract. On success you see `Muse contract OK`. Files stay unchanged. Open the plan to follow the steps from `pin_inputs` to `deliver_to_lab`.

**Run the offline demos** from the same directory. Installing dependencies requires network access.

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r deploy/factory/requirements.txt httpx==0.28.1 openai==2.32.0
python scripts/factory/demos.py --only muse,repair,delivery,pack-resend
```

Expect four `PASS` lines. These [demos][demos] check the Muse contract, repair an invalid quantization recipe, deliver a test package locally, and resume an interrupted transfer. They use scripted responses and synthetic data without running inference.

The separate [scheduler smoke test][smoke] also needs the local `jiuwenbox` package, `libseccomp`, and Linux Landlock support.

## DGX Spark results

In the [Muse Spark Open 816B-A42B experiment][muse] on November 26, 2026, the factory adapted `llama.cpp` for one NVIDIA DGX Spark (GB10). It wired in per-expert scales, verified a mixed 2-bit weight pack, and sized prefill to process a 2,048-token prompt in one microbatch.

| Metric | NVFP4 baseline | Mixed 2-bit + planned prefill |
| --- | ---: | ---: |
| Time to first token (TTFT), 512 input tokens | 201.6 s | **71.4 s** |
| TTFT, 2,048 input tokens | 606.7 s | **85.7 s** |
| Decode throughput | 0.33 tokens/s | **1.59 tokens/s** |
| Total request time, 2,048 input tokens | 996.8 s | **105.2 s** |

**How to read these numbers.** The table shows warm requests from one run, each with 32 output tokens. The client measured latency and the server measured decode speed. The run used the November 25 baseline and reused records from earlier weight conversion and quantization jobs. The repository includes the summary but omits raw run logs. Precision and prefill changed together, so the comparison cannot isolate their individual effects. Model quality was outside the scope of this test.

A separate [DeepSeek V4.1 Flash experiment][deepseek] shows why startup time matters. At a 60 GiB cache budget, preloading experts reduced TTFT by a median **92.07 s** relative to the stock cache in ten matched pairs with 2,048-token prompts. Server startup took about **88 s** longer, with no clear decode gain.

## Run on hardware and contribute

- [Configure engine sources and model files][sources], then [deploy the factory and Studio][deploy] and [connect a Lab Agent][agent]. The [Muse walkthrough][muse] lists the additional inputs for that run.
- Use the [M2 Factory operator runbook](deploy/factory/operator-runbook.md) to check or launch an operator route.
- Browse the [architecture][architecture] and [factory tests][tests]. For performance changes, include the engine revision, model and quantization, hardware, workload, baseline, and correctness checks in your [pull request][pulls].
- For the underlying JiuwenSwarm platform, see the [user guide](docs/README_EN.md). For AI4Research M1, see [architecture](docs/architecture/README.md) and [operations](deploy/m1/OPERATIONS.md).

## License

[Apache License 2.0](LICENSE) · [Third-party notices](OPEN_SOURCE_SOFTWARE_NOTICE.md)

Supply model weights separately and follow the relevant model licenses and regulations, including the EU AI Act where applicable.

[source]: https://github.com/Stellven/Inferece-Engine-SW-Factory/tree/M2/jiuwenswarm/factory
[m2]: https://github.com/Stellven/Inferece-Engine-SW-Factory/tree/M2
[intent]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/M2/jiuwenswarm/factory/intent_compiler.py
[ontology]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/M2/system-ontology/README.md
[planner]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/M2/docs/architecture/factory/PLANNER.md
[nodes]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/M2/docs/architecture/factory/NODE-CONTRACTS.md
[checks]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/M2/docs/architecture/factory/NODE-CHECKS.md
[lab]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/M2/docs/architecture/factory/LAB-MANAGER.md
[rsi]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/M2/packages/software-factory-rsi/README.md
[ccs]: https://github.com/Stellven/Inferece-Engine-SW-Factory/tree/M2/jiuwenswarm/factory/ccs
[kernel]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/M2/jiuwenswarm/factory/ccs/quantized_matmul_kernel/GUIDE.md
[pack]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/M2/jiuwenswarm/factory/ccs/weight_pack_compiler/METHOD.md
[prefill]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/M2/jiuwenswarm/factory/ccs/prefill_batch_sizing/METHOD.md
[contract]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/M2/jiuwenswarm/factory/contracts/muse-2bit-demo-r8-rev9.json
[task]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/M2/jiuwenswarm/factory/tasks/muse-2bit-demo-r8.json
[plan]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/M2/jiuwenswarm/factory/tasks/muse-2bit-demo-r8.plan.json
[demos]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/M2/docs/architecture/factory/DEMOS.md
[smoke]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/M2/scripts/factory/smoke_scheduler.py
[muse]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/167e1a25eb135dfb53bd54e7bae3ef24fe085067/docs/architecture/factory/EXAMPLE-MUSE-2BIT.md
[deepseek]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/167e1a25eb135dfb53bd54e7bae3ef24fe085067/ops/spark/demo-20261120/README.md
[sources]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/M2/docs/architecture/factory/REPOS.md
[deploy]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/M2/deploy/factory/README.md
[agent]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/M2/deploy/lab_agent/README.md
[architecture]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/M2/docs/architecture/factory/README.md
[tests]: https://github.com/Stellven/Inferece-Engine-SW-Factory/tree/M2/tests/factory
[pulls]: https://github.com/Stellven/Inferece-Engine-SW-Factory/pulls

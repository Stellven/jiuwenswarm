# `ifbench` — Inference Engine Benchmark & Profiling Suite (M2 Lab Integration)

`ifbench` (`v0.4.1`) is the reference benchmark, telemetry, and Nsight Systems profiling toolkit for DGX Spark inference engine evaluation. It uses Python 3.11+ standard library only and integrates with `jiuwenswarm`'s M2 Lab Manager / Lab Agent protocol (`factory.contract/2`, `factory.lab-task/1`, `factory.lab-report/1`).

## Contents

- `benchmarks/ifbench/` — Core `ifbench` package (`run.py`, `engine.py`, `benchmarks.py`, `telemetry.py`, `profile.py`, `proxy.py`, `requests.py`, `bundle.py`, `coverage.py`, `stats.py`, `routing.py`, `gguf_info.py`, `gpu_calibration.py`).
- `benchmarks/ifbench/data/` — Pinned prompt filler, token-probability prompts, and CUDA kernel operator-category map.
- `benchmarks/ifbench/configs/` — Portable compact and full-workload TOML templates.
- `benchmarks/ifbench/infer_check_launcher.py` — Optional live infer-check compatibility entry point; dependencies load only when invoked.
- `benchmarks/ifbench/lab_adapter.py` — Thin `CommandAdapter` bridge for `jiuwenswarm.factory.lab_agent`.
- `benchmarks/ifbench/examples/muse-nvfp4-baseline-lab-report-1.json` — Verified `factory.lab-report/1` sample generated from the 2026-11-26 Muse-Spark-Open-816B-A42B-NVFP4 single-Spark baseline run.
- `jiuwenswarm/factory/contracts/muse-nvfp4-spark-v2.json` — `factory.contract/2` contract for Muse NVFP4 on `spark-gb10`.

## Deployment and external tools

The repository includes scheduling, HTTP collection/proxying, telemetry parsing,
statistics, bundle verification, the M2 adapter, and Nsight trace analysis. These
modules require only Python 3.11+ standard library and remain importable with
`python -S`. Live Linux runs additionally require a model server, its checkpoint
and tokenizer, datasets, NVIDIA drivers, and the execution tools below. They are
not installed or bundled by importing ifbench. Offline analysis and conversion
do not require those tools or a GPU.

The historical versions below were verified in the local deployment records
`spark/SETUP-NOTES.md` and `spark/preflight.txt`; GPU calibration versions were
also recorded in `spark/runs/20261118T204925Z-calibrate/build/toolchain.log`.
These are the versions used for those recorded runs, not a claim that a fresh
machine has them installed. The recorded host used Python 3.12.3, CUDA 13.0
(`nvcc` 13.0.88), and CMake 3.28.3.

| External tool | Recorded version | Purpose and local check |
|---|---|---|
| llama-benchy | 0.4.0 | Full performance sweeps; `llama-benchy --help` |
| lm-eval, with api/ruler extras | 0.4.13 | GSM8K and full RULER; `lm-eval run --help` |
| infer-check | 0.2.6 | Determinism; `python -m benchmarks.ifbench.infer_check_launcher --help` |
| Nsight Systems (`nsys`) | Available and profile/export checked; numeric version not recorded in those two setup records | Separate profile pass; `nsys --version`, `nsys profile --help`, `nsys export --help` |
| pidstat (sysstat package) | Available; numeric version not recorded | CPU/process monitoring; `pidstat -V` |
| fio (optional) | 3.36, revision `624e263f6acb1563471a83601ce19dfb77ac5694` | Read-only storage calibration; `fio --version` (the I/O tool, not the Python Fiona CLI) |
| BabelStream (optional) | v5.0, revision `f6ae48de899408cf50c24079417dc71a03dbb5a8` | FP64 Triad bandwidth; `cuda-stream --help` |
| CUTLASS Profiler (optional) | v4.4.3, revision `b18df7d206c53394bcdbd71dca917fed0842e684` | Verified GEMM FLOP/s; `cutlass_profiler --help` |

On the target host, create a separate environment from the repository root:

```bash
python3 -m venv .venv-ifbench
. .venv-ifbench/bin/activate
python -m pip install 'llama-benchy==0.4.0' 'lm-eval[api,ruler]==0.4.13' 'infer-check==0.2.6'
python -m pip check
python -c 'from importlib.metadata import version; print({p: version(p) for p in ("llama-benchy", "lm-eval", "infer-check")})'
llama-benchy --help
lm-eval run --help
python -m benchmarks.ifbench.infer_check_launcher --help
```

For an offline host, prepare a wheelhouse and model/tokenizer/dataset caches on a
matching OS, CPU architecture and Python version first, then install with
`python -m pip install --no-index --find-links "$IFBENCH_WHEELHOUSE"` followed by
the same three pinned requirements. Full RULER/GSM8K still need their external
datasets in the cache; offline importability does not download them. Use the
same virtual environment for ifbench and its external Python CLIs.
The full template's llama-benchy command names a pinned public book URL. For a
network-isolated live run, provision that text and use a local text source
supported by the installed tool, checking its CLI before changing the template.
Offline bundle conversion and verification do not follow that URL.
For example, serve the pre-provisioned book with `python -m http.server 8090
--bind 127.0.0.1 --directory "$IFBENCH_CORPUS_DIR"` and change the template's
three `--book-url` arguments to `http://127.0.0.1:8090/1661.txt` before an
isolated live run. Keep the corpus bytes pinned; a different book changes the workload.

Install `pidstat` with the host's `sysstat` package, for example
`sudo apt-get install sysstat` on Ubuntu. Install Nsight Systems' Linux Arm SBSA
package appropriate for the target and driver, following NVIDIA's
[installation guide](https://docs.nvidia.com/nsight-systems/InstallationGuide/index.html),
then put `nsys` on `PATH` and record the actual `nsys --version`. Do not substitute
an unverified version for the missing historical version. `nvidia-smi` and
Linux `/proc` must be visible to the process collecting telemetry.

Optional calibration tools are installed separately. Ubuntu's `fio` package is
sufficient for exploratory runs; to reproduce the recorded version, build the
`fio-3.36` tag from the [fio repository](https://github.com/axboe/fio) with its
`libaio` development dependency, run `./configure` and `make`, then check
`./fio --version`. Confirm `fio --enghelp` lists `libaio`. The built-in storage
calibrator only reads the largest checkpoint shard (`--readonly --direct=1`).

For the recorded GB10 GPU targets, after making the CUDA compiler available on
`PATH`, build the pinned optional tools in an operator-selected directory:

```bash
git clone --depth 1 --branch v5.0 https://github.com/UoB-HPC/BabelStream.git
cmake -S BabelStream -B BabelStream/build -DMODEL=cuda \
  -DCMAKE_CUDA_COMPILER="$(command -v nvcc)" -DCUDA_ARCH=sm_121
cmake --build BabelStream/build --parallel 4
BabelStream/build/cuda-stream --help

git clone --depth 1 --branch v4.4.3 https://github.com/NVIDIA/cutlass.git
cmake -S cutlass -B cutlass/build -DCMAKE_BUILD_TYPE=Release \
  -DCUTLASS_NVCC_ARCHS=121a -DCUTLASS_LIBRARY_OPERATIONS=gemm,block_scaled_gemm \
  -DCUTLASS_ENABLE_CUBLAS=ON -DCUTLASS_UNITY_BUILD_ENABLED=ON
cmake --build cutlass/build --target cutlass_profiler --parallel 4
cutlass/build/tools/profiler/cutlass_profiler --help
```

These flags follow [BabelStream's CUDA build](https://github.com/UoB-HPC/BabelStream/tree/v5.0)
and [CUTLASS Profiler's build interface](https://docs.nvidia.com/cutlass/latest/media/docs/cpp/profiler.html),
with the architecture choices from the recorded GB10 build. They are target
specific; other GPUs require appropriate architectures. Supply executable paths
to `python -m benchmarks.ifbench calibrate --config "$IFBENCH_CONFIG" --gpu-only
--babelstream "$IFBENCH_BABELSTREAM" --cutlass-profiler "$IFBENCH_CUTLASS"`.

GPU calibration is self-contained on Linux. Each command starts in a separate
session/process group after five continuously idle minutes (at most 30 minutes
waiting). GPU compute-process queries run every two seconds; an unreadable
query, an external compute process, a command timeout (60 minutes), or a nonzero
exit aborts the calibration explicitly. Cleanup signals only the owned process
group. Each attempt preserves `command.log`, GPU query logs and a state receipt
under the chosen output directory. No external controller script or fixed
working directory is required. Run the guard on the main thread so it can handle
termination signals and stop its owned group. These checks are polling based and do not
replace scheduling an exclusive GPU window. Nsight Compute hardware counters
remain optional and permission dependent; absent counters stay unavailable.

## Choosing a portable workload

Bind the deployment's server, model and tokenizer through `IFBENCH_SERVER`,
`IFBENCH_MODEL` and `IFBENCH_TOKENIZER`; use absolute paths for the latter two.
The server may be an absolute executable path or a command on `PATH`. Templates
contain no operator home paths. `${ENV}` values must be set, `{package_dir}` and
`{data_dir}` resolve to the shipped code/data, and other relative input paths in
templates with `portable_paths = true` resolve from the configuration directory.
Resolved configuration is retained with each run for later analysis.

| Template and set | Intended workload |
|---|---|
| `configs/muse-nvfp4-compact.toml`, `compact` | Muse contract's reduced 512/32 x 3, GSM8K x 3, two frozen ~2K RULER tasks, infer-check 1 x 2, and token probabilities 2 x 16/top-5 |
| `configs/reference-full.toml`, `smoke` | Quick toolchain rehearsal; does not establish the Muse compact contract |
| `configs/reference-full.toml`, `baseline` / `baseline_short` | Larger reference workload and a shorter variant; different sample/context counts from compact |
| `profile` | Separate Nsight Systems execution; never supplies formal speed results |
| `probe` | Budget estimation only; never relabeled as a formal performance request |
| `configs/cache-retention.toml`, `cache_retention` | Opt-in single-slot prompt reuse, pressure and rewrite experiment |

From the repository root, after binding the three deployment variables:

```bash
export IFBENCH_CONFIG="$PWD/benchmarks/ifbench/configs/muse-nvfp4-compact.toml"
export IFBENCH_SET=compact
export IFBENCH_INFER_CHECK_TIMEOUT=600
python -m benchmarks.ifbench run --config "$IFBENCH_CONFIG" --set "$IFBENCH_SET" --out runs

# Use the larger template only when that workload/time budget is intended.
python -m benchmarks.ifbench run \
  --config benchmarks/ifbench/configs/reference-full.toml --set baseline_short --out runs
# Profile and probe are separate runs, using the selected configuration.
python -m benchmarks.ifbench run --config "$IFBENCH_CONFIG" --set profile --out runs
python -m benchmarks.ifbench run --config "$IFBENCH_CONFIG" --set probe --out runs
```

The infer-check launcher forwards CLI arguments, sets the HTTP timeout (default
600 seconds), and maps `reasoning_effort=minimal` to `low`. Missing request seeds
default to 1234 (override with `IFBENCH_INFER_CHECK_SEED`); an explicitly supplied
request seed is retained. Templates pass temperature zero through the tool's CLI.
It imports infer-check
and httpx only when executed, and works either as a module or a script path.
Missing optional dependencies fail explicitly. The compact runner freezes its
RULER input and isolates measured performance requests from warm-up traffic;
it does not manufacture missing memory, disconnect-recovery or profiler evidence.
The M2 adapter reports unavailable evidence in `not_run`.

`pack` includes the templates, compatibility entry point and pinned data in its
source tree; `verify` checks them against the bundle's checksum manifest. After
unpacking, the toolkit can run as `python -B -m ifbench` from the bundle's `source`
directory. Set deployment variables again on the receiving host. Models,
external executables, virtual environments and dataset caches are not copied.
`-B` avoids writing bytecode into the checksummed evidence tree; keep new run
output outside that tree as well.
The portable additions have offline regression coverage; the historical result
below is not a new run of these templates on Spark.

## Measuring prompt cache retention

Use a dedicated llama.cpp instance and a GGUF with an embedded tokenizer.
The example runs on CPU and binds to loopback at `127.0.0.2:5175`. It needs
no Lab Agent. From the repository root, set the two paths and run the set.

```bash
export IFBENCH_SERVER=/absolute/path/to/llama-server
export IFBENCH_MODEL=/absolute/path/to/model.gguf
python -m benchmarks.ifbench run \
  --config benchmarks/ifbench/configs/cache-retention.toml \
  --set cache_retention --out runs
```

The server must support `/props`, `/tokenize` and streamed `/v1/completions`
with token ID prompts. The template selects one slot, disables the separate
RAM prompt cache and chunk reuse, and uses raw token IDs without a chat
template. With `--no-server`, point the configuration at an idle, dedicated
endpoint. Requests replace slot 0's context. The local file hashes then
describe the declared configuration only. IFBench leaves process memory
unavailable and marks the external run non-comparable.

The versioned synthetic fixture runs one warm-up and five independent cases.
Each starts with the same 512-token prime with prefix reuse disabled. When the
server reports cache counters, the prime must have zero hits. All completions
have the same output budget and must return the digit `7`.

| Follow-up | What changes after the prime |
|---|---|
| `unrelated` | Different history with the same total input length and final question |
| `immediate` | The exact prime token IDs followed by the final question |
| `paused` | The same follow-up after a 12-second idle interval |
| `pressure` | Two unrelated requests occupy the same slot during the 12 seconds. The client waits out the remaining time. |
| `rewrite` | A short summary replaces the long history before the same final question |

Tune `prefix_tokens`, `pause_s`, `pressure_requests` and `max_tokens` under
`[cache_retention]`. Keep these fixed across comparisons. If traffic overruns
the interval by more than 50 ms, increase the pause for both cases and rerun.
An incomplete run retains its evidence and exits unsuccessfully. This set
always starts fresh and skips the normal speed probe.

Read `report.md` for the comparison and `report.json` for deltas and fixture
identity. The manifest pins the host, engine, checkpoint and settings.
`cache_retention.jsonl` records each request in order, including primes and
traffic. Match its sequence to `requests.jsonl` for raw token IDs, client
events and server counters. TTFT ends at the first nonempty generated text.
Total latency runs through stream completion. Peak RSS uses engine process
samples within that request and can be unavailable on short requests.

Full reuse requires reported hits covering the exact prime. Hits beyond the
common token prefix with the preceding request stay unattributed. A missing
counter leaves reuse unknown. A lower TTFT alone cannot establish a cache hit.
The pressure comparison measures same-slot replacement under these settings.
It does not establish the cause of eviction in a production cache.

## Running with M2 `lab-agent`

Start the M2 Lab Agent with `CommandAdapter` pointing at `benchmarks.ifbench.lab_adapter`:

```bash
# Live execution mode (runs ifbench on the Spark host)
export IFBENCH_CONFIG="$PWD/benchmarks/ifbench/configs/muse-nvfp4-compact.toml"
export IFBENCH_SET=compact
jiuwenswarm-factory lab-agent --profile spark-gb10 serve \
  --adapter command \
  --command "python -m benchmarks.ifbench.lab_adapter {package} {output} {payloads}"

# Offline conversion mode (ingests an already-verified ifbench bundle)
export IFBENCH_BUNDLE=/path/to/lab-agent-nvfp4-baseline
export IFBENCH_REV4_DIR=/path/to/rev4-offline
jiuwenswarm-factory lab-agent --profile spark-gb10 serve \
  --adapter command \
  --command "python -m benchmarks.ifbench.lab_adapter {package} {output} {payloads}"
```

`--bundle` / `IFBENCH_BUNDLE`, `--rev4` / `IFBENCH_REV4_DIR`, and live
`--config` / `IFBENCH_CONFIG` retain their single-arm behavior. A task declaring
multiple arms must bind each collected bundle explicitly:

```bash
python -m benchmarks.ifbench.lab_adapter package.json out payloads.json \
  --arm-bundle baseline=/path/to/baseline-bundle \
  --arm-bundle candidate=/path/to/candidate-bundle \
  --arm-rev4 baseline=/path/to/baseline-rev4 \
  --arm-rev4 candidate=/path/to/candidate-rev4

# The unchanged three-positional command also accepts JSON environment maps.
export IFBENCH_ARM_BUNDLES='{"baseline":"/path/to/baseline-bundle","candidate":"/path/to/candidate-bundle"}'
export IFBENCH_ARM_REV4_DIRS='{"baseline":"/path/to/baseline-rev4","candidate":"/path/to/candidate-rev4"}'
python -m benchmarks.ifbench.lab_adapter package.json out payloads.json
```

Use one input mode at a time; unset single-arm environment settings before using
the maps. Explicit per-arm CLI assignments override that arm's environment entry.
Unknown arms, duplicate CLI assignments, reused bundle/supplement paths, and
supplements without their own arm bundle fail explicitly. A supplied bundle that
cannot be read or fails its checksum manifest also fails explicitly. Small summary
bundles without `checksums.json` retain their existing support; their authenticity
must be established by the caller before ingestion.

If a requested arm has no bundle, its metrics and checks are absent, the report
is `partial`, and each affected test's `not_run.reason` identifies the missing arm.
Available arms retain their own values. A metric collected for another request is
also recorded as unavailable rather than relabeled. The JSON summary attachment
records the bundle and optional supplement paths, metrics and checks separately
under `arms`, plus `missing_arms`; single-arm summaries keep their original
top-level `metrics` and `checks` fields.

The curated `preflight/final-baseline-selection.json` takes precedence when
present. Without it, the adapter reads ordinary `ifbench pack` output from
`handoff.json`, each run's `report.json` and `requests.jsonl`. Both the handoff
entry and report must say `completed` and `comparable: true`; the handoff must
say `profiler_attached: false`, with no profiler in the manifest or report.
Only successful benchmark rows named `gsm8k_sample`, `ruler_sample` and
`infer_check_sample` supply the corresponding compact quality measurements.
Other benchmark names and score layouts do not establish those workloads.
The standard RULER result must include finite `selected_sample_match` scores
for both `niah_single_2` and `ruler_qa_hotpot`; unrelated task scores are ignored.

For `pp512_tg32`, a successful `pp512_tg32` or `llama_benchy*` benchmark must
provide a time window containing exactly three successful raw requests: each
has 512 input tokens and 32 output tokens, requests 32 tokens at temperature
zero, streams with the prompt cache disabled, and supplies matching engine
token counts and finite timing values. Requests must run sequentially.
Engine decode throughput is `sum(output_tokens - 1) / sum(predicted_ms / 1000)`;
E2E throughput is total output tokens divided by the time from first measured
send to last completion, including gaps. TTFT is the mean time to first text.
Per-request samples are retained separately from these aggregate values.

Budget probes, warm-ups, profiling, quality requests and token-probability
requests cannot replace the formal performance group. Missing or invalid
requests invalidate that group; repeats are never assembled across runs.
Multiple performance windows or repeated compact benchmark names are ambiguous
and remain `not_run`. Compact quality scores also require the tool's raw output
and a complete request window: three distinct GSM8K questions, the two frozen
RULER tasks with 1800–2306 observed input tokens each, or one identical
infer-check request repeated twice. Token limits, temperature, prompt caching,
natural completion and infer-check seed/reasoning settings must match the
contract. A successful tool exit or a matching benchmark name alone is
insufficient; incompatible full workloads remain `not_run` for this contract.
Standard-bundle coverage is accepted only when its
`evidence` names an eligible run's telemetry file, excluding diagnostic and
simulation records. Booleans, numeric strings, NaN and infinity are rejected
as measurements throughout extraction. Missing data is reported through
`not_run`, and requested prose sections describe the actual outcome, measured
arms, result/check counts and missing-test reasons.
`cold_load_seconds` additionally requires an explicit cold `L0.weight_load`
observation with matching seconds and telemetry evidence; warm or unknown
readiness is not a cold-load measurement. Offline `noise` and `compare` block
formal statistics if any input run is incomplete, not explicitly comparable,
or profiled. A blocked A/A file cannot supply comparison thresholds. Both
string and argv-list server commands are supported by A/A analysis.
An existing benchmark window containing warm-up or calibration requests in
addition to the three measured requests needs a curated selection or a separate
measured window. The fallback does not guess which extra requests to discard.

The adapter uses only the Python standard library and the local `ifbench` package.
Its supported contract is `muse-nvfp4-spark-v2`, with the documented draft compact
thresholds. Live adapter mode defaults to `--set compact`; full reference sets
remain standalone ifbench workloads, not measurements for this compact contract.
Other contract IDs are rejected before execution. A task's request list selects
the applicable compact workloads: each metric retains its actual request ID,
including when M2 `draft_task` lists all requests in one measurement test.

Supported file deliverables are `ifbench_summary.json` (extracted metrics by arm)
and `report.json` (the actual lab report body). Other names or formats, including
`samples.tar.gz`, fail before live execution. Raw numeric samples remain available
in report results; bundles retain their raw request files.

Live mode enforces the package's `lab_task.constraints.wall_clock_s` (default six
hours, matching M2), reserving up to 30 seconds for cleanup. Timeout fails the
command and stops owned engine/tool process groups and the telemetry sampler;
it does not produce a successful lab report. `--no-server` excludes the detected
external service PID from competition checks and never terminates that service.
Live deadline enforcement requires the Linux main thread. A shorter outer
CommandAdapter timeout must also be reflected in the package budget.

Curated and standard telemetry both require evidence from a completed,
comparable, unprofiled run in the bundle. Missing, foreign, simulated or diagnostic
evidence cannot satisfy a formal gate. A/A speed comparisons exclude probe data;
when `--min-top1` is set, missing token probabilities in any pair yield an
incomplete result.
Other contract IDs are rejected explicitly. General contract-driven extraction
and threshold evaluation are outside this adapter's current scope.

Before reporting, each arm's bundle must identify the requested executable
SHA256 (or container image ID) and the contract's exact checkpoint file hashes.
Attached subject payload bytes are rehashed. Release packages additionally need
matching bundle `release_digest`, release pack hashes, and any supplied admission
identity. Missing or mismatched identity fails explicitly; legacy bundles without
this metadata must be recollected or supplied with authentic collection-time
identity evidence, never filled from the requested package merely to pass checks.
New live runs record the launched executable SHA256 and supplied release digest.
Checksums establish file integrity; matching manifest identities are recorded
collection evidence, not cryptographic attestation of execution.

Memory coverage retains per-window observations and uses the minimum available
memory and maximum host/GPU memory across eligible windows. Simulation and
diagnostic observations cannot supply formal measurements, including curated
selection mode. `L1.failed_requests` counts all captured requests at run finish;
external tools without captured requests retain their separate benchmark outcomes.
Resumed benchmarks retain their original raw requests, timestamps and source run;
missing raw evidence prevents reuse. Malformed statistics files fail explicitly.

The standalone collectors and analysis modules intentionally avoid importing M2
labkit or Nsight helpers, preserving offline standard-library-only use and portable
bundles. The Lab adapter is the protocol boundary to M2.
M2's `CommandAdapter` admits an optional package `release` before invoking the
command; `LabAgent` then adds the corresponding `admission` receipt to the report.
No `lab_control` module is required. Offline conversion performs no model launch
or network access. Live mode only supplies measurements that the resulting bundle
actually contains; missing measurements remain `not_run`.

### Held-out quality evidence

Keep each managed IFBench run's `manifest.json`, `report.json`, `server.log`,
and the raw lm-eval `results_*.json` and `samples_gsm8k_*.jsonl` under
`bench/<benchmark>/`. Use the same held-out GSM8K documents, rendered prompts,
and strict-match settings on both arms. The compact three-question sample
exercises collection, and the gate can return inconclusive at a one percentage
point margin.

```bash
python3 -m benchmarks.ifbench quality-pins --run "$REFERENCE_RUN" \
  --benchmark gsm8k --pins "$REFERENCE_FILE_PINS"
python3 -m benchmarks.ifbench quality-evidence --plan "$QUALITY_PLAN" \
  --sources "$QUALITY_SOURCES" --out "$QUALITY_EVIDENCE"
```

The first command verifies the retained scores and emits `dataset_sha256`,
`scorer_sha256`, and ordered `case_ids` for the plan. The second writes
`reference` and `candidate` evidence for the Factory quality receipt and
retains the original perplexity logs beside it.

The sources JSON has one shared `corpus` path and `context` length, with an
optional `timeout` in seconds. Under `reference` and `candidate`, supply
`run`, `benchmark`, `release_path`, `arm_id`, `model`, `executable`,
`executable_sha256`, and a `pins` object with the trusted file SHA-256 values
`manifest`, `report`, `server_log`, `results`, `samples`, and `release`.
The release path points to its `document` and `digest` envelope. Use the
corresponding Lab build's `llama-perplexity` executable and runtime libraries.
The adapter handles native llama.cpp launches with one sealed GGUF and
reproduces supported runtime flags such as KV cache type and GPU offload.
It derives llama.cpp's scored token count from the logged chunk count and
context and requires that count to match `corpus_token_count` on both arms.
Retain the trusted raw artifact digests alongside the normalized evidence.

## Muse NVFP4 Single-Spark Baseline Summary (2026-11-26, Compact Sample)

- **Model**: `unsloth/Muse-Spark-Open-816B-A42B-NVFP4` (`fc6908f53c6882d4ec48fca5ba144e41d21e1f92`, lossless GGUF V3 container, 528.94 GB)
- **Engine**: `llama.cpp` `ba3c05f` + 3-arg Muse expert global-scale fix (`d166c044`)
- **Performance (3 × 512/32)**:
  - `engine_decode_tok_s`: **0.2289 tokens/s**
  - `e2e_output_tok_s`: **0.0642 tokens/s**
- **Quality & Stability**: GSM8K **3/3 (1.0)**, RULER **2/2 (1.0)**, infer-check determinism **1.0**, truncation **0/7 (0%)**, L2 disconnect recovery **pass**.
- **Bottleneck (separate Nsight Systems pass)**: GPU busy **1.56%–3.49%** (96.5%–98.4% idle waiting on SSD reads / CPU); physical SSD reads **~564–583 GB** per 512-token prefill and **~162–186 GB** per 32-token decode.
- **Telemetry coverage (rev4)**: 60 items (43 `ok`, 10 `unavailable`, 7 `not_applicable`). Required T3 counters for factory-generated engines: `M.expert_tier_share`, `L4.expert_selection`, `L3.step_phase_split`, `L5.fastpath_fallback_rate`.

## Validation

```bash
python -m pytest tests/unit/test_ifbench_lab_integration.py -v
```

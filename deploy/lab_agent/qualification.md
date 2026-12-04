# Spark qualification and image preparation

The Agent runs on the Spark. The Manager or the fixture receiver runs elsewhere and retrieves evidence over the control API. This document prepares one bounded experiment. The command that writes the request does not register a grant or contact the Agent.

## Factory mailbox token-evidence smoke

For an authorized, single ARM64 llama-server completion, the Manager first publishes the sealed request. On the target, the operator supplies a private JSON binding for that exact mailbox request. Use a regular binding file owned by the service user or root, readable by that service, with all group and other permissions cleared (for example, mode 0600).

| Binding fields | Required values |
| --- | --- |
| `request_id`, `package_sha256` | Published request ID and SHA-256 of the complete package encoded with `jiuwenswarm.factory.lab_mailbox.canonical(package).encode()`. The package authorizes the specific image, model, argv, limits and generation settings. |
| `hostname`, `device`, `lab` | Exact Spark hostname, operator-reserved GPU index and mailbox Lab identity. An optional `profile` overrides the legacy `spark-gb10` default. An optional `gpu_name` pins the device name. |
| `mailbox`, `token_file` | Manager's HTTPS endpoint or loopback HTTP tunnel, and a private file containing the Lab role token. Use the endpoint receiving this request. |
| `host_lock`, `state` | Existing absolute lock file shared by supervisors for the physical target and a durable, host-controlled state directory writable by the Agent. |
| `expires_at`, `total_s`, `max_release_bytes`, `mem_available_floor_bytes` | Expiration timestamp with timezone, positive execution seconds, transfer size ceiling and minimum available host bytes. The sealed task and contract can tighten these limits. |

The Spark service user needs its approved Docker daemon, NVIDIA runtime, accessible idle GPU, `nvidia-smi`, `tar`, and disk space for the release and evidence. The sealed image supplies its digest-bound engine, `curl`, `cat`, and `sha256sum`. The package must match the supported single-arm, single-request `tokens_present` workload, including one read-only GGUF mount, a loopback server, and positive CPU/memory limits with zero swap.

From the same checkout revision as the receiving Manager, run once using the binding path supplied by the operator.

```bash
python -m deploy.lab_agent.stories_worker --binding "$LAB_OPERATOR_BINDING"
```

The worker reads the port, prompt, sampling settings, output cap and model pin from the sealed input. It checks the mounted model and the running executable and captures the native completion response. Report publication can resume after interruption using the same state directory and binding. Reopening the request cannot extend its original execution deadline or launch an additional inference. To qualify the actual run, collect and export the receipt, JSON report, Markdown and raw token evidence from Manager storage as described in [the Lab Manager guide](../../docs/architecture/factory/LAB-MANAGER.md#retrieve-the-complete-technical-report).

## Read-only host evidence

Observed on the development host on 2026-11-30 using OS files, package metadata and tool version output. No GPU probe, container launch, image pull or build was used.

| Read-only source | Observed |
| --- | --- |
| Kernel/OS, DMI | aarch64, Ubuntu 24.04.5 LTS, Acer Veriton GN100 |
| Installed kernel module | NVIDIA aarch64 580.178.04 from `/proc/driver/nvidia/version` |
| Docker and toolkit packages | Docker CE 29.6.2, NVIDIA Container Toolkit 1.20.1-1. This account received permission denied reading the Docker API. Registration of the runtime and digest-pinned images remains unverified. |
| Native engine source | Local llama.cpp HEAD `ba3c05f71da85cd0439e84ba42b0478b24d5db16` had working-tree changes. This source ID alone cannot identify the effective build. |
| Small model on local disk | Qwen2.5-1.5B-Instruct Q8_0 GGUF, 1,894,532,128 bytes. Tokenizer directory has tokenizer/config JSON, merges and vocabulary. No new model-byte validation was performed here. |
| Host profiler commands | Nsight Systems 2025.3.2.474 and Nsight Compute 2025.3.1.0. Kernel `RmProfilingAdminOnly: 1` restricts performance counters. There was no counter or capture probe. |
| Host benchmark environment | Installed metadata in the existing ifbench environment reported llama-benchy 0.4.0, lm_eval 0.4.13, infer-check 0.2.6 and tokenizers 0.23.3. Container tool identity requires independent verification. |

Verify local facts before installation with `uname -m`, `cat /proc/driver/nvidia/version`, `dpkg-query -W docker-ce nvidia-container-toolkit`, and the configured Agent doctor. On the examined host the kernel proc GPU product name is Unknown. A GB10-qualified run requires the approved execution-time GPU identity check to actually return NVIDIA GB10. NVIDIA documents the ARM64 and shared-memory architecture. The upstream llama.cpp container matrix varies with the exact backend and release. Require inspection of the exact Linux/ARM64 image and its build provenance. [NVIDIA DGX Spark platform](https://docs.nvidia.com/dgx/dgx-spark-porting-guide/latest/overview.html) · [llama.cpp container documentation](https://github.com/ggml-org/llama.cpp/blob/master/docs/docker.md)

## Prepare the images only during an approved setup window

The Agent and fixture receiver use the Python standard library. The client has a separate dependency lock, `deploy/lab_agent/client-arm64-py312.lock`, for CPython 3.12 on Linux ARM64. On 2026-12-01 all 55 pinned wheels downloaded with matching hashes and installed offline into an empty virtual environment on the Spark host. `pip check` passed. The native llama-benchy and infer-check client tests passed against controlled responses, alongside the GSM8K scoring and data tests. The Docker base image, final client image, engine image, and profiler image still require execution under the intended service identity. [llama-benchy 0.4.0](https://pypi.org/project/llama-benchy/0.4.0/) · [Upstream progress event format](https://github.com/eugr/llama-benchy/blob/main/docs/progress-schema.md)

On an approved Linux/ARM64 preparation machine compatible with Ubuntu 24.04 and CPython 3.12, start in the repository root. Set `CLIENT_BASE` to a verified, allowlisted `registry/path@sha256:...` base with Python 3.12, venv/ensurepip, and /bin/sleep. The operator supplies a real destination tag in `CLIENT_TAG`. The temporary build context keeps local credentials out of the image.

```bash
set -eu
: "${CLIENT_BASE:?set approved base digest}" "${CLIENT_TAG:?set destination tag}"
case "$CLIENT_BASE" in *@sha256:*) ;; *) exit 2 ;; esac
client_context=$(mktemp -d)
cp deploy/lab_agent/Dockerfile.client deploy/lab_agent/client-arm64-py312.lock deploy/lab_agent/workload_client.py jiuwenswarm/lab_agent/gsm8k.py "$client_context/"
python3.12 -m pip download --only-binary=:all: --require-hashes \
    -r "$client_context/client-arm64-py312.lock" -d "$client_context/wheelhouse"
docker build --platform linux/arm64 --network=none --pull=false --build-arg "CLIENT_BASE=$CLIENT_BASE" \
    -t "$CLIENT_TAG" -f "$client_context/Dockerfile.client" "$client_context"
```

The image promotion owner must publish or distribute the resulting image through the approved registry, verify it and provide its immutable RepoDigest. A local image ID or mutable tag cannot satisfy admission. Engine and diagnostic images must already carry the selected qualified llama.cpp build, model architecture support, `llama-server` on PATH, `/bin/sleep`, shell and coreutils; the profiler variant must additionally carry a compatible `nsys`. Select an upstream or private Linux/ARM64 engine build with independently checked sources, compiler, driver and CUDA configuration. Its exact llama.cpp commit must match `org.jiuwenswarm.lab.engine-revision`; record patch/build provenance with the package and use the exact image digest. For the diagnostic image also bind `org.jiuwenswarm.lab.nsys-version` to the verified profiler version. The client build sets `org.jiuwenswarm.lab.client-version=1`. Supply the actual image digests to the operator profile and provision them into the local Docker cache during a separately permitted window. Workload containers use `--pull=never`.

Keep the same engine binary/configuration in both engine images for comparisons. Optional CUDA performance-counter access depends on installed policy. This Agent does not relax kernel settings, grant SYS_ADMIN or run privileged containers for profiling. [NVIDIA Container Toolkit Docker setup](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html) · [NVIDIA profiler permission guidance](https://developer.nvidia.com/ERR_NVGPUCTRPERM)

## Materialize the exact small-model proposal

1. The data owner supplies `model.json`, `tokenizer.json`, `chat_template.json`, and `corpus.json` in a manifest directory. See `examples/` for field shapes. Record upstream revision and actual ordered per-file hashes. Include ordered corpus sample IDs/split/membership and exclusions. For a template extracted from tokenizer configuration, record parent/source/config/runtime digests and a reproducible extraction rule. Place the approved plain files under the configured staging source with the manifest's exact leaf filenames. This version does no archive extraction. Model and tokenizer files are local read-only assets during execution.
2. The operator reserves a **separate** staging window with SSD space and bytes/time for verifying and publishing those files. Use the `stage` operation once per manifest. No asset staging occurs at scoring time. Source reads and verification can warm file caches; record the resulting state in any comparison. Do not flush shared caches.
3. Prepare authoritative contract and package bytes, the operator profile, unique request/attempt/idempotency identities and an intended grant ID. Use the following proposal builder. It hashes the supplied contract and package files; the operator must inspect them and the exact generated plan together before issuing approval. A changed case, set, budget, code/policy digest or arm identity requires a new approval.

```bash
python3 -m deploy.lab_agent.prepare_qualification \
  --profile "$OPERATOR_PROFILE" --manifests "$MANIFEST_DIR" \
  --contract "$CONTRACT_FILE" --package "$PACKAGE_FILE" \
  --request-id "$REQUEST_ID" --attempt-id "$ATTEMPT_ID" --grant-id "$GRANT_ID" \
  --out qualification-request.json
```

The fixed proposal contains one Qwen arm and three mandatory cases in order. First the unprofiled engine answers “The capital of France is” with one generated token and the frozen expected raw text “ Paris” (including the leading space). A mismatch must be reported. Then llama-benchy runs one 128-prompt-token / 16-generated-token speed case, depth zero, concurrency one, on the pinned text corpus and tokenizer. The final case captures a separate engine-side Nsight Systems trace for the one-token smoke input using a second engine launch. These speed and diagnostic workloads differ. They cannot yield an estimate of profiler overhead.

The proposed budget is 600 s total, 120 s queue, 120 s startup, 90 s per ordinary case, 120 s diagnostic, 30 s cleanup, 120 s transfer and 30 s reserved for the staging field; asset ingestion itself needs separate staging authorization. The minimum available host memory is 16 GiB, retained evidence cap 512 MiB, and scratch cap 1 GiB. The frozen profile also binds the device, engine/client/profiler digests, CPU, container memory, PID, log and stop limits. The operator may reject the proposal. The server must not silently downsize it.

4. The authorized operator grants the displayed exact request digest under `GRANT_ID`, target, validity window, and existing profile limits using the separate host-controlled policy process. Start or reload the Agent in an approved window as required for policy changes. The client cannot create that grant. Confirm doctor/capabilities and local staging before submission. Pass the request using the control credential to `python3 -m jiuwenswarm.lab_agent --port "$LOCAL_PORT" --token-file "$CONTROL_TOKEN_FILE" submit qualification-request.json`. Follow the service runbook for status, export, receiver verification and receipt. Validate actual responses, actual token counts, Nsight GPU activity, sample provenance, cleanup state and readiness; archive any partial report. For a second run, obtain a new exact grant/identity. No live authorization, image pull/build or GPU experiment was exercised while preparing this runbook.

## Additional adapter gates

| Capability | Existing input observed | What to close before advertising the adapter |
|---|---|---|
| GSM8K | The implemented `openai-exact-0shot-1` adapter uses the original OpenAI test JSONL and exact numeric-marker scorer. Source identity and per-example scoring have CPU coverage. A separate local Hugging Face Parquet snapshot is a different representation. | Stage and verify the canonical split and selected rows, enable this exact adapter revision on a verified client image, supply the fixed threshold/model/budgets and obtain operator approval. No live Docker GSM8K result has been qualified. |
| RULER | lm_eval 0.4.13 contains the generator and scorer. The local `baber/paul_graham_essays` snapshot `792d672b77d1a67720f7e9820d646358fc18792e` has an `essays.parquet` verified as SHA-256 `825448033be010042ffd6fc77c32bbcab61f2ef63196f0fc4bfbf5b388a1660e`. The installed Hotpot loader names `namlh2004/hotpotqa@7e54db4656209750ff487f6fdf8e39a66dba136b/hotpot_dev_distractor_v1.json`. Historic ifbench configuration on this host references `niah_single_2` and `ruler_qa_hotpot` with 4,096 and 16,384 context lengths. | Verify Hotpot bytes and stage frozen generated tasks for both source corpora. Pin the generator, scorer, tokenizer, seed, expected answers, input lengths and ordered membership. Supply pinned evaluator/image, fixed context-aware engine and budgets, and verify samples for each requested context. The current Docker engine is configured for 8,192 context, so a 16,384 request would require an explicit capability revision. |
| infer-check | Host package metadata identifies 0.2.6; existing native configuration uses its `determinism` runner and OpenAI-compatible backend. | The optional adapter requires an approved image bearing the matched infer-check version label, a frozen prompt, repeat/decoding limits and all responses present. Verify the image/output protocol and obtain an exact-run grant. No live Docker determinism run has been qualified. |
| Paired token probabilities | The host has candidate text prompts. | Supply two independently pinned arms, tokenizer-alignment policy, tolerance/scorer and raw comparable probabilities. Current Agent supports one engine arm per attempt. |
| Nsight Compute | Host CLI 2025.3.1.0 exists; performance counters are restricted. | An operator-authorized counter-access context, supported target GPU/driver and a registered bounded diagnostic adapter are required. None was probed or enabled. |


## Prepare a GSM8K case for a separate operator decision

This version implements a fixed zero-shot plain completion against the original 1,319-row OpenAI test split. It uses the first numeric marker following `#### `, removes comma separators and compares the resulting strings exactly. This protocol has its own version. The prompt asks for the numeric marker, contains no demonstration, and never includes the reference answer. Retained evidence includes the actual request, raw model response, reference row and extracted score per selected example. The receiver independently checks each row identity and score, then recomputes mean accuracy and the requested threshold verdict. [Original split and source revision](https://github.com/openai/grade-school-math/blob/3101c7d5072418e28b9008a6636bde82a006892c/grade_school_math/data/test.jsonl) · [Upstream answer extraction](https://github.com/openai/grade-school-math/blob/3101c7d5072418e28b9008a6636bde82a006892c/grade_school_math/dataset.py)

On the preparation machine the data owner supplies the original `test.jsonl` from this revision. Its size is 749,738 bytes and its SHA-256 is `3730d312f6e3440559ace48831e51066acaca737f6eabec99bccb9e4b3c39d14`. The helper verifies all split bytes and produces an ordered case and asset manifest. The example requests rows 0 and 1, up to 128 generated tokens each and a required minimum of one correct answer in two.

```bash
python3 -m deploy.lab_agent.prepare_gsm8k --test-jsonl "$DATA_DIR/test.jsonl" \
  --indices 0 1 --max-tokens 128 --min-accuracy 0.5 --arm "$ARM_ID" \
  --creator "$DATA_OWNER" --retrieved-at "$SOURCE_RETRIEVED_AT_UTC" --out-dir gsm8k-proposal
```

Stage `gsm8k-proposal/manifest.json` using the operator staging budget. The Manager includes the generated case in a separately approved request and locks its threshold, generation budget, row identities, contract and package. The operator must allow `gsm8k: openai-exact-0shot-1` and verify the image digest bearing the matching client capability label. Keep the ordinary accuracy pass separate from diagnostics. Different shot counts, splits, chat templates, extraction rules, or the full lm-evaluation-harness task are different protocols. This adapter supports 1–32 selected test rows per case and a maximum of 512 generated tokens per row.

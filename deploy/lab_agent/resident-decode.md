# Resident llama.cpp decode screening on Spark GB10

Use this opt-in Lab Client mode to compare standard and flash attention in one admitted CUDA build. Each job uses one physical GB10 and one GGUF for a decoder-only transformer. The worker loads the model once and visits standard, flash, flash, standard (ABBA) for each context and round. Every visit creates a fresh llama.cpp context and checks that KV is empty. It observes the CUDA attention operations on every synchronized decode step. A missing operation, fallback kernel or failed reset invalidates the comparison.

For different images, builds, weight layouts, or switches outside this pair, use the usual [isolated A/B methodology](../../jiuwenswarm/factory/ccs/methodology_ab/AB.md) and its ordinary contract. Unsupported selections return `RESIDENT_INELIGIBLE`. No automatic fallback spends additional GPU launches.

## Prepare the image as the operator

Use a clean build directory, a local Spark runtime with the existing ARM64, CUDA 13 and SM121 target labels, Python 3.11+ at `/usr/bin/python3`, and matched llama.cpp headers and shared libraries. The tested source revision is `ba3c05f`. Set `SRC` to the source tree, `LIB` to the build output directory, `CUDA_HOME` to the CUDA toolkit, `BASE` to the pinned runtime image, and `TAG` to a fresh local tag. From the repository root run

```bash
set -euo pipefail
stage=$(mktemp -d)
c++ -O2 -std=c++17 -Wall -Wextra -Werror \
  -I"$SRC/include" -I"$SRC/ggml/include" -I"$SRC/vendor" -I"$CUDA_HOME/include" \
  deploy/lab_agent/resident_llama.cpp -L"$LIB" -L"$CUDA_HOME/lib64" \
  -lllama -lggml -lggml-base -lcudart -o "$stage/resident-llama"
cp -L "$LIB"/{libllama,libggml,libggml-cpu,libggml-base,libggml-cuda}.so.0 "$stage/"
driver_sha=$(sha256sum "$stage/resident-llama" | cut -d' ' -f1)
docker build --pull=false --network=none -f deploy/lab_agent/Dockerfile.resident \
  --build-arg BASE="$BASE" --build-arg DRIVER_SHA256="$driver_sha" -t "$TAG" "$stage"
docker image inspect "$TAG" --format '{{.Id}}'
echo "$driver_sha"
nvidia-smi --query-gpu=uuid --format=csv,noheader
```

Retain the successful build receipt and build log for the resulting image in the task's Factory Store. Both image inputs must name that same successful build and local immutable image. An image tag alone cannot authorize execution. The packaged image advertises the version and binary digest. The Manager checks both labels and the worker verifies the executable bytes before launch.

If the operator build already belongs to another task, link it after creating the screening task. Keep the provenance in the Store and send only the three image fields that the Lab Client accepts.

```python
from jiuwenswarm.factory.manager import import_baseline_build

linked = import_baseline_build(manager, task_id, source_task, source_attempt)
image = {key: linked[key] for key in ("tag", "id", "build_attempt_id")}
```

Use a local tag resolving to the same immutable image ID if the historical build has no recorded tag.

## Pin a dedicated screening contract

Create a format-1 contract with the following shape. Replace the placeholders with actual digests, the device UUID, absolute model path and byte size. Choose the variation limit and budget before measuring. These example values reproduce the [local test workload](../../docs/code/Missions/M2-LAB-SCREENING/RESIDENT-285/gb10.json).

```json
{
  "contract_id": "gb10-attention",
  "version": 1,
  "tolerance": "byte-identical stdout",
  "scope": "GB10 attention screening",
  "model": {"path": "/path/to/model.gguf", "size": 1894532128, "sha256": "<weights-sha256>"},
  "workload": {
    "tool": "llama-resident",
    "contexts": [
      {"id": "short", "prompt": "The capital of France is", "n_ctx": 512, "n_predict": 32},
      {"id": "long", "prompt": "Complete the sequence of integers: 1, 2, 3, 4, 5,", "n_ctx": 1024, "n_predict": 32}
    ]
  },
  "extensions": {
    "factory.resident-comparison": {
      "version": "llama-flash-v1",
      "purpose": "fast_screening",
      "image_id": "sha256:<image-id>",
      "driver_sha256": "<driver-sha256>",
      "gpu_uuid": "GPU-<uuid>",
      "max_variation": 0.25,
      "rounds": 1,
      "time_budget_s": 120
    }
  }
}
```

Set the task target to `spark-gb10`, its contract ID to the file path, and `constraints.contract_sha256` to the exact file SHA-256. The Manager allows 1–8 unique contexts, 32–8192 context slots, 2–128 predicted tokens, 1–10 rounds, a budget of 1–3600 seconds and a positive variation limit up to 1. The tokenized prompt plus decode steps must fit. The job queue reserves an additional 60 seconds for cleanup.

To require the [#284 decode screen](https://github.com/Stellven/Inferece-Engine-SW-Factory/issues/284), add `"decode_screen": {"task_id": "...", "request_id": "labreq-..."}` inside the policy before pinning it. The Manager replays the retained report and attachments at admission, on each retry and before a terminal result can pass screening. The candidate image, weight digest, explicit context size and every selected request ID, prompt and prediction count must match. The screen can cover additional requests. One prior screen covers a single context size, so split the example into separate contracts when enabling this option. Use an image that also includes the compatible gated llama-server required by #284. This prerequisite checks that image and workload. The resident driver independently verifies the actual standard and flash CUDA operations. If the verifier from [#391](https://github.com/Stellven/Inferece-Engine-SW-Factory/pull/391) or its evidence is unavailable, the requested check blocks submission. Without this field the local output and stability checks still apply.

## Submit and read the comparison

The Scheduler selects the advertised pair. It supplies no executable, environment overrides, timing policy or GPU controls. The following Python example uses the same Manager operation as `lab_client.ab_submit`. Supply the task's Manager, task ID and retained image reference `image` with `tag`, `id` and `build_attempt_id`.

```python
from jiuwenswarm.factory import lab_runner, resident_ab

pair = resident_ab.advertised(lab_runner.inspect_image(image["id"]))
if pair is None:
    raise ValueError("Use the ordinary isolated A/B workflow for this image")
inputs = dict(base_image=image, candidate_image=image, base_env={}, candidate_env={},
              component="llama.flash_attention", rounds=1)
job = manager.ab_submit(task_id, **inputs, resident_comparison=pair, idem_key="resident-1")
run = job["attempt_id"]
# After jobq finishes, collect the terminal receipt using the same attempt ID.
result = manager.ab_result(run)
```

For a matched load-per-visit control, submit separately with `resident_comparison=dict(pair, mode="isolated")` and a new idempotency key. This option launches a fresh container for each ABBA visit using the same driver, prompts and gates. The example costs eight launches. Both modes produce screening evidence only. Ordinary A/B requests without the extension keep their existing scoring rules and receipts.

Read `result["ab_result"]["resident_comparison"]` after completion. The Store retains the attempt manifest and `process-*/stdout.log` with the launch binding, model load, token IDs, per-token samples, observed operation counts, graph rebuilds and completion. Each process warms each used kernel once on disposable state. The first output token comes from prefill, so 32 output tokens yield 31 timed decode steps. Per-arm variation is the range of visit means divided by their mean. All visits for a context must produce identical greedy tokens.

`elapsed_ms` includes host verification, launches, driver work and teardown, excluding queue wait. `total_ms` sums driver time, including warm-ups. `load_ms` sums weight loads. The per-context speedup is the ratio of standard to flash mean decode times. Keep turnaround comparisons separate from kernel timing.

Only `screening_pass` can inform a shortlist. A mismatch or excessive variation retains diagnostic timings under `inconclusive`. Cancellation, timeout, overlap, failed switches and incomplete evidence cannot qualify. After a terminal result, use `manager.jobs.retry(run, "resident-retry-1")` with a new key. The Manager checks the original contract, build, image, and any pinned decode screen again. A retry preserves the earlier attempt and records its parent before queue submission. If a check fails, restore the missing evidence or submit an independently authorized new experiment. The Manager can retry cleanup for an interrupted recorder without changing the sealed measurements. Submit shortlisted work to the independent acceptance benchmark. Neither screening mode can register an independent baseline, accept a component, promote a candidate or satisfy `acceptance_validation`.

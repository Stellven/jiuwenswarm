# Spark Agent implementation and verification record

## CPU container boundary on 2026-12-01

On `gn100-730a`, the working tree on `AI4Research-Main` at base `141c1c401138` passed 124 Lab Agent tests. The standalone opt-in real Docker test was the one skip. The run included the pinned native benchmark clients, the verified GSM8K split and Muk's factory source at `b05166d03d80e81a90c6c536c38452fec88bd74f`. Separately, 17 upstream Muk HTTP and release tests passed. The following command ran the full Agent suite on this host. The temporary dataset path held the original test split with SHA-256 `3730d312f6e3440559ace48831e51066acaca737f6eabec99bccb9e4b3c39d14`.

```bash
PYTHON=/tmp/jiuwen-m2-lab-verify/bin/python \
PYTHONPATH=/home/tpc_ws_001/ifbench/.venv/lib/python3.12/site-packages \
GSM8K_TEST_JSONL=/tmp/tmp.NpRRkgEkCe/test.jsonl \
deploy/lab_agent/test_muk_integration.sh --all
```

Two retained fixture attempts ran the actual service and Manager over authenticated loopback HTTP with an injected Docker CLI. The Manager accepted eight attachments per attempt. The mounted output, sealed Agent copy and copy in Manager storage all contained the same 23 bytes, SHA-256 `96f2b62b4c50035262433745a45b0c6e8106cb3af6f733f9bf9c1e401971fd8d`. Both simulated containers and both real temporary scratch directories were removed. Tests separately exercised missing output, exit failure, timeout, active cancellation over HTTP, delivery outages, lost replies, quarantine on uncertain removal and recovery across two crashes. Manager custody of a failed attempt preserves that attempt's outcome.

The Spark host reported Linux aarch64. Docker was active and its 29.6.2 client used the default context. Both the version handshake and image inventory were denied on the local `root:docker` socket (0660) for `tpc_ws_001`. The template's `spark-lab` account and installed `spark-agent.service` were absent. Daemon API and local image availability therefore remain unknown under a deployed service identity. The real Docker lifecycle, NVIDIA container runtime and GPU benchmarks have separate qualification requirements. [Probe commands and prerequisites](docker.md#qualify-the-agent-docker-and-mailbox-together)

## 2026-11-30 baseline

Reviewed on 2026-11-30 on the Linux ARM64 development host. The base was `AI4Research-Main` at `141c1c401138`. No live GPU inference, profiling, image build, image pull, real SSH connection, or system-service installation took place. The previously present standalone Agent prototype and its tests were preserved. All sessions below used this checkout as their working directory.

## Verified factory mailbox handoff

The assembled Spark Agent and pinned Muk factory runtime passed 97 Lab tests, including nine real loopback HTTP mailbox integrations. Four optional tests were skipped in this Python environment (the official GSM8K split, two pinned native clients and the opt-in disposable Docker test). A passing prediction, a failing prediction, cancellation, restart, lost responses and rejected custody acknowledgements were exercised. The Manager, mailbox, Spark journal, report storage and custody checks were real. Image inspection and model execution used fixtures. [Reproduce the mailbox tests](factory.md)

## Earlier standalone Agent results

| Check | Result |
|---|---|
| Agent suite with pinned native tools, verified official GSM8K split and schema validator | **80 passed, 1 skipped** in 5.707 s. The sole skip was the operator-only disposable CPU Docker test. All 81 test methods were discovered. |
| Same Agent suite under the development pytest environment without the optional data and native packages | **77 passed, 4 skipped, 31 subtests passed**. The four skips were the official GSM8K byte check, two native client integration tests, and the CPU Docker test. This is an overlapping suite. |
| Separate research regression suite across measurement, scheduler, run evidence, comparisons and evidence binding | **57 passed, 4 failed**. One finite-run evidence test required unavailable pinned OpenJiuwen commit `9e3390195a9ea15235b2b5f7412cb2aa440622cc`. Three scheduler variants timed out waiting for their native owner boundary. All four failures reproduced in a separate pristine `git archive HEAD` tree with the same interpreter. |
| Production protocol exercised with a synthetic executor | Two independent fixture attempts completed, returned verifiable bytes and were acknowledged. Redelivering the original request did not repeat it. A separately tested incorrect model response produced a failed check and a valid, verifiable report eligible for custody ACK. |
| Linux supervisor sample | 27.09 MiB idle peak sampled RSS, 0.00 observed CPU-s over 25 samples. 27.94 MiB fixture-active peak sampled RSS, 0.02 observed CPU-s over 41 samples. Same subprocess; 10 ms cadence; active fixture wrote 8 MiB of synthetic data. CPU comes from kernel ticks. These figures exclude external workloads and do not measure production Docker/GPU overhead. |
| Packaging and readiness | Golden request, policy, report, manifest and ACK reproduced. Ruff undefined/unused-name checks and SSH helper shell syntax passed. The supplied operator template reported `ready: false`, `missing approved digest-pinned engine_image`, and `gpu_probe_performed: false`. |

## Capability status

| Capability | Implemented and exercised | Remaining qualification |
|---|---|---|
| Approved request through durable receipt | Real loopback API, three roles, policy digest and expiry, persistent reservations, deduplication, event replay, cancellation, range export, independent scoring and evidence custody ACK | Deployed two-host SSH, production Manager transactions and policy provisioning |
| Bounded llama-server smoke | Fixed completion request, raw output, token/latency fields, pass/fail exact text; synthetic HTTP/output evidence | Real engine image, local assets, authorized Spark execution |
| llama-benchy 0.4.0 | Actual installed package invoked with fixture transport/timing; native output parsed, cross-checked and separated from profiling | Approved local images and official speed run with real engine samples |
| infer-check 0.2.6 | Actual installed TestRunner and HTTP backend with isolated responses; missing repeats and inconsistent scores rejected | Verify image, frozen prompt and decoding limits, then qualify on Spark |
| GSM8K | Zero-shot 1–32 selected questions, original split and documented answer-extraction rule, deterministic per-example checks and threshold; actual split bytes verified | Approved selected rows, threshold, model, client digest and live budget. This protocol has a distinct version from lm-evaluation-harness. |
| Nsight Systems | Separate diagnostic engine path, bounded capture/transfer, trace header/metadata validation and positive CUDA-kernel requirement | Real trace under the selected driver, engine and profiler image, with authorized resource window |
| RULER | Capability explicitly unavailable. Seeded generated membership, verified scenario bundles and evaluator integration are outstanding. | Bind corpus and evaluator, stage the Hotpot assets, and qualify requested context lengths. The 16,384-token request exceeds the configured 8,192. |
| Token probability comparison and Nsight Compute | Both advertised unavailable | Paired identities, tokenizer alignment and scoring contract for the former. Registered diagnostic, compatible GPU and permitted hardware counters for the latter. |

The tests cover invalid feature/grant combinations, duplicate/conflicting submission, ownership generations, crash gaps around creates/starts and final seal, loss of journal/spool identity, cache pinning and mutation, SQLite migration/backup/restore, failed cleanup and quarantine. Negative controls exercise unrelated Docker IDs, privileged/widened or unexpected mounts, bounded commands and partial results. Socket disconnects, byte-range retries, transaction rollback, lost receipt replies, receiver process death during re-scoring, and post-ACK retirement were exercised. Docker lifecycle tests used controlled subprocess/inspection responses. A command or a simulated inspect result cannot establish which settings the live daemon actually enforces.

## Commands used

From the repository root, the test harness used these existing interpreters. For the native run, `GSM8K_TEST_JSONL` named a temporary copy of the official test split after verifying its exact SHA-256. The extra system Python path supplied the test-only JSON Schema validator absent from the native benchmarking environment. No product dependency was installed into either interpreter.

```bash
export PYTHONDONTWRITEBYTECODE=1
PYTEST_PY=/tmp/jiuwen-m2-lab-verify/bin/python
NATIVE_PY=/home/tpc_ws_001/ifbench/.venv/bin/python
"$PYTEST_PY" -m pytest -o addopts='' -p no:cacheprovider -q -rs tests/unit_tests/lab_agent
GSM8K_TEST_JSONL="$DATA_DIR/test.jsonl" "$NATIVE_PY" -B \
  -c "import sys,runpy; sys.path.append('/usr/lib/python3/dist-packages'); runpy.run_module('unittest',run_name='__main__')" \
  discover -s tests/unit_tests/lab_agent -v
"$PYTEST_PY" -m pytest -o addopts='' -p no:cacheprovider -q -rs \
  tests/unit_tests/research/{test_measurement,test_run_evidence,test_scheduler,test_target_comparisons,test_verifier_evidence_binding}.py
python3 -B -m deploy.lab_agent.offline_demo "$(mktemp -d)/fixture"
python3 -B -m jiuwenswarm.lab_agent --config deploy/lab_agent/operator.template.json doctor
sh -n deploy/lab_agent/ssh-forward
```

For the baseline comparison, `git archive HEAD` was extracted to a fresh temporary directory. The failing selectors were `test_run_evidence.py::test_finite_run_bundle_retains_original_qualification_and_omitted_stage_reasons` and `test_scheduler.py::test_scheduler_does_not_publish_start_before_awaited_owner_boundary` with the `allow`, `refuse` and `cancel` parameters.

The operator-only CPU container command is in [the Docker runbook](docker.md). The smallest proposed GPU case uses Qwen2.5-1.5B Q8_0, smoke, a 128/16 single-run unprofiled speed case and a separate Nsight Systems engine, with two engine starts, 600 s total, 16 GiB minimum available host memory, 512 MiB evidence and 1 GiB scratch. It requires verified staged assets, exact image digests, a target reservation and an independently approved exact request. [Qualification preparation](qualification.md)

## Files from the original standalone Agent checkpoint

The following paths are relative to the repository root. The three previously present files were `jiuwenswarm/lab_agent/agent.py`, `jiuwenswarm/lab_agent/__init__.py` and `tests/unit_tests/lab_agent/test_agent.py`.

```text
deploy/lab_agent/Dockerfile.client
deploy/lab_agent/README.md
deploy/lab_agent/client-arm64-py312.lock
deploy/lab_agent/docker.md
deploy/lab_agent/examples/ack.json
deploy/lab_agent/examples/chat_template.json
deploy/lab_agent/examples/corpus.json
deploy/lab_agent/examples/fixture-contract.json
deploy/lab_agent/examples/fixture-package.json
deploy/lab_agent/examples/inputs/chat-template.txt
deploy/lab_agent/examples/inputs/empty-commit.txt
deploy/lab_agent/examples/inputs/empty-image-config.json
deploy/lab_agent/examples/inputs/empty-image-manifest.json
deploy/lab_agent/examples/inputs/example-prompts.jsonl
deploy/lab_agent/examples/inputs/fixture-model.txt
deploy/lab_agent/examples/inputs/tokenizer.json
deploy/lab_agent/examples/make_fixture.py
deploy/lab_agent/examples/make_results.py
deploy/lab_agent/examples/manifest.json
deploy/lab_agent/examples/model.json
deploy/lab_agent/examples/policy.json
deploy/lab_agent/examples/report.json
deploy/lab_agent/examples/request.json
deploy/lab_agent/examples/tokenizer.json
deploy/lab_agent/factory.md
deploy/lab_agent/offline_demo.py
deploy/lab_agent/operator.template.json
deploy/lab_agent/prepare_gsm8k.py
deploy/lab_agent/prepare_qualification.py
deploy/lab_agent/qualification.md
deploy/lab_agent/requirements.lock
deploy/lab_agent/spark-agent.service
deploy/lab_agent/ssh-forward
deploy/lab_agent/verification.md
deploy/lab_agent/workload_client.py
jiuwenswarm/lab_agent/__main__.py
jiuwenswarm/lab_agent/adapters.py
jiuwenswarm/lab_agent/assets.py
jiuwenswarm/lab_agent/client.py
jiuwenswarm/lab_agent/docker_backend.py
jiuwenswarm/lab_agent/evidence.py
jiuwenswarm/lab_agent/factory_bridge.py
jiuwenswarm/lab_agent/gsm8k.py
jiuwenswarm/lab_agent/journal.py
jiuwenswarm/lab_agent/policy.py
jiuwenswarm/lab_agent/receiver.py
jiuwenswarm/lab_agent/service.py
jiuwenswarm/lab_agent/telemetry.py
jiuwenswarm/lab_agent/transport.py
tests/unit_tests/lab_agent/factory_reference/lab-message-1.schema.json
tests/unit_tests/lab_agent/factory_reference/lab-package-1.schema.json
tests/unit_tests/lab_agent/factory_reference/lab-report-1.schema.json
tests/unit_tests/lab_agent/factory_reference/lab-task-1.schema.json
tests/unit_tests/lab_agent/test_evidence.py
tests/unit_tests/lab_agent/test_factory_bridge.py
tests/unit_tests/lab_agent/test_gsm8k.py
tests/unit_tests/lab_agent/test_journal.py
tests/unit_tests/lab_agent/test_policy_assets.py
tests/unit_tests/lab_agent/test_service.py
tests/unit_tests/lab_agent/test_spark_docker.py
tests/unit_tests/lab_agent/test_supervisor_memory.py
tests/unit_tests/lab_agent/test_transport.py
```

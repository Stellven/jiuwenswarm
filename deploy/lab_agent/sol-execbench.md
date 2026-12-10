# Optional SOL-ExecBench evaluation

The native/OCI Spark command adapter can evaluate one submitted PyTorch/Triton
kernel after the inference engine exits. Existing requests remain unchanged.
This is a standalone kernel benchmark. It does not discover kernels inside an
engine image, prove an engine improvement, or emit an official B200 SOL score.
Scope/interface: [SOL-001](../../docs/code/Missions/M2-SOL-BENCH/SOL-001/TASK.md).

## Host setup

Use a dedicated Python 3.12 environment with CUDA-enabled PyTorch, Triton, the
official SOL evaluator, Pydantic, Click, Rich, CUDA bindings and CUPTI support.
The Lab Agent also requires PyYAML and jsonschema. Do not install dependencies
from a submitted request. Pin the evaluator and preserve the installed package list.
The verified GB10 environment used SOL 1.0.2 at
`a9fa0804c793d438e70850c33fe34426e66d53dd`, PyTorch 2.14.1+cu130, Triton 3.8.0,
cuda-bindings 13.1.1, cupti-python 13.0.1, and NVIDIA driver 580.178.04.
Triton compilation needs Python development headers; the run extracted them to
an isolated directory and supplied CPATH instead of changing system packages.

Enable the runner only on a host with a reserved idle GPU slot:

```sh
export FACTORY_LAB_SOL_ENABLED=1
export FACTORY_LAB_SOL_PYTHON=/absolute/path/to/isolated/venv/bin/python
# Optional, if headers are installed separately:
export CPATH=/absolute/path/to/python-headers:/absolute/path/to/platform-headers
```

The interpreter directory is placed first on the child PATH because official SOL
starts its evaluator subprocess with `python`. Factory/Discord environment values
are excluded from the child environment. Submitted code is trusted executable code;
the subprocess is not a security sandbox for hostile submissions. An operator
must provide container/user isolation for an untrusted-code deployment.

## Submit a small kernel with an inference experiment

Add `sol_execbench` to the existing authenticated `POST /v1/experiments` payload:

```python
import json
from pathlib import Path

sample = Path('/pinned/SOL-ExecBench/examples/triton/rmsnorm')
payload['sol_execbench'] = {
    'definition': json.loads((sample / 'definition.json').read_text()),
    'solution': json.loads((sample / 'solution_triton.json').read_text()),
    'workloads': [json.loads(line) for line in
                  (sample / 'workload.jsonl').read_text().splitlines()[:2]],
    'config': {'warmup_runs': 3, 'iterations': 10, 'benchmark_reference': True},
    'timeout_s': 120,
    'provenance': {'revision': 'a9fa0804c793d438e70850c33fe34426e66d53dd',
                   'purpose': 'official sample integration qualification'},
}
```

Sources must include inline content. The bounded initial adapter accepts at most
1 MiB, one or two workloads, PyTorch/Triton, random/scalar inputs and at most
8M declared tensor elements per workload. It accepts no caller-selected host
executable or input-file path. Both intake and runner validate and normalize the
bundle; its SHA and source provenance are retained in the report.

Manager seals a separate `factory.sol-execbench` contract extension, separate
SOL tests and workload IDs. These are not sent to the model as text prompts.
After engine teardown the Agent runs the official evaluator and returns:

- `sol_correctness` and `sol_kernel_latency_ms` for the separate kernel workload;
- `files/sol-execbench.json` with device, input identity, per-workload outcome and latency;
- `files/sol-execbench-evidence.zip` with actual definition, solution, workloads,
  configuration, official traces and bounded logs;
- normal measurement index rows and the existing Discord report notification.

Missing host configuration is `unavailable`, with an incomplete Lab report;
incorrect results, missing traces or evaluator errors fail the requested SOL check.
No failure becomes a zero latency or a success. Timeout and log limits terminate
the evaluator subtree and retain bounded evidence. GPU clocks are not changed.
The adapter supports opt-in combined `factory.ifbench` + `factory.sol-execbench`
requests, as well as the native/OCI inference paths. Seal explicit benchmark tests
under `factory.ifbench.tests` to preserve each test's workloads, measurements and
checks; Manager adds separate SOL tests for the single submitted arm. IFBench
runs first, and SOL runs after inference engine teardown. Both stages retain
their own evidence in one collected report; a failed quality check stays failed.

For independent profiling, set `factory.ifbench.profile_set` to a different set
in the same live configuration: the main set must be unprofiled and the profiling
set must have `profile = true`. Both sets must be permitted by the sealed contract
when `allowed_sets` is specified. A requested `profile_set` cannot be combined
with imported bundles; `config_sha256`, when supplied, binds the configuration
bytes. Profiling is a separate pass and cannot stand in for benchmark timings.

Combined evaluation is explicitly requested, and SOL still requires the host's
`FACTORY_LAB_SOL_ENABLED=1` opt-in. Measurements describe the local hardware,
not an official B200 SOL score. The controlled sample qualification does not
establish a security sandbox: submitted SOL code runs as trusted executable code.

## Reproduce the connected qualification

Start an isolated authenticated mailbox and the existing `LabAgent` with
`CommandAdapter` on the GPU host. Use an existing small local model, a dedicated
Agent name, and the host options above. Reserve/check the physical GPU first.
Keep the Discord URL in a private file outside the checkout.

```sh
python -m deploy.lab_agent.sol_live \
  --directory /new/private/qualification-run \
  --source-config /existing/manager/sparks.json --source-target existing-spark \
  --target qualification-spark --profile spark-gb10 \
  --mailbox-url http://GPU-PRIVATE-IP:PORT \
  --request /private/real-request.json --webhook-file /private/discord-webhook.url
```

This starts an isolated Manager and submits over authenticated HTTP. It verifies
the received input digest, retained attachment bytes, measurement index and the
actual Discord message/Markdown attachment. On a readback interruption, repeat
with `--resume` and identical inputs: it reopens the same run without submitting,
executing GPU work or sending a second notification. The wrapper does not start
or replace production services. Stop the temporary mailbox after qualification.

Verified run and limitations: [qualification summary](../../docs/code/Missions/M2-SOL-BENCH/SOL-001/tasks.md#verified-qualification-summary).

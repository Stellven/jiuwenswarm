# Screen a Factory change on one Spark

The first adapter runs the Factory's native llama.cpp cross-build recipe. Each attempt starts from the same approved Factory and llama.cpp commits. The proposer gets the permitted Factory source, prior attempt feedback and the reproduced development measurement. The critic can reject the diff. A successful build produces an arm64 OCI image whose entrypoint is `/opt/llamacpp/llama-server`.

## Prepare the session

1. Run the trusted CLI on the Intel Linux producer with Node 24, Git and a Python environment containing the M2 Factory dependencies. Use the installed `rsi-demo-run` launcher for the approval and runner commands. Its user systemd slice must cap the producer, dedicated rootless Docker daemon and compiler **together** at 14 logical CPUs and 32,000,000,000 bytes. Docker must use cgroup v2 and the systemd driver.
2. Start with an M2 opportunity review for the relevant Factory commit. Select the CC `spark-llama-cross-build`. Add `author_declaration: "jiuwenswarm/factory/labkit/cross/rsi-change-scope.json"` and include the exact files to edit in both `paths` and `mutable_paths`. The inspector verifies the declaration and source from the pinned Git commit. Earlier read-only targets require a new scoped review. Obtain an opened PR 06 reproduction and retain its key.
3. Use a single-arm development package with a sealed launch for the engine and an existing Lab mailbox runner capable of loading that OCI release. Keep the contract, mandatory checks, model pack, workload, Lab identity and producer credentials used for the reproduction. The producer checks the pinned remote endpoint and role. The candidate report records what the Lab actually admitted and reported. Formal hidden qualification is separate.
4. Provision a pinned local Linux/amd64 cross-toolchain image on the dedicated daemon with Bash, GNU timeout, CMake, Ninja, Python, CUDA 13 NVCC/SBSA and the aarch64 GNU compiler. Provision an immutable arm64 runtime OCI layout and a local, fully materialized llama.cpp Git checkout. The private build has no network, GPU, credentials or Docker socket. These inputs must already be available locally.
5. Configure two separate approved chat-completions model identities that support JSON output, a token ceiling and usage reporting. Supply optional credentials through `RSI_PROPOSER_API_KEY` and `RSI_CRITIC_API_KEY` in the producer environment. Source text for the permitted files is sent to the approved endpoints. The observer needs neither credential. Use a prepaid RSI budget with a ceiling of at least A2 and room for both model calls and Spark time per attempt.

## Approve once and run

Example approval JSON, with installation-specific values in angle brackets:

```json
{
  "reproduction_key": "<opened PR 06 key>",
  "mutable_paths": ["jiuwenswarm/factory/labkit/cross/build-llama-server.sh"],
  "deadline": "<UTC timestamp ending Z within the budget>",
  "max_attempts": 2,
  "attempt_cost": {"spark_time_h": 0.25, "tokens": 65536, "model_calls": 2, "hidden_loop_queries": 0},
  "session_cost": {"spark_time_h": 0.5, "tokens": 131072, "model_calls": 4, "hidden_loop_queries": 0},
  "host": {
    "proposer": {"url": "<approved HTTPS chat completions URL>", "model": "<proposer model>", "max_output_tokens": 2048},
    "critic": {"url": "<approved HTTPS chat completions URL>", "model": "<different critic model>", "max_output_tokens": 512},
    "build": {
      "source_checkout": "<absolute llama.cpp checkout>",
      "source_revision": "<40 hex commit>",
      "build_image": "sha256:<64 hex local toolchain image ID>",
      "docker_socket": "<absolute rsidemo/docker.sock>",
      "docker_data_root": "<absolute dedicated daemon data root>",
      "runtime_oci_layout": "<absolute arm64 runtime layout>",
      "runtime_manifest_digest": "sha256:<64 hex runtime manifest digest>",
      "target_arch": "arm64",
      "timeout_s": 1800
    }
  }
}
```

```sh
rsi-demo-run rsi iterate --workspace "$RSI_WORKSPACE" --approve approval.json
rsi-demo-run rsi iterate --workspace "$RSI_WORKSPACE" --session "$SESSION_ID" --python "$FACTORY_PYTHON"
```

The first command returns the session ID. The second uses that approval until the proposer stops, a limit is reached, or work needs reconciliation. Add `--once` to return after an attempt or a pending Lab request. Resume with the same session ID. A reservation covers a whole attempt, including a rejection. The provider must report token usage within the reserved share of the two calls.

## Inspect an attempt

`rsi status --workspace "$RSI_WORKSPACE"` includes the session, costs and attempt history. Follow the references from proposal and critic review through Factory base and candidate commit, patch SHA-256, llama.cpp revision, executable and OCI digests, sealed release and package, Lab request and report. The private Factory home retains its own artifacts. With a lost send reply the producer looks up the same request. With an uncertain build or model call it stops for reconciliation. To close a session use `rsi iterate --workspace "$RSI_WORKSPACE" --session "$SESSION_ID" --stop "reason"`. Closing the RSI journal does not cancel an already-dispatched Lab job.

A candidate must improve the selected metric relative to its independently reproduced parent, in the approved direction, with matching Lab setup and passing guards. For example, higher decode tokens per second is better. The journal records both values. Passing development screening leaves an unevaluated candidate for independent qualification.

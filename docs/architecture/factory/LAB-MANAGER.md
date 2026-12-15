# Lab manager and lab agents

The factory's software agents build things; a lab tests them. The lab manager (`factory.lab_manager`, code in `jiuwenswarm/factory/lab_manager.py`) is how a software agent asks a lab for a test, without running the lab itself.

```
software agent ── lab task + subjects ──▶ lab manager ── package ──▶ lab mailbox ◀── lab agent
               ◀── lab_report evidence ──             ◀── report, answers ───────
```

## What moves

| Document | Format | Written by | Holds |
|---|---|---|---|
| Lab task | `factory.lab-task/1` ([schema](../../../jiuwenswarm/factory/schemas/lab-task-1.schema.json)) | software agent | Which subjects fill which contract arms, the tests (a contract check, contract metrics or both, on named arms and requests, optionally an A/B comparison), steps, deliverables (files, sections, raw samples) and constraints |
| Subject | inside the lab task | software agent | A result under test, named by identity: `container_image` (tag and image id), `native_build` (executable digest), `source` (commit), `artifact` (digest) or `stock`. With `build_attempt_id` the lab manager checks the identity against the build receipt. With `transfer: attach` its bytes travel with the package (below) |
| Lab package | `factory.lab-package/1` | lab manager | The lab task, the full contract snapshot and its SHA-256, the checked subjects with any payload digests, and the originating task. Its id is a digest of its content, and it is stored as a task artifact |
| Payload | a file in the mailbox | lab manager | The bytes of a subject marked `transfer: attach`: a container image as a `docker save` archive, or the stored artifact named by `identity.artifact_id` (for example a native build tarball). Its SHA-256 is sealed in the package |
| Message | `factory.lab-message/1` | both sides | One step of the conversation (below) |
| Lab report | `factory.lab-report/1` ([schema](../../../jiuwenswarm/factory/schemas/lab-report-1.schema.json)) | lab agent | Outcome, summary, setup and deviations, results per test, arm, request and metric (value or samples, with unit and interval), check verdicts, tests not run with reasons, attached files with digests, limits |

## Shipping the engine

A lab task can be written in YAML. To have the lab test an engine image the factory holds, name it and mark it for transfer:

```yaml
subjects:
  stock:
    kind: container_image
    identity: {id: "sha256:9454516f…", tag: "factory/llamacpp:deepseek-stock-20261120"}
    transfer: attach
```

`compose` runs `docker save`, checks that the archive holds that image id, stores the archive as a task artifact and seals its digest into the package. `send` uploads it with the request. The lab agent's `fetch` downloads it, checks the digest and the image id (without Docker, from the archive's `manifest.json` or `index.json`; both the classic and the containerd image store are handled) and, with `--load`, runs `docker load` and checks the loaded id again.

## Shipping source instead: the lab builds the image

The factory and the lab may have different architectures (an x86 workstation and an arm64 DGX Spark). Then ship source (`lab_build.py`, capability `source_bundle`):

- **What travels** is a source bundle (`factory.lab-source/1`): the base commit of any repository, branch or fork, the binary diff from it to the tree under test (uncommitted and untracked files included), the name of a lab build recipe, extra `-D` flags, and source dependencies described the same way (each passed to CMake as `-D<VAR>=<dir>`, for example a Strata build's ggml). The base history can travel too (`include_base`) when the lab cannot reach the repository.
- **The lab rebuilds the exact tree.** It fetches the base commit (depth 1) or reads the shipped history, applies the diff and refuses to build unless the result has the git tree hash sealed in the package.
- **Recipes belong to the lab.** A bundle names one (`llama-server-cuda-sm121`, `llama-server-cpu`, or the lab's own in `$FACTORY_LAB_RECIPES`); it cannot bring build commands. Extra flags must look like `-DNAME=value`.
- **Warm slots make rebuilds fast.** Each (repository, base, recipe, flags) keeps a checkout and build directory. A new diff resets the checkout to the base (only the files that differ are rewritten), applies the diff and builds incrementally. The image context also stays in the slot, with the toolkit libraries in their own layer, so Docker reuses it. Ninja and ccache are used when installed.
- **The lab reports what it built** under `builds` (tree, image id, executable digest, seconds per phase, warm or cold); the lab manager rejects a report whose build is not the sealed tree.

```bash
jiuwenswarm-factory lab-agent serve --adapter command --build-sources --command "RUNNER {package} {output} {payloads}"
python -m jiuwenswarm.factory.lab_build recipes            # what this lab can build
```

Measured on 2026-11-22: a factory on x86_64 (WSL on a workstation) bundled the expert weight cache candidate (the 11-20 direct-seed diff, 6 files, +797 lines) against stock llama.cpp `9048bad`: a **61 KB** bundle, sent over Tailscale in under a second, against 3.1 GB for the image. The Spark lab assembled, checked and built it:

| Build on the Spark (aarch64, CUDA 13, sm_121, Ninja, -j12) | Compile | Image | Total |
|---|---|---|---|
| Cold slot (configure and full build) | 160 s | 22 s | 186 s |
| Warm slot, next diff (one file changed) | 4.1 s | 21.5 s | 26 s |
| Warm slot, layered image context reused | 4.0 s | 0.8 s | **4.8 s** |

Each built image ran `llama-server --version` on the Spark, and the x86 factory recorded each report as valid `lab_report` evidence.

**Or cross-compile on the factory.** `labkit/cross/` holds a CMake toolchain and a build script that build the same arm64 CUDA llama-server on x86_64 (see its README for setup and timings). The result runs on the Spark and finds the GB10; ship its `app/` directory as a stored artifact (`transfer: attach`). On the workstation tested (WSL limited to 2 CPUs) a clean cross build took 28 minutes against 164 s on the Spark, so letting the arm64 lab build is the default; cross-compiling pays on a large x86 build server or to compile-check a diff before it takes a lab slot. With ccache installed in the lab (a static aarch64 binary needs no root), a new slot rebuilds in about 6 s instead of 164 s.

## Shipping a release: one delivery, named by content

For a remote lab (another machine, another team) the factory seals one **release** (`factory.release/1`, capability `release`): the source change, the engine image (by OCI digests, optionally with its layers), the weight pack (every shard by name, size and SHA-256), the launch of every arm (argv, env, logical mounts, limits and their digest), workload assets and the contract digest. `compose(..., release=<digest>)` puts it in the package; `send` asks the lab manager which blobs it lacks and uploads only those; the lab agent admits the release before it loads anything, and the report carries the admission receipt, which `report` checks. The protocol, the admission receipt and measured transfers are in [DELIVERY.md](DELIVERY.md).

## The mailbox

The mailbox (`lab_mailbox.py`) is a directory, by default `$FACTORY_HOME/lab-mailbox`, or `$FACTORY_LAB_MAILBOX`. Each request gets `requests/<request_id>/` with `package.json`, `messages/` and content-addressed `files/`. A message may only name files already in the request's `files/`.

- **The factory sends** `request`, `question` and `cancel`.
- **The lab sends** `accepted`, `rejected`, `progress`, `answer`, `report`, `failed` and `cancelled`.
- **State is folded from the lab's messages:** `requested`, then `accepted` or `rejected`, then `running`, then `reported` or `failed`. A cancel turns an open request into `cancel_requested` until the lab confirms `cancelled`. Questions and answers can come at any time, also after the report.
- **Each side only creates its own files** (`factory-000001.json`, `lab-000001.json`) and never rewrites one. A message appears only when complete. So the directory can be synced both ways between machines with `rsync` or `scp` without conflicts. A lab off the factory machine needs only the directory.
- **Malformed files and out-of-order messages are listed and ignored**, never folded into the state.

### Waiting deliveries

The receiving mailbox assigns a receipt sequence when the Factory publishes a request. Uploading a package or some of its files does not reserve a place. Retrying the same published request keeps its original place. The queue spans Factory tasks in that mailbox and retains the request ID, package ID and Factory origin. A delivery can be waiting here while the Spark runs another command. The separate Lab `accepted` message identifies the worker that claimed it.

```bash
jiuwenswarm-factory lab-agent queue
jiuwenswarm-factory lab-agent hold <request-id> --reason "Waiting for the staged weights"
jiuwenswarm-factory lab-agent release <request-id>
```

`queue` lists pending deliveries in receipt order and shows the reason for a prep hold. The hold and its position survive a mailbox restart. A command worker finishes its active claim and then takes the oldest ready request compatible with its configured `--profile`. Releasing a hold keeps the original receipt sequence. Concurrent command pollers for one target must share its Lab name and work directory. The HTTP equivalents are `GET /v1/queue` for the ledger and the Lab-authenticated `PUT /v1/requests/<request-id>/readiness` for hold or release. Use the original request ID for status, cancellation, reports and follow-up questions.

Keep `delivery-queue.sqlite` with the receiving mailbox and include it in mailbox backups. If mirroring request directories, sync the immutable request files and keep the queue database local to its receiver. On its first read, the receiver imports previously published requests using their recorded publication times and breaks ties by request ID. New publications receive a sequence directly from the receiver.

A Spark worker started with an operator binding follows only the request named in that binding. It waits through a preparation hold and resumes that request after release. A place in the queue grants no additional execution permissions.

### Over HTTP

For a lab on another machine, serve the mailbox (`lab_http.py`):

```bash
# on the machine that keeps the mailbox, bound to its Tailscale address
jiuwenswarm-factory lab-server --host 100.x.y.z --port 8790     --factory-token-file factory.token --lab-token-file lab.token
# on the factory machine and on the lab machine
export FACTORY_LAB_MAILBOX=http://100.x.y.z:8790 FACTORY_LAB_TOKEN_FILE=<its token file>
```

Everything else stays the same: the lab manager and `lab-agent` accept a directory or an address.

- **Two tokens, two roles.** Only the factory token opens requests and posts factory messages; only the lab token posts lab messages. A wrong token gets 401, a wrong role 403.
- **Large files resume.** Uploads go in 64 MiB chunks and continue from the bytes the server already has; downloads continue with HTTP ranges. A file is installed only when its whole content matches its digest, and every download is checked again.
- **No TLS of its own.** Run it on a private network such as Tailscale (WireGuard-encrypted) and bind it to that address, not to all interfaces.

## Routing: production names the lab manager

Production sets `$FACTORY_LAB_MANAGER_URL` to the lab manager's `http(s)://` endpoint. The factory then talks only to it: the route is `mailbox`, the in-process queue is refused, and a different `$FACTORY_LAB_MAILBOX` beside it is a configuration error. Without an endpoint, `$FACTORY_LAB_ROUTE` decides who works a request:

| Route | What happens |
|---|---|
| `queue` | Development only. The factory's own lab queue, the system behind `factory.lab_client`, works every request it can run, in process, each time the lab manager is asked for `status` or `report`. The Manager rejects this route when an endpoint is configured or a new source custody request would be published. |
| `mailbox` | Requests wait for a lab agent reading the mailbox |
| `auto` (default) | `mailbox` for an HTTP endpoint or dispatch-bound source custody with `wait_for_report=false`. Other local requests use `queue`. |

With no configured endpoint or mailbox, source custody uses the mailbox under the Factory
store for the batch. The persisted custody binding keeps the request on the mailbox route
when a later Manager reconciles or reads the publication.

A request the queue cannot run (a format-2 contract, a subject that is not a factory-built image) is left open for a lab agent, and `status` says why. Planning is unchanged: the task graph's measure steps still call `factory.lab_client`, so testing runs on the lab CC system as before.

## Capabilities

`draft_task`, `compose`, `send`, `status`, `cancel`, `ask`, `reply` and `report` (see `ccs/lab_manager/LAB-MANAGER.md` for the agent-facing steps). Each returns one `result` object.

`report` checks the report against the package:

- every test is answered or listed as not run;
- results use the test's arms, metrics and requests, in the contract's units;
- raw samples and deliverable files and sections are present when asked;
- `completed` means nothing was skipped;
- attachments match their digests.

It then records the report as a `lab_report` observation, with the report and files as artifacts. A report that fails these checks is still recorded, as `valid: false` with its problems, so the failure is visible. Agents cannot publish `lab_request`, `lab_report` or `lab_answer` evidence themselves.

## Lab agents until a real one exists

There is no autonomous lab agent yet. `lab_agent.py` gives any lab agent the same steps, and checks a report against the package before posting it. Run it as `jiuwenswarm-factory lab-agent ...` or `python -m jiuwenswarm.factory.lab_agent ...`. It has three stand-ins:

| Stand-in | How it runs | Use |
|---|---|---|
| Operator | `lab-agent inbox`, `show`, `accept`, `progress`, `answer`, `report <request> report.json --file name=path` | A person or a coding agent at the lab machine. This is the role the lead engineer played on 2026-11-20, running the Spark contract under the memory-capped runner and importing results by hand; now it follows a recorded protocol |
| Queue | `lab-agent serve --adapter queue` | The factory's own lab queue runs format-1 contracts on container images the factory built, as `factory.lab_client` did. It rejects what it cannot run, with the reason |
| Command | `lab-agent serve --adapter command --command "RUNNER {package} {output}"` | Any lab script: it reads the package, runs the lab and writes `report.json` and `files/`. The identity fields are filled in and the report is checked before it is posted |

`--profile spark-gb10` limits a lab agent to requests for its machine. Every stand-in answers questions that ask only for files, metrics or tests already in its report; other questions wait for the operator.

## Tested between two machines

On 2026-11-22 the factory on the DGX Spark composed two lab tasks from YAML for the stock llama.cpp DeepSeek image (`docker save` archive, 3.14 GB) and sent them through a lab server on the Spark's Tailscale address:

- A lab agent on the Spark (command stand-in) fetched the archive over HTTP, checked it, ran `docker load` and `llama-server --version`, and posted a report. The factory checked it against the sealed package and recorded it as `lab_report` evidence (valid, `partial`: no model was loaded, so the measurement is listed as not run).
- A lab agent on a Windows workstation fetched the same archive over Tailscale (through a relay at about 3 MB/s, 17 minutes, interrupted once at 344 MB and resumed with a range request) and checked its digest and image id without Docker. It answered a factory question (the image's CUDA version) and posted its report with an inspection file back over HTTP; the factory recorded both as evidence.

The first run also found a real defect, since fixed: Docker's containerd image store names an image by its OCI index digest, not its config digest.

## Limits

- The lab is trusted for its numbers. The lab manager checks that a report answers its package and that files match their digests; the mailbox directory and the server's tokens are the trust boundary.
- The queue stand-in measures only what the factory lab queue records (reference parity, engagement checks, decode ms per token, A/B gate and ratio). It is not an independent lab.
- `factory.lab_client` remains the planned path for testing. The lab manager reaches the same queue through the `queue` route, and reaches other machines through the mailbox.

## Evidence-backed smoke reports and resumable collection

The retained December 3 Stories260K demonstration verified publication. Its receipt identifies an intentionally empty Spark inbox with no consumer, zero inference calls and zero Lab messages. The separate assisted smoke and its rejected report are described in the operator findings. The raw rejection and the two original contract bundles were unavailable during this repair. The reporting tests reconstruct the two obligations separately using synthetic data. [Published retained-build receipt](https://github.com/Stellven/jiuwenswarm/blob/77e555299e67e108cfcf55b4d11149ebbdea787e/docs/architecture/factory/evidence/20261203-retained-build-handoff.json)

| Stage | Evidence, ownership and limits |
| --- | --- |
| Seal | `LabManager.release` retains `factory.release/1` and its run record. `compose` checks the task, subjects and contract, and retains the exact `factory.lab-package/1`. The approved build and frozen delivery checks still apply. |
| Publish | `send` persists the package/key/destination binding before contacting the mailbox. A staged package can exist without a Factory request message. Publication requires the matching message and attachment identities. Use the same package and key after a caller timeout. |
| Observe execution | `accepted` records a Lab acknowledgment. Progress records what the Lab reported. Engine readiness, actual launch and completion require observations from the remote runner. An empty inbox history alone cannot establish consumer health. |
| Gather and post | A command adapter reads its command’s output report and files. The native Spark projection retains its sealed manifest and measurement sources. `LabAgent.check_report` and `report` validate the serialized report and references. A sender with a state directory retains its validated envelope for replay. |
| Receive | `LabManager.report` ingests verified bytes into Factory storage and records a correlated observation. It returns validity, field diagnostics and the experiment verdict. The capsule’s native product checker independently reconstructs its product from the Store. Studio and the delivery node have their own acceptance obligations. |

A `send` with `wait_for_report=false` returns the publication status. A later `status` or `report` call can collect the same request. With an explicit `true`, the Manager polls after publication for five seconds by default. Set `FACTORY_LAB_REPORT_WAIT_S` to adjust the requested polling time. Polling also stops by 45 seconds from entry to `send`, reserving time within the 49-second capsule subprocess deadline. Blob transfers and receiving-side report verification retain their separate deadlines. Retained-engine publication records the authorized delivery dispatch immediately before posting, after rechecking the build. A retry with the same key can recover its posted request after the dispatch has ended. A poll timeout leaves the request available and gives the last observed state. A failure or rejection includes the Lab's reason. The generic command consumer can mark an interrupted command terminal. A report retry can reconcile a committed report or complete an open thread. A terminal thread retains its history.

### Finalize an existing captured smoke

The report-only adapter consumes two JSON attachments in the command output directory. An authorized external runner must capture the actual observations. The reporter cannot produce missing hardware evidence.

- `files/runtime-observation.json` identifies the request, package, release, contract, arm, workload request and invocation. Supply the attempt ID when pinned. Record the actual runner/tool, profile, timestamps, state, effective launch, manifest/config digests and executable digest when pinned. For inference include readiness and the measured model member with its mounted target. Preserve source/build/run provenance through the sealed package and admission. Indicate a deterministic narrative with the optional `report_rendering` field set to `observed-smoke/1`. Other producer prose is treated as commentary.
- `files/execution-response.json` binds the raw response to that invocation. For Stories it contains the actual wire request and full native completion response, including effective generation settings. The pinned server can return native IDs with `return_tokens` and per-token output entries with `n_probs`. The generic exact-text smoke retains its own seed and client settings. For an authorized Stories invocation, the dedicated `stories` mode in the existing workload client uses the sealed prompt, seed, temperature and token limit and requests native token evidence. The capture includes HTTP status and the exact bounded response body as Base64. The reporter checks those bytes against the parsed response before using its count. The report preserves ID zero, spaces and Unicode. A token count remains reportable when the individual tokens are unproven. Coalesced UTF-8 output or stop filtering can make emitted byte evidence ambiguous. The supplied wording about nonempty tokens is tested only when nonempty native byte entries match each generated ID and reproduce the visible response. The historical canonical checker was unavailable. [Pinned completion API](https://github.com/ggml-org/llama.cpp/blob/9048bad8d6e3a0f9f1726e238e451181c7e02613/tools/server/README.md) · [Pinned token handling](https://github.com/ggml-org/llama.cpp/blob/9048bad8d6e3a0f9f1726e238e451181c7e02613/tools/server/server-context.cpp#L2069-L2115)
- For the separate MiMo version probe, preserve the version command, exit status, output streams and observed checkpoint mount/load status. The cgroup sample identifies the same invocation and records the pre-teardown integer values of `memory.peak` and `memory.max` in bytes. The supported fixture checks the exact 1 GiB cap and a strictly lower peak. Recognized version output can appear on stderr. The test uses fixture check ID `version_memory_bound` and fixture metric names `cgroup_memory_peak_bytes` and `cgroup_memory_max_bytes`. Verify these against the original MiMo contract before qualification. Unknown obligations are reported explicitly. [Pinned version output](https://github.com/ggml-org/llama.cpp/blob/9048bad8d6e3a0f9f1726e238e451181c7e02613/common/build-info.cpp.in#L29-L32)

Run the following **inside the authorized command adapter after evidence capture**, with the existing package, admission and output environment. It finalizes the existing `factory.lab-report/1` JSON and includes `files/report.md` in the attachment inventory. The Agent validates and publishes them using the existing mailbox. The optional runtime field `evidence_mode` distinguishes `synthetic` from runner-reported `real` execution. The lifecycle booleans `engine_started`, `model_loaded` and `inference_ran` are displayed only when supplied. An omitted observation is shown as unavailable.

```bash
python -m jiuwenswarm.factory.lab_observed_report \
  --package "$FACTORY_LAB_PACKAGE" --admission "$FACTORY_LAB_ADMISSION" \
  --output "$FACTORY_LAB_OUTPUT"
```

The workload supervisor can run the following inside the approved private runtime after verifying engine identity and readiness. Use the client from this checkout, the hostname of the admitted engine on port 8080, the actual invocation ID, and the remaining execution deadline in seconds. This command issues one inference request and creates its evidence file. An existing file prevents another call. The supervisor separately captures the runtime observations and owns cancellation and the overall deadline.

```bash
(
  set -o noclobber
  python -c 'import json,os; print(json.dumps(dict(package=json.load(open(os.environ["FACTORY_LAB_PACKAGE"])),invocation_id=os.environ["LAB_INVOCATION_ID"],timeout=float(os.environ["LAB_REMAINING_S"]))))' \
    | python /opt/lab/client.py stories "$LAB_ENGINE_HOST" > "$FACTORY_LAB_OUTPUT/files/execution-response.json"
)
```

### Retrieve the complete technical report

On the Manager host, use the existing Factory home, task ID and Lab request ID. Give the exporter a new directory under an existing parent.

Keep the request ID returned by each `send`, including when one task sends several candidate patches. To collect a result, call `LabManager.report(task_id, request_id)` in the originating Factory store. The publication receipt identifies the sealed package for that request. For a source candidate, the package records the exact Git tree under its source subject. Reports can arrive in a different order from publication. Recollecting the same return reuses its stored observation.

The `<request-id>:request` observation records publication and survives a failed evaluation. The separate `<request-id>:report` observation records Manager validation and the experimental verdict. For example, a valid report can establish that the candidate failed its required test.

```bash
python -m jiuwenswarm.factory.lab_report_custody \
  --home "$FACTORY_HOME" --task "$FACTORY_TASK_ID" --request "$LAB_REQUEST_ID" \
  --output "$PWD/received-lab-report"
```

For a collected report this reads the immutable Factory observation, envelope, sealed package and attachment bytes directly from the Store. The export includes canonical `report.json`, `receipt.json`, `package.json`, the original attachment bytes under `files/`, and the Manager’s receipt-bearing `report.md`. The sender copy records that it is awaiting a receipt. The final copy records the observed message ID, validation result and experimental verdict. A native Spark report retains its existing manifest and ACK format. Its readable copy is derived at retrieval. A request that stopped before a report arrived yields its recorded status and reason.

The input generation limit applies only to inference and the contracted token check. Rendering and attachment transfer use bytes. The exporter reads full verified artifacts rather than the Store’s 64 KiB display preview. The original observation bounds, HTTP size limits and authorized evidence budgets still apply.

### Repeat the offline round trip

From the repository root in the Factory test environment, the following runs current Factory, Spark and native HTTP boundary tests. The final command builds a small synthetic OCI layout and synthetic model file, transfers and admits them, then verifies the returned report, attachments and the real Manager capsule product. The fixture generates the inference observations. The example uses a fresh temporary directory for each invocation.

```bash
export PYTHONPATH="$PWD"
python -B -m pytest -q -p no:cacheprovider -o addopts='' tests/factory/test_lab*.py
python -B -m pytest -q -p no:cacheprovider -o addopts='' tests/unit_tests/lab_agent
example_root=$(mktemp -d)
python -B -m pytest -q -p no:cacheprovider -o addopts='' --basetemp="$example_root/pytest" \
  tests/factory/test_lab_observed_report.py -k smoke_report_command
find "$example_root" -name receipt.json -o -name report.md -o -name product-check.json
```

### Next authorized live check

Use the running Factory delivery context supplied by the operator with its original scoped credentials, `FACTORY_HOME`, `FACTORY_TASK_ID`, `FACTORY_NODE_ID`, `FACTORY_LAB_ROUTE=mailbox`, `FACTORY_LAB_MANAGER_URL` and `FACTORY_LAB_TOKEN_FILE`. Confirm the active consumer listens to that exact mailbox and supports the original Stories contract, including capture of native token evidence. Obtain the approved newly sealed package ID in `APPROVED_PACKAGE_ID` and a fresh approved send key in `SMOKE_SEND_KEY`. The command below uses existing authorization checks. Preserve the key if the transport or capsule times out.

```bash
python -c 'import json,os; print(json.dumps({"capability":"send","inputs":{"package_id":os.environ["APPROVED_PACKAGE_ID"],"idem_key":os.environ["SMOKE_SEND_KEY"],"wait_for_report":True}}))' \
  | python -m jiuwenswarm.factory.ccs.lab_manager.run
```

Set `LAB_REQUEST_ID` to the returned request ID. Collect the result from the same context. Verify its request, evidence ID, valid flag, verdict and per-token file on the Factory recipient. Generic return failures and missing observations remain visible. Leave MiMo qualification for its own approved version-only package and capable consumer.

```bash
python -c 'import json,os; print(json.dumps({"capability":"report","inputs":{"request_id":os.environ["LAB_REQUEST_ID"]}}))' \
  | python -m jiuwenswarm.factory.ccs.lab_manager.run
```

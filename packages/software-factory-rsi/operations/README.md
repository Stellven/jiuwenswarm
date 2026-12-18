# Run RSI on the Factory PC

The PC hosts the deterministic Factory observer, the optional local LLM observer, a diagnosis orchestrator and the RSI cockpit. The operator starts an observation period in the cockpit. The orchestrator records that start in its SQLite journal, requests a fresh host discovery, and publishes a source map. The observer reads current evidence and the map. The controller checks a nomination against the current policy and reviewed evidence before a diagnosis can run.

## Lab Manager diagnosis requests

Run the Lab mailbox server with a separate `--rsi-token-file`. Set `RSI_LAB_MANAGER_URL` and `RSI_LAB_TOKEN_FILE` on the orchestrator service. This credential can read diagnosis requests and post report-linked advisories. Installations using only Factory report handoff can omit it.

### Improving the Factory from an engine report

RSI can open an investigation from a verified measurement or check on one delivered inference engine, including an engine that meets its goal. The case keeps the engine identity, Factory receipt and pointer to the original Lab observation. RSI uses the existing diagnosis allowance and approval mode.

RSI uses the observation and relevant prior investigations to propose a concrete change to how the Factory builds engines and a measurement for evaluating that change. Set `RSI_DIAGNOSIS_WEB_SEARCH=1` to permit the diagnosis worker to look up public technical references. It sends only policy-approved terms derived from the kind of measurement or check. A proposal describes an experiment. A performance claim requires measurements from an actual engine. An enrolled Factory route receives authorized proposals and preserves the original investigation. If a verified report lacks usable input, RSI can request a specific sealed measurement or check and resume on the same engine when the verified evidence arrives.

After posting a report, the Lab can call `LabAgent.request_diagnosis` or use its existing Lab credential with the CLI:

```sh
jiuwenswarm-factory lab-agent --mailbox "$LAB_MANAGER_URL" request-diagnosis "$REQUEST_ID" \
  --run-id "$FACTORY_RUN_ID" --report-sha256 "$FACTORY_REPORT_SHA256" \
  --question "What Factory change could improve this engine’s decode throughput?"
```

RSI matches the returned report to its Factory receipt and records the question in its controller journal. Reposting the same question for the same run and report reuses the request. In Manual mode the operator approves or rejects it in Logs. An accepted diagnosis produces a finding linked to the request and report. The Lab can keep working while RSI reviews it.

## Check an indexed Lab measurement

On the Factory PC, use a finished request that RSI has already observed. Supply the unified metric name and the result pointer from Lab’s measurement index.

```sh
python3 operations/check_lab_measurement.py \
  --url "$RSI_LAB_MANAGER_URL" --factory-home "$FACTORY_HOME" \
  --journal "$RSI_OPERATIONS_DIR/controller/journal.sqlite" \
  --request-id "$REQUEST_ID" --metric decode_rate --pointer /body/results/0
```

The check reads the Lab dictionary and measurement index, hashes the original Factory report, compares the indexed cell’s metric, value and unit, and looks up RSI’s receipt for the same run and request. On success it prints the result with its digest and RSI decision. A decision of `needs_evidence` can accompany a successful handoff. The check uses existing data and consumes no Spark time.

## Install the user services

Use a Linux user account with systemd, delegated cgroup v2 CPU and memory controllers, Node 24+, Python 3.12+, Git, and access to the Studio instances and the existing [read-only observer journals](../../../deploy/factory/README.md#continuous-rsi-observer-on-the-factory-pc). Run the installer from this package on the PC. Supply the Factory checkout whose source should be inspected.

```sh
bash operations/install.sh /path/to/factory-checkout
```

The installer registers a fresh controller at A0, links this package into the service user's home, installs the units and reloads the user service manager. An existing controller keeps its factory binding, grants, pinned profile, history and approvals. Keep the checkout at its installed path and use a persistent home. For always-on operation, the account needs a user manager that survives logout (for example, administrator-enabled lingering).

When upgrading from the staged PC rehearsal, stop the old collector, worker and intake timer before replacing their units. Disable its separate `rsi-warmup-discovery.path` if installed. The packaged host collector handles discovery and status publication in one process. Stop the earlier cockpit listener or choose a free loopback port for the new one. Retain the existing RSI state directories.

State lives in `~/.local/share/rsidemo/operations`. The controller writes `controller/` and `orchestrator/`. The discovery and collection services publish `view/`. The local observer reads the published context and writes its own snapshots and votes under `observer-state/`. A separate intake service revalidates the vote and journals an eligible request. The deterministic observer continues to use the dedicated journal and read-only run-store mount for each Studio.

The units use `rsidemo.slice`. Its drop-in applies one aggregate quota of 14 logical CPUs and 32,000,000,000 bytes to the slice. Place the dedicated demo daemon, build workers and observer workloads under the same capped ancestor as described in [the private iteration setup](../integrations/m2/iteration.md). Installing these units does not migrate already-running containers. Verify their kernel cgroup memberships during PC deployment.

## Configure and start

Set site-specific runtime options in `~/.config/rsi-operations/runtime.env` (systemd EnvironmentFile syntax). If Node 24 or the signed-in subscription CLI uses a user-specific bin directory, set an absolute `PATH` here. Keep the operator token in the separate `cockpit.env` file which only the cockpit loads.

The host collector discovers same-user Studio processes using `ss` and `/proc`, and labeled containers using Docker inspect. It needs read access to the corresponding host-side volume paths. To select a dedicated rootless Docker daemon, set `DOCKER_HOST` for the collector. The collector contacts the loopback Studio environment endpoint and reads snapshots of the scheduler databases and observer journals. The local LLM receives a bounded excerpt of the resulting evidence.

For a Studio or observer that needs an explicit mapping, set `RSI_STUDIO_INSTANCES` to the absolute path of a local JSON file. The Studio's `root` is the host-visible run store. Set `origin_root` to its original in-Studio path when those paths differ. The collector still verifies the active listener, run identities, journal and observer mount. For example:

```json
{
  "studios": [
    {"id": "acceptance", "url": "http://127.0.0.1:5175", "root": "/srv/demo/scheduler", "origin_root": "/home/studio/.jiuwenswarm/factory-scheduler"}
  ],
  "observers": [
    {"id": "acceptance-reader", "container": "example-rsi-observer-1"}
  ]
}
```

To enable the five-minute LLM observer, set `RSI_LOCAL_OBSERVER_LLAMA_BIN` to the installed llama.cpp completion executable, `RSI_LOCAL_OBSERVER_MODEL` to the GGUF file, and `RSI_LOCAL_OBSERVER_LLAMA_DEVICE` to the device name exposed by that executable. Set device visibility for the selected GPU in the local observer's service environment. The collector and deterministic observer work independently of GPU availability. Activate inference with `systemctl --user enable --now rsi-local-observer.timer`.

```sh
umask 077
# For a new operator credential. Keep the file private across service restarts.
(set -C; node -e 'console.log("RSI_OPERATOR_TOKEN=" + require("node:crypto").randomBytes(32).toString("hex"))' > "$HOME/.config/rsi-operations/cockpit.env")
systemctl --user enable --now rsi-diagnosis-intake.timer
systemctl --user enable --now rsi-operations-collect.service rsi-orchestrator.service rsi-cockpit.service
```

The cockpit binds to loopback. Forward the port over SSH from the operator workstation, for example `ssh -N -L 19207:127.0.0.1:19207 <pc-ssh-alias>`. Use the same port locally and on the PC. Set `RSI_COCKPIT_PORT` in the runtime environment if that port is already occupied. Open `http://127.0.0.1:19207/factory-cockpit/rsi.html` for the read-only view. The private link adds `#operator=<token>` in the browser fragment. Retrieve that token from the private config on the PC. Anyone with the operator token and access to the listener can authorize work.

Choose **Start RSI**, set the Codex token allowance and period, and confirm in the dialog. The allowance and mode are also available in **Settings**. In **Manual** mode, open **Logs** to review the evidence for a proposal and type `approve` or `reject` for that proposal. **Autonomous** mode dispatches an eligible diagnosis under the active grant. A proposed fix is recorded for iteration planning. Building or promoting a release still uses the existing authority gates.

## Receive a Lab report

For a standalone producer, mount its exact Factory home (the directory containing `factory.sqlite`) read-only in a dedicated observer and give that observer a persistent journal. Add an entry such as `{"id":"crossbuild","container":"rsi-crossbuild","standalone_root":"/srv/crossbuild/factory"}` to the `observers` list in `RSI_STUDIO_INSTANCES`. The collector matches the configured path, actual mount, journal binding and Factory task receipt. Standalone reports can be ingested without a Studio listener.

When a hardened host service cannot inspect the Docker socket, replace `container` in that entry with `pid_file` (the runtime's absolute path to the selected container's `init.pid`), `root` (host Factory home), `mount` (that home's path in the observer), and `journal` (host path to its observer.sqlite). The Factory home and journal workspace must each have a dedicated mount. The collector checks the running observer arguments, kernel mount device and backing paths, read-only flags, writable aliases and journal binding on every poll. A container restart reuses the same PID file. Replacing the container requires updating the configured binding.

After warmup, the orchestrator reads the observer journal for each active Studio run store discovered by the collector. It cross-checks each receipt against the Factory task, Lab request, package, sealed release and report artifact. The Lab Manager owns its mailbox and Studio owns report ingestion. The observer and the orchestrator read those records through snapshots. RSI writes each verified receipt and its decision to the controller journal, with a separate restart checkpoint in `orchestrator/report-handoff.sqlite`.

The public **Lab report handoff** panel shows counts. In the private cockpit, open a report to see its run, request, release digest, report and receipt hashes, decision and any linked reproduction or assessment. A pending request, a Factory rejection and a verified smoke result each have a distinct status. Recent request discovery covers up to eight requests in each of the last eight observed runs. Verified receipts are paged through the full observer journal. The cockpit displays the 40 most recently updated items.

If a receipt matches an existing RSI reproduction, the orchestrator reconciles it against the original request and reservation. Restarting the orchestrator or replaying the receipt does not submit another Lab job. A smoke report is recorded as an observation.

An operator can enroll a separate opportunity assessment with its own recurrence and reproduction requirements. The default engine investigation starts from the verified report itself.

For cross-run assessment, the host can delegate a standing experiment scope once. Place a JSON object with `schema` set to `software-factory-rsi/m2-comparison-scope/1`, `contract_sha256`, and `review` under `comparison-scopes/<contract-sha256>.json` in the operations directory. The review uses the [M2 opportunity format](../README.md#assess-m2-development-runs), including target revision, costs, metric semantics, and physical Spark, environment, protocol, model and workload references. Use explicit metric selectors. The orchestrator resolves omitted `request_id`, `report_sha256`, and `report_pointer` from matching verified records. Each selector must match exactly one cell. A different Spark requires its own measurement identity. Scopes are trusted RSI configuration outside the Factory and Lab stores.

To enroll later runs automatically, set the wrapper's `development_source_root` to the observer's exact origin root. Replace `measurement.run_id` with `measurement.task_ids` containing the authorized Factory development task names. Use a dedicated Lab identity bound to one physical device and frozen environment for that series. Keep the baseline and any designated independent reproduction as explicit run IDs in `review.development_run_ids`. On later receipts the orchestrator discovers matching runs in the same observer journal, resolves their measurements and rechecks all five opening gates. A shared Lab name or a class such as `spark-gb10` alone cannot identify a physical device. Use explicitly pinned runs when the Lab route is shared.

An exact receipt override is also supported. Obtain the receipt ID and **receipt SHA-256** from the private cockpit. The report artifact has a separate digest used in the measured cell. Save the following wrapper as `report-reviews/<receipt-sha256>.json` under the operations directory. The example uses `jq` to wrap an existing review:

```sh
umask 077
reviews="$RSI_OPERATIONS_DIR/report-reviews"
tmp=$(mktemp "$reviews/.review.XXXXXX")
jq --arg id "$RECEIPT_ID" --arg sha "$RECEIPT_SHA256" \
  '{schema:"software-factory-rsi/m2-report-review/1",receipt_ref:{id:$id,sha256:$sha},review:.}' \
  "$REVIEW_JSON" > "$tmp" && mv "$tmp" "$reviews/$RECEIPT_SHA256.json"
```

The orchestrator rechecks receipts for new evidence and applies the existing five opening conditions. An eligible assessment can then enter the policy-guided diagnosis flow. Manual mode requires operator approval for both an observer nomination and a Lab Manager request.

The orchestrator uses a private Codex home so the CLI can refresh its subscription login under the service sandbox. Check the installed session with `env CODEX_HOME="$HOME/.local/share/rsidemo/operations/codex-home" codex login status`. If it needs sign-in, run the same command ending in `codex login`. The controller records reported token usage and pauses on an uncertain invocation after interruption. The allowance is an application spending gate. A subscription returns exact usage after a call, so the final receipt can put the period over its allowance.

## Check a deployment

1. Start with a fresh or stopped controller. Confirm the public view can read status and only the private operator tab can start a period or approve a proposal.
2. Start RSI. Match each discovered Studio listener to its effective scheduler root and a healthy observer with a read-only mount. Use a known failed run from one Studio and verify its run ID and observer receipt under the same root.
3. With a reviewed development candidate, check the evidence, the current policy and the selected mode. Restart the orchestrator while waiting for manual approval. The pending action should retain its identity. A restart after dispatch must never silently issue the same model call again.
4. Inspect `systemctl --user show rsidemo.slice -p ControlGroup -p CPUQuotaPerSecUSec -p MemoryMax` and the corresponding `cpu.max` and `memory.max` in cgroup v2. Confirm the demo build and dedicated daemon are descendants before interpreting aggregate CPU and RAM in the cockpit.
5. With the updated Studio and bound Spark worker, start RSI before sending a fresh Stories request. Match the Factory's ingested report digest to the private cockpit receipt. Restart `rsi-orchestrator.service` with the same operations directory and confirm the receipt count is stable. Send a later comparable decode request and confirm its distinct receipt and review disposition. For an RSI-requested reproduction, also check that the Lab mailbox still contains only the original submission for that key.

Run `npm test`, `npm run verify:policy`, and `python3 -B -m unittest discover -s operations -p 'test_*.py'` from the package to exercise the local implementation.

## Component diagnosis of an accepted run

For a verified omission from `scheduler.next_work`, the action agent sends the Scheduler the cited node IDs and expected behavior. Set `scheduler_trial` to `true` in the private planner scope to reproduce the fault and check a bounded candidate in a temporary checkout. The default records the request only. Trial results never install or activate a patch.

For PC review run `node operations/managed-review-pc.mjs --component <run-id> <transport> <args...>` with a trusted transport that starts `node operations/managed-component-review.mjs <run-id>` in this package on the isolated Factory host. Each investigator uses a metered read-only PC completion. If a lead needs the return site, the host can revisit the same evidence with `revisit_boundary[run-id]` set to the retained diagnosis reference.

Only a cited capsule call in an autonomous, explicitly enrolled run can use `RSI_CC_ROUTES`. Use `--submit-receipt '<diagnosis reference JSON>'` after the run ID on the Factory command to submit an existing finding without another diagnosis. The proposal still requires Scheduler admission.

Give the RSI workspace its normal Factory map and A1 diagnosis allowance. In `planner-scope.json`, add a `component_sources` object keyed by the enrolled development run ID. Each entry contains that same `run_id`, the full Factory Git `revision` recorded for the run, and `files`, a mapping from approved repository-relative Python paths to SHA-256 digests from the original deployment. The required source manifest includes `jiuwenswarm/factory/plan_compile.py`, `jiuwenswarm/factory/scheduler.py` and `jiuwenswarm/ccv2/ccv2.py`. Additional enrolled files can include the selected capsule implementation and dispatch binding module. The workspace Factory checkout must contain the commit. A missing binding or differing source bytes leaves attribution unresolved.

Run `node operations/planner-admission.mjs diagnose RUN_ID` with the operations directory and subscription configured. The host verifies the original planning inputs, compiled node contracts and scoped run records. If a correction exists it also verifies the changed contract or graph. The run and repository investigators operate on separate read-only evidence. The repository investigator can request a bounded follow-up search within the pinned files. The lead cites both investigators and names an owner or missing evidence. The controller journals each invocation and its usage. Set `RSI_DIAGNOSIS_MODEL` to the Codex model selection and `RSI_DIAGNOSIS_MODEL_REVISION` to its operator-verified immutable deployment ID for reuse across processes. Without that pin, completed responses are reusable within this process. Cached responses must still pass the active validator. An uncertain invocation requires reconciliation.

At a scheduler decision that consumes a capsule result, issue the task-local `Host.call` with `key=run_record.component_call_key(task_id, node_id)`. Before selecting work, call `run_record.retain_component_boundary(store, task_id, node_id=node_id, call_id=receipt["call"])` or run `jiuwenswarm-factory --home HOME scheduler-boundary TASK NODE CALL_UUID`. Select from its returned `next_work` IDs. The host records the runnable, waiting, done and to-finalize node identities together with the committed graph revision. The reader replays that revision and verifies the retained request, release, inputs and outputs against the capsule host's call database. Historical checker calls can also be resolved through their host dispatch binding and output receipt. A missing or conflicting chain leaves ownership unresolved.

The cockpit can dispatch this investigation for an enrolled run after its normal diagnosis approval. A scheduler correction can produce a planner patch proposal only after attribution to the planner and the independent parent-reproduction check. Scheduler and CC findings are retained as diagnoses. The Python activation process independently resolves the reservation, proposal, exact candidate bytes, measured planner attribution and corrected run from the configured operations journal. The activation receipt retains the proposal and diagnosis references.

For PC acceptance, use a separate operations journal and the archived development case. Run `node integrations/m2/test-support/component-replay.mjs` there for the archived correction and controlled counterexamples. Add `--single-pass` for the same-input single-call comparison. The evaluator retains expected answers outside model contexts.

From the Factory checkout, run `python -m pytest -q tests/factory/test_rsi_blind_owners.py` to verify the production evidence for three shuffled batch-delivery faults. On the configured Factory PC, set `RSI_LIVE_OWNER_REPLAY=1` to also run the real admission tick and read-only diagnosis agents for each case. Each case gets its own checkout, Factory home, and RSI journal. The evaluator saves the diagnosis, citations, requested next check, and evidence in `batch-case*/result.json` under pytest's temporary directory. Use a fresh `--basetemp` directory to retain a particular run.

## Local planner admission

The timer scans scheduler handoffs, links applied changes to their recorded reason and evidence, and compares the parent and candidate on archived planning inputs. The supported target is `jiuwenswarm/factory/plan_compile.py`. An applied node contract revision or a single-node scheduler dependency update supplies the expected graph. The service replays both graph revisions for a dependency update. Node additions, cancellations and changes to the model prompt require a different evaluator.

Install the Factory and RSI package from the same checkout. The Factory Python environment needs its usual planner dependencies and TLC runtime. The RSI service and every Studio or scheduler process that can run the planner need Linux user namespaces, `bwrap`, and `/usr/bin/prlimit`. Set the Java and TLC paths in the service environment for installations outside the Factory defaults.

The admission unit sends compilation inputs over a private Unix socket to `rsi-planner-compiler@.service`. The worker runs as the same user, checks the Factory host revision and invokes the existing isolated compiler. This avoids nesting the compiler sandbox inside the admission unit's filesystem namespace. Static checks, TLC and registry writes remain in the admission process. Set `Environment=RSI_PLANNER_PYTHON=/absolute/path/to/factory/.venv/bin/python` in the compiler service's systemd drop-in when the Factory dependencies are in a virtual environment. Point both units at the same deployed package directory.

1. Run the existing operations installer. Set `FACTORY_PLANNER_RELEASES` to the installed operations directory's `planner-releases` path. Use the Factory Python interpreter to initialize it from the package directory with `echo '{}' | "$FACTORY_PYTHON" -IB integrations/m2/planner_trial.py init`. Give the RSI admission service write access. Give Studio and scheduler processes read access to the same directory, mounting it read-only when running in containers. Set `FACTORY_PLANNER_RELEASES` in those processes when deploying this revision. Keep each host-code revision and its registry together for in-flight plans and replay.
2. Write `planner-scope.json` in the private operations directory. Use absolute host paths visible to the service. The preservation case must identify a distinct accepted TaskInput. For example:

   ```json
   {
     "python": "/srv/factory/.venv/bin/python",
     "sources": [{"scheduler_root": "/srv/runs/factory-scheduler", "planner_root": "/srv/runs/factory-planner"}],
     "control": {"home": "/srv/runs/factory-scheduler/control", "planner_root": "/srv/runs/factory-planner", "run_id": "0123456789abcdef01234567"},
     "limits": {"per_day": 4, "per_case": 2, "timeout_ms": 90000, "context_bytes": 240000}
   }
   ```

   Both proposal counts are optional. Omit `per_day` and `per_case`, or set them to JSON `null`, to allow further attempts on each timer tick. A retry starts from the last saved edit for the same parent and evidence. RSI compares the new result to the original parent. Each model invocation uses the configured timeout and context limit.

3. Use the configured RSI Codex subscription for proposals. For a reproducible trial of an existing change, set `candidate_checkout` and `candidate_revision` to a Git directory and full commit. A fixed `defect` entry in the same format as `control` selects one case. For relocated cases, `origin_home` identifies their original absolute scheduler home. Older plans need a catalog whose digest matches their acceptance record. Optional `cc_root` and `include_builtin` select that catalog.
4. Enable the installed user timer with `systemctl --user enable --now rsi-planner-admission.timer`. Read results with `journalctl --user -u rsi-planner-admission.service`. The existing RSI journal records reservations, proposals, comparison results and Factory activation receipts. The compiler registry retains exact source bytes for replay.

New plans select the active compiler at synthesis. Existing plans and their replans use the version recorded at handoff. If a later applied correction reproduces a regression in the active compiler and its parent produces the required graph, the service automatically restores the parent. An explicit rollback uses `node operations/planner-admission.mjs rollback <active-sequence> <active-version>` with the same operations and release directories.

The orchestrator can apply an optional ceiling to one investigation. With the same operations directory, pass a JSON object containing the reservation's `key`, a `limit` and a `reason` to `node operations/orchestrator.mjs planner-limit` on standard input. The limit counts total reservations for that case. Zero pauses future reservations and `null` clears the orchestrator's ceiling. The decision is recorded in the RSI journal.

## Capsule change requests

On a Factory host an RSI controller can submit a proposal directly through its CLI. Use the controller workspace created by `rsi init`, the receiving Factory home, and an existing observation from the receiving task. The Factory Python interpreter must be able to import the deployed M2 runtime. The registered Factory checkout is its working directory.

```sh
node rsi/cli/index.js cc-request --workspace "$RSI_OPERATIONS_DIR/controller" \
  --home "$FACTORY_HOME" --task "$TASK_ID" --node "$NODE_ID" \
  --proposal cc-proposal.json --patch fix.diff --python "$FACTORY_PYTHON"
```

For an exact repair, the JSON file has this shape:

```json
{
  "mode": "direct",
  "cc": "example_capsule",
  "why": "The existing operation rejects a successful invocation on the enrolled route.",
  "finding_ref": {"id": "RSI finding record ID", "sha256": "RSI record digest"},
  "finding_id": "Factory observation ID in the receiving task",
  "parent_release": "sealed CC release digest",
  "check_profile": "example_regression"
}
```

Use a current development finding or a recorded RSI diagnosis from the same controller. `--patch` reads the exact file bytes, including the version increase. For `indirect`, omit `--patch` and `check_profile`, describe the expected behavior in `why`, and optionally pin the parent. For `new`, omit the parent as well and add a `capability` describing the missing operation. The CLI journals the immutable proposal and returns the Scheduler proposal ID. Repeat the same command to recover after interruption. Scheduler owns request admission and Factory owns release verification.

### Autonomous PC handoff

For a controller initialized against an older checkout, pass `--factory-checkout /path/to/deployed/M2` to the CLI to use the installed importer with the existing journal.

Factory enrolls the direct check under `constraints.cc_factory.patch_profiles` when it creates the receiving task. For example, a profile named `clamp_negative` can define the following operation and expected results. The parent digest must match the release bound by Scheduler.

```json
{
  "cc": "example_capsule",
  "parent_release": "<sealed parent SHA-256>",
  "operation": "reserve",
  "route": "ccv2-image",
  "regression": {"inputs": {"argument": -1}, "parent_outputs": {"result": -1}, "expected_outputs": {"result": 0}},
  "happy": {"inputs": {"argument": 10}, "expected_outputs": {"result": 10}}
}
```

`ccv2-image` uses the capsule's existing digest-pinned image. `ccv2-fixture` supports the bounded Factory expression runtime. An indirect fix through the built-in generator needs an enrolled intake and prior Factory fixture qualification for the parent on that host. Other generation routes use the configured CC Factory provider.

For an ordinary native callable, set the direct check profile's `route` to `ccv2-native-image` and its `runner_image` to a local Docker image ID or repository digest. The task operator selects an image containing the native command and its dependencies. The parent regression, child regression, child happy path, and the requesting node's call all execute the original declared command in that image. The capsule retains its native binding. This route supports operations whose effects are empty or limited to `process.exec` and whose ports require no resource handles. The container has no network or workspace mount.

The child release digest covers its source, declaration, qualified operation and runner image. Reopening or resealing the installed child preserves that identity. Changing the image or operation produces a distinct release. Run the qualifier and consuming node with the updated CCv2 host. Experimental registrations created by earlier PR builds with a separate `native-runner.json` require fresh qualification from the parent and original patch.

For an operation that reports a defect as a CCv2 error, use `"parent_error": {"code": "INVALID_FIXTURE"}` in place of `parent_outputs` in the regression case. Factory requires a schema-valid error from the parent process and complete successful outputs from the repaired child on both checks.

For a Lab Markdown handoff, attach the original `.diff` or `.patch` file to the report and include `"patch_evidence": {"path": "/absolute/path/to/repair.diff", "sha256": "<attachment digest>"}` alongside `direct` on the enrolled route. The orchestrator must be able to read this file. Before diagnosis it checks the file against the report attachment and saves the exact bytes. A Markdown action can select that saved patch by returning `{"action":"direct","cc":"...","why":"..."}`. If the attachment or matching file is unavailable, the handoff can still request an indirect repair.

Set `RSI_CC_ROUTES` in the operations `runtime.env` to an absolute path visible to the orchestrator and the host importer. Enroll only diagnosis runs with a receiving Factory node and evidence. The socket receiver independently reads the host-owned enrollment. The model never chooses a filesystem path or executable.

```json
{
  "routes": [{
    "run_id": "enrolled diagnosis run ID",
    "factoryPath": "/srv/m2-checkout",
    "python": "/srv/m2-checkout/.venv/bin/python",
    "home": "/srv/factory/enrolled-run",
    "task_id": "receiving-task",
    "node_id": "receiving-node",
    "finding_id": "Factory observation ID",
    "direct": {
      "cc": "example_capsule",
      "parent_release": "sealed CC release digest",
      "check_profile": "example_regression"
    }
  }]
}
```

The optional `direct` entry enables patch proposals for that capsule and parent. It refers to a check profile already enrolled on the receiving Factory task. Omit the entry to allow behavioral proposals only. Install the bundled units, enable `rsi-cc-submit.socket` with `systemctl --user enable --now rsi-cc-submit.socket`, then restart `rsi-orchestrator.service` to pick up the environment. The receiver runs with the Factory account's existing access to the enrolled home. The orchestrator retains its read-only view of Factory data.

In Autonomous mode, an eligible diagnosis of an enrolled run can produce a structured proposal. RSI records the original finding and proposal before handing it to the local receiver. A restarted controller reuses the same submission and receipt. Changing the route requires a new diagnosis before automatic delivery. Manual diagnosis continues to return an advisory. An operator can use the CLI to submit an explicitly reviewed proposal.

When a diagnosis identifies a needed change but lacks the capsule ID, the orchestrator saves the finding and dispatches a read-only QA lookup under the active allowance. QA can inspect operation names, capsule IDs and release evidence from the enrolled Factory node. An existing-capsule repair needs a verified ID and parent release. A new-capsule proposal needs evidence of the missing capability and an available ID. Direct fixes retain the diagnosis patch and its enrolled parent.

The operator cockpit shows lookup progress under **Capsule lookup**. A temporary receiver failure schedules another attempt with backoff. If the evidence is ambiguous, RSI keeps the request pending and checks for updated inventory before spending tokens on another QA call. Other capsule submissions can proceed while QA works. The original request resumes automatically when the checks pass.

### Durable repair cases

An enrolled repair retains the original finding, claim, success criterion and next actor in the controller journal. A route can pin a consumer check in its `success` field. For example, a numeric result can use this shape (supply the actual digest when enrolling).

```json
{"kind":"node","operation":"evaluate","inputs_sha256":"<SHA-256 of fresh CCv2 inputs>","output_path":["result","max_abs_error"],"expected":1}
```

Compute the input digest with Python's `hashlib.sha256(jiuwenswarm.ccv2.ccv2.encoded(inputs)).hexdigest()`. This preserves integer precision and the JSON representation of floats. Factory registration leaves the case open. The enrolled host checks the CCv2 call ledger against the requesting node, its dispatch, registration, child release, operation, input digest and expected output. Historical acknowledgements on a matching enrolled route can restart receipt collection. Routes without a machine-checkable criterion retain an open case.

For a performance claim, enroll `kind: "lab"` with the sealed `contract_sha256`, `test_id`, `workload` (or null), `metric`, `unit`, `baseline_arm`, `candidate_arm` and nonnegative `minimum_gain` in that unit. For named indirect proposals, the case records the parent release from Scheduler's admitted request. The Factory queue can attest paired `decode_ms_per_token` cells for image-backed CCv2 operations. Enroll each subject's immutable image and exact capsule command as described in the [Lab Manager guide](../../../jiuwenswarm/factory/ccs/lab_manager/LAB-MANAGER.md#measuring-an-image-backed-capsule-repair). Each arm must trace to its own native worker result and Manager evaluation under the requesting node. A benchmark without those links leaves the case waiting for Lab. A regression, no improvement, or insufficient gain returns the comparison to diagnosis.

With the operations directory and enrollment configured, run `node operations/orchestrator.mjs repair-cases` to see the durable state. `repair-poll` processes outstanding receipts once. The daemon does this during its normal tick even after the token allowance runs out. To stop a case, pass `{"case_id":"…","reason":"…"}` on stdin to `repair-stop`. For a diagnosis awaiting more evidence, pass `{"case_id":"…","ref":{"id":"…","sha256":"…"},"reason":"…"}` to `repair-evidence`. Diagnosis consumes the new evidence under the existing allowance and approval controls.


### Diagnosis case context

Diagnosis receives a short case summary assembled by the orchestrator from journaled receipts. It
labels comparison attachments, QA receipts, underlying Lab documents and model packs by their
distinct roles. For earlier terminal failures, the orchestrator can verify the requested mode
against the enrolled run and workload contract. An unavailable contract leaves the mode unknown.
The summary shows the four most recent QA assignments. The Diagnosis tool `ask_orchestrator`
accepts a case question, searches earlier case receipts, and returns the matching facts and
source handles. The investigation chat records the question and reply. A question without
matching evidence receives an explicit unresolved response.

### DeepAgent Diagnosis and Factory QA

The standard orchestrator and allowance issuer default to Jiuwen DeepAgent with `agent_invocations` accounting. An active CLI allowance stays on the compatible CLI runtime when no runtime override is supplied. Set `RSI_DIAGNOSIS_RUNTIME=codex` on both processes for an explicitly enrolled CLI workflow.

For a PC-authenticated subscription use `RSI_DIAGNOSIS_PROVIDER=pc-subscription`, pin the model with `RSI_DIAGNOSIS_MODEL`, and configure `RSI_DIAGNOSIS_PC_URL` plus `RSI_DIAGNOSIS_PC_TOKEN_FILE` on the Factory host. The private SSH relay serves the host's loopback and forwards model rounds to the authenticated PC CLI over stdio. Jiuwen owns the tool loop. On the PC, `operations/pc-relay.py connect --help` describes relay launch, readiness, native completion receipt capture, and shutdown. The PC credential stays with its existing CLI profile. The host records each matching provider intent and receipt, including input, cached input and output tokens. Unknown usage stops new model work until exact receipts can be reconciled.
Configure `FACTORY_AGENT_OPENAI_BASE_URL`, the corresponding Factory model credentials,
and `RSI_DIAGNOSIS_MODEL` or `FACTORY_ACTOR_MODEL`. The Python selected by
`RSI_DEEPAGENT_PYTHON` must have the Factory openJiuwen SDK installed. Grant an
agent-invocation allowance through the existing Start or allowance control. Existing
Codex grants retain their recorded invocation unit. The default runner is Codex.

Diagnosis receives the case, capabilities, skills, available corpus leads and prior
attempts. It can request more corpus entries, target-specific RSI memory and
case-linked evidence. For a run with an enrolled CC route, Diagnosis can ask a
separate read-only Factory QA agent to inspect the route's capsule inventory.
QA cites the verified inventory digest. The cockpit links these reads and reports
to their case. Both agents share the diagnosis token reservation and deadline.
The existing change admission and receipt checks govern subsequent work.

Set `RSI_DIAGNOSIS_WEB_SEARCH=1` to allow the public technical-keyword search tool.
The tool transmits canonical terms from `web-search-policy.json` through the
configured DuckDuckGo providers. It records accepted, rejected and unavailable
searches. A public source can guide an investigation. Performance closure still
requires a matched local Lab comparison.

### Resume a Lab diagnosis with report QA

On a DeepAgent Lab turn, Diagnosis can call `request_lab_qa` with a question about the
measurement. Its provisional answer and the outstanding question are journaled together.
An operator can also ask about a completed Lab turn with `orchestrator.mjs case-qa-request`
using JSON on stdin with `case_id`, the original dispatch `key`, and `question`.
The cockpit displays the wait while unrelated requests continue.

Set `RSI_LAB_ARTIFACTS_DIR` to the Lab Manager's read-only content-addressed artifacts directory.
When Report QA is waiting, the orchestrator reads the pinned report there and follows its
declared `summary.json` digest. Missing evidence stays pending across restarts.
For a paired run, enroll `lab_pair` on the current `case-qa-request` and set
`RSI_LAB_CONTROL_URL` to the Lab Manager. Each role pins its run, task, executable,
image manifest and launch digest. Both share the target, pack and workload digest.
The orchestrator verifies both worker reports, contract documents and summaries before
queuing QA. A terminal Lab failure contributes its run identity and error as evidence;
it supplies no metric values. Re-reading the same results with `case-lab-receipt` and the original
`case_id` and `key` returns the existing attachment receipt. The submission caller owns Lab scheduling. The orchestrator only reads results.

An operator can also deliver the original envelope and its declared summary through
`case-qa-attach` using the same `case_id` and `key`, plus local `report_path` and
`attachment_path`. This operator input verifies both byte digests before queuing a
read-only QA invocation under the active agent allowance. The daemon retains the reply
and evidence and queues Diagnosis on the same case, subject to the normal approval mode.
For redelivery, `case-qa-receipt` accepts `case_id`, `key`, and the QA result `ref`.
Only the result of the recorded QA invocation can resume that turn. Report QA currently
reads metric semantics from the enrolled summary. Factory catalog QA remains available
during an active non-Lab turn. For Lab investigations, a Factory QA question ends the
current Diagnosis turn. The orchestrator checks the enrolled route pin and runs Factory
QA with its own metered deadline, supplying a verified first inventory page. Factory QA
can query further pages and must cite inventory it received. Diagnosis resumes with the
reply under the same case ID. An interrupted or unconfirmed QA invocation remains
subject to the existing receipt reconciliation rules.


## Predictive runtime waves

Use the [Scheduler prediction contract](../docs/RSI-PREDICTION/TASK.md) in an isolated host with Node 24, Python 3.12 and NumPy. Set `RSI_MANAGED_PYTHON` to the approved Python interpreter if it is not `python3`. The stock ordering and both Ridge predictors need no checkpoint. Optional BoTorch and TabPFN adapters require their qualified runtimes and TabPFN needs its pinned local checkpoint. An adapter's source bytes and dependency versions are part of its identity.

The host supplies the controller and explicitly approved enrollment. It must validate the operator grant, expiry, case, policy revisions and budget before opening each future boundary. Running plans retain their original pins.

1. Import `openRuntimeWave` from `prediction-wave.mjs`. Pass the controller, enrollment and an `authorized` callback that checks current authority. The [connected fixture](prediction-wave.test.mjs) shows a minimal enrollment. The observer and Lab host own the case, verified proposal and original measurements.
2. Use the returned `job.job_id` as the idempotency key. An unfinished reservation can already be in flight. Check transport status before dispatch. The Factory must call `scheduler.admit_engine_experiment(job)` and execute the admitted recipe. A completed job needs no dispatch.
3. After the host records the exact Lab receipt and verified Cockpit result, call `wave.release(delivery)` with the job ID, request ID and report digest. A failed quality result remains in history and cannot become a parent. Reopening the same enrollment recovers its reservation. Use the next approved boundary and current proposal for another selection.

This interface does not run a shared service or provision model access. For a frozen finite menu, the lower-level `python -m jiuwenswarm.factory.engine_prediction` accepts one JSON request on stdin. Use `enroll`, then `recommend` for adaptive policies, `reserve`, `record` and `verify`. See the [CLI fixture](../../../tests/factory/test_engine_prediction.py) for the request schema. The caller is responsible for authenticating Lab evidence before using the lower-level interface.

## Qualify two consecutive matrix dispatches

Prepare the private enrollment with `operations/qualify_matrix.py` using measured worker configs, the retained same-case Lab receipt and its UC6 evidence. Preparation verifies each executable and pack identity, one physical binding per compute/data pair, distinct runtime recipes, historical report hashes and the frozen policy. Obtain the human approval for the emitted subject, then pass it as the grant to the standard `python -m jiuwenswarm.factory.matrix_prediction` enroll action. Repeating preparation with the same catalog reproduces the same subject.

Set `RSI_ENGINE_QUALIFICATION_ENROLLMENT` to the sealed file and `RSI_OPERATIONS_DIR` to the private fork. Configure the authenticated model relay, enrolled Factory QA socket and routes, actual Lab artifact archive, and managed Python. Start `node operations/qualify-engine.mjs` from the RSI package. It supervises the standard orchestrator daemon, binds a fresh read-only observer, and exercises a restart at a persisted QA question. The native Factory node selects a sealed physical row. The Manager and Lab execute its reservation. RSI admits the measurement into the next prediction boundary after the observer and live UC6 confirm its lineage.

A wire intent with missing usage holds further model reservations. Preserve its invocation ID and the original PC receipt. The standard `reconcile-provider` command accepts a matching receipt on stdin. A settled invalid turn can be retried under the corrected adapter revision while retaining the original charge.

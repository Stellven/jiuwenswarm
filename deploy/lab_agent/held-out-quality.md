# Held-out quality evidence for Bluezone candidates

[D1, D5 and D8 candidates](https://github.com/Stellven/Inferece-Engine-SW-Factory/issues/228) need a passing quality receipt before Scheduler carryover. The Stage 1 and Stage 2 performance checks keep their own results. The quality comparison uses two independently admitted single-GGUF releases so a high-precision reference can use a different pack from the candidate.

## Pin the plan before evaluation

Choose the high-precision reference and held-out datasets with the benchmark owner. Use the same checkpoint lineage and scored cases for both arms. Freeze the plan before either Lab quality run. The plan pins each arm's `candidate_id`, native executable SHA-256, raw GGUF SHA-256, and `launch_sha256` from `release.digest_of(release_document['launch']['arms'][arm_id])`.

The plan also contains `dataset_sha256`, `scorer_sha256`, the ordered `case_ids`, `corpus_sha256`, and `corpus_token_count`. The default maximum accuracy loss is one percentage point. Set a separate `perplexity_max_ratio` using the benchmark owner's policy. A missing perplexity limit leaves the verdict inconclusive. Tiny identical accuracy panels can also be inconclusive when the confidence interval exceeds the allowed loss.

Pin `release.digest_of(normalize_quality_plan(plan))` in `contract.extensions['factory.held-out-quality']` on both Lab requests. Each extension carries `plan_sha256`, `role` (`reference` or `candidate`), and the single `arm_id`. Pin the exact Scheduler `choices` on the candidate's contract. Compiled packages already carry the candidate ID in `origin`. For other packages, seal `candidate_id` in the extension. The quality comparison preserves the separately retained same-format performance control.

## Collect the held-out evidence

The IFBench adapter currently supports managed single-GGUF GSM8K archives with retained strict-match sample scores. For a planned archive, use its custody-pinned artifact digests to inspect the dataset and scorer identity.

```sh
python3 -m benchmarks.ifbench quality-pins \
  --run reference-run --benchmark gsm8k_sample --pins reference-files.json
```

For manual certification the approved plan includes a `protocol` object. Use version `ifbench-ppl/2` and pin `context`, `batch` (equal to context), `chunks` and each arm's `perplexity_sha256` under `reference` and `candidate`. For example, a context and batch of 512 with 16 chunks score 4,080 positions.

The managed server must own its local IPv4 loopback listener. The report pins `requests.jsonl`. Each strict GSM8K sample must match one successful request to that server during the corresponding benchmark, including prompt, raw completion and extracted answer. Keep the manifest, report, server log, request log, results and samples together. Archives without that evidence remain available for analysis. Certification requires a new run.

For each arm in `sources.json`, provide the managed run directory (`run`), benchmark name, the sealed release envelope (`release_path`), `arm_id`, model path (`model`), and the `executable` and SHA-256 of that build's `llama-perplexity`. Each arm's `pins` map names the SHA-256 of its `manifest`, `report`, `server_log`, `results`, `samples` and `release` files. If you supply a separate `requests` digest, it must match the report. Include the common held-out `corpus` path and `context` at the top level. The adapter reconciles case-level scores, matches the release and effective runtime settings, and retains both perplexity logs.

```sh
python3 -m benchmarks.ifbench quality-evidence \
  --plan quality-plan.json --sources sources.json --out quality-arms.json
```

Each arm's Lab report must retain that arm's evidence object as `held-out-quality-arm.json` and report its matching `perplexity` metric. The Manager must collect both complete reports and their verified attachments before certification. Local archives alone can support analysis and fixture development.

```sh
python3 -m jiuwenswarm.factory.lab_quality_report quality-plan.json \
  --store /path/to/factory-store \
  --reference reference-task-id reference-agent-request-id \
  --candidate candidate-task-id candidate-agent-request-id \
  --out candidate-quality-receipt.json
```

The command produces a Manager-retained quality observation and exports a supplemental sealed receipt. The verdict can be `pass`, `fail`, or `inconclusive`. The Scheduler checks the observation, original Lab report digests, choice map, executable, model and launch when a tactic supplies `candidate_request_id` and `quality_evidence_id`. The Factory host passes the intended parent's exact identity as `quality_parent_identity` to `plan_matrix_batch`. A quality-required parent remains pending until that identity matches the retained report and the receipt.

The engineering report treats an offline leaderboard receipt as unverified unless its identity matches `compiled_receipt.quality_identity` in the separately sealed wave handoff. The qualified Pareto frontier includes quality-gated candidates only after that check and a passing verdict.

## Run automatically after Stage 2B

On a Bluezone Manager with a local native worker, set `held_out_quality` in its operator configuration to a map from the exact compiled candidate ID to an absolute profile file. For example, a Manager configuration fragment might contain the following entry.

```json
{"held_out_quality": {"granite-kv8": "/srv/lab/profiles/granite-kv8.json"}}
```

The Manager reads this file at registration. It verifies the sealed Stage 2B executable, model member, complete launch (including any logical pack mount) and option choices. The Factory host must provision the shared GPU lock directory in `FACTORY_GPU_LOCK_DIR` and keep the server and perplexity executable for each arm together with that build's runtime libraries. A profile must use the GPU UUID of the performance measurement. Only deploy operator-reviewed binaries and runtime libraries. The HTTP screening request cannot supply executables or paths.

Each profile is a JSON object with the following fields.

| Field | Value |
| --- | --- |
| `candidate`, `reference` | Each has `candidate_id`, `server`, `engine_sha256`, `model`, `model_sha256` and `launch`. Use absolute file paths for the server and single GGUF. Copy the candidate launch verbatim from its sealed release. Supply `argv` and `env` for the higher-precision reference. Keep the Stage 1 `-m {pack}/<member>` and `-np 1` arguments. The adapter resolves the single admitted model once and owns the loopback host and port. Omit `-m` for an implicit single-member launch. |
| `choices`, `gpu_uuid` | Exact screening option map and NVIDIA GPU UUID. |
| `dataset`, `indices`, `max_tokens` | Canonical OpenAI GSM8K test JSONL file, ordered distinct zero-based indices and greedy answer length. The adapter checks the complete split SHA and uses the repository's exact-match scorer. |
| `corpus`, `corpus_sha256`, `context`, `chunks` | Separate held-out text file, SHA-256, even context and fixed chunk count. Each chunk contributes half its context minus one scored position. Keep quality questions and corpus separate from all screening prompts. |
| `cuda_root` | Absolute path to the approved toolkit. Its `lib64` entries must resolve inside the toolkit. |
| `candidate.perplexity`, `reference.perplexity` | Each arm needs its own absolute executable path, `perplexity_sha256` and `libraries`. A shared file is acceptable if its digest and actual mappings match both plans. |
| `model_id` | Optional campaign model ID for scoped historical lookup. |
| `accuracy_margin_pp`, `perplexity_max_ratio` | Maximum paired accuracy loss in percentage points (default and ceiling 1) and independently approved candidate/reference perplexity ratio. There is no default ratio. |

For each arm, build the approved library map from its trusted release directory and toolkit. Use `bluezone_runtime.engine_libraries(Path(arm["server"])) | bluezone_runtime.cuda_library_manifest(Path(profile["cuda_root"]))`. Freeze this map as `arm["libraries"]` before registration. The `gsm8k-ppl/2` protocol binds these maps, the two tool digests, GPU, generation limit, context, batch and chunk count. The candidate's application libraries must match the sealed Stage 2B runtime. Both native processes must provide verified executable and library mappings on the selected GPU.

The performance campaign runs normally. After the Stage 2B result passes, a background worker obtains the shared GPU lease and issues distinct reference and candidate Lab requests. Other screenings continue. Stable request IDs permit recollection after restart. The worker checks GPU placement, retains raw completions and logs, and embeds the verdict and deltas in the candidate report's `sections.held_out_quality`. Both reports must pass their own required checks. Before issuing or reusing a receipt, the Manager verifies the logged launch and GPU, replays the pinned GSM8K scorer on the ordered raw responses and parses the independent perplexity estimate and token count. Missing or inconsistent logs prevent certification.

On shutdown the Manager stops quality dispatch and cancels waiting jobs. A running child retains the GPU lease through process exit. Interrupted attempts keep partial files under `quality-runs/<task>/failed-<request>/` in the private Store. A retry uses a new request ID for a failed arm and reuses any previously published arm. Keep the Store and mailbox together when restarting.

A missing profile produces `inconclusive`. A changed plan, invalid evidence or worker error blocks promotion. Check `quality_reason` in the screening response. The Manager writes the engineering view under `<factory_home>/lab-screenings/<screening_id>/`. Each campaign requires unique candidate IDs. The leaderboard rejects ambiguous screening results and shows measured performance even for excluded candidates. Only a verified quality pass is eligible for the frontier.

To verify an operator profile independently of the performance stages, run the same paired worker against a separate Store.

```sh
python -m jiuwenswarm.factory.lab_quality_run /srv/lab/profiles/granite-kv8.json \
  --store /srv/lab/validation-store --out /srv/lab/validation-result.json
```

This command certifies quality only. It does not establish Stage 1, Stage 2 or winner status. The reference request and candidate request in `values.sources` can be replayed with the retained-report command above.

## Carry a certified winner

A performance winner's tactic must be recorded under its quality task with the matching candidate request, evidence ID and matrix choices. The Scheduler reads its Factory Store and revalidates the exact intended parent. For native selector and dispatch tools, the host can set `FACTORY_QUALITY_PARENT` to a read-only JSON file containing the Store path (`store`), `target_profile`, `task_id`, `evidence_id` and `identity`. Use the operator's intended executable, model, launch and candidate ID for the identity. The tools open that Store read-only and recheck both reports before allowing carryover. No inline leaderboard claim or tool input grants approval. The standalone Cockpit source-wave runner does not promote tagged sources from performance data alone.

Direct dispatch checks the assembled control before writing a bundle. Supply the executable digest as `compiled_receipts.stock.executable_sha256`, the GGUF digest in the selected model pack and all effective launch flags and environment variables in the selected options. Include the ordered `launch` object from the release when argument order matters or the launch has mounts. Native controls also need the Stage 2B `libraries_sha256`. Any supplied local files must match their digests. A restrictive slot or retained measurement also applies to older records with the same model, target and active choices.

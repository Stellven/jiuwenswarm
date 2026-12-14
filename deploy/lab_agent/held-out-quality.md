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

For each arm in `sources.json`, provide the managed run directory (`run`), benchmark name, the sealed release envelope (`release_path`), `arm_id`, model path (`model`), and the `executable` and SHA-256 of that build's `llama-perplexity`. Each arm's `pins` map names the SHA-256 of its `manifest`, `report`, `server_log`, `results`, `samples` and `release` files. Include the common held-out `corpus` path and `context` at the top level. The adapter reconciles case-level scores, matches the release and effective runtime settings, and retains both perplexity logs.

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

The automatic handoff from a compiled Stage 2B finalist to the two quality runs remains an integration step. The current Cockpit wave runner keeps quality-required candidates pending until it can consume the Manager receipt. Live Granite certification requires the selected reference, pinned corpus and a Bluezone worker that can run both admitted arms.

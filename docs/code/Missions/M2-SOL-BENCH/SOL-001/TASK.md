# SOL-001 — Optional SOL-ExecBench in M2 Lab

## Identity
Revision 2, 2026-12-10. Parent: [TASKS](../TASKS.md). Executor: Codex and delegated
runner/integration/environment collaborators. User requested a GitHub branch,
implementation, real tiny GPU evaluation and actual Discord delivery.
Base: M2 `0f66958132a4cdc63dd1787fb0bfbbe273e696e6`; branch `M2-SOL-Bench`.
Scope is the bounded Lab journey; no master-PRD changes or unrelated deployment.
Affected code: `deploy/lab_agent/sol_execbench.py`, `lab_loop_manager.py`,
`spark_command_adapter.py`, focused tests, live qualification utility and docs. Follow-up scope includes shared report context,
Discord summaries and Markdown rendering with their focused checks.

## Spec Kit registry
One feature directory: `docs/code/Missions/M2-SOL-BENCH/SOL-001/`.
[spec.md](spec.md) owns acceptance, [plan.md](plan.md) design/procedures,
[tasks.md](tasks.md) progress, `evidence/` actual retained runs.

## Dependencies
Existing Factory contract/package/report and authenticated HTTP mailbox are
consumed unchanged. Runtime requires a host-enabled pinned SOL evaluator,
compatible CUDA GPU, idle physical measurement slot, and Discord configuration.
Missing GPU/Discord does not block independent implementation or unit checks.

## Interface SOL-IF-001@r1
Provider/consumer: SOL-001 Manager → SOL-001 Agent runner → existing report collector.
Input: optional `sol_execbench` JSON containing bounded inline official definition,
workloads and submitted solution source content. No caller-supplied executable,
host file path or shell command. Normalize/validate and seal under contract
extension `factory.sol-execbench`; canonical input digest binds received results.
Host controls interpreter and opt-in. At most two workloads and bounded timeout.
Output: independent per-workload correctness and latency (ms), input digest,
evaluator/environment identity and raw official traces as SHA-addressed attachments.
GB10 measurements carry no official B200 SOL score or engine-speedup claim.
States: completed only for valid complete official results; failure/unavailability
is retained explicitly and cannot satisfy a requested correctness check.
Timeout/cancellation must stop child processes. Existing request IDs, retries,
report custody and notification deduplication are retained. No request installs
dependencies or modifies the host runtime. Existing requests without SOL unchanged.
Source validation and runner in `deploy/lab_agent/sol_execbench.py` implement this IF.
Verification: V01 runner, V02 package/report boundary, V03 live journey.

## Changes and unresolved decisions
Initial feature authorized by user 2026-12-10. Exact available GPU dependencies and
Discord destination are discovered during preparation; conclusions go in tasks.md.

## Revision 2: report subject and coverage
User requires future reports to identify what was tested (LLM, engine, hardware)
and which benchmarks/cases ran. Read the sealed package and stored evidence;
share an allowlisted context between Markdown and Discord. Preserve requested
versus observed identity and failed/not-run/unknown coverage. Do not publish
raw prompts, host paths, environment values or credentials in the new fields.
No wire-schema change, altered report digest, or claim of RSI delivery. The live
qualification also reads back the Discord message and its Markdown contents.

## Revision 3: Scheduler and combined evaluation
User follow-up expands the qualification beyond the direct SOL experiment API.
Use real Scheduler and Actor delivery through existing LabManager capabilities,
a sealed engine/model identity, explicit small benchmark cases, independent
profiling, and one collected report automatically delivered to Discord. Preserve
production services. Do not substitute an unrelated stock engine or precollected
benchmark results for the dispatched subject.

SOL-IF-001@r2 extends the existing factory.ifbench contract extension with an
optional explicit tests list, config_sha256, and profile_set. The Manager preserves
test-to-workload grouping and adds separate SOL cases. The Agent validates the
configuration and subject, runs the selected benchmark set and a distinct profile
set, then SOL after engine teardown. Raw traces and per-stage execution identity
are retained; unavailable tests stay not_run, not smoke-derived passes. Existing
contracts without these optional fields preserve their defaults.

## Revision 4: latest M2 integration and forwarded notification repair
User authorized committing the frozen candidate, synchronizing latest M2,
repairing P0 forwarded admission and P2 aggregate report wording, adding P1
compiled-package compatibility and local Linux HTTP verification, and pushing
the branch for PR preparation. Integrated base: `2c2028f5` (includes #193/#201).
Preserve exact request/package/node authority, destination-bound durable intents,
recovery and deduplication. Only authenticated forwarded custody grants notification
authority; skipped admission remains visible and retryable. No global legacy bypass.
The prior candidate-05 code matches the normalized frozen manifest; tasks.md alone
had an additional historical attempt-05 conclusion before the initial commit.
No production deployment, real Discord delivery, GPU rerun or threshold relaxation
is authorized in this revision. No dedicated SOL Issue was found in GitHub search;
PR preparation must flag the pending Issue instead of inventing an Issue number.

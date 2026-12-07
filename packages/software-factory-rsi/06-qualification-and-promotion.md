# 6. Qualification and promotion

Two decisions are always made separately:

1. Does the engine patch meet its contract? (factory: the Verifier decides, and RSI has no say)
2. Does the revised factory produce accepted improvements more reliably or efficiently across distinct tasks? (RSI)

## Two stages

A change is judged twice, and the two results are never reported as one.

| Stage | Question | Judged on | By | Result |
|---|---|---|---|---|
| Component qualification | Does the child do its own job better than its parent, within its contract? | The object itself, on hidden inputs, in the session | Referee | Session ends `QUALIFIED`; RSI admits the child to the sandbox |
| Factory confirmation | Do fresh factory runs using the child beat fresh runs using the parent? | Whole fresh factory attempts on tasks not used in the session, and the engines they produce | Lab, then referee | RSI promotes the child to live plans |

A child that passes the first stage is a better component. Only the second stage makes it an RSI result.

## Qualifying a child

Everything below is frozen in the session and target profile before any code is proposed.

| Element | Rule |
|---|---|
| Mandatory tests | The child passes every mandatory parent test. No exception for a large gain |
| Primary score | Count of passed tests. Decides first |
| Secondary score | Paired timing, only when pass counts are equal |
| Pass gain | At least `min_pass_rate_gain`, with a one-sided exact paired binomial test at `alpha` |
| Timing gain | At least `min_timing_gain`, and above `noise_multiplier` times the calibrated noise; 7 paired rounds in alternating order after 5 warm-up batches |
| Missing results | A missing or crashed unit counts as failed, in the full denominator. Above the missing limit the evaluation is invalid (section 4) (RRSI) |
| Liveness | A quick start-up check proves the child loads and runs. It gates entry to evaluation and is never evidence of improvement (RRSI) |
| Repeats | 1 per fixture for a deterministic target, 3 for a model-backed one |
| Data | Four distinct splits. The proposer sees visible results only. The hidden loop split has a query budget per session and for life. The hidden final split is used once |
| Integrity | Custody, mutation and effect checks pass; the referee signs |

Session outcomes: `QUALIFIED`, `NO_IMPROVEMENT`, `INVALID`, `ERROR`, `CANCELLED`, `SECURITY_HALTED`, `UNEVALUATED_CANDIDATE`. All are kept and reported, including no-gain and inconclusive sessions.

## Cost for gain (RRSI)

The factory's rule decides on passes first and timing second. It has no rule for a child that passes more but costs more. This policy adds one, as a proposed extension to the frozen scoring (see `OPEN-QUESTIONS.md`).

Cost is the median total tokens of an execution, with median duration reported beside it (`proposed`; both are already on the scorecard).

| Case | Rule |
|---|---|
| Pass gain qualifies | Relative cost growth must be at most `allowance + rate x pass-rate gain`. Start at allowance 0.10 and a rate that permits about 25% more cost per additional pass, both `proposed` from RRSI's coding values |
| Passes equal, inside noise | Qualifies only by a timing gain under the existing rule, or by a cost saving above cost noise. Never by a score difference inside the noise band |
| Any case | A child is never credited for being new or for adding a component. RRSI's novelty bonus is not copied |

## Lineage-best floor (RRSI)

A child is compared with its parent in paired runs. In addition, its pass rate must be at least the best pass rate any version in its lineage reached on the same frozen split, less the calibrated noise. This stops a sequence of noise-sized losses, each acceptable against its own parent, from walking a capability downhill. The floor uses a stored figure, so it is a necessary condition only; the paired comparison with the parent still decides.

## Factory-side guards (RRSI)

Rates the pass count cannot see, each with a limit fixed before scoring. A child that crosses one does not qualify, whatever its gain.

| Guard | Limit, `proposed` |
|---|---|
| Share of executions producing a valid, complete output | Drops by no more than 0.03 |
| Share of executions ending with no output | Rises by no more than 0.02 |
| Undeclared behavior in conformance | No new items |
| Tasks that move from pass to fail | Reported one by one; more hard drops than hard gains does not qualify |

## Engine key features as guards

The architecture document lists seven key features of a delivered image. For RSI they are the engine-side guards: a factory change is judged on fresh factory runs, and the engines those runs produce must still hold every one.

| Key feature | Pass criterion (from the architecture document) | Role in RSI |
|---|---|---|
| F1 Starts and answers | Container starts, health check passes, streaming works | Guard. Failing it voids the run |
| F2 Answers are correct | Accuracy not below the official implementation on the same questions | Guard |
| F3 Still correct on long inputs | Correct as the context grows | Guard |
| F4 Results are stable | Identical output on repeat at temperature 0; unchanged under concurrency | Guard |
| F5 Single-user speed | Prefill speed, generation speed, TTFT across context lengths; reported, no threshold | Target or reported quantity |
| F6 Multi-user throughput | Throughput, latency, goodput as concurrency rises; reported | Target or reported quantity |
| F7 Fits in memory | Peak memory within budget during F2 to F6; never killed by the OS | Guard |

F5 and F6 have no pass mark in the architecture document. A target profile that uses one as its target fixes the margin itself, before scoring.

Two warm-up rules exist and both stand. The factory's frozen timing rule for comparing a parent and child (5 warm-up batches, 7 paired rounds) applies to the referee's timing of the CC itself. Measurements of an engine in the lab discard the measured number of warm-up requests (section 4).

Evidence used to qualify or promote comes from the Full run size, with no profiler attached (section 4). Smoke and Standard runs are for liveness, pilots and diagnosis.

## Guards specific to engines

Beyond the key features, a child that helps one workload may hurt another. Each target profile names guard quantities and their limits before scoring, taken from the contract: another workload's `decode_rate`, p95 time to first token, peak memory, output correctness and quality. A child that crosses a guard does not qualify, whatever its primary gain.

## Admission

For the local planner compiler, a passing cross-run comparison and an independent admission decision authorize activation. The reviewer cites the changed node and field on an independent task and explains its benefit. When revision is needed, RSI retains the candidate, cause and actionable feedback for the next edit. Factory atomically records the compiler digest, parent, evidence and generation. A concurrent change to the active compiler invalidates the proposal. New plans select the admitted version. Existing runs retain their pins. The same review can authorize restoring a prior compiler.

RSI admits. When a session ends `QUALIFIED` with the referee's signed evidence, the critic review passed and no guard is crossed, RSI writes the admission for the child itself. This holds for all three factory targets: a CC version, a verifier (check bundle) version and a Planner version, which includes a library workflow version. No owner sign-off sits between qualification and admission, with one exception: a verifier change that loosens the Verifier is admitted only after a human approves it (section 5). RSI's own skills and code follow section 8.

An admitted version is used from the next run. Admission and promotion never pause the factory, never change a run in progress and never change a verdict the Verifier has given.

What keeps this safe is that admission is mechanical, not a judgment by the proposer: it is conditional on evidence RSI cannot write (the referee's signature, hidden splits held by the custodian) and on rules frozen before the session. An admitted child starts in `rsi_sandbox`. Moving it to `live_plans` is a separate step, taken by RSI after factory confirmation, at autonomy level A3 or above (section 7). The factory's records give that activation to an authenticated human (`actor`); this policy changes that, see `OPEN-QUESTIONS.md` 17.

## Promotion ladder

| Step | Entry condition | Standing and scope | Who |
|---|---|---|---|
| 1 Component-qualified | Session ends `QUALIFIED` | None yet | Referee |
| 2 Admitted | RSI admits the qualified child; it inherits the parent's check pins | Eligible in `rsi_sandbox` only | RSI |
| 3 Factory confirmation | Baseline and child each run fresh attempts on tasks not used in the session, equal budgets; child is no worse on any guard and better on the target, values `proposed`: at least 3 distinct tasks | Still sandbox | Lab runs; referee judges |
| 4 Live | Step 3 passes; autonomy level A3 or above; the child's effect class is allowed at that level (section 7) | `live_plans` | RSI |
| 5 Watch | Scorecard over the next window shows no regression against the parent's window | Live | RSI; rollback is automatic on a trigger |

**Hardened-verifier probe at step 3.** (RRSI) Parent and child are also run, paired in the same session, against a stricter version of the verifier with known loopholes closed. If the child's advantage shrinks there, part of its gain came from satisfying the verifier, not from better work; the child does not go live and the loophole becomes a verifier opportunity. The stricter verifier is held by the custodian and never shown to the proposer.

Step 3 is what turns an engineering improvement into an RSI result. A change that skipped it has not demonstrated RSI.

## Rollback

The parent stays admitted until the child has completed step 5. Rollback is an activation record moving the child to `suspended` and a version with lineage `rollback_of`. Triggers: a guard crossed in live runs, a rise in `capsule` class failures against the parent's window, or new undeclared behavior in conformance. Rolling back needs no session and no approval: RSI does it as soon as a trigger fires, and records it in the ledger. A rollback or a security halt also lowers the autonomy level by one (section 7).

## Stop rules

- Stop a session at `max_no_progress` consecutive attempts without a stronger result, when the query budget is spent, or on any violation.
- Do not open a new session on the same target and symptom after `NO_IMPROVEMENT` without a new diagnosis. Repeating the attempt spends hidden queries and risks fitting the hidden set.
- **Stall.** (RRSI) If 3 consecutive sessions on a target end without a gain beyond noise (`proposed`), the next diagnosis for that symptom must examine a cause class not yet tried: if the CC body was changed three times without effect, look at the verifier, the Planner or the upstream input.
- Close an opportunity as `NO_ATTEMPT` when it does not reproduce, headroom is below the minimum, or attribution is not `implementation` and no other route in section 3 applies.

## The ledger (RRSI)

One entry per change tried, whatever happened to it: rejected by the critic, invalid, no improvement, qualified, promoted, rolled back, retired. Each entry holds the target, the part changed, the hypothesis, the predictions, the measured effect on passes and cost, the outcome and its reason. Template: `templates/ledger-entry.yaml`.

The ledger is what makes RSI cumulative across sessions:

- **Predictions are scored.** After evaluation, the runs the proposer said would change are compared with the runs that did. The hit rate, and any regression nobody predicted, are recorded and shown to the next proposer on that target. Only aggregate results from hidden splits enter the ledger, never case identities.
- **Negative results stay.** A rejected mechanism remains visible so it is not proposed again unchanged.
- **Unmeasured failures are capped.** Entries that never reached evaluation (rejected by the critic, invalid) are shown to the proposer only for the most recent 4 (`proposed`, from RRSI), so a run of infrastructure failures is not mistaken for evidence against an idea.
- **It feeds retirement and the stall rule.**

The ledger records each change. RSI memory (section 9) arranges the same attempts by root cause, so the next diagnosis starts from what is already known about that cause. Every ledger entry names the memory entry it belongs to and the policy version it was made under. The measured outcome is copied into memory from the referee's and the Lab's output; RSI does not write it.

## Reporting

Per cycle: every session in scope with its outcome, gains read only from qualified results, the status of each requirement, residual containment limits, and whether transfer is claimed. A transfer claim (the improver itself works on a second, unrelated target) is a separate claim with its own held-out evidence.

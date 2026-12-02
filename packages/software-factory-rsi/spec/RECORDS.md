# Records

What RSI stores, and the rules that hold between records. This is a specification for the build: the executable record envelopes and validators live in `rsi/records/`. The files in `templates/` show authoring shapes; they are not schemas.

Adapted from the RSI policy package v0.1.0 (16 Nov) and rewritten to this policy's rules: a human sets only the budget, RSI admits and promotes, and RSI's own skills are targets too.

## Use the factory's records where they exist

The inference engine factory already defines RSI records in the unified dictionary: `rsi-opportunity`, `rsi-target-profile`, `rsi-session`, `rsi-attempt`, `rsi-referee-evidence`, `rsi-session-result`, `rsi-completion-report`, plus `library-admission`, `activation-record`, `capsule-scorecard`, `invocation-observation`, `gate-decision` and `verifier-assessment`. RSI reads and writes those through the adapter and does not invent a second copy.

The records below are RSI's own model. For this factory the adapter maps each one to the factory's record where one exists, and stores it as RSI's own where none does (budget, autonomy level, factory map, finding, ledger entry, experiment request). Where this policy needs a value the factory's record lacks, the gap is listed in `OPEN-QUESTIONS.md`, not patched silently.

## Common envelope

Every stored record has `schema_version`, `id`, `kind`, `factory_id`, `created_at` (UTC), `producer`, `visibility`, `refs` and `payload`.

- A reference is `{id, sha256}` and resolves through an immutable store. A path or URL locates something; it does not identify it.
- `producer` names the role (orchestrator, proposer, critic, lab, referee, custodian, controller) and the versions of the skills and models used.
- `visibility` is `development`, `restricted` or `custodian_only`. It is enforced when an agent's context is built, not left to the agent.
- Records are never edited. A correction is a new record with `supersedes`; the old bytes and verdicts remain.
- An absent field and a null field are different. Null means unset or unavailable, with a status beside it.

## Record kinds

| Kind | Holds |
|---|---|
| `budget` | What the human set: Spark time, tokens, model calls, hidden-loop queries, concurrent sessions, improver share, autonomy level ceiling, expiry; and what has been spent. Written only by the human and the controller |
| `autonomy_level` | The current level for this factory, the evidence for the last change, and the counts toward the next |
| `factory_map_snapshot` | Source identities (commits and hashes of uncommitted content), the findings and documents in the map, the mapping version, unresolved conflicts |
| `finding` | One statement about the factory: text, how it is known (`assumed`, `reported`, `measured`), source location, the source hashes it depends on, and status (`current`, `stale`, `contradicted`, `retired`) |
| `readiness` | Per adapter operation: `unavailable`, `found`, `verified`, `stale` or `blocked`, with evidence and reason |
| `target` | One reusable object: kind (CC, verifier, Planner, or one of RSI's own skills), the factory's own id and kind, parent version, interface, mutable and protected paths, dependencies, effect class, how it is qualified |
| `target_profile` | The frozen rules for judging one target: mandatory tests, objective, margins, guards, splits (as handles), limits. For this factory, `rsi-target-profile` |
| `opportunity` | Symptom as a quantity with baseline, runs and tasks, reproduction, headroom, engine location (layer and aspect), competing causes, success habits, attribution, decision |
| `experiment_request` | Kind (engine or factory), arms, the one intervention, what is held equal, workloads, target and guards, protocol, required returns by tier, budget, stop rules |
| `evidence_bundle` | Raw measurements, run environment record, counts requested, completed, failed and invalid, uncertainty, correctness, costs, what was unavailable |
| `session` | Frozen versions of the policy, RSI's skills, the factory map, the adapter, the target and its profile; the budget it draws on; status; attempts |
| `change` | Parent and child, the diff, declared part and part seen in the diff, predictions, what would disprove it, the critic's review |
| `operation` | One call through the adapter that changes something: idempotency key, inputs, job id, status, cost, reconciliation |
| `qualification` | Stage (component or factory confirmation), exact child, parent, profile and evidence, verdict, reasons, the referee's signature |
| `admission` | The child, its component qualification, the critic's pass, the sandbox standing written |
| `promotion` | The child, its factory confirmation, the autonomy level at the time, the standing change to live plans, the watch window, any rollback |
| `ledger_entry` | One per change tried: target, hypothesis, how far it got, outcome, reason, measured effect, predictions scored |

## States

| Object | Normal path | Other outcomes, all kept |
|---|---|---|
| Opportunity | `open` → `diagnosing` → `START` | `NO_ATTEMPT`, `NEEDS_REVIEW`, routed as a request or report |
| Session | `prepared` → `changed` → `critic_passed` → `evaluating` → `QUALIFIED` | `critic_rejected`, `NO_IMPROVEMENT`, `INVALID`, `ERROR`, `CANCELLED`, `SECURITY_HALTED`, `UNEVALUATED_CANDIDATE` |
| Standing | none → `rsi_sandbox` → factory-confirmed → `live_plans` | `suspended`, `revoked`, retired |
| Autonomy level | A0 → A1 → A2 → A3 → A4, one step at a time, up to the ceiling | Down one level on a rollback, a security halt or a referee integrity failure |
| Readiness | `unavailable` → `found` → `verified` | `stale`, `blocked` |

A finished attempt is never reopened. A rejected diff may be followed by a new revision; the rejected one stays. The controller makes every transition; no skill can declare its own change qualified, admitted or live.

## Metrics and costs

A metric has `quantity`, `unit`, `boundary`, `aggregation`, `direction`, `value`, `status`, the samples behind it and its conditions. Status is `measured`, `unavailable`, `invalid` or `not_applicable`. Only `measured` has a usable number. Zero is a real measured value. A rate carries its denominator.

Costs are kept apart: tokens and model calls, queue time, wall time, Spark time, build time, retries. An unknown cost is null, not zero. Wall times of things that ran in parallel are not added and called elapsed time.

## Rules across records

1. Everything a session fixed resolves and matches its hash before anything is dispatched.
2. A session changes either a factory object or one of RSI's own, never both, and records which.
3. The referee's signature covers the stage, factory, session, child, parent, profile and evidence. It cannot be reused for another child or another experiment.
4. Admission needs a matching component qualification and the critic's pass. Promotion needs, in addition, a matching factory confirmation, autonomy level A3 or above, and an effect class allowed at that level.
5. Nothing is dispatched that the remaining budget does not cover. Spending is recorded when it is committed, not when the result returns.
6. The two arms of an experiment may produce different images when the code differs. What is held equal is the model, tokenizer, quantization, workload, quality rules, environment and budgets, not the image digest of the product.
7. A newer factory map never changes a session in progress, and past evidence is never rewritten to fit a new mapping.
8. Hidden inputs used to guide a later change stop being hidden inputs. Access to each split is counted across sessions.
9. A profile with an unset margin, guard, split or limit cannot start a session. The model never chooses the missing value after seeing a result.
10. Anything the factory records that RSI has no place for is kept as it is. An unknown value in a field RSI depends on blocks the operations that depend on it.

## The chain every result must show

```text
factory map snapshot → target version → session → change
   → fresh factory attempt → what the coding agents actually loaded and invoked
   → source, build and image → lab experiment → qualification by the referee
   → admission → promotion → ledger entry
```

A diagnosis with no change has no build or image; those links are recorded as not applicable, not invented.

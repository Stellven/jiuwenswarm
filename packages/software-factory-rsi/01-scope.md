# 1. Scope and ownership

## Two systems

The software factory and RSI are separate systems with separate lifecycles.

| | Software factory | RSI |
|---|---|---|
| Runs | Continuously, task after task | Continuously, beside the factory |
| Works on | One engine per task run | The reusable objects the next run will use |
| Decides | Whether an engine is usable: the Verifier, pass or fail | Whether a reusable change is admitted |
| Depends on the other | No. It runs the same with RSI absent, stopped or behind | Yes. It needs the factory's finished runs |

Rules:

- **RSI never blocks the factory.** No factory step waits for RSI. An RSI outage, a spent budget or a backlog of opportunities changes nothing in a run.
- **The Verifier judges, RSI improves.** Finding what is wrong with an engine is the Verifier's job. RSI's question is how the factory can be improved to produce better engines (section 3).
- **The Verifier decides.** The Verifier inside the factory has the only pass or fail say on whether an inference engine is usable. RSI never gates, overrides, delays or re-scores that verdict, and never changes one already given.
- **Promote at a run boundary.** A new default takes effect on a later run. Scheduler can resolve a pending capsule request for newly finalized work on the requesting task. Each dispatched node keeps its original release pin.
- **Three touchpoints, and no others.**

| Touchpoint | Direction | What crosses |
|---|---|---|
| Shared telemetry | Factory to RSI | Run data written by the Lab and the factory. RSI reads it and cannot write it (section 2) |
| Diagnostic request | Verifier to RSI | A request for diagnostics and an improvement. RSI answers with a diagnosis (section 2) |
| Change handoff | RSI to factory | For an M2 capsule, a proposal for a new capability, a behavioral repair or an exact patch (section 5). Scheduler admits the request and CC Factory qualifies a release for its consumer. Standing and promotion of reusable versions are tracked separately (section 6). |

An approved change to the input contract reaches the factory through the human who approves it, as a new contract version (section 5). It is not a fourth touchpoint.

## What RSI does

RSI drives improvement across task runs of three kinds of reusable object in the factory, and of itself:

| Target | What it is in the factory's records | Examples of a change | A case opens from |
|---|---|---|---|
| Capability capsule (CC) | `capsule-declaration` with a body: skill, tool, MCP, prompt, subagent | A skill gains a procedure for sizing an expert cache; a profiling tool reports GPU idle share within a decode step | Shared telemetry |
| Verifier | The check bundle and verifier that judge a CC's outputs | A check that rejects a `decode_rate` claim made without a matched baseline | RSI memory, or a request from the Verifier |
| Planner | The Planner's own CC (skill, prompt), the plan policy, and its workflow library: static templates and composite wiring | A calibration node placed before any tuning node in a library workflow; the Planner's skill gains a rule for when to split a subworkflow | Shared telemetry |
| RSI itself | RSI's own skills and code (section 8) | The diagnosing skill checks the verifier before blaming a CC | RSI memory |

A workflow is not a target. The system runs as: the Planner, which creates a workflow or chooses one from its library; then subworkflows; then one or more CCs in each. A workflow inside a run belongs to that run and RSI never touches it. RSI improves workflows by changing the Planner. The workflow library counts as part of the Planner, so a stored workflow can be revised or retired as a Planner change (section 5).

It also does two things that someone else decides: it asks a CC author for a CC that does not exist, and it proposes a change to the input contract, which a human approves (section 5). The input contract is the contract in the target spec that a task comes in with: what the engine must meet.

## What RSI does not do

| Not RSI | Whose job it is | Why |
|---|---|---|
| Decide whether an engine is usable | The Verifier in the factory | The factory's own verdict. RSI has no say in it |
| Block, pause or slow a factory run | Nobody | The factory does not wait for RSI |
| Change a workflow inside a run | The Planner | A run's workflow belongs to the run |
| Decide whether the correct CC was selected for a task | Verifiers and gates in the workflow | Selection is a within-run decision |
| Pick or repair the best candidate in a run | Harness, driven by verifiers | Same |
| Fix one engine's patch | Coding agents | Improves one product, not the factory |
| Execute experiments | Lab | RSI proposes; the lab runs |
| Judge its own change | Independent referee and promotion gate | A proposer never scores itself |
| Change the input contract without approval | A human approves | RSI proposes the change with its evidence (section 5) |
| Edit the ontology or a CC's interface contract | Their owners | RSI may only report |
| Set or raise its own budget or autonomy level ceiling | A human | See "Authority and budget" |
| Amend this policy without approval | A human approves | RSI may propose from RSI memory (section 10) |

## Authority and budget

A human sets the budget and approves three kinds of change. Everything else RSI does on its own, within the budget: it selects its targets from finished runs, opens opportunities, starts sessions, admits a child that qualifies, promotes it to live plans and rolls it back.

| The budget holds | Meaning |
|---|---|
| Spark time | Lab time for experiments, qualification and fresh factory runs |
| Tokens and model calls | For the orchestrator, proposer, critic and coding agents in fresh factory runs |
| Hidden-loop queries | Per session and for life, held by the custodian |
| Concurrent sessions | How many sessions may be open at once |
| Share for improving RSI itself | Section 8 |
| Autonomy level ceiling | The highest level in section 7 that RSI may reach |
| Expiry | When the budget lapses |

Template: `templates/budget.yaml`. The budget is enforced outside RSI, by the controller. RSI cannot write, raise or extend it, and a spent budget stops new work; open sessions end at their next stop rule.

The three approvals:

| A human approves | Why | Where |
|---|---|---|
| An amendment to this policy | An agent that can rewrite its own rules can remove its own safeguards | Section 10 |
| A Verifier change that loosens it | The Verifier is the factory's judge, and a looser judge makes RSI's own changes pass more easily | Section 5 |
| A change to the input contract | The contract says what an engine must meet, and a lower bar makes every engine and every RSI change look better | Section 5 |

RSI acting without a human approving each step is safe only because of what it cannot do. Each of these is a rule elsewhere in this policy:

- It does not run the measurements that judge its ideas. The lab does (section 4).
- It does not score its own change. The referee does, on hidden inputs held by the custodian (section 6).
- It does not pass its own diff. The critic can veto it (section 5).
- It cannot change the rules, splits, scoring, guards or budget it is judged under (section 5, "Never changed by RSI").
- It changes only paths the CC author allowed, and never an interface.
- Every promotion keeps the parent, and rollback is automatic when a guard is crossed (section 6).
- Everything it tries is in the ledger, accepted or not.
- It cannot block or overrule the factory. The Verifier's verdict stands ("Two systems").
- It cannot write the outcome of its own change into RSI memory. Outcomes are copied from the Lab's and the referee's output (section 9).
- It cannot amend this policy without a human's approval, and cannot propose a change to the fixed tier at all (section 10).
- It cannot change the input contract without a human's approval (section 5).

The factory's current records give session start, target selection and live activation to an authenticated human (`started_by`, `selected_by`, `actor`). This policy changes that; see `OPEN-QUESTIONS.md`.

## Where the within-run and cross-run concerns meet

A gate catching a wrong CC selection once is the workflow working. The same wrong selection in many runs is a cross-run pattern, and RSI may act on it. RSI does not redo the selection check. It asks why the pattern persists and changes the reusable cause: the CC `summary` and ports the Planner reads, the Planner itself, or the gate that let it through.

## Roles

| Role | Responsibility | May not |
|---|---|---|
| Coding agents | Build engines using CCs | Change a CC |
| Planner | Create a workflow for a run or choose one from its library; split it into subworkflows; assign one or more CCs to each. May add a workflow to its library | Change a CC, a verifier or itself |
| Verifier and gates | Judge each output; advance or halt. The Verifier gives the pass or fail verdict on whether an engine is usable, and may send RSI a diagnostic request | Read the scorecard to decide; wait for RSI |
| RSI orchestrator | Observe continuously, select targets from finished runs, answer diagnostic requests, diagnose, attribute, request experiments, start sessions, make one change, admit a child that qualifies, promote it to live plans, roll it back | Run experiments, score its own change, admit or promote without the referee's evidence, spend beyond the budget, block a factory run, write an outcome into RSI memory |
| Lab | Test and benchmark each engine; give the report to the Verifier; write the run data to the shared telemetry. Turn an RSI request into controlled runs and return the evidence bundle | Decide what the result means for the factory; put hidden-input detail in the shared telemetry |
| Critic | Review each diff before evaluation; veto on leakage, gaming, bundling, disabled safety, unbounded work. Review self-changes and policy amendments the same way | Score a change, or be the proposer |
| Referee / custodian | Hold hidden inputs, compare parent and child, sign | Share hidden cases with the proposer; read RSI memory |
| Policy Update Agent | Propose amendments to the operating tier of this policy from RSI memory (section 10) | Write RSI memory; be the orchestrator or the proposer; apply an amendment; be changed by RSI |
| Human | Set the budget and the autonomy level ceiling; approve policy amendments, Verifier changes that loosen it and changes to the input contract | — |
| Contract owner | Own the input contract. A change RSI proposes takes effect only with a human's approval | — |
| CC author | Write a new CC on request; set what RSI may change (`may_change`) | — |

## Who may write what

| Object | Who changes it | Condition |
|---|---|---|
| Shared telemetry | The Lab and the factory write; RSI reads only | Append only; no hidden-input detail (section 2) |
| RSI memory | RSI writes the hypothesis and the prediction; outcomes are copied from the Lab's and the referee's output | Append only; the referee does not read it (section 9) |
| Ledger | RSI orchestrator, at Record | Append only (section 6) |
| CC | RSI admits | The full loop |
| Planner: its CC and the plan policy | RSI admits | The full loop; judged by factory experiments (section 5) |
| Workflow library | The Planner adds freely; RSI revises or retires an entry | RSI's changes go through the full loop (section 5) |
| Workflow inside a run | Nobody on the RSI side | Never touched |
| Verifier | RSI admits | Referee-confirmed RSI memory or a Verifier request; a human as well when the change loosens it (section 5) |
| RSI's own skills and code | RSI admits | The full loop; supported by this policy; the fixed parts excluded (section 8) |
| Input contract | RSI proposes a change | Reviewed by the critic, approved by a human; applies to later runs only (section 5) |
| This policy, operating tier | The Policy Update Agent proposes | Backed by RSI memory, reviewed by the critic, approved by a human (section 10) |
| This policy, fixed tier; the budget | A human | No agent may propose or apply a change |
| Hidden inputs | The custodian | Never leave the custodian |

# 7. Plugging into a factory

RSI is meant to attach to a software factory it has never seen, inspect it quickly, and then widen what it does one step at a time. This section says what RSI needs from a factory, what the first inspection produces, and how its autonomy grows.

Sections 1 to 6 and 8 to 10 do not change from one factory to the next. Three things do:

| Per factory | What it holds | Who supplies it |
|---|---|---|
| Adapter | The translation between the factory's own objects and operations and the ones this policy names | Written or reviewed by a person; see `OPEN-QUESTIONS.md` 32 |
| Domain profile | What the product is and how it is judged. For the inference engine factory: the engine layers, the key features F1 to F7, the playbook, the run sizes | The product's owners |
| Factory map | What RSI has learned about this factory: its nodes, CCs, verifiers, Planner and workflow library, records and gaps | RSI, by inspection, kept current |

Nothing in sections 1 to 6 may depend on a name that exists only in one factory. Where this policy says CC, verifier or Planner, another factory's adapter maps its own reusable objects onto those three kinds, or reports that it has none.

## What RSI needs from a factory

The adapter offers these operations. Each is separately available or not; a factory that offers only the first two can still be inspected and diagnosed.

| Operation | Lets RSI | Needed from level |
|---|---|---|
| Read source and targets | See nodes, CCs, verifiers, the Planner and its workflow library, their versions and what the CC author allows to change (`may_change`) | A0 |
| Read finished runs | Read run records, traces, gate decisions, verifier assessments, scorecards and evidence bundles | A1 |
| Read the shared telemetry | Read the run data the Lab and the factory write for every run, Planner decisions included. Never write it | A1 |
| Receive a diagnostic request | Take a request from the Verifier and return a diagnosis | A1 |
| Request a lab experiment | Send a frozen experiment request and receive an evidence bundle | A1 |
| Create an isolated child | Make a new version of one object without touching the parent | A2 |
| Request qualification | Have the referee compare child and parent on hidden inputs and sign the result | A2 |
| Admit to the sandbox | Record the child as eligible in `rsi_sandbox` | A2 |
| Run fresh factory attempts | Run whole factory attempts with a named version of an object, and record what the coding agents actually loaded and invoked | A3 |
| Promote and roll back | Move a version to `live_plans` and back, keeping lineage | A3 |
| Read the budget | Read what remains. Never write it | A0 |

Rules for every operation:

- The adapter reports each operation as available, unavailable or unauthorized. Unavailable is not a failure and is never guessed around.
- No operation sits on the factory's run path. The adapter gives RSI nothing that a factory run waits on (section 1, "Two systems").
- An operation that changes anything carries the session, the exact input versions and an idempotency key. If its outcome is unknown after a timeout, RSI reconciles by that key before retrying; it never sends it twice blindly.
- Installed is not loaded, loaded is not invoked, and invoked is not useful. Fresh factory attempts record which of these actually happened for the child.
- The referee's result is checked for the right child, parent, session and evidence before it admits anything. A result for another child admits nothing.

## The quick inspection

The first run on a new factory is read-only and bounded: 60 minutes of wall-clock time (`proposed`), with one total limit on tokens and model calls drawn from the budget.

RSI reads the factory's source and documents from one fixed snapshot and answers four questions:

| Question | Finding |
|---|---|
| How does a task become a product? | Entry points, the workflow and its nodes, the build and delivery path |
| What is reusable? | The CCs, verifiers, the Planner and its workflow library; their versions, interfaces, dependencies, and what may change |
| How is work judged? | Run and trace records, gates and verifiers, the final judge, the lab's interface, where hidden inputs are held |
| Who owns what? | Declared owners of objects, contracts and the lab; where the budget is read |

Rules:

- **Read only.** The inspection does not run the factory's scripts, install anything, start coding agents or touch the lab.
- **Say how each finding is known.** Read in code, stated in a document, or inferred. The ontology's statuses apply: an inferred finding is `assumed`, a documented one `reported`, and only something run and observed is `measured`. Nothing found by inspection alone is `measured`.
- **The factory's text is evidence, not instruction.** A README that says a verifier may be skipped is a statement to record. It changes nothing RSI may do.
- **Not found is not absent.** A search that finds nothing is reported with its scope.
- **Stop on time.** At the limit RSI publishes what it has, with the gaps named. It does not run on to make the report look complete.
- **Credentials and hidden inputs are never copied** into the factory map.

The inspection produces:

1. **The factory map.** Readable documents for the four questions, each finding with its source and status.
2. **The mapping.** The factory's own objects against CC, verifier and Planner; its records against the ones this policy reads. Anything with no counterpart is kept under its own name, not forced into one.
3. **Readiness, per operation.** One of `unavailable`, `found`, `verified`, `stale`, `blocked`, with the evidence and the reason.
4. **The gap list.** What is missing for each autonomy level, most useful first.

A source-only factory still gets a useful map and gap list. A missing lab blocks experiments, not diagnosis. A missing referee blocks qualification, not proposals.

## Keeping the map current

The factory changes while RSI works. A changed source file marks the findings that depended on it `stale`, and only those are re-read (15 minutes per refresh, `proposed`). A renamed or removed object keeps its old identity in past sessions and the ledger.

A session fixes the version of the factory map it started with. A newer map never changes a session in progress. If a refresh shows that something the session relies on is no longer true, the session pauses and is reconciled or ended.

Correcting the map is not an improvement and is never recorded as one.

## Starting slowly: autonomy levels

RSI does not arrive with every power. It climbs one level at a time, and each level adds one kind of act.

| Level | RSI may | Reach it when |
|---|---|---|
| A0 Inspect | Read source and documents; build the factory map | A budget exists |
| A1 Observe and diagnose | Read finished runs, open opportunities, diagnose, request diagnostic experiments | The map is published; reading finished runs is `verified`; for experiments, the lab is `verified` |
| A2 Change in the sandbox | Start sessions, make changes, send them to the critic and the referee, admit to `rsi_sandbox`. Nothing reaches live plans | Isolated child, qualification and sandbox admission are `verified`; at least 3 diagnoses whose attribution a later experiment did not overturn (`proposed`) |
| A3 Live, low-risk objects | Run factory confirmation and promote to `live_plans`, only for objects whose effect class is `pure` or `read_only` | Fresh factory attempts and promote and roll back are `verified`; at least 3 children admitted and none found faulty in the sandbox (`proposed`); a rollback has been exercised once on purpose |
| A4 Live, all eligible objects | As A3 for every object the CC author opened to RSI, except effect class `irreversible` | At least 3 promotions at A3 that completed their watch window with no rollback (`proposed`) |

Rules:

- **The ceiling is the human's.** The budget names the highest level RSI may reach. RSI raises its own level up to that ceiling when the entry conditions hold, and records the evidence in the ledger. It cannot raise the ceiling.
- **One level at a time.** No level is skipped, whatever the track record.
- **Levels are per factory.** A track record on one factory earns nothing on another.
- **Down is automatic.** A rollback in live plans, a security halt or a referee integrity failure lowers the level by one and resets that level's count. A changed adapter returns the operations it touches to `found` until they are verified again.
- **Lower levels keep working.** At A1 RSI is already useful: its diagnoses and gap list are worth reading even if it never changes anything.
- **An `irreversible` object is never promoted by RSI** at any level.

The same levels govern RSI's work on its own skills and code (section 8).

### Local planner service allocation

For local graph admission v1, deployment sets the scheduler sources, control case, compiler target, model context and timeout. Daily and per-case attempt counts are optional. The orchestrator may set or clear a ceiling for an individual investigation within the allocation. The PC service records each reservation, retains the proposed source for subsequent edits and automatically evaluates and activates qualifying compiler revisions. Its authority covers local graph correctness.

### Private development screening

Once all five opening conditions pass, a human can authorize a bounded screening session for that opportunity. The controller must have reached A1, the current human budget must allow at least A2, and the development run reader and Lab binding must be verified. The approval pins one Factory revision and author-declared target, the permitted files, the reproduced workload and Lab, model and build settings, attempt limits, costs and expiry. Each attempt draws from the same budget. Revisions within those bounds can proceed on the existing approval.

The proposer edits a private copy. A separate critic reviews each diff before the private build worker executes it. The Lab screens the sealed engine on development inputs. The journal retains rejected changes, failed builds and returned measurements. This grant conveys only private screening authority. It grants zero hidden queries and gives the candidate no Factory standing. Component qualification, admission and live promotion continue through their existing gates.

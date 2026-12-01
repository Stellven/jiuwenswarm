# 9. RSI memory

RSI is driven by this policy and by its memory. The policy says what RSI must and must not do. RSI memory holds what RSI has learned on this factory: each root cause it has diagnosed and every attempt made against it, with what was predicted and what happened.

"Memory" in this section always means RSI memory. It is not the engine's M layer (Memory and state), and it is not a CC's working context.

Rules marked (SIM) are taken from the paper "Self-Improvement Memory Enables Continual Recursive Self-Improvement" (arXiv 2611.18856, 13 November 2026), which builds on the RRSI reference. Unmarked rules are this policy's own. What the paper does and does not support is at the end of the section.

## Whose memory it is

RSI memory belongs to RSI: the orchestrator, the proposer and the critic. (SIM) It is not given to the factory's coding agents, the Planner or the Verifier, and it is not part of any CC. What the factory should know reaches it as an admitted version or as Knowledge (section 5), not as RSI memory.

## What it holds

One entry per root cause. Under it, every attempt made against that cause, in order. (SIM)

| Level | Holds |
|---|---|
| Cause class | One of the classes in section 3. Fixed by this policy; memory cannot add one |
| Root-cause entry | A statement of one recurring cause, the target it sits in, other wordings of the same cause, and its status |
| Attempt | One change tried against that cause |

Each attempt holds:

| Field | Written | By |
|---|---|---|
| The change and its rationale | Before the lab runs | RSI |
| The prediction: which runs or tasks it will fix, as failure signatures visible in the shared telemetry | Before the lab runs | RSI |
| The outcome: what it fixed, what it missed, pass counts, guards | After evaluation | Copied from the Lab's and the referee's output. Never written by RSI |
| How far it got and why it stopped | After it stops | Copied from the ledger entry |
| Provenance: versions of the CC, the verifier, the Planner, the library workflow, RSI's skills and code, and this policy; the model, the machine, the telemetry window | With each part | The controller |

Template: `templates/memory-entry.yaml`.

## Writing

- **Prediction first.** (SIM) The prediction is registered before the experiment or evaluation it concerns. A prediction written after the result is not a prediction, and the controller rejects it.
- **Append only.** (SIM) An entry and an attempt are never edited or deleted. A correction is a new record that names the one it supersedes.
- **Failures stay.** (SIM) A change that regressed or missed its prediction is kept with the same care as one that worked. This policy also keeps attempts the critic rejected and the referee did not qualify, which the paper does not.
- **RSI does not write its own results.** The outcome fields are filled from the referee's signed result and the Lab's evidence bundle. RSI writes the hypothesis, the rationale and the prediction only.
- **Merging is reviewed.** Two entries are merged only when they state the same root cause. (SIM) The merge keeps both wordings, and the critic reviews it, because a wrong merge hides a cause.
- **No lesson without its evidence.** (SIM) A list of lessons with the attempts stripped out is not kept and not read. In the paper, root causes without their attempt record helped in some cases and hurt in others.
- **No hidden-input detail.** (SIM) Only the referee's verdict and aggregate results enter memory, as in the ledger. No case identity, no hidden input, nothing the custodian holds.

## Status of an entry

| Status | Meaning | May be used as |
|---|---|---|
| `hypothesis` | RSI diagnosed it. No referee result supports it yet | A lead for the next diagnosis |
| `referee_confirmed` | At least one attempt against it has a referee-signed result consistent with the cause | Evidence, including for a Verifier case, a self-change or a policy amendment |
| `advisory` | Its provenance no longer matches the current versions | A lead only, until an attempt under current versions confirms it |
| `contradicted` | A later experiment rejected the cause | A record of what not to conclude |

Only `referee_confirmed` entries count as evidence. RSI writes the hypotheses, and RSI gains when the Verifier is looser or its own rules are lighter. Its unconfirmed conclusions therefore cannot be what justifies either.

## Reading

| Role | Reads RSI memory | Why |
|---|---|---|
| Orchestrator and proposer | Yes | To diagnose, choose a change and state a prediction |
| Critic | Yes (SIM) | To see whether a change repeats a failed direction |
| Policy Update Agent | Yes, read only | To back an amendment (section 10) |
| Referee and custodian | No | The referee judges the change in front of it. What RSI believed must not reach it |
| Lab | No | It runs the request it is given |

- **Cite or open.** (SIM) Every diagnosis cites an existing entry or opens a new one (section 3).
- **Revisit only with new justification.** (SIM) A direction already tested under an entry is tried again only when something has changed: new evidence, a new version of what it depends on, or a different mechanism.
- **Check provenance.** (SIM) An attempt made under other versions is prior experience, not a result. See "Staleness".
- **By cause class and target.** The paper puts the whole memory in front of the optimiser, over about ten rounds. A factory that runs continuously outgrows that. Entries are retrieved by cause class and target kind, and a retrieved entry always comes with all of its attempts (`proposed`).

## Staleness

When a version in an entry's provenance is no longer current, the entry becomes `advisory`. This happens whenever a CC, the verifier, the Planner, a library workflow, one of RSI's skills, its code or this policy gets a new version.

A new version of the verifier, the Planner or the model also triggers a reassessment. (SIM) The admitted changes that were qualified under the old version are listed, and RSI checks from the shared telemetry whether each still holds. One that no longer holds becomes an opportunity like any other.

## What memory may and may not do

| Memory may influence | Memory may never |
|---|---|
| Which opportunity is worked first | Skip a step of the loop |
| Which cause a diagnosis considers first | Lower a threshold, a margin or a guard |
| Which change is tried, and the prediction made | Stand in for the referee or the critic |
| How the experiment is designed | Spend budget or raise an autonomy level |
| How closely the critic looks | Act against a rule of this policy |

**Policy overrides memory.** When what memory suggests conflicts with a rule, the rule applies and the conflict is recorded in the ledger. A conflict that keeps recurring is the evidence for a policy amendment (section 10). It is never settled by acting on the memory.

## What memory drives

| Target | A case opens from | Admitted by |
|---|---|---|
| CC | Shared telemetry | RSI |
| Planner | Shared telemetry | RSI |
| Input contract | Shared telemetry, with the attempts recorded in RSI memory | A human |
| Verifier | RSI memory, a request from the Verifier, or a human escalation | RSI; a human as well when the change loosens it |
| RSI's own skills and code | RSI memory | RSI, inside this policy |
| This policy | RSI memory | A human |

Memory informs every diagnosis. For the last three targets it is also the required evidence. The more a target decides, the more evidence its change needs and the more slowly it moves.

## Memory and the ledger

The ledger has one entry per change tried (section 6). RSI memory arranges those same attempts under the root cause each was aimed at, and adds the prediction made beforehand. Most of memory can be rebuilt from the ledger. The ledger answers "what was tried on this target". Memory answers "what is known about this cause".

## Changing memory itself

A change to the schema, to retrieval or to how entries are merged is a change to RSI and follows section 8, with the critic and the referee. The write rules above are in the fixed tier of this policy (section 10), and no self-change may alter them. Past entries are never rewritten, whatever changes.

## What the paper supports

| Claim | Support in the paper |
|---|---|
| A memory of root causes with their attempts, predictions and outcomes helps an optimiser continue after its benchmark or model changes | One repeated study (coding, 10 paired runs): about 2.4 points higher, ahead in 9 of 10. The other comparisons are single runs |
| Root causes kept without the attempt record | Mixed. Hence "no lesson without its evidence" |
| Retrieval, forgetting, memory at the scale of a continuous factory | Not tested. The paper's memory fits in one prompt |
| An optimiser changing its own skills, code or memory | Not tested. The paper holds the optimiser fixed |
| Cost | Not reported. The gain is not adjusted for tokens spent |

The paper's selector chooses candidates on the same split it tunes on. This policy does not copy that: the critic and the referee stay separate from the proposer (sections 5 and 6). None of this has been run on our factory, and every number in this section is `proposed`.

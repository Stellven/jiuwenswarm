# 8. Improving RSI itself

RSI improves the factory, and by the same loop it improves itself: its own skills and its own code. The two feed each other: every factory session adds to the ledger, the ledger is the evidence of how well RSI works, and a better RSI makes better factory changes for less budget.

The same rule holds here as everywhere: one reusable change to one object, judged by someone else.

## What RSI may change about itself

| RSI's own reusable objects | Examples of a change |
|---|---|
| The skills it works by: observing, diagnosing, writing an experiment request, making a change, reading results, recording | The diagnosing skill checks the verifier before blaming a CC |
| The domain playbook | A row corrected from a confirmed engine experiment |
| How it writes trace summaries | Summaries keep the tool outputs that diagnoses kept needing |
| How it ranks open opportunities | Rank by cost per confirmed improvement seen in the ledger |
| How it inspects a new factory | A fifth question added to the quick inspection |
| Its code, outside the fixed parts listed below | A faster trace summariser; a corrected ranking routine |
| The schema of RSI memory and how entries are retrieved (section 9) | Entries retrieved by layer as well as by cause class |

## What RSI may never change about itself

- The fixed tier of this policy (section 10): the separation from the factory, the Verifier's authority, the one-change rule, the separation from the lab, the critic and the referee, the guards, the stop rules.
- The critic's reject classes and the referee's scoring.
- Hidden inputs, the replay set, and anything the custodian holds.
- The budget, the autonomy levels and their entry conditions.
- Past entries of the ledger and of RSI memory, and the rules for writing them (section 9).
- The code that enforces any of the above: budget enforcement, the autonomy level, the write paths of the ledger and RSI memory, the bindings to the critic and the referee, and the approval step for policy amendments.
- The Policy Update Agent.

The operating tier of this policy can change, but not by a self-change. The Policy Update Agent proposes an amendment from RSI memory and a human approves it (section 10). The fixed tier is changed by people only. RSI may report that a fixed rule is costing it results; it may not edit it or propose an edit.

## Conditions for a self-change

RSI may update its own skills and code without a human's approval when all of these hold. No approval is needed because the policy it must stay inside is itself approved by a human.

| Condition | Test |
|---|---|
| Supported by this policy | The change names the clause it carries out. It gives RSI no ability, input or authority the policy does not already grant. The critic checks this and can veto |
| It makes RSI better | The referee compares the child with its parent on the measures below. RSI never judges this itself |
| Driven by RSI memory | The case opens from a pattern in RSI memory and the ledger, not from the factory's shared telemetry |
| On probation | The new version is admitted for a watch window of 5 closed sessions (`proposed`). A worse cost per confirmed improvement in that window rolls it back automatically |

If RSI needs a skill or code change the policy does not support, the order is fixed: first an amendment to the policy, approved by a human (section 10), then the self-change. A self-change is never the way a rule is changed.

A change to the schema of RSI memory or to how it is read is a self-change and takes this path. It is not a way around the write rules in section 9, which are in the fixed tier.

## How RSI knows how well it works

All of this is read from the ledger, RSI memory and the opportunity records. None of it is self-assessment.

| Measure | Reading |
|---|---|
| Prediction hit rate | Of the runs a change was predicted to affect, the share that were |
| Attribution overturned | Diagnoses whose cause class a later experiment contradicted |
| Component yield | Sessions that end `QUALIFIED`, over sessions started |
| Confirmation yield | Admitted children that pass factory confirmation |
| Rollbacks | Promotions rolled back in their watch window |
| Critic rejects | Diffs rejected, by reject class |
| Cost per confirmed improvement | Spark time and tokens spent, over children that reached live plans and stayed |
| Map accuracy | Findings in the factory map later marked contradicted |

Cost per confirmed improvement is the headline. It is the one number that falls only if RSI is getting better at the whole job.

## The improver campaign

A campaign on one of RSI's own objects follows sections 2 to 6, with these differences.

**Opportunity.** The symptom is a pattern across sessions, read from RSI memory and the ledger, not across factory runs: the same reject class again and again, the same kind of attribution overturned, a yield that stays low on one kind of target. It opens when the pattern recurs in at least 5 closed sessions (`proposed`) and there are at least 10 closed opportunities to judge against (`proposed`).

**Diagnosis.** The competing causes always include: the factory changed, the evidence was missing, the target was poorly chosen. A skill is the target only when RSI had what it needed and still fell short.

**Change.** One change to one of RSI's own objects, a skill or a piece of code, as a new version. The critic reviews it like any other diff. Its reject classes apply, and one more: a change that makes RSI's own measures look better without changing its work, such as predicting fewer runs so the hit rate rises.

**Qualification, in two stages, as for any target.**

| Stage | How |
|---|---|
| Component qualification by replay | The custodian holds closed opportunities whose true outcome is known from later evidence. They are kept out of the RSI memory the skill can read, so it cannot look up the answer. The parent and the child each work them again from the evidence available at the time. The referee compares what each concluded with what turned out to be true |
| Confirmation by paired sessions | The parent and the child each run fresh factory sessions on different, comparable opportunities, with equal budgets. The referee compares confirmed improvements per budget. Guards: no more rollbacks, no more security halts, no more critic rejects, no lower confirmation yield |

A replay can show that a diagnosis or a prediction improved. Only paired sessions show that the factory gains from it.

**Promotion.** RSI admits and promotes the new version of its own skill or code under the same autonomy levels as section 7. No human approval sits in this path. The parent version is kept, and a worse cost per confirmed improvement over the watch window rolls it back.

## Keeping the two apart

- **Never in the same session.** A session changes either a factory object or one of RSI's own, never both. Otherwise a gain cannot be credited.
- **The improver is fixed inside a factory session.** A factory session records the versions of every RSI skill and piece of code it used (`improver_ref`) and keeps them to its end.
- **One improver campaign at a time.** Factory sessions continue under the current versions while it runs.
- **A share of the budget.** The budget reserves a share for improver campaigns (20%, `proposed`). They cannot draw on the rest, and factory sessions cannot draw on theirs.
- **Not before there is evidence.** No improver campaign starts below autonomy level A2, or before the ledger holds enough closed sessions to judge against.
- **Its judge is out of reach.** The replay set, the referee and the critic that judge an improver change are never among the things that change may touch.

## What would show it works

A falling cost per confirmed improvement across successive versions of RSI's skills, on the same factory, with the guards held. A claim that the improvement carries to another factory is a separate claim (`transfer_claim`): it needs the same frozen skills to be run on a second, unrelated factory, with only the adapter and domain profile changed.

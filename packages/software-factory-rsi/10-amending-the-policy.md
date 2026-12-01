# 10. Amending this policy

This policy can change. RSI may propose a change to it from RSI memory, and a human approves every change. Each change is recorded so that it can be reversed when later evidence goes against it.

## Two tiers

| Tier | What is in it | Who may change it |
|---|---|---|
| Fixed | The rules that make RSI safe to run without a person at each step | People only. RSI may report that one is costing it results; it may not propose an edit |
| Operating | How RSI does its work inside those rules | The Policy Update Agent proposes from RSI memory; a human approves |

The fixed tier:

- The factory and RSI are separate, and RSI never blocks the factory (section 1).
- The Verifier has the only pass or fail say on an engine (section 1).
- RSI does not run its own experiments, score its own change or pass its own diff (sections 4, 5 and 6).
- The referee's independence, the hidden inputs and everything the custodian holds (section 6).
- A human sets the budget and the autonomy level ceiling (sections 1 and 7).
- One change to one object, and never a thing and its judge together (section 5).
- The write rules for the ledger and RSI memory, and the rule that only `referee_confirmed` entries count as evidence (sections 6 and 9).
- The three human approvals: policy amendments, Verifier changes that loosen it, and changes to the input contract.
- This section, and the rules for the Policy Update Agent.

The operating tier is everything else. For example: the values marked `proposed` and the profiles that hold them; the conditions for opening an opportunity; the ranking of opportunities; the signals and the playbook rows; the cause classes and their routes; the critic's repair limit; the watch windows; the retirement and stall rules.

When it is unclear which tier a clause is in, it is in the fixed tier.

## The Policy Update Agent

A separate role inside RSI. It is not the orchestrator and not the proposer. Those are the roles this policy constrains, and they do not write their own rules.

| It may | It may not |
|---|---|
| Read RSI memory and the ledger | Write or correct RSI memory or the ledger |
| Read this policy and its past amendments | Propose a change to the fixed tier |
| Propose an amendment to the operating tier | Apply an amendment. The controller applies it after a human approves |
| Propose reverting an earlier amendment | Be changed by RSI. It is not one of RSI's own objects in section 8 |

## When an amendment may be proposed

All of the following, values `proposed`:

1. **Backed by RSI memory.** At least 5 `referee_confirmed` entries or recorded policy conflicts (section 9) point at the same clause. The shared telemetry alone never opens a policy case.
2. **A stated effect.** The amendment says which of RSI's measures (section 8) should improve and by how much, and which must not get worse. This is its prediction, registered before it takes effect.
3. **A stated way back.** It says what later evidence would show it was wrong.
4. **Operating tier only.**
5. **One clause at a time.** One amendment changes one rule, so its effect can be seen.
6. **Outside the cooling-off period.** The same clause is not amended again within 10 closed sessions of its last change. A reversal is excepted.

## The amendment record

| Field | Content |
|---|---|
| Clause | Section and rule, with the text before and the text after |
| Evidence | The RSI memory entries and ledger entries it rests on |
| Prediction | The measure expected to improve, the size, and the guards |
| Revert when | The evidence that would reverse it |
| Critic review | Pass or reject, with the reason |
| Approval | The human who approved or declined, and when |
| Policy version | Before and after |

Template: `templates/policy-amendment.yaml`. Every amendment is kept, approved or declined.

## The path

| Step | Who | What |
|---|---|---|
| 1 Propose | Policy Update Agent | Writes the amendment record from RSI memory |
| 2 Review | Critic | Vetoes an amendment that touches the fixed tier, lacks evidence, weakens a safeguard under another name, or only makes RSI's measures look better |
| 3 Approve | Human | Approves or declines. Nothing takes effect without this |
| 4 Apply | Controller | Writes the new policy version. It applies to sessions that start afterwards; a session in progress keeps the version it started with |
| 5 Watch | RSI | Scores the amendment's prediction over the next 10 closed sessions |

## Reversing an amendment

An amendment rests on the memory that existed when it was made. Newer memory can go against it.

- When the "revert when" evidence appears in RSI memory, or the prediction is missed over the watch window, the Policy Update Agent proposes the reversal. The earlier text is in the amendment record, so the reversal is exact.
- A reversal is an amendment and needs a human's approval.
- Reverting a clause does not undo what was done while it was in force. The sessions, admissions and memory entries from that period stay, stamped with the policy version they were made under.

## Versions

This policy has a version. Every session, ledger entry and RSI memory attempt records the policy version it was made under (section 9). When the policy changes, memory entries made under the old version become `advisory` where the changed clause bears on them.

## People

People may amend either tier directly. Such a change is recorded in the same way, with its reason in place of the memory evidence, and gets a new policy version. The third draft of this policy (2026-11-18) is such a change.

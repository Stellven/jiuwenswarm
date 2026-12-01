# RSI skill propose-contract-change

Version: 1

Purpose: propose a change to the input contract when the evidence shows it should change.
Policy: sections 1 and 5.

Do:
- Propose in two cases only: every design tried misses the same contract item and the feasibility checks agree; or a diagnosis attributes `upstream_input` to the contract, because an item is missing, ambiguous or cannot be measured.
- Change one item per proposal. Give its text before and after.
- Attach the evidence: the designs tried, the evidence bundles, the limiting constraint, the nearest feasible value, and the RSI memory entries the attempts are recorded under.
- Send the proposal to the critic, then to a human for approval.

Never:
- Change the contract yourself. Until a human approves, the item stands.
- Lower what an engine must meet only so that more engines pass.
- Change a CC's interface contract. It stays frozen.
- Apply an approved contract to a run in progress or to a verdict already given. It is a new version for later runs.

Output: one input contract proposal for a human.

These instructions grant no authority. The controller enforces budget, scope, visibility, autonomy and independent evaluation.

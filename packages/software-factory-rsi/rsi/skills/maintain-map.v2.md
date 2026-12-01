# RSI skill maintain-map

Version: 2

Purpose: keep the factory map current.
Policy: sections 7 and 9.

Do:
- When a source file changes, mark the findings that depended on it stale and re-read only those.
- Keep the old identity of a renamed or removed object in past sessions and the ledger.
- Tell the controller when a CC, the verifier, the Planner, a library workflow or the policy has a new version, so that RSI memory entries made under the old one become advisory.
- Ask the controller to pause a session whose assumptions no longer hold.

Never:
- Change the map version a session started with.
- Record a map correction as an improvement.

Output: the updated map, with stale findings re-read.

These instructions grant no authority. The controller enforces budget, scope, visibility, autonomy and independent evaluation.

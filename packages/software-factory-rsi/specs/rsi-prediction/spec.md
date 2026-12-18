# RSI-PREDICTION feature specification

**TASK** [RSI-PREDICTION](../../docs/RSI-PREDICTION/TASK.md)
**Parent TASKS** [Software Factory RSI tasks](../../docs/TASKS.md)
**Revision and date** r7, 2026-12-17
**Feature branch** isolated integration candidate on M2 9062394c and #468 through #470
**Source** Companion M2 RSI Factory Build Plan §§4–6 and scheduler.prediction 1.4.0 replay baseline
**Status** Implemented for isolated qualification

## User scenarios and requirements

- The Scheduler opens an approved future campaign with a versioned predictor and chooses an untested configuration from the supplied eligible menu. Invalid model replies, timeouts and missing dependencies surface in the decision or prevent a reservation.
- RSI evaluates stock and statistical choices on the same archived starting observations and budget. Hidden outcomes are released only when selected. Recommendations can qualify for a future activation.
- A Lab retry uses the original reservation key and releases one authenticated terminal receipt. An interrupted campaign resumes with its original policy and latest completed observation.
- RSI detects a measurable forecast limitation from a released archive prefix and can generate a new executable prediction policy using a bounded method definition. An independent replay compares it with the incumbent using the same warm-up and budget.

| AC ID | Source | Observable outcome | Required verification |
| --- | --- | --- | --- |
| RSI-PREDICTION/AC-001 | §4.1–4.2 | Stock preserves queue order. Additive fits a ridge model. TabPFN ranks regressions using a pinned checkpoint. BoTorch returns separate log expected improvement and posterior mean. An extension uses the same registry. Closed budgets, stale inputs and invalid model choices are rejected or use the approved fallback under a finite timeout. | Block and boundary |
| RSI-PREDICTION/AC-002 | §§5–6 | Released-only folds preserve the original default 8/22 checkpoints and score selected outcomes by parity and throughput. Incumbent wins exact ties. Matched campaigns count warm-up picks in the budget and independently record first hit, best passing throughput and limitations. Run 6 and Q2_K reference comparisons require pinned archives and model environments. | Boundary |
| RSI-PREDICTION/AC-003 | §6 | Approval and activation apply to eligible future boundaries. Restarts preserve the original plan, decision, reservation and terminal receipt. Same input, exact revision and seed reproduce the candidate and selection reason. | Boundary |
| RSI-PREDICTION/AC-004 | §6 Bluezone UC6 | An authorized isolated run reserves and executes one untested configuration, verifies independent parity, and returns its receipt to the same case. Restart after dispatch adds zero duplicate measurements or jobs. | System |
| RSI-PREDICTION/AC-005 | Isolated Granite adaptive campaign | Each runtime wave selects an untested recipe using only previously released comparable observations and explicitly approved native pins. Insufficient, tied or unavailable forecast evidence is visible. Supported improvement can change the method. The strategy and terminal UC6 receipt independently replay from the frozen inputs. | Boundary and connected system |
| RSI-PREDICTION/AC-006 | §§4.3–6 | RSI records a chronological forecast miss from the released prefix and creates one versioned prediction CC through the existing adapter registry. The isolated evaluator validates the exact definition, executes bounded cold-start and fitted fixture calls, and replays identical starting receipts and budgets against Additive. Same-snapshot reconstruction matches the candidate and reason. Development archives and ties retain Additive. Subsequent unseen outcomes cannot alter generation or an earlier decision. | Block and archived boundary |
| RSI-PREDICTION/AC-007 | Cross-run learning | Reconstruct comparable history, reject missing feedback, reserve exactly one eligible runtime job and admit its recipe through the Scheduler. On restart return the same job. A verified result can inform the next plan. Retained decisions must replay without access to future measurements. | V07 |
| RSI-PREDICTION/AC-008 | RSI-IF-PREDICTION@r3 | A sealed menu with varying Compute, Data and Runtime choices reaches one native Factory planning boundary. Learned and native selection on the same eligible menu retain the same controls and can select different challengers. A bounded exact human approval governs two ordered dispatch boundaries. A newly released outcome may change the next plan. A retained measured anchor costs no new dispatch, retries preserve the frozen decision and exact physical job binding, and the historical policy pins replay unchanged. | V08 and connected M2 dispatch/release verification |
| RSI-PREDICTION/AC-009 | Build plan 4.3 to 6 and RSI-IF-PREDICTION@r4 and r5 | RSI can author a cited bounded forecast program from released errors. Hidden suffix outcomes cannot affect the brief. Independent equal-budget replay grants no activation. An exact human approval permits only the sealed revision at a new isolated matrix boundary. Mutated evidence, invalid expressions and stale grants fail closed. An explicit Stock-only campaign uses native ranking, and an explicit generated comparison preserves the incumbent unless the paired rule admits the challenger. Failed statistical fits return the effective Stock fallback when approved. | V09 |

Archive evaluation can support development conclusions. Promotion requires the qualified evidence and authorization defined by the owning admission and Factory processes.

For the scoped performance-study portion of AC-009, a completed negative screen, abstention or shortage of comparable history returns once to the same case with the exact outcome evidence and remaining eligible actions. A second author request requires a new released history and remaining allowance. A technical qualification enters isolated review even when the developmental comparison keeps the incumbent.

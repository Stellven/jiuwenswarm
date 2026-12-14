# CC-247 implementation and verification

| Block | Contract |
| --- | --- |
| CC-247/B01 | Follow the between-kernel and Rust builder layouts. Derive symbolic integration hooks and correctness obligations from the retained overnight runs and adapt from the task-pinned checkout. Use native read-only source tools and independent Checker rules for runtime evidence. |
| CC-247/B02 | Add atlas entries and issue a first release for each bundle through the named ledger under CC-247-IF-001@r1. Use the existing Scheduler admission and authority checks. |
| CC-247/B03 | Add the Factory workflow entry and retain full local CI output and the commit identity at the requested path. |

| Verification | Level and blocks | ACs | Procedure and expected result |
| --- | --- | --- | --- |
| CC-247/V01 | Block, B01 | AC-001 | In the worktree's Factory CI environment, run `tests/factory/test_bigjump_ccs.py` with pytest. Real Host calls on tiny local C++ fixtures exercise hook discovery and the static opt-in check. Expect only the correctly gated and marked fixture to pass. |
| CC-247/V02 | Boundary, B01–B02 | AC-001–002 | Execute the requested named reseal command. The same tests check the tracked pins against real Host seals, Builder catalog entries and Scheduler admission into a frozen fixture dispatch whose Planner names other CCs. Cases use a temporary local Store and ccstore. |
| CC-247/V03 | Feature integration, B01–B03 | AC-003 | Run the exact nine-file pytest command from the user request in the worktree. Expect exit 0 and retain the raw output and commit identity. CUDA qualification and a live Factory wave have no assigned check in this task. |

## Technical context and system contribution

The implementation uses Python 3.12 and the existing YAML declarations, JSON audience kits and Git-based source tooling. It adds one ledger under `jiuwenswarm/factory/ccs/` through [CC-247-IF-001@r1](TASK.md#cc-247-if-001r1-named-first-releases). There are no new services or generated schemas. B01 precedes the seals in B02. B03 tests the combined checkout in a temporary local Store with fixture Planner choices and real host calls.

The supplied CI suite is the integrated feature journey. Its exact invocation, candidate, prerequisites and raw log are recorded in the requested receipt. No separate system or hardware prerequisite blocks capsule delivery.

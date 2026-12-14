# Screening work and evidence

| Work | Acceptance | Evidence |
| --- | --- | --- |
| Seal, resume and dispatch the three stages | AC-001 | Local Factory tests exercise valid and invalid prepared cohorts, report integrity, promoted finalists and resumption. |
| Measure the pinned panels and retain paired observations | AC-001 | Local worker tests exercise package-to-report behavior for both policies. A local llama-server CPU probe confirmed streaming token timing. |
| Measure the 10–15 candidate screening budget | AC-001 | Pending on Bluezone. Tailscale rejected SSH from this workspace. No hardware acceptance is claimed. |
| Stage and verify the two Granite formats | AC-002 | Fixture download, digest rejection, resume, no-clobber and pack parser verified locally. Actual Bluezone staging is pending host access. |
| Reject inapplicable and screened-out options | AC-003 | Local matrix and Scheduler tests exercise the eligible and excluded paths. |

The Factory CI selection passed 195 tests on the screening branch. The Lab
Manager, native assembly, readiness and Stage 1 regression selection passed 142
tests. Both ran locally on Python 3.12.3. The worker package-to-report tests use
simulated CUDA processes and SSE events. The separate CPU smoke used a real
llama-server to exercise token arrival parsing. Neither run verifies Bluezone
worker readiness or the 30-minute service target.

# FE-314 specification

An actor reviewing an admitted Factory node must be able to see which evidence both CCs should check and why a prior sign-off lost custody. A Scheduler must be able to act after repeated non-advancing changes.

| Acceptance criterion | Observable outcome |
| --- | --- |
| FE-314/AC-01 | `next_work` and node-check status name the active evidence digest, exact refs and establishing reservation. For a missing or superseded CC, the advertised start call can review that scope through the normal capability. A stale call fails before acquisition. |
| FE-314/AC-02 | Repeated settled mismatches without new coverage reach a typed Scheduler blocker across process restart. A provider error, unsettled request, substantive new coverage or fresh sign-off on the retained candidate does not consume the alignment allowance. Associated capsule fix turns remain independently accounted. |
| FE-314/AC-03 | A fresh pair of matching signed measurements admits overall verification. The Scheduler closes the node only with a current accepted verdict and exact citations. Candidate, sign-off replacement, binding, final and reopen changes preserve the existing invalidation gates. |

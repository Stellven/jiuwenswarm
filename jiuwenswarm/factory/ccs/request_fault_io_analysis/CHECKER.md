# analysis.request_fault_io checker

**Job:** Attribute observed counter deltas to the bounded request or calibration interval they actually cover.

**Rules:**

1. For the first-token report match the request and capture identities, take differences at the retained boundaries, and distinguish page faults, file-cache change and backing-store reads.
2. For calibration require progress markers for the same live server request at the selected boundaries. Require the corresponding verify or verify_calibration row to reproduce the report from the pinned artifacts.

**Planted faults:**

- Count a cache-resident page fault as a backing-store read. Rule 1 checks distinct counters.
- Join progress markers from successive requests into one interval. Rule 2 checks identity.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

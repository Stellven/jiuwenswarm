# factory.source_workbench checker

**Job:** Read or change bounded source files in the owned checkout and return evidence that identifies the exact bytes.

**Rules:**

1. Match an inspection or read to its checkout, path and reported HEAD or complete file hash. For a write or edit compare the expected preimage and result digest with the actual file versions.
2. For a change sign-off require verify_change for the exact proposed delta against the owned HEAD. Check its applicability and regular UTF-8 file scope. A local commit claim must match the reported commit and explicit changed paths.

**Planted faults:**

- Return the right path but the digest of the pre-edit bytes. Rule 1 catches the stale result.
- Verify an earlier, applicable patch instead of the submitted delta. Rule 2 checks the patch identity.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

# Verification

| Acceptance | Test evidence |
| --- | --- |
| AC-1 | The producer suite compares active DB, WAL and shared-memory digests before and after lookup. It exercises the original path of a relocated store and rejects an incorrect one. |
| AC-2 | The M2 Lab Manager seals, sends, admits and ingests a release. The tests cover idempotent sends, a second request for the same release, an invalid admission and a package without a release. |
| AC-3 | M2 queue report output retains the failed attempt and its evidence. A report with samples retains its original cell pointer. A same-size alteration fails full verification. |
| AC-4 | The Node suite checks the workflow's actual observation function, a reopened task, separate Lab trial identities and mismatches in each join key. |

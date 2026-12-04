# factory.source_workbench checker

Review the source output against the owned checkout and the node contract.

- For an inspection or read output, check the reported checkout, path and HEAD or file hash.
- For a diff output, use the candidate's `verify_change` tool row. Its `verified_diff` identifies the reserved HEAD and patch SHA-256. Use the candidate and contract to assess the intended paths and change. The tool checks that the exact patch applies and stays within bounded regular UTF-8 files. A passing tool row establishes those facts without separate pre-edit and post-edit inspection receipts.
- For a committed output, check the claimed commit and changed paths against the recorded local commit result.

Fail when the candidate contradicts the contract or its required check fails. Return `cant_tell` only when evidence required for the output is missing. Do not require ancillary calls as evidence for a diff that the native check already verified.

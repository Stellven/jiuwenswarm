# Verification

Check the source and binary identity, CUDA execution evidence, workload coverage and exact token parity. Retain command and measurement receipts for claims that depend on live execution.

Require `debug_batch_parity` evidence for observed B=3 through B=8, exact greedy tokens and matched probe coverage. Retain the first divergent layer/op when a candidate fails, with the matching input prefix and rollback evidence.

# Issue #379 · Shared Lab dispatcher

Implemented on `feat/lab-unify-379`. The SQLite queue dispatches profile-pinned
jobs by priority and FIFO order, persists receipts, leases multiple GPUs
atomically, and exposes queue depth and lease utilization for Cockpit consumers.

Bluezone uses a supplied synchronous runner and the existing GPU UUID locks.
Spark sends sealed `factory.lab-package/1` jobs through Lab Manager and retains
its reservation across dispatch calls until the remote job reaches a terminal
state. Call `dispatch_next()` periodically to collect remote receipts.

The requested dispatcher suite passed **15/15**. The existing Bluezone lock
regression passed **1/1**. Verification used temporary SQLite queues, real flock
files and a fixture mailbox. Live GPU execution and remote connectivity were
outside the test run. [Task and verification](docs/code/Missions/M2-LAB-ROUTING/LAB-379/tasks.md)

# Implementation and verification

The RSI CLI and enrolled autonomous diagnoses share the proposal producer. The socket-activated importer resolves the Factory destination from host configuration. Scheduler reads task-local proposal evidence and uses the existing capsule request and reconciliation path. New and indirect requests reuse the configured factory intake or external provider.

The exact-patch policy applies a unified diff to a copy of the sealed parent and checks the resulting release through CCv2. The qualification ties the exact input and output of each check to a release, profile and request. Registration and the terminal outcome commit together. The trace reader joins these records to the RSI finding.

For an unnamed target, the orchestrator persists the request with the diagnosis and delegates identity lookup to a read-only QA worker. The receiver restricts the inventory to the enrolled destination. QA cites the finding and host evidence, and Factory rechecks the resolved target on first import. A failed lookup or a change in release can return the same finding to the queue.

Run the connected Linux test on the Factory PC with Node 24, the Factory Python environment and a locally available digest-pinned Python image. The test uses isolated task and controller stores. Configure a real enrollment as described in the [PC operations guide](../../operations/README.md).

The orchestrator projects cases from its append-only journal. Proposal IDs link to the receiving task's verified Scheduler and Factory trace. The CCv2 call fingerprint and receipt include the consumer's frozen dispatch for a selected release. The receiver reads both ledgers through its enrolled route. A bounded case history and structured RSI memory enter diagnosis with evidence references. Waiting for external evidence consumes no model invocation.

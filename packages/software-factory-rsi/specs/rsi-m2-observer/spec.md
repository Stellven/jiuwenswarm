# Continuous observation on the PC

| ID | Acceptance |
| --- | --- |
| AC-1 | Start the observer before Studio creates a run. Observe Studio's active scheduler homes read-only, with a separate persistent journal, a CPU and memory cap, and no GPU requirement. |
| AC-2 | Automatically record an ingested report for a newly discovered run. A restart and repeated polls preserve a single receipt. A subsequent report for the same run is discoverable. |
| AC-3 | Status identifies the last processed run and report and exposes the last error. A failed read can be retried without losing prior receipts. |
| AC-4 | On the installation, the Intel PC builds a Spark-targeted release, the Spark admits and tests it, and the returned report is ingested into the scheduler's Factory home. Check that run and report against RSI status before and after a restart, then check a later report. |

# M2 observation acceptance

| ID | Observable behavior |
| --- | --- |
| AC-1 | A Factory UI run ID resolves to exactly one task in the configured home. Reading an active WAL leaves source files intact. |
| AC-2 | A request resolves to the sealed release and a separately identified admission when present. Missing, rejected and partial reports retain their distinct states. |
| AC-3 | Trial IDs and evidence resolve through explicit records. The reader preserves reported samples and can verify stored evidence bytes. |
| AC-4 | RSI observes only admitted development runs with a finished Factory outcome. A Lab-owned lookup must match the run, release and request before its trials appear. |

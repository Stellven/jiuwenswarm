# Plan

1. Mount the Studio scheduler subtree at its producer path. Initialize the directory for observer-first startup on a fresh Studio volume and retain existing homes on upgrade.
2. Discover new Factory homes and report observations. Use the M2 trace checks to validate each report and its references. Commit receipts and progress to the observer's SQLite journal and expose progress through the CLI.
3. Exercise the service with the real Factory and Lab Manager writers in local temporary stores. Check Compose startup, access and resource limits separately.
4. On the demo installation, compare the scheduler's run and the Lab admission and report identities with RSI's durable receipt. Follow the [deployment procedure](../../../../deploy/factory/README.md).

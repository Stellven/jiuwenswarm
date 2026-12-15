# LAB-304 · Acceptance

[Task](TASK.md) · [Register](../TASKS.md) · Revision 1 · 2026-12-15

- AC1. A Granite or MiMo delivery selects a compatible enrolled worker. Among
  otherwise eligible peers prefer the exact available manifest. Never use an
  alias, filename or generic weight digest as proof of a manifest pin.
- AC2. Report an unavailable worker, conflicting contract or missing required
  staged pack without substituting a different model. An explicit target
  cannot bypass eligibility checks.
- AC3. A transferable compiled package can acquire custody before upload.
  Retain its target across retries, verify release bytes before publication
  and prevent a changed worker profile from receiving the execution request.

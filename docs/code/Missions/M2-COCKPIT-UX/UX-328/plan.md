# UX-328 verification plan

[TASK](TASK.md) · [Acceptance](spec.md) · Revision 1

| Block | Method | Check |
| --- | --- | --- |
| B01 | Run a bounded Java version check and a small TLC model in worker conditions. | V01 exercises unavailable, incompatible, failing, timed out and qualified tools. |
| B02 | Check before registration and inside the worker. Return typed launch failures. | V02 exercises the authenticated API, worker and unaffected executor modes. |
| B03 | Show operator guidance for recognized codes. | V03 builds the SPA and checks an offline Chromium launch. |
| B04 | Preserve the Planner's proof for each graph. | V04 runs real TLC and the existing Factory regression command. |

Repeat the affected checks when worker settings, proof invocation or launch error handling changes.

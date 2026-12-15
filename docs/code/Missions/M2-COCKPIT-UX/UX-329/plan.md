# UX-329 plan

[TASK](TASK.md) · [Acceptance](spec.md) · Revision 1

| Block | Method | Verification |
| --- | --- | --- |
| B01 | Bind recorded starts to worker requests. Publish outcomes with campaign progress. | V01 runs local workers, restarts the reader and verifies carryover. |
| B02 | Project scoped legacy archives without writing to them. | V02 replays seven attempts and rejects mismatched evidence. |
| B03 | Share bounded failure categories with Cockpit. | V03 checks disclosure in the API and browser and runs existing Factory checks. |

Rerun affected checks if the worker envelope, campaign scope or recovery behavior changes.

# CC-247 work and evidence

[TASK](TASK.md) · [Specification](spec.md) · [Plan](plan.md), revision 1

## Work items

- [x] CC-247/T001 Author the three portable builder bundles in `jiuwenswarm/factory/ccs/` (B01).
- [x] CC-247/T002 Register the atlas entries and seal via the named ledger (B02).
- [x] CC-247/T003 Verify native source tools, pins and dynamic Scheduler admission (V01–V02).
- [x] CC-247/T004 Add the suite entry to Factory CI and verify the full feature candidate (B03, V03).

## Acceptance and evidence

| AC | Block / IF | Implementation | Verification | Result | Evidence |
| --- | --- | --- | --- | --- | --- |
| AC-001 | B01 | T001 | V01 / T003 | PASS | Three real native Host calls for each builder exercise hook discovery, rejection and success on a local source fixture. |
| AC-002 | B02 / CC-247-IF-001@r1 | T002 | V02 / T003 | PASS | Named seals verified against Host and catalog. A frozen test dispatch dynamically admitted all three pinned actor kits. |
| AC-003 | B03 | T004 | V03 / T004 | PASS | Requested CI suite logged 142 passes. Commit identity, exact invocation and raw log are linked in the user-requested receipt. |

The evidence is for the capsule delivery tree identified in
`/home/tcpuser01/studio-runs/bigjump-ccs-pr/receipt.md`. A supplemental
global pin check detected existing M2 drift in `lab_manager` and
`quantized_matmul_kernel`. An archived base comparison reproduced both
mismatches and confirmed all 91 pre-existing pins are unchanged. There was no
new GPU integration or live Factory wave in this task. Edits to bundle bytes
require a new seal and rerunning V01–V03.

# NC-327 implementation plan

[TASK](TASK.md) · [Specification](spec.md) · Revision 1

| Block | Implementation | Verification |
| --- | --- | --- |
| B01 | Reuse the host's evidence ownership check before specialist dispatch. | V01 submits nine references and counts reviewer calls. |
| B02 | Report the bad IDs and proven parents via NC-327-IF-001. | V02 checks ambiguous parents and displays the rejection for the right task in Cockpit. |
| B03 | Retain the original sign-off and closure checks. | V03 resubmits the three observations, checks attachment visibility and repeats after revision. |

Use a local reconstruction of the topology in #327. Rerun affected checks when
dispatch identity, evidence rules or the Cockpit projection changes.

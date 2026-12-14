# Tasks

| Work item | Acceptance | Block and check | Progress and evidence |
| --- | --- | --- | --- |
| ENG-001/T001 Read Factory and Lab exports and render both report formats | AC-001, AC-002 | B01/V01, B02/V02 | PASS. Report tests cover serialized bundles, DAGs, pruning, multi-wave metrics, SVG charts and standalone CLI. A real sealed bundle and a real TLC-proven graph rendered in an additional boundary smoke. |
| ENG-001/T002 Configure the CI guard and verify on Bluezone | AC-003 | B03/V03 | PASS. The exact CI invocation ran on Bluezone with Python 3.12 and yielded 138 passes, zero skips and zero failures. |
| ENG-001/T003 Render the live reports and retain the receipt | AC-003 | B04/V04 | PASS. The report rendered 40 deliveries from four runs. Firefox rendered the standalone HTML and verified all filters. The outputs and candidate receipt are in `/home/tcpuser01/studio-runs/eng-viz-pr/`. |

The Bluezone receipt records commands, fixture paths, candidate identity and limitations. GitHub Actions execution is unrun locally.

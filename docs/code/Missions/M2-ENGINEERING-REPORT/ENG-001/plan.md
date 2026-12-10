# Implementation and verification

| Block | Design | Check and expected result |
| --- | --- | --- |
| ENG-001/B01 | Normalize optional evidence by run, match measured deliveries to sealed IDs, and retain distinct statuses, controls and sources | ENG-001/V01. API and CLI fixtures exercise a real sealed bundle, planner graph and historical leaderboard formats. Counts, edges, CCs, decisions and missing evidence must agree with inputs. |
| ENG-001/B02 | Share KPI and evidence calculations across offline HTML and Markdown output | ENG-001/V02. Local pytest checks real SVG markup, dominance, bandwidth arithmetic, filter controls, data escaping and Markdown headings and diagrams. |
| ENG-001/B03 | Run the explicitly listed suite on Ubuntu with Python 3.12 and only its required packages | ENG-001/V03. Run the workflow's pytest invocation in a fresh Python 3.12 environment on Bluezone and retain the exact command and result in the user-requested receipt. |
| ENG-001/B04 | Render the requested four Bluezone directories to the requested destination | ENG-001/V04. The CLI runs against the four live exports, with successful output checks, and the receipt identifies inputs, estimates and limitations. |

V01–V03 run from the feature worktree. Test fixtures cover isolated execution and serialized producer-to-renderer boundaries. V04 uses real stored Lab measurements and requires access to the requested directories. The smoke reads completed runs without scheduling new GPU jobs.

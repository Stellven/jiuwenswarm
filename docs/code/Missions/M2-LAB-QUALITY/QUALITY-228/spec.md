# Quality acceptance

| ID | Acceptance |
| --- | --- |
| AC-001 | Identify `D1`, `D5` and `D8` options from sealed choices or an explicit quality policy. Preserve greedy parity for the bit-exact path. |
| AC-002 | Compare paired task accuracy and perplexity from separately admitted releases against a predeclared higher-precision reference. Use the default one-percentage-point accuracy margin and a separately pinned perplexity ratio policy. Bind intended identities and prevent mismatched or incomplete observations from earning a pass. |
| AC-003 | Generate a sealed `pass`, `fail`, or `inconclusive` quality verdict. Report the delta in the engineering Pareto view and require a passing Manager receipt before promoting a tagged candidate. |
| AC-004 | Invoke the held-out quality runs automatically for qualifying compiled finalists and verify the complete Bluezone path with the approved Granite reference and benchmark inputs. |

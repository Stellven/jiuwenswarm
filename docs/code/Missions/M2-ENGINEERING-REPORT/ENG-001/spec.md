# Specification

- ENG-001/AC-001. The standard-library API and CLI read mixed run directories and produce offline HTML and Markdown with Mermaid. The reports show the pipeline, recorded TaskGraph dependencies, TLC status, CC bindings, dimension shapes, and recorded drop reasons.
- ENG-001/AC-002. The HTML matrix filters by wave, quantization, parity, Stage 1 and search text. Both reports summarize measured throughput, paired confidence intervals, peak VRAM reduction, Stage 1 coverage and evaluated delivery counts. The HTML includes SVG Pareto and bandwidth plots. Missing evidence stays visible.
- ENG-001/AC-003. An Ubuntu Python 3.12 workflow runs the eight requested test files for PRs and pushes targeting M2. A clean Bluezone environment runs the same suite with zero skips and failures. Four named live run directories render to the requested paths and the receipt identifies the committed candidate.

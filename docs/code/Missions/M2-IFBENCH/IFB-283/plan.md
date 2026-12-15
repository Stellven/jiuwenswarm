# IFB-283 · Plan

[Task](TASK.md) · [Spec](spec.md) · revision 1

1. Build deterministic prompts as exact token sequences. Verify the negative
   control has the same length and the rewrite retains the question.
2. Use IFBench streaming requests and process sampling. Exercise invalid,
   missing and contradictory counters, wrong answers, incomplete streams and
   an overrun of the allotted pause. Keep raw records on failure.
3. Drive the CLI against a controlled HTTP fixture, run the IFBench and
   Factory CI suites, then compare all cases on a dedicated local CPU
   llama.cpp process. Review the observed counters and timing with the
   host and checkpoint hashes. No GPU or production service is required.

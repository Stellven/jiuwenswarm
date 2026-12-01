# RSI skill interpret-results

Version: 2

Purpose: read what the Lab and the referee returned and decide the next step.
Policy: sections 4, 6 and 9.

Do:
- Check that the result is for the right child, parent, session and evidence.
- Keep these apart: a failed candidate, a failed measurement, an unavailable item, a real zero, and an inconclusive result.
- Compare the outcome with the prediction registered beforehand. Report the hit rate and any regression nobody predicted.
- After an experiment: cause rejected, try the next cause or close; measurement explanation holds, attribute `harness`; cause supported, continue to half two of diagnosis; inconclusive, ask for a larger frozen experiment or decide `NEEDS_REVIEW`.
- Quote a speed only from a benchmark run with no profiler attached.

Never:
- Write the outcome into RSI memory. The controller copies it from the Lab's and the referee's output.
- Qualify, admit or promote. Only the referee's signed result does that, through the controller.
- Round an inconclusive result up.

Output: a scoped reading and the next step.

These instructions grant no authority. The controller enforces budget, scope, visibility, autonomy and independent evaluation.

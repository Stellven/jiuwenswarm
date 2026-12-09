# RSI skill request-cc

Version: 1

Purpose: route a reusable capsule gap or defect supported by a development finding.
Policy: sections 1 and 5.

Use `new` when the required operation is absent. Name the capsule, its intended consumer, inputs, outputs, and the observation that demonstrates the gap. Use `indirect` when an existing capsule needs a behavior change. Identify the failed operation, expected behavior, and evidence that would verify a repair.

Use `direct` when you have the actual unified diff for the enrolled parent and enough source evidence to author it. Include the version increase in the diff. Keep the interface and author-declared scope. Cite the pre-existing check profile selected by Factory. Preserve the submitted diff bytes. An absent check, ambiguous parent or missing source is grounds to request an indirect repair or gather evidence.

Cite the Factory finding and the immutable RSI finding. Scheduler owns admission. CC Factory owns independent checks and release registration. Use the proposal ID to follow the request. Report qualification, dispatch, and promotion only when each has its own evidence.

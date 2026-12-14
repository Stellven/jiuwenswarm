# Bluezone release gate acceptance

| ID | Observable outcome |
| --- | --- |
| UX-299/AC-001 | The outbound poller queues exact SHAs observed on public M2. The newest eligible SHA starts after the active check. A stale queued SHA retains its superseded state. |
| UX-299/AC-002 | A real browser submits and observes one pinned Bluezone wave through Cockpit. Preflight, submission and terminal proof must agree with the installed clean-build pin. A deployment, prompt, model, KV, or budget mismatch blocks release. |
| UX-299/AC-003 | The receipt binds deployment, Factory lineage, paired parity-qualified measurements, cap and observed accounting. A flat result requires verified RSI receipt and decision. Pending, failed or cancelled checks do not pass. |
| UX-299/AC-004 | Offline Chromium covers success, flat and cancelled paths against a controlled backend. The deployment and permission blockers for live validation are documented. |

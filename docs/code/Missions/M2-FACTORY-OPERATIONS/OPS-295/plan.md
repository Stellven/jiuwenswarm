# Operator entrypoint plan

| Block | Implementation | Verification |
| --- | --- | --- |
| B01 | Resolve existing role settings and share Cockpit worker environment construction | V01 red/green for unavailable and reused routes, review isolation and model/role capability |
| B02 | Versioned command with sanitized local checks, bounded live probes and native CLI launch | V02 focused CLI tests and existing runtime, reviewer and worker regression checks |
| B03 | Canonical runbook and read-only own-identity access evidence | V03 runbook review and bounded Bluezone Studio, Cockpit and developer access attempts |

The smoke accepts only fixed input and records a native tool call when the role requires one. It never runs the model-returned operation. The existing controller owns worker admission and tool execution. A provider response body is kept out of diagnostics. Host probes use existing listeners and allocate no GPU work.

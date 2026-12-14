# UX-281 specification

[TASK](TASK.md) · [Program register](../TASKS.md) · Revision 1, 2026-12-14 · `feat/281-ux-first-ui-testing`

## User scenarios

An operator can understand the current wave, throughput and hardware status from the cold landing page. The operator can enter an ordinary language goal, see immediate submission feedback, then see the accepted run ID and stop control. Benchmark visitors can read the Roofline and wave results. Invalid requests and rejected submissions explain how to recover.

A maintainer can run the same audit with a local build or observe the deployed Cockpit read-only. Offline checks can simulate authorization and busy states without GPU access.

## Acceptance

| AC | Issue clause | Observable result | Verification |
| --- | --- | --- | --- |
| UX-281/AC-001 | Layer 1 | Unexpected HTTP and browser errors, broken sockets, visible error banners and indicators stuck over three seconds fail the audit. Deliberate offline rejections are verified by endpoint and status. | Block, boundary |
| UX-281/AC-002 | Layer 2 | Journeys operate through roles, labels or text. Controls have names and the document fits the viewport. Local overlap and clipping fail, while observed deployment layout debt is recorded. | Block, boundary |
| UX-281/AC-003 | Layer 3 | Cold landing is ready within five seconds with visible KPIs and waves. Offline prompt entry, submitting, accepted run, stop control, and recovery are verified. Live verification covers navigation, observation and input validation. Benchmark and wave details expose readable metrics. | Boundary, deployed observation |
| UX-281/AC-004 | Layer 4 | Desktop 1440×900 and laptop 1280×800 produce screenshot sets, five rubric decisions per state, JSON and Markdown in under 30 seconds. Live mode blocks outbound writes and sockets. | Boundary, deployed observation |

## Scope

The suite uses existing Cockpit routes. No model is required. Vision critique may consume the artifacts. Live mutation and kernel profiling requests are outside the audit's authority. The Cockpit does not expose a dedicated kernel-profile view and the inspection gap is recorded.

# Software Factory Engineering Policies

These policies apply equally to human contributors, Codex/AI coding agents, and PR reviewers working on `M2`. They were created after our Dec 15 adversarial audit of live E2E regressions (`#248`, `#377`, `#392`, `#394`, `#399`).

---

## Policy 1 — Ground Truth Lives on the GPU, Not in Read-Only Paperwork
- Put heavy verification where it is unforgeable: **compiled binaries, 16/16 greedy-token parity against stock, held-out quality gates (`#228`), and paired GPU benchmarks**.
- Keep read-only pre-work steps (`inspect_engine`) fast and deterministic (commit-pin verification + concise map). Do not stack multiple LLM reviewers policing line-number citation formatting before a single line of C++ has been written.

## Policy 2 — No Strictness or Rejection Gate Without Live E2E Proof
- Any PR that adds a new `node_check`, `source_workbench`, `scheduler_actions`, or `gui_wave_executor` rejection rule **must** be verified against the live `1×2` Bluezone E2E gate (`tests/factory/test_unattended_frontend_e2e_gate.py`, `BLUEZONE_LIVE_E2E=1 E2E_SHAPE=2x1x1`) — or shipped behind an opt-in flag until verified live.
- Passing mocked unit tests alone is **not** sufficient to merge a new hard failure path into `M2`.

## Policy 3 — Shared Contracts, Zero Private Schemas
- Cross-boundary records (`cuda_op_profile`, `factory.kernel-profile/1`, `lab-report`, `seed_runtime`, `wave-result`) must have **one** canonical producer/consumer contract and a unit test covering both ends.
- Never invent a new `kind` or switch name in one file without verifying the consumer and the target source tree actually read it.

## Policy 4 — Zero Unversioned Scratch Services in Production
- Every production daemon on Bluezone and DGX Spark (`cockpit-tailnet-19210.service`, `factory-studio-model.service`, Lab workers) must run from a clean, tracked `M2` checkout — never from a temporary scratch folder or worktree.
- Record the deployed `M2` SHA in wave receipts so any live regression is reproducible by commit hash.

## Policy 5 — Full CI Test Discovery (No Silent Skips)
- `.github/workflows/factory-ci.yml` must execute all unit/regression tests in `tests/factory/` (excluding opt-in live GPU gates), never a stale hardcoded subset.
- Every new fix PR must include a focused regression test that actually runs in GitHub Actions `factory` CI.

## Policy 6 — Respectful Ownership & Constructive Unblocking
- **Do not use "blocking" as a reason to stall.** Frame challenges as concrete next deliverables, workarounds, or shared interim ownership when a teammate is unavailable.
- **PR etiquette:** Fast-merge your own green PRs to keep `M2` moving; on teammate-authored PRs, comment clearly with CI/conflict status and invite the author to rebase and merge themselves.
- **Zero fake E2E:** Never use bypass scripts or manual wave injection to claim E2E readiness. Real E2E starts with a browser click in Cockpit and ends with a verified `lab-report.json` SHA-256 read back in Cockpit.

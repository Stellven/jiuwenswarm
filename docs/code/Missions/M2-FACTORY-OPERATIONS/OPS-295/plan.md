# Operator entrypoint plan

| Block | Implementation | Verification |
| --- | --- | --- |
| B01 | Resolve effective role settings at operator and worker admission boundaries, including Intent selection | V01 unavailable and reused routes, real worker child admission, reviewer and Cockpit credential isolation |
| B02 | Sanitize receipts, bind local and peer source identity, and use a bounded Python HTTP client | V02 redirected and invalid destinations, model identity, peer revision, token files, Codex mode, and correlated local DeepAgent echo |
| B03 | Update the runbook and Compose build SHA wiring | V03 validate the Compose configuration and installed wheel, then smoke the built Studio image and active host routes when available |

The smoke sends a fixed challenge with a fresh nonce. The probe can replay a validated wire proposal through a DeepAgent with a single harmless echo, then check the tool result's call ID and returned nonce. The receipt preserves their digests. The host retains task and GPU admission. External legacy routes may lack identity metadata or token-budget enforcement.

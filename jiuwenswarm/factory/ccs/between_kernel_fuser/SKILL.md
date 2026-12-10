---
name: between-kernel-fuser
description: Build and verify bounded between-kernel fusion candidates for Spark GB10 or Granite-4.0-H-Tiny on Bluezone SM89.
---

Use [METHOD.md](METHOD.md) to select the track authorized by the plan. For Granite, read the [builder spec](components/granite_moe_fusion/component.yaml), locate the two graph seams in the supplied base and author a candidate in the task-owned checkout. Run `local_patch_check` and have the Checker run `verify` against that same base. Submit source through the existing Builder and use Lab evidence for engagement, fallback, parity and performance decisions.

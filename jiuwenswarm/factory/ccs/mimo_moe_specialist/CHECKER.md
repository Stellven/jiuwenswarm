# MiMo MoE Specialist Checker Rules

When verifying a candidate patch produced under `mimo.moe_specialist`:

1. Run `mimo.moe_specialist.verify` on the candidate checkout (or explicit `diff_path`).
2. Confirm the diff is non-empty and applies cleanly to `HEAD` in a private index. The patch and each touched source blob must be at most 2 MiB. Added and modified files must be regular UTF-8 files with no conflict markers or syntax corruption.
3. Confirm every changed path is listed in `change.touches` in the bundled `components/mimo_moe_routing/component.yaml`. At least one added or changed line must contain a target MiMo MoE routing, residency, KV cache, or grouped-expert symbol.
4. Record `done: false` if any mandatory check reports `status: fail`.

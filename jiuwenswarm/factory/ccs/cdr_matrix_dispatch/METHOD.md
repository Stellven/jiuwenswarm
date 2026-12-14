# Method: Sealed Wave Dispatch

Invokes `export_sealed_wave_bundle()` with the selected VariantCombos, target_profile, parent_winner, and model_packs so Lab Manager and RSI `compareSealedArms` consume identical sealed plans.

For Bluezone, `kernel_profile: true` selects auto mode, or set `profile_tier` to `tier3a`, `tier3b` or `auto`.
Choose `finalists` 1 or 3. Pass the returned sealed wave and one v2 delivery ID per non-stock candidate
to `LabManager.profile_wave(wave_handoff, requests)`. The Manager waits for runtime receipts, then
schedules diagnostic-only requests. Repeat the call to inspect completion and file references.

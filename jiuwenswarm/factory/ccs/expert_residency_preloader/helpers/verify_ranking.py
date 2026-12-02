"""Offline N-ranking schema validator and pre-generation cache slot planner."""
from __future__ import annotations

import math
from typing import Any


def validate_and_plan_ranking(
    ranking: Any,
    *,
    layers: int = 62,
    experts_per_layer: int = 256,
    cache_slots: int = 128,
    max_preload_share: float = 0.50,
     stage: str = "native CC execution",
) -> dict[str, Any]:
    """Validate an offline ``N-ranking`` object and compute bounded preload vs warming slot allocation."""
    checks: list[dict[str, str]] = []

    def add(name: str, status: str, detail: str) -> None:
        checks.append({"name": name, "status": status, "stage": stage, "detail": detail})

    if not isinstance(layers, int) or isinstance(layers, bool) or layers < 1:
        add("topology_bounds", "fail", f"Invalid layers={layers!r}; expected positive integer")
        return {"done": False, "checks": checks, "plan": {}}
    if not isinstance(experts_per_layer, int) or isinstance(experts_per_layer, bool) or experts_per_layer < 1:
        add("topology_bounds", "fail", f"Invalid experts_per_layer={experts_per_layer!r}; expected positive integer")
        return {"done": False, "checks": checks, "plan": {}}
    if not isinstance(cache_slots, int) or isinstance(cache_slots, bool) or cache_slots < 0:
        add("topology_bounds", "fail", f"Invalid cache_slots={cache_slots!r}; expected non-negative integer")
        return {"done": False, "checks": checks, "plan": {}}
    if not isinstance(max_preload_share, (int, float)) or isinstance(max_preload_share, bool) or not math.isfinite(max_preload_share):
        add("share_bounds", "fail", f"Invalid max_preload_share={max_preload_share!r}; expected finite float")
        return {"done": False, "checks": checks, "plan": {}}
    if not (0.0 < float(max_preload_share) <= 0.80):
        add("share_bounds", "fail", f"max_preload_share={max_preload_share} must be in (0.0, 0.80] to preserve warming headroom")
        return {"done": False, "checks": checks, "plan": {}}

    add("topology_bounds", "pass", f"layers={layers}, experts_per_layer={experts_per_layer}, cache_slots={cache_slots}")
    add("share_bounds", "pass", f"max_preload_share={float(max_preload_share):.2f}")

    if not isinstance(ranking, dict):
        add("ranking_schema", "fail", "N-ranking must be a JSON object")
        return {"done": False, "checks": checks, "plan": {}}

    decl_layers = ranking.get("layers", layers)
    decl_experts = ranking.get("experts_per_layer", experts_per_layer)
    if decl_layers != layers or decl_experts != experts_per_layer:
        add(
            "ranking_schema",
            "fail",
            f"Ranking topology ({decl_layers}x{decl_experts}) mismatches model ({layers}x{experts_per_layer})",
        )
        return {"done": False, "checks": checks, "plan": {}}

    entries = ranking.get("entries")
    if not isinstance(entries, list) or not entries:
        add("ranking_schema", "fail", "N-ranking `entries` must be a non-empty list")
        return {"done": False, "checks": checks, "plan": {}}

    seen: set[tuple[int, int]] = set()
    normalized: list[dict[str, Any]] = []
    for idx, item in enumerate(entries):
        if not isinstance(item, dict):
            add("ranking_entries", "fail", f"Entry {idx} is not an object")
            return {"done": False, "checks": checks, "plan": {}}
        lay = item.get("layer")
        exp = item.get("expert_id")
        freq = item.get("frequency", item.get("count", item.get("score")))
        if not isinstance(lay, int) or isinstance(lay, bool) or not (0 <= lay < layers):
            add("ranking_entries", "fail", f"Entry {idx} layer={lay!r} out of range 0..{layers - 1}")
            return {"done": False, "checks": checks, "plan": {}}
        if not isinstance(exp, int) or isinstance(exp, bool) or not (0 <= exp < experts_per_layer):
            add("ranking_entries", "fail", f"Entry {idx} expert_id={exp!r} out of range 0..{experts_per_layer - 1}")
            return {"done": False, "checks": checks, "plan": {}}
        if not isinstance(freq, (int, float)) or isinstance(freq, bool) or not math.isfinite(freq) or freq < 0:
            add("ranking_entries", "fail", f"Entry {idx} frequency={freq!r} must be finite and >= 0")
            return {"done": False, "checks": checks, "plan": {}}
        key = (lay, exp)
        if key in seen:
            add("ranking_entries", "fail", f"Duplicate (layer={lay}, expert_id={exp}) at entry {idx}")
            return {"done": False, "checks": checks, "plan": {}}
        seen.add(key)
        normalized.append({"layer": lay, "expert_id": exp, "frequency": float(freq)})

    normalized.sort(key=lambda r: (-r["frequency"], r["layer"], r["expert_id"]))
    if cache_slots <= 1:
        preload_budget = 0
    else:
        preload_budget = min(int(math.floor(cache_slots * float(max_preload_share))), cache_slots - 1)
    seeded = normalized[:preload_budget]
    warming_headroom = max(0, cache_slots - len(seeded))

    add("ranking_schema", "pass", f"Validated {len(normalized)} unique ranked expert entries")
    add(
        "slot_arbitration",
        "pass",
        f"Preload seeds {len(seeded)}/{cache_slots} slots; reserves {warming_headroom} warming/demand headroom slots",
    )
    return {
        "done": True,
        "checks": checks,
        "plan": {
            "layers": layers,
            "experts_per_layer": experts_per_layer,
            "cache_slots": cache_slots,
            "max_preload_share": float(max_preload_share),
            "preload_slot_budget": preload_budget,
            "seeded_count": len(seeded),
            "warming_headroom_slots": warming_headroom,
            "seeded_experts": seeded,
        },
    }

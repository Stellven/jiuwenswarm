#!/usr/bin/env python3
"""Dedicated, decoupled read-only Hardware-Aware Advisor for Stage-0 ontology resolution.

Accepts ONLY verified deterministic facts (``probed_facts``, ``misfits``, ``mechanisms``,
``harness``, and sanitized intent summary) and returns 2-4 ranked, plain-language selectable
strategy option cards ordered with the recommended card first.
"""
from __future__ import annotations

import json
import math
import pathlib
import re
import sys
from typing import Any, Callable

TOOLS_DIR = pathlib.Path(__file__).resolve().parent
ADVISOR_SKILL_PATH = TOOLS_DIR / "stage0_advisor_skill.md"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import so_catalog  # noqa: E402
import so_check  # noqa: E402
import so_security  # noqa: E402
from so_catalog import VALID_FREEDOMS, VALID_MODES, VALID_SAFETY_BARS  # noqa: E402

_ALLOWED_PATCH_KEYS = frozenset({"mode", "freedom", "safety_bar", "memory_limit", "streaming"})
_REQUIRED_CARD_KEYS = frozenset({
    "id", "title", "summary", "recommended", "mode", "freedom", "safety_bar",
    "memory_tradeoff", "speed_expectation", "pros", "cons", "fact_refs", "patch",
})
# ASCII lookarounds (not Unicode \b) catch CJK-adjacent mentions like "需要512GB内存" and "1,108 GiB".
_BYTE_MENTION_RE = re.compile(
    rf"(?<![A-Za-z0-9_.,])(\d+(?:,\d{{3}})*(?:\.\d+)?)\s*({so_catalog.DEC_UNIT_GROUP}|{so_catalog.IEC_UNIT_GROUP}|{so_catalog.BARE_UNIT_GROUP})(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_FACT_ID_RE = re.compile(r"^F[0-9]+$")
_SMOKE_CAP_BYTES = float(so_check.UNIT_BYTES["GiB"])  # Standard 1 GiB smoke/version probe cap.


def load_advisor_skill() -> str:
    if ADVISOR_SKILL_PATH.is_file():
        return ADVISOR_SKILL_PATH.read_text(encoding="utf-8")
    return "Produce 2-4 grounded JSON strategy options referencing only probed_facts."


def _bi(zh: bool, zh_text: str, en_text: str) -> str:
    return zh_text if zh else en_text


def _floor_tenth(val: float) -> int | float:
    if val < 0.1:
        return round(val, 4) if val > 0 else 0.1
    raw = math.floor(val * 10.0) / 10.0
    return int(raw) if float(raw).is_integer() else raw


def _infer_pool_capacity_bytes(probed_facts: list[dict[str, Any]]) -> float | None:
    for f in probed_facts:
        if not isinstance(f, dict):
            continue
        label = str(f.get("label") or "")
        unit = str(f.get("unit") or "")
        val = f.get("value")
        if label.startswith(("pool_allocatable", "pool_nominal", "pool_capacity")) and isinstance(val, (int, float)) and not isinstance(val, bool):
            if unit in so_catalog.CANONICAL_BYTE_UNITS:
                try:
                    return so_catalog.byte_quantity_to_bytes(f"{val} {unit}")
                except so_catalog.Stage0ValidationError:
                    continue
    return None


def _grounded_byte_pairs(probed_facts: list[dict[str, Any]]) -> set[tuple[float, str]]:
    """Collect grounded ``(value, unit)`` pairs strictly from numeric byte-typed ``probed_facts``."""
    pairs: set[tuple[float, str]] = {(1.0, "GiB")}
    for f in probed_facts:
        if not isinstance(f, dict):
            continue
        unit = f.get("unit")
        val = f.get("value")
        if isinstance(unit, str) and unit in so_catalog.CANONICAL_BYTE_UNITS:
            if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
                pairs.add((float(val), unit))
    return pairs


def _pair_is_grounded(val: float, unit: str, allowed: set[tuple[float, str]]) -> bool:
    return any(u == unit and abs(val - a) <= max(0.05, 0.002 * abs(a)) for a, u in allowed)


def _validate_patch(
    patch: Any,
    card: dict[str, Any],
    prefix: str,
    pool_cap_bytes: float | None,
) -> tuple[list[str], tuple[float, str] | None]:
    errors: list[str] = []
    if not isinstance(patch, dict):
        return [f"{prefix}.patch: expected object"], None
    unknown = sorted(set(patch.keys()) - _ALLOWED_PATCH_KEYS)
    if unknown:
        errors.append(f"{prefix}.patch: unsupported keys {unknown}")
    for k, v in patch.items():
        if isinstance(v, str) and so_security.find_host_paths(v):
            errors.append(f"{prefix}.patch.{k}: contains forbidden host path")

    enum_domains = (("mode", VALID_MODES), ("freedom", VALID_FREEDOMS), ("safety_bar", VALID_SAFETY_BARS))
    for enum_key, valid_set in enum_domains:
        if enum_key not in patch:
            errors.append(f"{prefix}.patch.{enum_key}: required to match card.{enum_key}")
            continue
        pv = patch[enum_key]
        if pv not in valid_set:
            errors.append(f"{prefix}.patch.{enum_key}: invalid value {pv!r}")
        elif pv != card.get(enum_key):
            errors.append(f"{prefix}.patch.{enum_key}: must match card.{enum_key} ({card.get(enum_key)!r})")

    if "streaming" in patch and not isinstance(patch["streaming"], bool):
        errors.append(f"{prefix}.patch.streaming: expected boolean")

    patch_pair: tuple[float, str] | None = None
    if "memory_limit" in patch:
        ml = patch["memory_limit"]
        if not isinstance(ml, str):
            errors.append(f"{prefix}.patch.memory_limit: expected strict byte string")
        else:
            try:
                parsed = so_catalog.parse_strict_byte_quantity(ml, path=f"{prefix}.patch.memory_limit")
                n_bytes = so_check.to_bytes(parsed)
                if n_bytes is None:
                    errors.append(f"{prefix}.patch.memory_limit: unsupported quantity '{ml}'")
                else:
                    disp_pair = (float(parsed["value"]), so_catalog.canonical_display_unit(parsed))
                    is_smoke = abs(n_bytes - _SMOKE_CAP_BYTES) <= 1.0
                    if pool_cap_bytes is not None:
                        if n_bytes > pool_cap_bytes + 1.0 and not is_smoke:
                            errors.append(f"{prefix}.patch.memory_limit: '{ml}' exceeds probed pool capacity")
                        else:
                            patch_pair = disp_pair
                    elif is_smoke:
                        patch_pair = disp_pair
                    else:
                        errors.append(f"{prefix}.patch.memory_limit: '{ml}' cannot be verified without probed pool capacity")
            except so_catalog.Stage0ValidationError as exc:
                errors.append(f"{prefix}.patch.memory_limit: {exc.message}")
    return errors, patch_pair


def validate_advisor_options(
    options: Any,
    probed_facts: list[dict[str, Any]],
    *,
    pool_capacity_bytes: float | None = None,
) -> tuple[bool, list[str]]:
    """Verify structure, enums, required patch parity, fact_refs, unit-aware numeric grounding, and hygiene."""
    errors: list[str] = []
    if not isinstance(options, list) or not (2 <= len(options) <= 4):
        return False, ["advisor must return between 2 and 4 option cards"]

    known_facts = {f["id"] for f in probed_facts if isinstance(f, dict) and isinstance(f.get("id"), str)}
    base_pairs = _grounded_byte_pairs(probed_facts)
    cap_bytes = pool_capacity_bytes if pool_capacity_bytes is not None else _infer_pool_capacity_bytes(probed_facts)
    seen_ids: set[str] = set()
    rec_count = 0

    for idx, card in enumerate(options):
        prefix = f"options[{idx}]"
        if not isinstance(card, dict):
            errors.append(f"{prefix}: expected object")
            continue
        missing = sorted(_REQUIRED_CARD_KEYS - set(card.keys()))
        if missing:
            errors.append(f"{prefix}: missing keys {missing}")
            continue
        cid = card.get("id")
        if not isinstance(cid, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", cid):
            errors.append(f"{prefix}.id: invalid kebab-case id")
        elif cid in seen_ids:
            errors.append(f"{prefix}.id: duplicate id '{cid}'")
        else:
            seen_ids.add(cid)

        if not isinstance(card.get("recommended"), bool):
            errors.append(f"{prefix}.recommended: expected boolean")
        elif card["recommended"]:
            rec_count += 1

        if card.get("mode") not in VALID_MODES:
            errors.append(f"{prefix}.mode: invalid value {card.get('mode')!r}")
        if card.get("freedom") not in VALID_FREEDOMS:
            errors.append(f"{prefix}.freedom: invalid value {card.get('freedom')!r}")
        if card.get("safety_bar") not in VALID_SAFETY_BARS:
            errors.append(f"{prefix}.safety_bar: invalid value {card.get('safety_bar')!r}")

        refs = card.get("fact_refs")
        if not isinstance(refs, list) or (known_facts and not refs):
            errors.append(f"{prefix}.fact_refs: must cite at least one verified probed_fact")
        else:
            for r in refs:
                if not isinstance(r, str) or not _FACT_ID_RE.fullmatch(r) or r not in known_facts:
                    errors.append(f"{prefix}.fact_refs: unknown fact ref {r!r}")

        p_errs, patch_pair = _validate_patch(card.get("patch"), card, prefix, cap_bytes)
        errors.extend(p_errs)
        card_pairs = set(base_pairs)
        if patch_pair is not None:
            card_pairs.add(patch_pair)

        prose_fields = [
            ("title", card.get("title")), ("summary", card.get("summary")),
            ("memory_tradeoff", card.get("memory_tradeoff")), ("speed_expectation", card.get("speed_expectation")),
        ]
        for list_key in ("pros", "cons"):
            vals = card.get(list_key)
            if not isinstance(vals, list) or not vals or not all(isinstance(x, str) and x.strip() for x in vals):
                errors.append(f"{prefix}.{list_key}: must be a non-empty list of strings")
            else:
                prose_fields.extend((f"{list_key}[{j}]", x) for j, x in enumerate(vals))

        for fname, text in prose_fields:
            if not isinstance(text, str) or not text.strip():
                errors.append(f"{prefix}.{fname}: must be a non-empty string")
                continue
            if so_security.find_host_paths(text):
                errors.append(f"{prefix}.{fname}: contains forbidden host path")
            for num_s, unit in _BYTE_MENTION_RE.findall(text):
                num_val = float(num_s.replace(",", ""))
                if unit.upper() in so_catalog.AMBIGUOUS_BYTE_UNITS:
                    errors.append(f"{prefix}.{fname}: ambiguous bare byte unit '{num_s} {unit}'")
                elif unit not in so_catalog.CANONICAL_BYTE_UNITS:
                    errors.append(f"{prefix}.{fname}: non-canonical byte unit casing '{num_s} {unit}'")
                elif not _pair_is_grounded(num_val, unit, card_pairs):
                    errors.append(f"{prefix}.{fname}: ungrounded byte quantity '{num_s} {unit}'")

    if rec_count != 1:
        errors.append(f"expected exactly 1 recommended option, found {rec_count}")
    return len(errors) == 0, errors


def _fact_ids_matching(probed_facts: list[dict[str, Any]], *prefixes: str) -> list[str]:
    out = [f["id"] for f in probed_facts if any(str(f.get("label", "")).startswith(p) for p in prefixes)]
    return out or ([probed_facts[0]["id"]] if probed_facts else [])


def _pool_labels(pool: str, pool_kind: str | None, is_allocatable: bool, zh: bool) -> tuple[str, str]:
    kind = str(pool_kind or "").lower()
    if "unified" in kind:
        mem_lbl = _bi(zh, "统一内存", "unified memory")
    elif any(k in kind for k in ("vram", "device", "hbm", "gpu")) or pool == "vram":
        mem_lbl = _bi(zh, "设备显存", "device memory")
    else:
        mem_lbl = _bi(zh, "主机内存", "host memory")
    qual = _bi(zh, "可分配" if is_allocatable else "标称", "allocatable" if is_allocatable else "nominal")
    return mem_lbl, qual


def _build_smoke_card(zh: bool, recommended: bool, refs: list[str]) -> dict[str, Any]:
    return {
        "id": "build-smoke-probe",
        "title": _bi(zh, "仅执行可复现构建与 1 GiB 冒烟探针验证", "Reproducible pure build + bounded 1 GiB smoke/version probe"),
        "summary": _bi(
            zh,
            "不修改引擎源码、不改动权重，先验证固定源码版本的可复现镜像构建与 1 GiB 内存上限内的基础探针。",
            "Make zero source edits and ship a reproducible engine image verified by a bounded 1 GiB version/smoke probe before optimizing.",
        ),
        "recommended": recommended,
        "mode": "build_smoke", "freedom": "no_source_edits", "safety_bar": "L0_alive",
        "memory_tradeoff": _bi(zh, "探针阶段仅使用 1 GiB 上限，不加载完整权重。", "Caps probe peak memory at 1 GiB without loading full checkpoint weights."),
        "speed_expectation": _bi(
            zh,
            "仅报告构建与版本探针结果（report-only）；不设 TTFT 或 decode tokens/s 加速目标。",
            "Report-only build and version-probe pass; no TTFT or decode tokens/s speedup target assumed.",
        ),
        "pros": [_bi(zh, "零源码改动（no_source_edits），产出可回放容器构建凭据", "Zero source edits (no_source_edits) with replayable container build receipts")],
        "cons": [_bi(zh, "仅验证存活与构建（L0_alive），不设推理加速目标", "Only checks liveness/build integrity (L0_alive); no TTFT or decode tokens/s target")],
        "fact_refs": refs,
        "patch": {"mode": "build_smoke", "freedom": "no_source_edits", "safety_bar": "L0_alive", "memory_limit": "1 GiB", "streaming": False},
    }


def generate_deterministic_options(
    *,
    probed_facts: list[dict[str, Any]],
    misfits: list[dict[str, Any]],
    preferred_mode: str | None = None,
    catalog_budget_gib: float | None = None,
    default_pool: str = "mem0",
    architecture_detail: str = "coarse",
    has_harness: bool = False,
    raw_text: str = "",
) -> list[dict[str, Any]]:
    """Generate 3-4 physically grounded, plain-language strategy cards strictly from ``probed_facts``."""
    zh = so_security.is_cjk(raw_text)
    spill = so_catalog.select_primary_misfit(misfits, default_pool)
    all_refs = [f["id"] for f in probed_facts if isinstance(f.get("id"), str)]

    if spill is not None:
        m_gib, c_gib, d_gib = spill["model_weight_gib"], spill["pool_capacity_gib"], spill["deficit_gib"]
        pool = str(spill.get("pool") or default_pool)
        slow = ", ".join(spill.get("slow_pools") or ["secondary storage"])
        mem_lbl, qual = _pool_labels(pool, spill.get("pool_kind"), bool(spill.get("capacity_is_allocatable")), zh)
        safe_gib = _floor_tenth(catalog_budget_gib) if (catalog_budget_gib is not None and catalog_budget_gib < c_gib) else max(1, math.floor(c_gib * 0.90))
        rec_id = (
            "quantize-fit-ram" if preferred_mode == "adapt_quantize"
            else "characterize-baseline" if preferred_mode == "characterize"
            else "build-smoke-probe" if preferred_mode == "build_smoke"
            else "preserve-weights-ssd"
        )
        mem_refs = _fact_ids_matching(probed_facts, "model_weight", "pool_allocatable", "pool_nominal", "memory_deficit", "catalog_memory_budget")
        coarse_note = (
            _bi(zh, "当前模型目录条目为粗粒度描述；后续补充头文件探针可解锁更细粒度机制。", "Model entry currently uses coarse structure; probing local config/weight headers later unlocks finer mechanisms.")
            if architecture_detail == "coarse"
            else _bi(zh, "已具备细粒度模型结构，可直接匹配推理优化机制。", "Detailed operation structure is available for mechanism matching.")
        )
        h_note = _bi(zh, " 将在已配置的评测框架下完成一致测量。", " Measured inside your configured benchmark harness.") if has_harness else ""
        cards = [
            {
                "id": "preserve-weights-ssd",
                "title": _bi(zh, f"保持原权重字节不变，优化 {pool} 与 {slow} 协同调度", f"Preserve exact checkpoint bytes via {pool}/{slow} streaming optimization"),
                "summary": _bi(
                    zh,
                    f"不改模型权重，在 {safe_gib} GiB 上限内通过 placement/caching/scheduling 优化缓解 {d_gib} GiB 溢出至 {slow}。{h_note}".strip(),
                    f"Keep checkpoint weights bit-for-bit intact and optimize placement, caching, and scheduling within {safe_gib} GiB to reduce overhead from the {d_gib} GiB spill to {slow}.{h_note}",
                ),
                "recommended": rec_id == "preserve-weights-ssd",
                "mode": "improve", "freedom": "runtime_strategy_only", "safety_bar": "L2_greedy_exact",
                "memory_tradeoff": _bi(
                    zh,
                    f"模型权重 {m_gib} GiB > {qual}{mem_lbl} {pool} {c_gib} GiB（溢出 {d_gib} GiB 至 {slow}）；运行上限锁定 {safe_gib} GiB。",
                    f"Weights ({m_gib} GiB) exceed {qual} {pool} {mem_lbl} ({c_gib} GiB) by {d_gib} GiB, spilling to {slow}; runtime cap pinned at {safe_gib} GiB.",
                ),
                "speed_expectation": _bi(
                    zh,
                    f"测量 TTFT 与 decode tokens/s（不预设加速阈值）；通过缓存与调度减少 {slow} 换页开销，冷路径仍受 {slow} 读取带宽约束。",
                    f"Reports TTFT and decode tokens/s with no threshold assumed; targets {slow} page-in overhead via caching and scheduling while cold reads remain bounded by {slow} read bandwidth.",
                ),
                "pros": [_bi(zh, "输出与基线贪心解码严格一致（L2_greedy_exact），无量化精度风险", "Exact greedy token parity (L2_greedy_exact) with zero quantization risk")],
                "cons": [_bi(zh, f"权重总量仍超过 {c_gib} GiB，冷路径需从 {slow} 读入", f"Full weights still exceed {c_gib} GiB, so cold paths stream from {slow}"), coarse_note],
                "fact_refs": mem_refs,
                "patch": {"mode": "improve", "freedom": "runtime_strategy_only", "safety_bar": "L2_greedy_exact", "memory_limit": f"{safe_gib} GiB"},
            },
            {
                "id": "quantize-fit-ram",
                "title": _bi(zh, f"探索更低比特量化/重打包以缩小 {pool} 溢出", f"Calibrate a lower-bit weight pack to reduce {pool} spill"),
                "summary": _bi(
                    zh,
                    f"允许修改/重打包权重，尝试压缩 {m_gib} GiB 权重以缩小对 {slow} 的 {d_gib} GiB 溢出（是否可完全驻留 {c_gib} GiB 取决于具体量化方案），配合质量评测守门。",
                    f"Permit offline weight quantization/repacking to shrink the {m_gib} GiB checkpoint toward {c_gib} GiB (reducing the {d_gib} GiB spill to {slow}; full residency requires feasibility check), guarded by quality non-regression.",
                ),
                "recommended": rec_id == "quantize-fit-ram",
                "mode": "adapt_quantize", "freedom": "weights_modifiable", "safety_bar": "L3_eval_non_regression",
                "memory_tradeoff": _bi(zh, f"目标将 {m_gib} GiB 权重向 {safe_gib} GiB {mem_lbl} 预算压缩，减少从 {slow} 换入。", f"Compresses the {m_gib} GiB checkpoint toward the {safe_gib} GiB {mem_lbl} cap to reduce streaming from {slow}."),
                "speed_expectation": _bi(
                    zh,
                    f"测量 TTFT 与 decode tokens/s（不预设加速阈值）；减少超出 {c_gib} GiB 的溢出字节可降低 {slow} 读取，额外包含离线校准与质量基准评测集耗时。",
                    f"Reports TTFT and decode tokens/s with no threshold assumed; fewer bytes spilled past {c_gib} GiB lowers {slow} reads, plus offline calibration and benchmark accuracy set run time.",
                ),
                "pros": [_bi(zh, f"缩小至 {slow} 的 {d_gib} GiB 溢出，并配有显式质量基准防退化守门（L3_eval_non_regression）", f"Reduces the {d_gib} GiB {slow} spill toward {safe_gib} GiB with an explicit benchmark accuracy gate (L3_eval_non_regression)")],
                "cons": [_bi(zh, "允许改动权重，输出不再逐 bit 一致，且需离线校准与对照质量基准评测集", "Modifies weights (not bit-exact); requires offline calibration and a held-out benchmark accuracy set")],
                "fact_refs": mem_refs,
                "patch": {"mode": "adapt_quantize", "freedom": "weights_modifiable", "safety_bar": "L3_eval_non_regression", "memory_limit": f"{safe_gib} GiB"},
            },
            _build_smoke_card(zh, rec_id == "build-smoke-probe", all_refs[:2] if len(all_refs) >= 2 else all_refs),
            {
                "id": "characterize-baseline",
                "title": _bi(zh, "先执行无改动基线测量（report-only）", "Characterize unchanged baseline first (report-only)"),
                "summary": _bi(
                    zh,
                    f"不修改源码与权重，在 {pool}/{slow} 溢出 {d_gib} GiB（上限 {safe_gib} GiB）下先执行仅报告（report-only）基线测量，记录 TTFT、decode tokens/s 与峰值内存后再设定优化目标。{h_note}".strip(),
                    f"Make zero source or weight edits; run a report-only baseline under the {d_gib} GiB {pool}/{slow} spill (cap {safe_gib} GiB) to record TTFT, decode tokens/s, and peak memory before setting tuning targets.{h_note}",
                ),
                "recommended": rec_id == "characterize-baseline",
                "mode": "characterize", "freedom": "no_source_edits", "safety_bar": "L1_sane_logits",
                "memory_tradeoff": _bi(
                    zh,
                    f"模型权重 {m_gib} GiB > {qual}{mem_lbl} {pool} {c_gib} GiB（溢出 {d_gib} GiB 至 {slow}）；不改权重，在 {safe_gib} GiB 上限内观测峰值内存。",
                    f"Weights ({m_gib} GiB) exceed {qual} {pool} {mem_lbl} ({c_gib} GiB) by {d_gib} GiB, spilling to {slow}; records peak memory within {safe_gib} GiB with unmodified weights.",
                ),
                "speed_expectation": _bi(
                    zh,
                    "仅报告基线（report-only）：记录 TTFT、decode tokens/s 与重复运行波动，不预设加速阈值。",
                    "Report-only baseline: records TTFT, decode tokens/s, and repeatability spread with no threshold assumed.",
                ),
                "pros": [_bi(zh, "零源码与权重改动（no_source_edits），验证输出有效（L1_sane_logits）并采集 N-baseline 基线证据", "Zero source or weight edits (no_source_edits); checks finite non-degenerate output (L1_sane_logits) and collects N-baseline evidence")],
                "cons": [_bi(zh, f"本轮仅报告不产出优化补丁；冷路径仍需经 {slow} 换入 {d_gib} GiB", f"Report-only run produces no optimization patch; cold paths still stream {d_gib} GiB from {slow}"), coarse_note],
                "fact_refs": mem_refs,
                "patch": {"mode": "characterize", "freedom": "no_source_edits", "safety_bar": "L1_sane_logits", "memory_limit": f"{safe_gib} GiB"},
            },
        ]
        return sorted(cards, key=lambda c: not c["recommended"])

    cap_fact = next(
        (f for f in probed_facts if str(f.get("label", "")).startswith(("pool_allocatable", "pool_nominal")) and f.get("unit") == "GiB" and isinstance(f.get("value"), (int, float)) and not isinstance(f.get("value"), bool)),
        None,
    )
    cap_val = float(cap_fact["value"]) if cap_fact else None
    safe_gib = (
        _floor_tenth(catalog_budget_gib) if (catalog_budget_gib is not None and catalog_budget_gib > 0 and cap_val is not None and catalog_budget_gib < cap_val)
        else (max(1, math.floor(cap_val * 0.90)) if cap_val is not None else None)
    )
    b_patch = {"memory_limit": f"{safe_gib} GiB"} if safe_gib is not None else {}
    rec_id = "characterize-baseline" if preferred_mode == "characterize" else ("build-smoke-probe" if preferred_mode == "build_smoke" else "optimize-in-memory")
    refs = all_refs[:3] if all_refs else []
    cards = [
        {
            "id": "optimize-in-memory",
            "title": _bi(zh, "保持权重不变，优化内存内推理调度与缓存", "Optimize in-memory runtime strategy with exact weights"),
            "summary": _bi(zh, "在不改动模型权重的前提下，通过 placement/caching/scheduling 测量并优化 TTFT 与 decode tokens/s。", "Keep checkpoint weights exact and tune placement, caching, and scheduling targeting TTFT and decode tokens/s."),
            "recommended": rec_id == "optimize-in-memory",
            "mode": "improve", "freedom": "runtime_strategy_only", "safety_bar": "L2_greedy_exact",
            "memory_tradeoff": _bi(zh, f"运行内存上限设为 {safe_gib} GiB。" if safe_gib else "沿用目标硬件默认内存边界。", f"Bounds peak resident memory to {safe_gib} GiB." if safe_gib else "Uses the target hardware's active memory pool."),
            "speed_expectation": _bi(zh, "测量 TTFT 与 decode tokens/s（不预设加速阈值），同时保持贪心输出一致。", "Reports TTFT and decode tokens/s with no threshold assumed while keeping greedy token outputs exact."),
            "pros": [_bi(zh, "输出与基线贪心解码一致（L2_greedy_exact）", "Preserves exact greedy outputs (L2_greedy_exact)")],
            "cons": [_bi(zh, "不改变数值精度，受算力与带宽上限约束", "Bounded by memory bandwidth and unmodified weight precision")],
            "fact_refs": refs,
            "patch": {"mode": "improve", "freedom": "runtime_strategy_only", "safety_bar": "L2_greedy_exact", **b_patch},
        },
        {
            "id": "characterize-baseline",
            "title": _bi(zh, "先做无改动基线评测与可重复性测量", "Characterize unchanged baseline first (report-only)"),
            "summary": _bi(zh, "不修改源码与权重，先执行仅报告（report-only）基线测量，记录 TTFT、decode tokens/s、峰值内存与多次运行波动。", "Run a report-only baseline measuring TTFT, decode tokens/s, peak memory, and repeatability without changing code or weights."),
            "recommended": rec_id == "characterize-baseline",
            "mode": "characterize", "freedom": "no_source_edits", "safety_bar": "L2_greedy_exact",
            "memory_tradeoff": _bi(zh, "按基线配置直接观测峰值内存。", "Records baseline peak memory with zero engine changes."),
            "speed_expectation": _bi(zh, "仅报告基线（report-only）：记录 TTFT、decode tokens/s 与重复运行波动，不预设加速阈值。", "Report-only baseline: records TTFT, decode tokens/s, and repeatability spread with no threshold assumed."),
            "pros": [_bi(zh, "零源码改动（no_source_edits），补齐可比基线证据（N-baseline）", "Zero source edits (no_source_edits); collects comparable reference evidence (N-baseline)")],
            "cons": [_bi(zh, "本轮仅报告不产出性能优化补丁", "Report-only run produces no optimization patch")],
            "fact_refs": refs,
            "patch": {"mode": "characterize", "freedom": "no_source_edits", "safety_bar": "L2_greedy_exact", **b_patch},
        },
        _build_smoke_card(zh, rec_id == "build-smoke-probe", refs),
    ]
    return sorted(cards, key=lambda c: not c["recommended"])


def _extract_json_object(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, dict):
        if "options" in raw:
            return raw
        raw = raw.get("text") if isinstance(raw.get("text"), str) else None
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if fence:
        text = fence.group(1)
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def advise_strategies(
    *,
    probed_facts: list[dict[str, Any]],
    misfits: list[dict[str, Any]],
    mechanisms: dict[str, Any] | None = None,
    harness_summary: dict[str, Any] | None = None,
    intent_summary: dict[str, Any] | None = None,
    preferred_mode: str | None = None,
    catalog_budget_gib: float | None = None,
    default_pool: str = "mem0",
    pool_capacity_bytes: float | None = None,
    architecture_detail: str = "coarse",
    raw_text: str = "",
    invoke: Callable[[str, str], Any] | None = None,
) -> dict[str, Any]:
    """Run the dedicated read-only Advisor (optional LLM with hard grounding gate + deterministic fallback)."""
    fallback_reason: str | None = None
    if invoke is not None:
        payload = so_security.scrub_host_info({
            "probed_facts": probed_facts, "misfits": misfits,
            "mechanisms": {k: v.get("verdict") for k, v in (mechanisms or {}).items()},
            "harness": harness_summary, "intent_summary": intent_summary or {},
            "preferred_language": "zh" if so_security.is_cjk(raw_text) else "en",
        })
        try:
            parsed = _extract_json_object(invoke(json.dumps(payload, indent=2, ensure_ascii=False), load_advisor_skill()))
            if parsed is None:
                fallback_reason = "advisor LLM reply was not valid JSON"
            else:
                ok, errs = validate_advisor_options(parsed.get("options"), probed_facts, pool_capacity_bytes=pool_capacity_bytes)
                if ok:
                    ordered = sorted(parsed["options"], key=lambda c: not c["recommended"])
                    return {"source": "llm", "options": so_security.scrub_host_info(ordered), "fallback_reason": None, "rejected_errors": []}
                fallback_reason = "; ".join(errs[:5])
        except Exception as exc:  # noqa: BLE001
            fallback_reason = so_security.scrub_text(str(exc) or type(exc).__name__)[:200]

    options = generate_deterministic_options(
        probed_facts=probed_facts, misfits=misfits, preferred_mode=preferred_mode,
        catalog_budget_gib=catalog_budget_gib, default_pool=default_pool,
        architecture_detail=architecture_detail, has_harness=bool(harness_summary), raw_text=raw_text,
    )
    ok, errs = validate_advisor_options(options, probed_facts, pool_capacity_bytes=pool_capacity_bytes)
    if not ok:
        raise RuntimeError(f"internal deterministic advisor invariant failure: {errs}")
    return {
        "source": "deterministic_fallback",
        "options": so_security.scrub_host_info(options),
        "fallback_reason": fallback_reason,
        "rejected_errors": [fallback_reason] if fallback_reason else [],
    }

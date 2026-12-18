#!/usr/bin/env python3
"""Wave 1a Stage-0 Input-to-Ontology Resolver coordinator and CLI (``so_stage0.py``).

Produces a single lightweight ``stage0_plan.json`` (``schema: stage0.plan/1``) separating
``system_facts`` and ``intent_choices`` with field-level ``provenance_class`` and verbatim ``quote``.
After hard confirmation gating (``state == READY_TO_LOCK`` and zero blocking questions), lowers in
one step to a run-scoped ephemeral ``v0.6.1 target.yaml`` overlay plus standard ``intent.task-input/1``.

Subcommands:
    so_stage0.py plan  --text TEXT [--target ID] [--repo URL] [--revision SHA] [--harness FILE|NAME] [--answers FILE] [--out FILE]
    so_stage0.py lock  --text TEXT --out-dir DIR [--overlay-dir DIR] [--target ID] [--harness FILE|NAME] [--answers FILE]
    so_stage0.py check --target SPEC_ID [--ontology DIR] [--json]
"""
from __future__ import annotations

import argparse
import copy
from dataclasses import dataclass
import json
import math
import os
import pathlib
import re
import sys
import tempfile
import time
from typing import Any, Callable
import uuid

TOOLS_DIR = pathlib.Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import so_advisor  # noqa: E402
import so_packs
import so_binding  # noqa: E402
import so_catalog  # noqa: E402
import so_check  # noqa: E402
import so_extract  # noqa: E402
import so_probe_harness  # noqa: E402
import so_security  # noqa: E402

# Re-exported public helpers used by callers and tests.
from so_catalog import (  # noqa: E402, F401
    DEFAULT_ENGINE_NAME,
    DEFAULT_ENGINE_REPO,
    DEFAULT_ENGINE_REV,
    EXTERNAL_MODEL_POLICY_QUESTION,
    GIB,
    Stage0ValidationError,
    V061_TO_DEC,
    V061_TO_IEC,
    build_catalog_index,
    byte_quantity_to_bytes,
    check_spec_json,
    clear_catalog_cache,
    default_ontology_root,
    detect_harness_conflicts,
    dump_yaml,
    get_cached_workspace,
    list_public_targets,
    load_yaml_strict,
    parse_strict_byte_quantity,
    select_primary_misfit,
    unit_basis_pct_diff,
    validate_no_status_required,
)
from so_extract import extract_and_gate  # noqa: E402
from so_lower import (  # noqa: E402, F401
    OVERLAY_REQUIRED_SUBDIRS,
    build_task_input,
    build_v061_target,
    compute_overlay_tree_sha256,
    is_link,
    materialize_overlay,
    overlay_target_path,
)
from so_security import lf_sha256_text  # noqa: E402

_TRUE_STRS = frozenset({"true", "yes", "1", "on"})
_FALSE_STRS = frozenset({"false", "no", "0", "off"})
_UNIT_BASIS_KEY_RE = re.compile(r"^unit_basis(?:_\d+)?$")


@dataclass(frozen=True)
class ResolvedField:
    value: Any
    provenance_class: str
    source_ref: str
    quote: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "value": self.value,
            "provenance_class": self.provenance_class,
            "source_ref": self.source_ref,
            "quote": self.quote,
        }


@dataclass(frozen=True)
class _QuestionContext:
    zh: bool
    answers: dict[str, Any]
    host_paths: list[str]
    resolution: so_binding.TargetResolution
    catalog: dict[str, Any]
    bare_items: list[dict[str, Any]]
    conflicts: list[dict[str, Any]]
    advisor_options: list[dict[str, Any]]
    need_advisor_confirmation: bool
    eff_streaming: bool | None
    eff_mem: str | None
    eff_ctx: int | None
    eff_mode: str
    eff_safety: str
    has_explicit_mem: bool
    harness_has_quality: bool


def _parse_bool_answer(val: Any, path: str) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        low = val.strip().lower()
        if low in _TRUE_STRS:
            return True
        if low in _FALSE_STRS:
            return False
    raise Stage0ValidationError(
        f"invalid boolean answer {val!r} for '{path}'",
        path=f"answers.{path}", code="invalid_answer", hint="Expected true or false.",
    )


def validate_answers(raw_answers: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize user confirmation ``answers`` strictly against closed domains."""
    clean: dict[str, Any] = {}
    for k, v in raw_answers.items():
        if v is None:
            continue
        key = str(k)
        if key in ("engine_repo", "repository"):
            ok, reason = so_security.validate_repository_url(v)
            if not ok:
                raise Stage0ValidationError(reason, path=f"answers.{key}", code="invalid_repository")
            clean[key] = v
        elif key == "mode":
            if not isinstance(v, str) or v not in so_catalog.VALID_MODES:
                raise Stage0ValidationError(f"invalid mode answer {v!r}", path="answers.mode", code="invalid_answer")
            clean[key] = v
        elif key == "freedom":
            if not isinstance(v, str) or v not in so_catalog.VALID_FREEDOMS:
                raise Stage0ValidationError(f"invalid freedom answer {v!r}", path="answers.freedom", code="invalid_answer")
            clean[key] = v
        elif key == "safety_bar":
            if not isinstance(v, str) or v not in so_catalog.VALID_SAFETY_BARS:
                raise Stage0ValidationError(f"invalid safety_bar answer {v!r}", path="answers.safety_bar", code="invalid_answer")
            clean[key] = v
        elif key == "streaming":
            clean[key] = _parse_bool_answer(v, "streaming")
        elif key == "harness_conflict":
            if not isinstance(v, str) or v not in ("use_harness", "use_catalog"):
                raise Stage0ValidationError(
                    f"invalid harness_conflict answer {v!r}; expected 'use_harness' or 'use_catalog'",
                    path="answers.harness_conflict", code="invalid_answer",
                )
            clean[key] = v
        elif _UNIT_BASIS_KEY_RE.fullmatch(key) or key in ("memory_candidate", "memory_limit"):
            if not isinstance(v, str) or not v.strip():
                raise Stage0ValidationError(
                    f"answer '{key}' must be a non-empty strict byte quantity",
                    path=f"answers.{key}", code="invalid_byte_quantity",
                    hint="Write e.g. '108 GiB' or '108 decGB'.",
                )
            parsed = parse_strict_byte_quantity(v, path=f"answers.{key}")
            clean[key] = f"{parsed['value']} {so_catalog.canonical_display_unit(parsed)}"
        elif key == "context_length":
            if isinstance(v, str) and v.strip() == "keep_unset":
                clean[key] = "keep_unset"
            else:
                if isinstance(v, bool):
                    raise Stage0ValidationError("context_length must be a positive integer", path="answers.context_length", code="invalid_answer")
                s_val = v.strip() if isinstance(v, str) else ""
                n = int(v) if isinstance(v, int) else (int(s_val) if (s_val.isascii() and s_val.isdigit()) else -1)
                if not (1 <= n <= 10_000_000):
                    raise Stage0ValidationError(f"invalid context_length answer {v!r}", path="answers.context_length", code="invalid_answer")
                clean[key] = n
        elif key == "quality_threshold":
            if not isinstance(v, str) or not v.strip():
                raise Stage0ValidationError("quality_threshold must be a non-empty string", path="answers.quality_threshold", code="invalid_answer")
            if so_security.find_host_paths(v):
                raise Stage0ValidationError("quality_threshold contains a local host path", path="answers.quality_threshold", code="host_path")
            clean[key] = v.strip()
        elif key in ("select_target", "advisor_strategy"):
            if not isinstance(v, str) or not v.strip():
                raise Stage0ValidationError(f"answer '{key}' must be a non-empty string", path=f"answers.{key}", code="invalid_answer")
            clean[key] = v.strip()
        else:
            if so_security.contains_host_path(v) or so_security.contains_host_path(key):
                raise Stage0ValidationError(f"answer '{key}' contains a local host path", path=f"answers.{key}", code="host_path")
            clean[key] = v
    return clean


def _check_advisor_answer(answers: dict[str, Any], advisor_options: list[dict[str, Any]]) -> dict[str, Any] | None:
    chosen_id = answers.get("advisor_strategy")
    if not chosen_id:
        return None
    valid_ids = {o["id"] for o in advisor_options}
    if chosen_id not in valid_ids:
        detail = f"expected one of {sorted(valid_ids)}" if valid_ids else "no advisor options were generated for this plan"
        raise Stage0ValidationError(
            f"unknown advisor_strategy {chosen_id!r} ({detail})",
            path="answers.advisor_strategy", code="invalid_answer",
        )
    return next(o for o in advisor_options if o["id"] == chosen_id)


def _select_harness(
    harness_toml: dict[str, str] | None,
    hints: dict[str, Any],
    catalog: dict[str, Any],
    harness_req: dict[str, Any] | None,
    chosen_target: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if isinstance(harness_toml, dict) and harness_toml.get("content"):
        return so_probe_harness.parse_ifbench_toml(harness_toml["content"], config_name=harness_toml.get("filename") or "harness.toml")
    if hints.get("harness"):
        h_key = str(hints["harness"]).strip()
        if h_key not in catalog["harnesses"]:
            raise Stage0ValidationError(
                f"unknown catalog harness '{pathlib.Path(h_key).name}' (available: {sorted(catalog['harnesses'])})",
                path="hints.harness", code="unknown_harness",
            )
        return catalog["harnesses"][h_key]
    if harness_req and chosen_target and chosen_target["matching_harnesses"]:
        return catalog["harnesses"].get(chosen_target["matching_harnesses"][0])
    return None


def _build_probed_facts(
    target: dict[str, Any] | None,
    harness: dict[str, Any] | None,
    catalog_budget_gib: float | None,
) -> list[dict[str, Any]]:
    facts: list[dict[str, Any]] = []

    def push(label: str, value: Any, unit: str | None, prov: str, src: str) -> None:
        entry: dict[str, Any] = {"id": f"F{len(facts) + 1}", "label": label, "value": value, "provenance_class": prov, "source_ref": src}
        if unit:
            entry["unit"] = unit
        facts.append(entry)

    if target:
        mid = target["model"]
        if target.get("model_weight_dec_gb") is not None:
            push("model_weight_dec_gb", target["model_weight_dec_gb"], "decGB", "catalog_resolved", mid)
        if target.get("model_weight_gib") is not None:
            push("model_weight_gib", target["model_weight_gib"], "GiB", "catalog_resolved", mid)
        primary = select_primary_misfit(target["misfits"], target.get("default_pool"))
        env_src = target["environment"] if target["environment"] != "UNSET" else target["hardware"]
        if primary is not None:
            cap_prefix = "pool_allocatable" if primary.get("capacity_is_allocatable") else "pool_nominal"
            push(f"{cap_prefix}_gib", primary["pool_capacity_gib"], "GiB", "catalog_resolved", env_src)
            push(f"{cap_prefix}_dec_gb", primary["pool_capacity_dec_gb"], "decGB", "catalog_resolved", env_src)
            push("memory_deficit_gib", primary["deficit_gib"], "GiB", "catalog_resolved", f"{mid} vs {primary['pool']}")
            for mf in target["misfits"]:
                if mf is not primary:
                    push(f"secondary_pool_{mf['pool']}_gib", mf["pool_capacity_gib"], "GiB", "catalog_resolved", env_src)
                    push(f"secondary_deficit_{mf['pool']}_gib", mf["deficit_gib"], "GiB", "catalog_resolved", f"{mid} vs {mf['pool']}")
        elif target.get("allocatable_gib") is not None:
            push("pool_allocatable_gib", target["allocatable_gib"], "GiB", "catalog_resolved", target["environment"])
        elif target.get("pool_capacity_bytes") is not None:
            push("pool_nominal_gib", round(target["pool_capacity_bytes"] / GIB, 2), "GiB", "catalog_resolved", env_src)
        if catalog_budget_gib is not None:
            push("catalog_memory_budget_gib", catalog_budget_gib, "GiB", "catalog_resolved", target["id"])
    if harness:
        ctx_len = (harness.get("server") or {}).get("context_length")
        if ctx_len:
            push("harness_context_length", int(ctx_len), "tokens", "probed", harness["config_name"])
        qtasks = so_probe_harness.quality_tasks_for_set(harness)
        if qtasks:
            push("harness_quality_tasks", ", ".join(qtasks), None, "probed", harness["config_name"])
    return facts


def _collect_target_questions(qctx: _QuestionContext, add: Callable[[dict[str, Any], str], None]) -> None:
    target = qctx.resolution.target
    if target is None:
        return
    zh, answers = qctx.zh, qctx.answers
    reqs = target["doc"]["contract"]["requirements"]
    cap_b = target.get("pool_capacity_bytes")

    if not qctx.has_explicit_mem and "memory_candidate" not in answers and "memory_limit" not in answers and not qctx.bare_items:
        for r in reqs:
            if r.get("quantity") == "memory_budget" and len(r.get("candidates") or []) > 1:
                opts = [{"id": (lbl := so_catalog.format_catalog_byte_cell(c)), "label": lbl, "recommended": False} for c in r["candidates"]]
                opts[-1]["recommended"] = True
                add({
                    "id": "memory_candidate", "kind": "candidate_select", "impact": 75, "blocking": True,
                    "recommended_option_id": opts[-1]["id"],
                    "prompt": f"Select one memory budget candidate for {r['id']}:",
                    "detail": "Resolves catalog [value_conflict].", "options": opts,
                }, "memory_candidate_conflict")

    if qctx.eff_mem and cap_b is not None and byte_quantity_to_bytes(qctx.eff_mem) > cap_b + 1.0:
        cap_gib = round(cap_b / GIB, 2)
        rec_gib = max(1, math.floor((cap_b / GIB) * 0.90))
        rec_mem = f"{rec_gib} GiB"
        headroom_gib = max(0.0, round(cap_gib - rec_gib, 2))
        is_device_vram = str(target.get("default_pool_kind") or "").lower() == "device_ram"
        headroom_label = (
            f"{rec_mem} (leaves {headroom_gib:.2f} GiB of {cap_gib:.2f} GiB VRAM headroom)"
            if is_device_vram
            else f"{rec_mem} (leaves {headroom_gib:.2f} GiB of {cap_gib:.2f} GiB for OS)"
        )
        mem_options = [
            {"id": rec_mem, "label": headroom_label, "recommended": True},
        ]
        if rec_mem != "1 GiB":
            mem_options.append({"id": "1 GiB", "label": "1 GiB (smoke/version probe)", "recommended": False})
        add({
            "id": "memory_limit", "kind": "infeasible_memory_budget", "impact": 78, "blocking": True,
            "recommended_option_id": rec_mem,
            "prompt": f"内存上限 {qctx.eff_mem} 超出 {target['default_pool']} 容量 ({cap_gib} GiB)，请调整：" if zh else f"Memory limit '{qctx.eff_mem}' exceeds {target['default_pool']} capacity ({cap_gib} GiB):",
            "detail": "so_check marks budgets above hardware pool capacity as blocking [infeasible].",
            "options": mem_options,
        }, "infeasible_memory_budget")

    if qctx.eff_streaming is None:
        ttft_req = next((r for r in reqs if r.get("quantity") == "ttft"), None)
        t_id = str((ttft_req or {}).get("id") or "ttft")
        t_start = str((ttft_req or {}).get("timing_start") or "")
        add({
            "id": "streaming", "kind": "streaming", "impact": 70, "blocking": True, "recommended_option_id": "true",
            "prompt": "请确认是否启用流式输出：" if zh else "Confirm interface streaming mode:",
            "detail": f"Catalog interface.streaming is UNSET while {t_id}.timing_start states \"{t_start}\"." if "stream" in t_start.lower() else "Determines first-token timing boundary.",
            "options": [
                {"id": "true", "label": "启用流式 (true)" if zh else "Enable streaming (true)", "recommended": True},
                {"id": "false", "label": "关闭流式 (false)" if zh else "Disable streaming (false)", "recommended": False},
            ],
        }, "streaming_unset")

    if qctx.eff_mode != "build_smoke":
        ctx_req = next((r for r in reqs if r.get("quantity") == "context_length"), None)
        if ctx_req is not None and so_check.is_unset(ctx_req.get("value")) and qctx.eff_ctx is None and answers.get("context_length") != "keep_unset":
            add({
                "id": "context_length", "kind": "unset_requirement", "impact": 65, "blocking": True, "recommended_option_id": "8192",
                "prompt": f"目录需求 {ctx_req['id']} (context_length) 为 UNSET，请指定上下文长度：" if zh else f"Catalog requirement {ctx_req['id']} (context_length) is UNSET; choose token count:",
                "detail": "Unset catalog requirements are preserved verbatim and block finalisation until set.",
                "options": [
                    {"id": "4096", "label": "4096 tokens", "recommended": False},
                    {"id": "8192", "label": "8192 tokens", "recommended": True},
                    {"id": "20480", "label": "20480 tokens", "recommended": False},
                ],
            }, "unset_context_length")
        qual_req = next((r for r in reqs if r.get("quantity") == "quality_score"), None)
        if (
            qual_req is not None and so_check.is_unset(qual_req.get("threshold"))
            and not qctx.harness_has_quality and qctx.eff_mode != "adapt_quantize"
            and qctx.eff_safety != "L3_eval_non_regression" and "quality_threshold" not in answers
        ):
            rec_th = "no degradation beyond repeatability spread"
            add({
                "id": "quality_threshold", "kind": "unset_requirement", "impact": 60, "blocking": True, "recommended_option_id": rec_th,
                "prompt": f"目录质量门禁 {qual_req['id']}.threshold 为 UNSET，请确认阈值：" if zh else f"Catalog quality gate {qual_req['id']}.threshold is UNSET; confirm pass threshold:",
                "detail": "Unset catalog thresholds are preserved verbatim rather than silently dropped.",
                "options": [{"id": rec_th, "label": rec_th, "recommended": True}],
            }, "unset_quality_threshold")


def build_binding_mismatch_question(mismatch: dict[str, Any], *, zh: bool = False) -> dict[str, Any]:
    """Build a blocking Stage-0 typed clarification card for a model, pack, or hardware binding mismatch."""
    exact = [b for b in mismatch["possible_bindings"] if b.get("exact_match")]
    rec_id = exact[0]["target_id"] if len(exact) == 1 else None
    exact_opts = [
        {"id": b["target_id"], "label": f"{b['model_title']} ({', '.join(b['packs']) or 'unspecified'})" + (f" on {b['hardware_title']}" if b.get("hardware_title") else ""), "recommended": bool(rec_id and b["target_id"] == rec_id)}
        for b in exact
    ]
    is_hw_only = mismatch.get("kind") == "hardware_mismatch"
    if is_hw_only:
        prompt = (
            f"目标 '{mismatch['target_id']}' 与输入意图指定的硬件平台不匹配，锁定前需要精确硬件/目标绑定或澄清："
            if zh else f"Target '{mismatch['target_id']}' mismatches written hardware intent; exact hardware/target binding or clarification required:"
        )
    else:
        prompt = (
            f"目标 '{mismatch['target_id']}' 与输入意图指定的模型/权重包不匹配，锁定前需要精确绑定或澄清："
            if zh else f"Target '{mismatch['target_id']}' mismatches written model/pack intent; exact binding or clarification required:"
        )
    out: dict[str, Any] = {
        "id": "select_target", "kind": "hardware_mismatch" if is_hw_only else "model_pack_mismatch",
        "mismatch_kind": mismatch["kind"],
        "impact": 98, "blocking": True, "recommended_option_id": rec_id, "prompt": prompt, "detail": mismatch["detail"],
        "ambiguous_fields": list(mismatch["ambiguous_fields"]),
        "requested_model": ", ".join(mismatch["requested_models"]) or None, "requested_pack": ", ".join(mismatch["requested_packs"]) or None,
        "requested_models": list(mismatch["requested_models"]), "requested_packs": list(mismatch["requested_packs"]),
        "mismatched_target_id": mismatch["target_id"], "target_model": mismatch["target_model"], "target_packs": list(mismatch["target_packs"]),
        "possible_bindings": so_catalog._clone_plain(mismatch["possible_bindings"]), "options": exact_opts,
    }
    if mismatch.get("requested_hardware"):
        out["requested_hardware"] = list(mismatch["requested_hardware"])
    if mismatch.get("target_hardware"):
        out["target_hardware"] = mismatch["target_hardware"]
    return out


def _collect_questions(qctx: _QuestionContext) -> tuple[list[dict[str, Any]], int, str | None, list[dict[str, Any]]]:
    zh, answers, res, target = qctx.zh, qctx.answers, qctx.resolution, qctx.resolution.target
    qs: list[dict[str, Any]] = []
    blocked: str | None = None
    open_policy: list[dict[str, Any]] = []

    def add(q: dict[str, Any], reason: str) -> None:
        nonlocal blocked
        blocked = blocked or reason
        qs.append(q)

    if qctx.host_paths:
        add({
            "id": "host_path", "kind": "host_path", "impact": 100, "blocking": True, "recommended_option_id": None,
            "prompt": "输入文本或文档摘录包含本地主机路径，已拦截。" if zh else "Input text or document excerpt contains a local host path (blocked).",
            "detail": "Remove absolute local paths and supply files via resource attachments or local://<id>.", "options": [],
        }, "host_path_in_prose")

    if res.status == "mismatch":
        assert res.mismatch is not None
        q_mm = build_binding_mismatch_question(res.mismatch, zh=zh)
        reason = "hardware_mismatch" if res.mismatch.get("kind") == "hardware_mismatch" else "model_pack_mismatch"
        add(q_mm, reason)
        if not q_mm["options"] and reason != "hardware_mismatch":
            open_policy.append(EXTERNAL_MODEL_POLICY_QUESTION)
    elif res.status == "ambiguous":
        add({
            "id": "select_target", "kind": "model_select", "impact": 95, "blocking": True,
            "recommended_option_id": res.candidates[0]["id"] if res.candidates else None,
            "prompt": "匹配到多个本地目标，请选择：" if zh else "Multiple local catalog targets match; select one:",
            "detail": "Offline local catalog resolution only.",
            "options": [{"id": t["id"], "label": f"{t['model_title']} on {t['hardware_title']}", "recommended": i == 0} for i, t in enumerate(res.candidates)],
        }, "ambiguous_target")
    elif res.status == "unknown":
        open_policy.append(EXTERNAL_MODEL_POLICY_QUESTION)
        unk = ", ".join(res.unknown_models) if res.unknown_models else "(unspecified)"
        add({
            "id": "select_target", "kind": "unknown_model", "impact": 95, "blocking": True, "recommended_option_id": None,
            "prompt": f"本地目录未找到模型 {unk}（未编造权重或 SHA）。" if zh else f"Model {unk} not found in local catalog (zero bytes/SHAs fabricated).",
            "detail": "Select a supported local catalog target. Tracked open question: external hub resolution security policy.",
            "options": [{"id": t["id"], "label": f"{t['model_title']} on {t['hardware_title']}", "recommended": False} for t in qctx.catalog["targets"]],
        }, "unknown_model")

    for idx_b, bi in enumerate(qctx.bare_items):
        qid = "unit_basis" if idx_b == 0 else f"unit_basis_{idx_b}"
        if qid not in answers:
            val, u = bi["value"]["value"], bi["value"]["unit"]
            iec, dec, pct = V061_TO_IEC[u], V061_TO_DEC[u], unit_basis_pct_diff(u)
            add({
                "id": qid, "kind": "unit_basis", "impact": 90, "blocking": True, "recommended_option_id": f"{val} {iec}",
                "prompt": f"请确认 \"{bi['quote']}\" 的字节进制（{iec} 与 {dec} 相差约 {pct:g}%）：" if zh else f"Disambiguate \"{bi['quote']}\" ({iec} binary vs {dec} decimal differ by ~{pct:g}%):",
                "detail": "Strict lowering rejects bare KB/MB/GB/TB.",
                "options": [
                    {"id": f"{val} {iec}", "label": f"{val} {iec} (binary 2^N)", "recommended": True},
                    {"id": f"{val} {dec}", "label": f"{val} {dec} (decimal 10^N)", "recommended": False},
                ],
            }, "ambiguous_byte_unit")

    if qctx.conflicts and "harness_conflict" not in answers:
        cf = qctx.conflicts[0]
        add({
            "id": "harness_conflict", "kind": "conflict", "impact": 85, "blocking": True, "recommended_option_id": "use_harness",
            "prompt": f"测试框架 ({cf['harness_config']}) 与目录基线 ({cf['catalog_target']}) 存在冲突：" if zh else f"Harness ({cf['harness_config']}) conflicts with catalog ({cf['catalog_target']}):",
            "detail": " | ".join(f"{d['dimension']}: {d['harness_value']} vs {d['catalog_value']}" for d in cf["dimensions"]),
            "options": [
                {"id": "use_harness", "label": f"采用 {cf['harness_config']}（推荐）" if zh else f"Use {cf['harness_config']} (Recommended)", "recommended": True},
                {"id": "use_catalog", "label": f"沿用 {cf['catalog_target']}" if zh else f"Keep {cf['catalog_target']}", "recommended": False},
            ],
        }, "harness_conflict")

    if qctx.advisor_options and qctx.need_advisor_confirmation:
        rec = next((o for o in qctx.advisor_options if o["recommended"]), qctx.advisor_options[0])
        mf = select_primary_misfit(target["misfits"], target.get("default_pool")) if target else None
        if mf:
            qual = ("可分配" if mf.get("capacity_is_allocatable") else "标称") if zh else ("allocatable" if mf.get("capacity_is_allocatable") else "nominal")
            slow = ", ".join(mf.get("slow_pools") or ["storage"])
            detail = (
                f"权重 {mf['model_weight_gib']} GiB > {qual} {mf['pool']} {mf['pool_capacity_gib']} GiB（溢出 {mf['deficit_gib']} GiB 至 {slow}）。"
                if zh else f"Weights ({mf['model_weight_gib']} GiB) exceed {qual} {mf['pool']} ({mf['pool_capacity_gib']} GiB) by {mf['deficit_gib']} GiB, spilling to {slow}."
            )
        else:
            detail = "Select one strategy option card."
        add({
            "id": "advisor_strategy", "kind": "advisor_strategy", "impact": 80, "blocking": True, "recommended_option_id": rec["id"],
            "prompt": "请选择硬件感知顾问策略：" if zh else "Choose a hardware-aware strategy option:",
            "detail": detail,
            "options": [{"id": o["id"], "label": o["title"], "description": f"{o['freedom']} · {o['safety_bar']}", "recommended": o["recommended"]} for o in qctx.advisor_options],
        }, "advisor_confirmation")

    _collect_target_questions(qctx, add)
    qs.sort(key=lambda q: q["impact"], reverse=True)
    return qs[:5], sum(1 for q in qs if q["blocking"]), blocked, open_policy


def _resolve_strategy_field(
    field_name: str,
    answers: dict[str, Any],
    adv_patch: dict[str, Any],
    extracted: dict[str, Any] | None,
    default_val: str,
    default_prov: str,
) -> ResolvedField:
    if field_name in answers:
        return ResolvedField(str(answers[field_name]), "user_stated", f"user_confirmation:{field_name}", None)
    if field_name in adv_patch:
        return ResolvedField(str(adv_patch[field_name]), "user_stated", "user_confirmation:advisor_strategy", None)
    if extracted is not None:
        return ResolvedField(str(extracted["value"]), "user_stated", extracted["source_ref"], extracted["quote"])
    return ResolvedField(default_val, default_prov, default_prov, None)


def _pick_answered_bare_mem(bare_items: list[dict[str, Any]], answers: dict[str, Any]) -> tuple[str, dict[str, Any] | None, str] | None:
    """Select the best answered ``unit_basis[_k]`` preferring cap-anchored and ``raw_text`` items."""
    answered: list[tuple[str, dict[str, Any], str]] = []
    for idx, bi in enumerate(bare_items):
        qid = "unit_basis" if idx == 0 else f"unit_basis_{idx}"
        if qid in answers:
            answered.append((qid, bi, str(answers[qid])))
    if answered:
        answered.sort(key=lambda t: (bool(t[1].get("cap_anchored")), t[1].get("source_ref") == "raw_text"), reverse=True)
        return answered[0]
    if "unit_basis" in answers:
        return ("unit_basis", None, str(answers["unit_basis"]))
    return None


def _resolve_memory_field(
    answers: dict[str, Any],
    bare_items: list[dict[str, Any]],
    mem_it: dict[str, Any] | None,
    adv_patch: dict[str, Any],
    selected_adv: dict[str, Any] | None,
    catalog_budget_str: str | None,
    chosen_target: dict[str, Any] | None,
) -> ResolvedField:
    if "memory_limit" in answers:
        return ResolvedField(answers["memory_limit"], "user_stated", "user_confirmation:memory_limit", None)
    bare_pick = _pick_answered_bare_mem(bare_items, answers)
    bare_beats_strict = False
    if bare_pick is not None:
        _, bi, _ = bare_pick
        if mem_it is None:
            bare_beats_strict = True
        elif bi is None:
            bare_beats_strict = True
        elif bi.get("cap_anchored") and not mem_it.get("cap_anchored"):
            bare_beats_strict = True
        elif bi.get("source_ref") == "raw_text" and mem_it.get("source_ref") != "raw_text" and not mem_it.get("cap_anchored"):
            bare_beats_strict = True
    if bare_pick is not None and bare_beats_strict:
        qid, bi, val = bare_pick
        return ResolvedField(val, "user_stated", f"user_confirmation:{qid}", bi["quote"] if bi else None)
    if "memory_candidate" in answers:
        return ResolvedField(answers["memory_candidate"], "user_stated", "user_confirmation:memory_candidate", None)
    if mem_it is not None:
        return ResolvedField(str(mem_it["value"]), "user_stated", mem_it["source_ref"], mem_it["quote"])
    if bare_pick is not None:
        qid, bi, val = bare_pick
        return ResolvedField(val, "user_stated", f"user_confirmation:{qid}", bi["quote"] if bi else None)
    if adv_patch.get("memory_limit"):
        return ResolvedField(str(adv_patch["memory_limit"]), "catalog_resolved", f"advisor:{selected_adv['id']}" if selected_adv else "advisor", None)
    if catalog_budget_str is not None:
        return ResolvedField(catalog_budget_str, "catalog_resolved", chosen_target["id"] if chosen_target else "catalog", None)
    return ResolvedField("UNSET", "unresolved", "unresolved", None)


def _is_det(item: dict[str, Any] | None) -> bool:
    return item is not None and item.get("origin") == "deterministic"


def _target_packaging(chosen_target: dict[str, Any] | None) -> str | None:
    if not chosen_target:
        return None
    b = chosen_target.get("doc", {}).get("boundary")
    if isinstance(b, dict):
        pkg = so_check.raw(b.get("packaging"))
        if isinstance(pkg, str) and pkg not in ("UNSET", "open", ""):
            return pkg
    return None


def _target_is_native_discrete(chosen_target: dict[str, Any] | None) -> bool:
    if not chosen_target:
        return False
    pkg = _target_packaging(chosen_target)
    if pkg is not None and pkg != "container":
        return True
    return str(chosen_target.get("default_pool_kind") or "").lower() == "device_ram" and pkg != "container"


def _synthesize_workload(
    mode: str,
    use_harness: bool,
    harness: dict[str, Any] | None,
    chosen_target: dict[str, Any] | None,
    items: list[dict[str, Any]],
) -> tuple[str, list[str], Any, Any]:
    h_gen = (harness.get("generation") or {}) if (use_harness and harness) else {}
    h_perf = (harness.get("primary_perf") or {}) if (use_harness and harness) else {}
    seed_val = h_gen.get("seed") if h_gen.get("seed") is not None else 1234
    reps_val = 1 if mode == "build_smoke" else (h_perf.get("repeats") if h_perf.get("repeats") is not None else 3)
    native_discrete = _target_is_native_discrete(chosen_target)
    if mode == "build_smoke":
        workload = (
            "One bounded native build with existing defaults and one version probe on the delivered runtime binary."
            if native_discrete
            else "One bounded build with existing defaults and one version probe on the delivered image, swap disabled."
        )
    elif use_harness and harness:
        workload = so_probe_harness.format_harness_workload(harness)
    elif chosen_target and isinstance(wl_raw := so_check.raw(chosen_target["doc"]["contract"].get("workload")), str) and wl_raw != "UNSET":
        workload = wl_raw
    else:
        workload = f"Target workload, seed {seed_val}, greedy, >={reps_val} warm repetitions." if chosen_target else "UNSET"

    deliverables: list[str] = []
    for it in items:
        if it["field"] == "deliverable" and it["value"] not in deliverables:
            deliverables.append(str(it["value"]))
    if not deliverables:
        if chosen_target and native_discrete:
            base_delivs = [
                str(d["item"])
                for d in ((chosen_target["doc"].get("delivery") or {}).get("deliverables") or [])
                if isinstance(d, dict) and isinstance(d.get("item"), str) and d["item"].strip()
            ]
            if base_delivs:
                deliverables = [d for d in base_delivs if d != "benchmark_report"] if mode == "build_smoke" else base_delivs
            else:
                deliverables = (
                    ["native_x86_64_runtime_build", "replayable_run_artifacts"]
                    if mode == "build_smoke"
                    else ["native_x86_64_runtime_build", "benchmark_report", "replayable_run_artifacts"]
                )
        else:
            deliverables = ["reproducible_container", "replayable_run_artifacts"] if mode == "build_smoke" else ["reproducible_container", "benchmark_report", "replayable_run_artifacts"]
    return workload, deliverables, seed_val, reps_val


def build_stage0_plan(
    raw_text: str,
    *,
    onto_dir: pathlib.Path | None = None,
    slug: str | None = None,
    hints: dict[str, Any] | None = None,
    compile_options: dict[str, Any] | None = None,
    docs: list[dict[str, Any]] | None = None,
    harness_toml: dict[str, str] | None = None,
    answers: dict[str, Any] | None = None,
    plan_id: str | None = None,
    llm_extractor: Callable[[str, list[dict[str, str]]], list[dict[str, Any]]] | None = None,
    advisor_invoke: Callable[[str, str], Any] | None = None,
    catalog: dict[str, Any] | None = None,
    dynamic_models: Any = None,
) -> dict[str, Any]:
    """Produce the single lightweight ``stage0_plan.json`` (``schema: stage0.plan/1``)."""
    if not isinstance(raw_text, str) or not raw_text.strip():
        raise Stage0ValidationError("raw_text must be a non-empty string", path="raw_text", code="empty_input")
    base_onto = pathlib.Path(onto_dir).resolve() if onto_dir else default_ontology_root()
    hints = dict(hints or {})
    clean_compile_options = so_catalog.validate_compile_options(compile_options)
    compile_options = clean_compile_options or None
    clean_answers = validate_answers(dict(answers or {}))
    pid = plan_id or f"s0-{uuid.uuid4().hex[:10]}"
    zh = so_security.is_cjk(raw_text)
    history = ["INGEST", "RESOLVE_ASSETS"]

    items, rejected, host_paths = extract_and_gate(raw_text, docs, llm_extractor=llm_extractor)

    raw_eff_repo = clean_answers.get("engine_repo") or clean_answers.get("repository") or hints.get("engine_repo")
    eff_repo = DEFAULT_ENGINE_REPO if raw_eff_repo is None or raw_eff_repo == "" else raw_eff_repo
    ok_repo, repo_reason = so_security.validate_repository_url(eff_repo)
    if not ok_repo:
        raise Stage0ValidationError(repo_reason, path="hints.engine_repo", code="invalid_repository")
    eff_rev = str(hints.get("engine_revision") or (compile_options or {}).get("parent_commit") or DEFAULT_ENGINE_REV).strip()
    ok_rev, rev_reason = so_security.validate_revision(eff_rev)
    if not ok_rev:
        raise Stage0ValidationError(rev_reason, path="hints.engine_revision", code="invalid_revision")

    catalog = catalog if catalog is not None else build_catalog_index(base_onto, dynamic_models=dynamic_models)
    binding_text = raw_text
    if compile_options and ('packs' in compile_options or 'reference_pack' in compile_options):
        packs_catalog = so_packs.load_pack_catalog()
        routes = so_packs.resolve_pack_routes(compile_options.get('packs', []),
                                              reference_label=compile_options.get('reference_pack'), catalog=packs_catalog)
        if not routes['ok']:
            issue = routes['clarification']
            raise Stage0ValidationError(issue['detail'], path='packs', code=issue['kind'])
        binding_text = so_packs.mask_pack_aliases_in_text(raw_text, routes['packs'], packs_catalog, routes['reference_pack'])
        anchor = routes['reference_pack'] or routes['packs'][0]
        target_id = packs_catalog['packs'][anchor['pack_id']].get('target_id')
        if target_id:
            hints.setdefault('target', target_id)
    resolution = so_binding.resolve_target_binding(binding_text, hints, clean_answers, catalog)
    chosen_target = resolution.target
    harness_req = so_extract.pick_item(items, "harness_requested")
    harness = _select_harness(harness_toml, hints, catalog, harness_req, chosen_target)

    history.append("DETECT_MISFIT_AND_CONFLICTS")
    catalog_budget_gib: float | None = None
    catalog_budget_str: str | None = None
    default_pool = chosen_target["default_pool"] if chosen_target else "mem0"
    conflicts: list[dict[str, Any]] = []
    if chosen_target:
        for r in chosen_target["doc"]["contract"]["requirements"]:
            if r.get("quantity") == "memory_budget" and "value" in r and not so_check.is_unset(r["value"]):
                if (b := so_check.to_bytes(r)) is not None:
                    catalog_budget_gib = round(b / GIB, 2)
                    catalog_budget_str = so_catalog.format_catalog_byte_cell(r)
        if harness:
            conflicts = detect_harness_conflicts(chosen_target["doc"], harness)

    probed_facts = _build_probed_facts(chosen_target, harness, catalog_budget_gib)
    mode_it = so_extract.pick_item(items, "mode", ("build_smoke", "adapt_quantize", "characterize", "investigate", "improve", "deliver"))
    freedom_it = so_extract.pick_item(items, "freedom", ("no_source_edits", "weights_modifiable", "runtime_strategy_only"))
    safety_it = so_extract.pick_item(items, "safety_bar", ("L3_eval_non_regression", "L2_greedy_exact", "L1_sane_logits", "L0_alive"))
    stream_it = so_extract.pick_item(items, "streaming")
    mem_it = so_extract.pick_item(items, "memory_strict")
    bare_items = [i for i in items if i["field"] == "bare_byte_unit"]
    ctx_it = so_extract.pick_item(items, "context_length")
    no_swap_it = so_extract.pick_item(items, "no_swap")
    min_sp_it = so_extract.pick_item(items, "min_speedup")
    zk_it = so_extract.pick_item(items, "user_uncertainty")

    # Only deterministic regex matches or explicit user answers can skip the Advisor gate (never untrusted LLM alone).
    det_complete = _is_det(mode_it) and _is_det(freedom_it) and _is_det(safety_it) and not zk_it
    direct_complete = (
        bool(clean_answers.get("mode") or _is_det(mode_it))
        and bool(clean_answers.get("freedom") or _is_det(freedom_it))
        and bool(clean_answers.get("safety_bar") or _is_det(safety_it))
        and (not zk_it or {"mode", "freedom", "safety_bar"} <= set(clean_answers))
    )
    advisor_options: list[dict[str, Any]] = []
    advisor_source = "none"
    if chosen_target and not det_complete:
        history.append("ADVISE_OPTIONS")
        adv = so_advisor.advise_strategies(
            probed_facts=probed_facts, misfits=chosen_target["misfits"],
            mechanisms=chosen_target["diag"]["mechanisms"],
            harness_summary={
                "config_name": harness["config_name"],
                "context_length": (harness.get("server") or {}).get("context_length"),
                "quality_tasks": so_probe_harness.quality_tasks_for_set(harness),
            } if harness else None,
            intent_summary={
                "mode": mode_it["value"] if mode_it else None,
                "freedom": freedom_it["value"] if freedom_it else None,
                "safety_bar": safety_it["value"] if safety_it else None,
                "user_uncertainty": bool(zk_it),
            },
            preferred_mode=mode_it["value"] if mode_it else None,
            catalog_budget_gib=catalog_budget_gib,
            default_pool=default_pool,
            pool_capacity_bytes=chosen_target.get("pool_capacity_bytes"),
            architecture_detail=chosen_target["architecture_detail"],
            raw_text=raw_text, invoke=advisor_invoke,
        )
        advisor_options = adv["options"]
        advisor_source = adv["source"]

    selected_adv = _check_advisor_answer(clean_answers, advisor_options)
    adv_patch = dict(selected_adv["patch"]) if selected_adv else {}

    f_mode = _resolve_strategy_field("mode", clean_answers, adv_patch, mode_it, "improve", "policy_default")
    f_freedom = _resolve_strategy_field("freedom", clean_answers, adv_patch, freedom_it, "UNSET", "unresolved")
    f_safety = _resolve_strategy_field("safety_bar", clean_answers, adv_patch, safety_it, "UNSET", "unresolved")

    if "streaming" in clean_answers:
        f_stream = ResolvedField(bool(clean_answers["streaming"]), "user_stated", "user_confirmation:streaming", None)
    elif _is_det(stream_it):
        assert stream_it is not None
        f_stream = ResolvedField(bool(stream_it["value"]), "user_stated", stream_it["source_ref"], stream_it["quote"])
    elif "streaming" in adv_patch:
        f_stream = ResolvedField(bool(adv_patch["streaming"]), "user_stated", "user_confirmation:advisor_strategy", None)
    elif f_mode.value == "build_smoke":
        f_stream = ResolvedField(False, "policy_default", "policy_default:build_smoke", None)
    elif chosen_target and isinstance(raw_st := so_check.raw((chosen_target["doc"].get("interface") or {}).get("streaming")), bool):
        f_stream = ResolvedField(raw_st, "catalog_resolved", chosen_target["id"], None)
    else:
        f_stream = ResolvedField("UNSET", "unresolved", "unresolved", None)

    use_harness = bool(harness) and (clean_answers.get("harness_conflict", "use_harness") == "use_harness")
    f_mem = _resolve_memory_field(clean_answers, bare_items, mem_it, adv_patch, selected_adv, catalog_budget_str, chosen_target)

    if isinstance(clean_answers.get("context_length"), int):
        f_ctx = ResolvedField(int(clean_answers["context_length"]), "user_stated", "user_confirmation:context_length", None)
    elif ctx_it is not None:
        f_ctx = ResolvedField(int(ctx_it["value"]), "user_stated", ctx_it["source_ref"], ctx_it["quote"])
    elif use_harness and harness and (harness.get("server") or {}).get("context_length"):
        f_ctx = ResolvedField(int(harness["server"]["context_length"]), "probed", harness["config_name"], None)
    elif chosen_target and (cat_ctx := next((int(r["value"]) for r in chosen_target["doc"]["contract"]["requirements"] if r.get("quantity") == "context_length" and isinstance(r.get("value"), (int, float))), None)) is not None:
        f_ctx = ResolvedField(cat_ctx, "catalog_resolved", chosen_target["id"], None)
    else:
        f_ctx = ResolvedField("UNSET", "unresolved", "unresolved", None)

    eff_mem = None if f_mem.value == "UNSET" else str(f_mem.value)
    eff_ctx = None if f_ctx.value == "UNSET" else int(f_ctx.value)
    eff_stream = f_stream.value if isinstance(f_stream.value, bool) else None
    harness_has_q = bool(use_harness and harness and so_probe_harness.quality_tasks_for_set(harness))

    questions, total_blocking, blocked_reason, open_policy = _collect_questions(_QuestionContext(
        zh=zh, answers=clean_answers, host_paths=host_paths,
        resolution=resolution, catalog=catalog, bare_items=bare_items,
        conflicts=conflicts, advisor_options=advisor_options,
        need_advisor_confirmation=(selected_adv is None and not direct_complete),
        eff_streaming=eff_stream, eff_mem=eff_mem, eff_ctx=eff_ctx,
        eff_mode=f_mode.value, eff_safety=f_safety.value,
        has_explicit_mem=bool(mem_it or adv_patch.get("memory_limit")),
        harness_has_quality=harness_has_q,
    ))
    state = "AWAIT_CONFIRMATION" if total_blocking > 0 else "READY_TO_LOCK"
    history.append(state)

    workload, deliverables, seed_val, reps_val = _synthesize_workload(f_mode.value, use_harness, harness, chosen_target, items)
    h_gen = (harness.get("generation") or {}) if (use_harness and harness) else {}
    h_perf = (harness.get("primary_perf") or {}) if (use_harness and harness) else {}
    eff_slug = so_catalog.slugify(slug, "stage0-task") if slug else so_catalog.slugify(
        f"{(chosen_target['model'] if chosen_target else 'task').removeprefix('model/')}-{f_mode.value}"
    )
    seam = chosen_target["planner_seam"] if chosen_target else {"profile": None, "planner_compatible": False, "reason": "No hardware bound yet."}

    fields = {
        "mode": f_mode.to_dict(), "freedom": f_freedom.to_dict(), "safety_bar": f_safety.to_dict(),
        "streaming": f_stream.to_dict(), "memory_limit": f_mem.to_dict(), "context_length": f_ctx.to_dict(),
        "model": ResolvedField(chosen_target["model"] if chosen_target else "UNSET", "catalog_resolved" if chosen_target else "unresolved", chosen_target["id"] if chosen_target else "unresolved").to_dict(),
        "hardware": ResolvedField(chosen_target["hardware"] if chosen_target else "UNSET", "catalog_resolved" if chosen_target else "unresolved", chosen_target["id"] if chosen_target else "unresolved").to_dict(),
    }
    if harness:
        fields["harness"] = ResolvedField(harness["config_name"], "probed", f"ifbench:{harness['config_name']}", harness_req["quote"] if harness_req else None).to_dict()

    q_thresh = None if clean_answers.get("quality_threshold") == "keep_unset" else clean_answers.get("quality_threshold")
    tgt_doc = chosen_target["doc"] if chosen_target else None
    tgt_boundary = tgt_doc.get("boundary") if (tgt_doc and isinstance(tgt_doc.get("boundary"), dict)) else {}
    tgt_form_raw = so_check.raw(tgt_boundary.get("form")) if tgt_boundary else None
    folded_form = tgt_form_raw if isinstance(tgt_form_raw, str) and tgt_form_raw not in ("UNSET", "open", "") else "service"
    tgt_pkg = _target_packaging(chosen_target)
    is_native_discrete = _target_is_native_discrete(chosen_target)
    if tgt_pkg and tgt_pkg != "container":
        folded_pkg_entry = {"field": "boundary.packaging", "value": tgt_pkg, "reason": "Target native runtime packaging", "provenance_class": "catalog_resolved"}
    elif is_native_discrete:
        folded_pkg_entry = {"field": "boundary.packaging", "value": "native_binary", "reason": "Discrete GPU native runtime packaging", "provenance_class": "policy_default"}
    else:
        folded_pkg_entry = {"field": "boundary.packaging", "value": "container", "reason": "Standard reproducible container packaging", "provenance_class": "policy_default"}
    tgt_reqs = (tgt_doc.get("contract") or {}).get("requirements") if tgt_doc else []
    tgt_acct = next(
        (str(r["accounting_boundary"]) for r in (tgt_reqs or []) if isinstance(r, dict) and r.get("quantity") in ("memory_budget", "peak_memory") and isinstance(r.get("accounting_boundary"), str) and r["accounting_boundary"].strip()),
        None,
    )
    if is_native_discrete or (chosen_target and str(chosen_target.get("default_pool_kind") or "").lower() == "device_ram"):
        acct_val = tgt_acct or "Per-GPU discrete VRAM sampled via nvidia_smi_sampled_process_vram"
        folded_acct_entry = {"field": "accounting_boundary", "value": acct_val, "reason": "Discrete GPU VRAM accounting boundary", "provenance_class": "catalog_resolved" if tgt_acct else "policy_default"}
    else:
        folded_acct_entry = {"field": "accounting_boundary", "value": "Engine cgroup including charged file cache, swap disabled", "reason": "Standard isolated memory boundary prose", "provenance_class": "policy_default"}
    plan = {
        **({"compile_options": so_catalog._clone_plain(compile_options)} if compile_options else {}),
        "schema": "stage0.plan/1", "plan_id": pid, "slug": eff_slug, "raw_text": raw_text.strip(),
        "state": state, "state_history": history, "blocked_reason": blocked_reason,
        "system_facts": {
            "target": chosen_target["id"] if chosen_target else None,
            "model": chosen_target["model"] if chosen_target else None,
            "model_title": chosen_target["model_title"] if chosen_target else None,
            "model_weight_bytes": chosen_target["model_weight_bytes"] if chosen_target else None,
            "model_weight_gib": chosen_target["model_weight_gib"] if chosen_target else None,
            "model_weight_dec_gb": chosen_target["model_weight_dec_gb"] if chosen_target else None,
            "architecture_detail": chosen_target["architecture_detail"] if chosen_target else None,
            "checkpoint": chosen_target["checkpoint"] if chosen_target else None,
            "hardware": chosen_target["hardware"] if chosen_target else None,
            "hardware_title": chosen_target["hardware_title"] if chosen_target else None,
            "environment": chosen_target["environment"] if chosen_target else None,
            "allocatable_gib": chosen_target["allocatable_gib"] if chosen_target else None,
            "pool_capacity_bytes": chosen_target["pool_capacity_bytes"] if chosen_target else None,
            "default_pool": default_pool,
            "engine": {"name": DEFAULT_ENGINE_NAME, "repository": eff_repo, "revision": eff_rev},
            "harness": harness, "harness_applied": use_harness,
            "unknown_model_tokens": resolution.unknown_models,
            "binding_mismatch": resolution.mismatch,
            "misfits": so_catalog._clone_plain(chosen_target["misfits"]) if chosen_target else [],
            "probed_facts": probed_facts, "planner_seam": seam,
        },
        "intent_choices": {
            "mode": f_mode.value, "freedom": f_freedom.value, "safety_bar": f_safety.value,
            "streaming": f_stream.value, "memory_limit": eff_mem, "context_length": eff_ctx,
            **({"quality_threshold": q_thresh} if q_thresh else {}),
            "workload": workload, "deliverables": deliverables,
            "no_swap": bool(no_swap_it), "min_speedup": min_sp_it["value"] if min_sp_it else "none",
            "use_harness": use_harness,
        },
        "fields": fields, "conflicts": conflicts, "advisor_source": advisor_source,
        "advisor_options": advisor_options, "questions": questions, "total_blocking_questions": total_blocking,
        "folded_defaults": [
            {"field": "generation.seed", "value": seed_val, "reason": "Harness seed" if h_gen.get("seed") is not None else "Deterministic greedy seed", "provenance_class": "probed" if h_gen.get("seed") is not None else "policy_default"},
            {"field": "measurement.repetitions", "value": reps_val, "reason": "Harness repeats" if (f_mode.value != "build_smoke" and h_perf.get("repeats") is not None) else f"Policy {reps_val}-run repeatability count", "provenance_class": "probed" if (f_mode.value != "build_smoke" and h_perf.get("repeats") is not None) else "policy_default"},
            {"field": "boundary.form", "value": folded_form, "reason": "Standard factory engine form", "provenance_class": "policy_default"},
            folded_pkg_entry,
            folded_acct_entry,
        ],
        "rejected_extractions": rejected, "open_policy_questions": open_policy,
        "answers": clean_answers, "overlay_check": None, "digests": None,
    }
    return so_security.scrub_host_info(plan)


def compute_plan_sha256(plan: dict[str, Any]) -> str:
    """Compute canonical SHA-256 over a ``stage0.plan/1`` dict excluding the ``digests`` field."""
    for_hash = {k: v for k, v in plan.items() if k != "digests"}
    return lf_sha256_text(json.dumps(for_hash, sort_keys=True, ensure_ascii=False))


def atomic_write_text(path: pathlib.Path, content: str) -> None:
    """Write UTF-8 LF text atomically with Windows ``PermissionError`` replace retries."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
        for attempt in range(8):
            try:
                tmp.replace(path)
                break
            except PermissionError:
                if attempt == 7:
                    raise
                time.sleep(0.02 * (attempt + 1))
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def lock_and_materialize(
    plan: dict[str, Any],
    out_dir: pathlib.Path,
    *,
    onto_dir: pathlib.Path | None = None,
    overlay_dir: pathlib.Path | None = None,
    ws: so_check.Workspace | None = None,
    dynamic_models: Any = None,
) -> dict[str, Any]:
    """Enforce hard gate, write locked ``stage0_plan.json`` + ephemeral ``v0.6.1`` overlay + ``task.json``."""
    locked_plan = so_catalog._clone_plain(plan)
    blocking_qs = [q for q in (locked_plan.get("questions") or []) if isinstance(q, dict) and q.get("blocking")]
    if locked_plan.get("state") != "READY_TO_LOCK" or blocking_qs or (locked_plan.get("total_blocking_questions") or 0) > 0:
        raise Stage0ValidationError(
            f"cannot lock plan in state '{locked_plan.get('state')}' "
            f"(blocked_reason={locked_plan.get('blocked_reason')}, {max(len(blocking_qs), int(locked_plan.get('total_blocking_questions') or 0))} blocking question(s))",
            path="state", code="confirmation_gate_blocked",
            hint="Answer all blocking confirmation cards before locking.",
        )
    base_onto = pathlib.Path(onto_dir).resolve() if onto_dir else default_ontology_root()
    out_dir = pathlib.Path(out_dir).resolve()
    ov_dir = pathlib.Path(overlay_dir).resolve() if overlay_dir else (out_dir / "overlay")

    if ws is not None:
        base_ws = ws
    elif dynamic_models:
        base_ws = build_catalog_index(base_onto, dynamic_models=dynamic_models)["workspace"]
    else:
        base_ws = get_cached_workspace(base_onto) or so_check.Workspace(base_onto)
    spec = build_v061_target(locked_plan, base_onto, ws=base_ws)
    target_yaml = dump_yaml(spec)
    task_input = build_task_input(locked_plan, spec["id"], base_onto)
    task_json_text = json.dumps(task_input, indent=2, ensure_ascii=False) + "\n"

    materialize_overlay(base_onto, ov_dir, spec, ws=base_ws)
    diag = check_spec_json(ov_dir, spec["id"])

    locked_plan["state_history"].extend(["LOCKED", "LOWER_TO_V061_OVERLAY", "CHECK_OVERLAY"])
    if diag["ok"]:
        locked_plan["state"] = "HANDOFF_TO_STAGE1_COMPILER"
        locked_plan["state_history"].append("HANDOFF_TO_STAGE1_COMPILER")
    else:
        locked_plan["state"] = "LOCKED"
        locked_plan["blocked_reason"] = "overlay_blocking_issues"

    # Scrub caller-supplied plan once; attach diag directly (already scrubbed by check_spec_json).
    locked_plan = so_security.scrub_host_info(locked_plan)
    locked_plan["overlay_check"] = so_catalog._clone_plain(diag)
    digests = {
        "spec_id": spec["id"],
        "plan_sha256": compute_plan_sha256(locked_plan),
        "target_sha256": lf_sha256_text(target_yaml),
        "task_input_sha256": lf_sha256_text(task_json_text),
        "overlay_sha256": compute_overlay_tree_sha256(ov_dir),
    }
    locked_plan["digests"] = dict(digests)

    out_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_text(out_dir / "target.yaml", target_yaml)
    atomic_write_text(out_dir / "task.json", task_json_text)
    atomic_write_text(out_dir / "stage0_plan.json", json.dumps(locked_plan, indent=2, ensure_ascii=False) + "\n")
    atomic_write_text(out_dir / "digests.json", json.dumps(digests, indent=2) + "\n")

    return {
        "plan": locked_plan, "spec_id": spec["id"], "target_yaml": target_yaml,
        "task_input": task_input, "overlay_dir": str(ov_dir), "overlay_check": diag, "digests": digests,
    }


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    default_onto = str(default_ontology_root())
    ap = argparse.ArgumentParser(prog="so_stage0.py", description="Wave 1a Stage-0 resolver (stage0_plan.json -> v0.6.1 overlay + intent.task-input/1).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for cmd in ("plan", "lock"):
        p = sub.add_parser(cmd)
        p.add_argument("--text", required=True)
        p.add_argument("--ontology", default=default_onto)
        p.add_argument("--target", default=None)
        p.add_argument("--slug", default=None)
        p.add_argument("--repo", default=None)
        p.add_argument("--revision", default=None)
        p.add_argument("--harness", default=None, help="Catalog .toml name or path to a local IFBench .toml file.")
        p.add_argument("--answers", default=None)
        p.add_argument("--delivery-count", type=int, default=None)
        p.add_argument("--min-deliveries", type=int, default=None)
        p.add_argument("--max-deliveries", type=int, default=None)
        p.add_argument("--dimension-shape", default=None)
        p.add_argument("--parent-winner", default=None)
        if cmd == "lock":
            p.add_argument("--out-dir", required=True)
            p.add_argument("--overlay-dir", default=None)
        else:
            p.add_argument("--out", default=None)
    pc = sub.add_parser("check", help="Run non-mutating so_check wrapper returning typed JSON.")
    pc.add_argument("--target", required=True)
    pc.add_argument("--ontology", default=default_onto)
    pc.add_argument("--json", action="store_true")

    args = ap.parse_args(argv)
    try:
        if args.cmd == "check":
            diag = check_spec_json(pathlib.Path(args.ontology), args.target)
            print(json.dumps(diag, indent=2, ensure_ascii=False) if args.json else f"{diag['target']}: {diag['conclusion']}")
            return int(diag["exit_code"])

        harness_toml = None
        harness_hint = None
        if args.harness:
            hp = pathlib.Path(args.harness)
            if hp.is_file():
                harness_toml = {"filename": hp.name, "content": hp.read_text(encoding="utf-8")}
            elif hp.parent != pathlib.Path(".") or args.harness.endswith(("/", "\\")):
                raise so_probe_harness.HarnessProbeError(f"harness config file not found: {hp.name}")
            else:
                harness_hint = args.harness

        hints = {k: v for k, v in (("target", args.target), ("engine_repo", args.repo), ("engine_revision", args.revision), ("harness", harness_hint)) if v}
        cli_compile_options: dict[str, Any] = {}
        if args.delivery_count is not None:
            cli_compile_options["delivery_count"] = args.delivery_count
        if args.min_deliveries is not None:
            cli_compile_options["min_deliveries"] = args.min_deliveries
        if args.max_deliveries is not None:
            cli_compile_options["max_deliveries"] = args.max_deliveries
        if args.dimension_shape is not None:
            raw_ds = args.dimension_shape.strip()
            cli_compile_options["dimension_shape"] = json.loads(raw_ds) if raw_ds.startswith("{") else raw_ds
        if args.parent_winner is not None:
            cli_compile_options["parent_winner"] = json.loads(args.parent_winner)
        answers = json.loads(pathlib.Path(args.answers).read_text(encoding="utf-8")) if args.answers else {}
        if not isinstance(answers, dict):
            raise Stage0ValidationError("--answers JSON must be an object", path="answers", code="invalid_answer")
        onto_path = pathlib.Path(args.ontology)
        plan = build_stage0_plan(
            args.text, onto_dir=onto_path, slug=args.slug, hints=hints,
            compile_options=cli_compile_options or None, harness_toml=harness_toml, answers=answers,
        )
        if args.cmd == "plan":
            txt = json.dumps(plan, indent=2, ensure_ascii=False) + "\n"
            if args.out:
                atomic_write_text(pathlib.Path(args.out), txt)
            else:
                sys.stdout.write(txt)
            return 0
        locked = lock_and_materialize(
            plan, pathlib.Path(args.out_dir), onto_dir=onto_path,
            overlay_dir=pathlib.Path(args.overlay_dir) if args.overlay_dir else None,
        )
        sys.stdout.write(json.dumps({"spec_id": locked["spec_id"], "state": locked["plan"]["state"], "overlay_ok": locked["overlay_check"]["ok"], "digests": locked["digests"]}, indent=2) + "\n")
        return 0 if locked["overlay_check"]["ok"] else 1
    except (Stage0ValidationError, so_probe_harness.HarnessProbeError, json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
        print(f"[STAGE0-ERROR] {so_security.scrub_text(str(exc))}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

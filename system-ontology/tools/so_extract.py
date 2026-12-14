"""Single-pass constrained extraction and strict deterministic quote/provenance firewall."""
from __future__ import annotations

import pathlib
import re
import sys
from typing import Any, Callable

TOOLS_DIR = pathlib.Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import so_catalog  # noqa: E402
import so_security  # noqa: E402

ALLOWED_EXTRACTOR_PROVENANCE = frozenset({"user_stated", "unresolved"})
VALID_DELIVERABLES = frozenset({
    "reproducible_container", "replayable_run_artifacts", "benchmark_report", "clean_rebuild",
})
ALLOWED_EXTRACTOR_FIELDS = frozenset({
    "mode", "freedom", "safety_bar", "streaming", "harness_requested",
    "user_uncertainty", "no_swap", "min_speedup", "memory_strict",
    "bare_byte_unit", "context_length", "deliverable",
})
_NUMERIC_BOUNDARY_FIELDS = frozenset({"memory_strict", "bare_byte_unit", "context_length"})

# ASCII token lookarounds (not Unicode \b) match CJK-adjacent mentions like "内存限制在108GB以内".
_IEC_MEM_RE = re.compile(rf"(?<![A-Za-z0-9_.,])(\d+(?:\.\d+)?)\s*({so_catalog.IEC_UNIT_GROUP})(?![A-Za-z0-9_])")
_DEC_MEM_RE = re.compile(rf"(?<![A-Za-z0-9_.,])(\d+(?:\.\d+)?)\s*({so_catalog.DEC_UNIT_GROUP})(?![A-Za-z0-9_])")
_BARE_MEM_RE = re.compile(rf"(?<![A-Za-z0-9_.,])(\d+(?:\.\d+)?)\s*({so_catalog.BARE_UNIT_GROUP})(?![A-Za-z0-9_])(?!\s*/\s*s)", re.IGNORECASE)
_CAP_PREFIX_RE = re.compile(
    r"(?:under|within|cap(?:ped)?(?:\s+at)?|limit(?:ed)?(?:\s+to)?|budget(?:\s+of)?|max(?:imum)?|at\s+most|<=|"
    r"cgroup|peak|probe|不超过|限制在|控制在|以内|上限(?:为|是)?|预算(?:为|是)?)\s*$",
    re.IGNORECASE,
)
_CAP_SUFFIX_RE = re.compile(r"^\s*(?:cgroup|peak|memory|cap|limit|budget|probe|上限|预算|以内|以下)", re.IGNORECASE)
_NEG_PREFIX_RE = re.compile(
    r"(?:\b(?:do\s+not|don'?t|never|not|no|without|avoid|forbid|skip)\s+(?:\w+\s+){0,2}|(?:不要|不能|不可|勿|禁止|拒绝|不|无需|避免)\s*)$",
    re.IGNORECASE,
)
_CTX_K_RE = re.compile(r"(?<![A-Za-z0-9_])(\d+)\s*[kK][- ]?(?:token\s*)?(?:context|ctx)(?![A-Za-z0-9_])")
_CTX_EXACT_RE = re.compile(
    r"\b(?:ctx|context(?:_length)?)\s*(?:=|:|of)?\s*(\d{1,3}(?:,\d{3})+|\d{3,7})\b|\b(\d{1,3}(?:,\d{3})+|\d{3,7})[- ]tokens?\b",
    re.IGNORECASE,
)


def _collapse_ws(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _quote_has_substance(nq: str) -> bool:
    return len(nq) >= 3 or so_security.is_cjk(nq, min_chars=2)


def _locate_verbatim_slice(field: str, quote: str, collapsed_corpus: dict[str, str]) -> tuple[str, str] | None:
    """Return ``(source_ref, exact_original_case_slice)`` anchored in ``collapsed_corpus``."""
    cq = _collapse_ws(quote)
    if not cq:
        return None
    if field in _NUMERIC_BOUNDARY_FIELDS:
        # Guard against alphanumeric, decimal, and thousands-comma slicing (e.g. "108 GiB" inside
        # "1,108 GiB", "155" inside "155.87", "1,000" inside "1,000,000"). Match memory_strict
        # case-sensitively so an earlier lowercase "108 gib" cannot shadow a valid "108 GiB".
        flags = 0 if field == "memory_strict" else re.IGNORECASE
        pat = re.compile(rf"(?<![A-Za-z0-9_.])(?<!\d,){re.escape(cq)}(?![A-Za-z0-9_]|\.\d|,\d)", flags)
        for sk, sv in collapsed_corpus.items():
            m = pat.search(sv)
            if m is not None:
                return sk, m.group(0)
        return None
    low_q = cq.lower()
    for sk, sv in collapsed_corpus.items():
        pos = sv.lower().find(low_q)
        if pos != -1:
            return sk, sv[pos:pos + len(cq)]
    return None


def _quote_matches_num_unit(
    source_slice: str,
    target_val: float,
    target_unit: str,
    *,
    case_sensitive: bool,
    require_space: bool = False,
) -> bool:
    sep = r"\s+" if require_space else r"\s*"
    flags = 0 if case_sensitive else re.IGNORECASE
    cleaned = so_security.strip_thousands_commas(source_slice)
    pat = rf"(?<![A-Za-z0-9_.])(\d+(?:\.\d+)?){sep}({re.escape(target_unit)})(?![A-Za-z0-9_])"
    for m in re.finditer(pat, cleaned, flags):
        if abs(float(m.group(1)) - float(target_val)) <= 1e-6:
            return True
    return False


def _validate_extracted_value(field: str, value: Any, source_slice: str) -> tuple[bool, Any, str]:
    """Validate field domain AND confirm numeric/unit values appear verbatim in ``source_slice``."""
    if not _quote_has_substance(source_slice.lower()):
        return False, None, "quote_too_short"

    if field == "mode":
        return (value in so_catalog.VALID_MODES, value, "invalid_mode_value")
    if field == "freedom":
        return (value in so_catalog.VALID_FREEDOMS, value, "invalid_freedom_value")
    if field == "safety_bar":
        return (value in so_catalog.VALID_SAFETY_BARS, value, "invalid_safety_bar_value")
    if field == "streaming":
        return (isinstance(value, bool), value, "invalid_streaming_value")
    if field in ("harness_requested", "user_uncertainty", "no_swap"):
        return (value is True, value, "expected_boolean_true")
    if field == "min_speedup":
        return (value == "none", value, "invalid_min_speedup_value")
    if field == "deliverable":
        return (value in VALID_DELIVERABLES, value, "invalid_deliverable_value")

    if field == "memory_strict":
        if not isinstance(value, str):
            return False, None, "invalid_memory_strict_type"
        try:
            parsed = so_catalog.parse_strict_byte_quantity(value, path="memory_strict")
        except so_catalog.Stage0ValidationError as exc:
            return False, None, f"invalid_memory_strict:{exc.code}"
        disp_u = so_catalog.canonical_display_unit(parsed)
        # For single-letter "B", require whitespace before "B" so "816B" param counts never parse as bytes.
        if not _quote_matches_num_unit(
            source_slice, float(parsed["value"]), disp_u,
            case_sensitive=True, require_space=(disp_u == "B"),
        ):
            return False, None, "value_not_grounded_in_quote"
        return True, f"{parsed['value']} {disp_u}", ""

    if field == "bare_byte_unit":
        if not isinstance(value, dict):
            return False, None, "invalid_bare_byte_unit_type"
        num, unit = value.get("value"), str(value.get("unit") or "").upper()
        if isinstance(num, bool) or not isinstance(num, (int, float)) or num <= 0 or unit not in so_catalog.AMBIGUOUS_BYTE_UNITS:
            return False, None, "invalid_bare_byte_unit_value"
        if not _quote_matches_num_unit(source_slice, float(num), unit, case_sensitive=False):
            return False, None, "value_not_grounded_in_quote"
        return True, {"value": num, "unit": unit}, ""

    if field == "context_length":
        if isinstance(value, bool) or not isinstance(value, int) or not (1 <= value <= 10_000_000):
            return False, None, "invalid_context_length_value"
        q_nocomma = so_security.strip_thousands_commas(source_slice)
        exact_hit = re.search(rf"(?<![A-Za-z0-9_.])(?<!\d,){value}(?![A-Za-z0-9_]|\.\d|,\d)", q_nocomma) is not None
        k_hits = [int(x) for x in re.findall(r"(?<![A-Za-z0-9_.])(?<!\d,)(\d+)\s*[kK](?![A-Za-z0-9_])", q_nocomma)]
        if not (exact_hit or any(k * 1024 == value or k * 1000 == value for k in k_hits)):
            return False, None, "value_not_grounded_in_quote"
        return True, value, ""

    return False, None, "unsupported_field"


def gate_extracted_items(
    candidates: list[dict[str, Any]],
    corpus: dict[str, str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Enforce positive field allowlist, exact-case verbatim slice grounding, and provenance firewall."""
    accepted: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    collapsed_corpus = {k: _collapse_ws(v) for k, v in corpus.items()}

    for item in candidates:
        if not isinstance(item, dict):
            rejected.append({"field": "(unknown)", "reason": "non_dict_candidate"})
            continue
        field = str(item.get("field") or "")
        prov = str(item.get("provenance_class") or "")
        origin = "deterministic" if item.get("origin") == "deterministic" else "llm"
        if prov not in ALLOWED_EXTRACTOR_PROVENANCE:
            rejected.append({"field": field, "provenance_class": prov, "reason": f"forbidden_provenance_class:{prov}"})
            continue
        if field not in ALLOWED_EXTRACTOR_FIELDS:
            rejected.append({"field": field, "reason": "disallowed_extractor_field"})
            continue
        if prov == "unresolved":
            accepted.append({
                "field": field, "value": None, "provenance_class": "unresolved",
                "source_ref": "raw_text", "quote": None, "origin": origin,
            })
            continue
        quote = item.get("quote")
        if not isinstance(quote, str) or not _collapse_ws(quote):
            rejected.append({"field": field, "reason": "missing_verbatim_quote"})
            continue
        loc = _locate_verbatim_slice(field, quote, collapsed_corpus)
        if loc is None:
            rejected.append({"field": field, "quote": quote[:100], "reason": "unanchored_quote_not_in_source"})
            continue
        src_hit, source_slice = loc
        ok_val, clean_val, err_reason = _validate_extracted_value(field, item.get("value"), source_slice)
        if not ok_val:
            rejected.append({"field": field, "quote": source_slice[:100], "reason": err_reason})
            continue
        entry: dict[str, Any] = {
            "field": field, "value": clean_val, "provenance_class": "user_stated",
            "source_ref": src_hit, "quote": source_slice, "origin": origin,
        }
        # Only deterministic regex matches may set cap_anchored.
        if origin == "deterministic" and item.get("cap_anchored"):
            entry["cap_anchored"] = True
        accepted.append(entry)
    return accepted, rejected


def _is_negated(blob: str, m: re.Match[str]) -> bool:
    prefix = blob[max(0, m.start() - 28):m.start()]
    return bool(_NEG_PREFIX_RE.search(prefix))


def _first_unnegated(blob: str, pattern: str) -> re.Match[str] | None:
    for m in re.finditer(pattern, blob, re.IGNORECASE):
        if not _is_negated(blob, m):
            return m
    return None


def _is_cap_anchored(blob: str, m: re.Match[str]) -> bool:
    prefix = blob[max(0, m.start() - 36):m.start()]
    suffix = blob[m.end():min(len(blob), m.end() + 28)]
    return bool(_CAP_PREFIX_RE.search(prefix) or _CAP_SUFFIX_RE.search(suffix))


def _regex_extract_blob(src: str, blob: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []

    def emit(field: str, value: Any, m: re.Match[str] | None, *, cap_anchored: bool = False) -> None:
        if m is not None:
            out.append({
                "field": field, "value": value, "provenance_class": "user_stated",
                "source_ref": src, "quote": m.group(0), "origin": "deterministic",
                **({"cap_anchored": True} if cap_anchored else {}),
            })

    m_smoke = re.search(r"one version probe|version probe|smoke probe|冒烟探针|冒烟验证", blob, re.I)
    emit("mode", "build_smoke", m_smoke)
    emit("mode", "adapt_quantize", _first_unnegated(blob, r"calibrated,?\s+(?:roughly\s+)?\d+(?:\.\d+)?-bit\s+GGUF|\b(?:re-?)?quantiz(?:e|ing|ation)\b|重新量化|低比特量化"))
    emit("mode", "characterize", re.search(r"\bcharacteriz(?:e|ation)\b|measure baseline|基线评测", blob, re.I))
    emit("mode", "investigate", re.search(r"\binvestigat(?:e|ion)\b|\bdiagnos(?:e|is)\b|排查|诊断", blob, re.I))
    emit("mode", "improve", re.search(r"\bimprove\b|\boptimi[sz]e\b|\bspeed\s*up\b|优化|提升|加速", blob, re.I))
    emit("mode", "deliver", re.search(r"\bship the identified engine\b|\bbuild and deliver\b|\bdeliver\b|交付", blob, re.I))

    emit("freedom", "no_source_edits", re.search(r"\bno source edits?\b|\bwithout source edits?\b|\bzero source edits?\b|不改源码", blob, re.I))
    emit("freedom", "weights_modifiable", _first_unnegated(blob, r"produce a new,?\s+calibrated,?\s+(?:roughly\s+)?\d+(?:\.\d+)?-bit|\b(?:re-?)?quantiz(?:e|ing|ation)\b|修改权重|重新量化"))
    emit("freedom", "runtime_strategy_only", re.search(r"identical\s+\w+\s+bytes|preserve exact (?:weights|bytes)|no fit or repack|不改权重|保持原权重", blob, re.I))

    m_l3 = re.search(r"held-out prompts|non-regression|\bgsm8k\b|\bruler\b|精度不退化", blob, re.I)
    m_l2 = re.search(r"\bbit[- ]exact\b|\bgreedy (?:exact|parity|identical)\b", blob, re.I)
    m_l1 = re.search(r"\bfinite logits\b|sane logits", blob, re.I)
    emit("safety_bar", "L3_eval_non_regression", m_l3)
    emit("safety_bar", "L2_greedy_exact", m_l2)
    emit("safety_bar", "L1_sane_logits", m_l1)
    if m_smoke and not (m_l3 or m_l2 or m_l1):
        emit("safety_bar", "L0_alive", m_smoke)

    m_soff = re.search(r"\bnon[- ]streaming\b|\bstreaming\s*(?:=|:)?\s*(?:false|off|disabled)\b|非流式", blob, re.I)
    if m_soff:
        emit("streaming", False, m_soff)
    else:
        emit("streaming", True, re.search(r"\bstreaming\s*(?:=|:)?\s*(?:true|on|enabled)\b|\bwith streaming\b|流式输出|开启流式", blob, re.I))

    emit("harness_requested", True, re.search(r"测试框架|评测框架|\bifbench\b|\btest framework\b|\bbenchmark framework\b", blob, re.I))
    emit("user_uncertainty", True, re.search(r"什么都不懂|不清楚|不太懂|不知道怎么选|\bdon'?t know\b|\bhelp me choose\b", blob, re.I))
    emit("no_swap", True, re.search(r"\bwithout swap\b|\bswap disabled\b|\bno swap\b|禁用\s*swap", blob, re.I))
    emit("min_speedup", "none", re.search(r"\bno minimum speedup\b|无最低加速比", blob, re.I))

    for pat in (_IEC_MEM_RE, _DEC_MEM_RE):
        for mm in pat.finditer(blob):
            emit("memory_strict", f"{mm.group(1)} {mm.group(2)}", mm, cap_anchored=_is_cap_anchored(blob, mm))
    for mm in _BARE_MEM_RE.finditer(blob):
        num = float(mm.group(1)) if "." in mm.group(1) else int(mm.group(1))
        emit("bare_byte_unit", {"value": num, "unit": mm.group(2).upper()}, mm, cap_anchored=_is_cap_anchored(blob, mm))

    mk = _CTX_K_RE.search(blob)
    if mk:
        emit("context_length", int(mk.group(1)) * 1024, mk)
    else:
        mc = _CTX_EXACT_RE.search(blob)
        if mc:
            raw_n = so_security.strip_thousands_commas(mc.group(1) or mc.group(2))
            emit("context_length", int(raw_n), mc)

    for ditem, pat in (
        ("reproducible_container", r"\bengine image\b|\bcontainer image\b|\bdelivered image\b|\breproducible\b"),
        ("replayable_run_artifacts", r"\breceipts\b|\breplayed\b|\bartifact digests\b"),
    ):
        emit("deliverable", ditem, re.search(pat, blob, re.I))
    return out


def extract_and_gate(
    raw_text: str,
    docs: list[dict[str, Any]] | None = None,
    *,
    llm_extractor: Callable[[str, list[dict[str, str]]], list[dict[str, Any]]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Single-pass constrained extraction + hard deterministic quote/provenance firewall."""
    corpus: dict[str, str] = {"raw_text": raw_text}
    doc_excerpts: list[dict[str, str]] = []
    for d in (docs or []):
        if isinstance(d, dict) and d.get("id") and isinstance(d.get("excerpt"), str) and d["excerpt"].strip():
            corpus[f"doc:{d['id']}"] = d["excerpt"]
            doc_excerpts.append({"id": str(d["id"]), "excerpt": so_security.scrub_text(d["excerpt"])})

    raw_items: list[dict[str, Any]] = []
    for src, blob in corpus.items():
        raw_items.extend(_regex_extract_blob(src, blob))

    extra_rejected: list[dict[str, Any]] = []
    if llm_extractor is not None:
        try:
            extra = llm_extractor(so_security.scrub_text(raw_text), doc_excerpts)
        except Exception as exc:  # noqa: BLE001
            err = so_security.scrub_text(str(exc) or type(exc).__name__)[:160]
            extra_rejected.append({"field": "(extractor)", "reason": f"extractor_exception:{err}"})
            extra = None
        if isinstance(extra, list):
            for cand in extra:
                raw_items.append({**cand, "origin": "llm"} if isinstance(cand, dict) else cand)

    accepted, rejected = gate_extracted_items(raw_items, corpus)
    rejected.extend(extra_rejected)
    host_paths = [p for blob in corpus.values() for p in so_security.find_host_paths(blob)]
    return accepted, rejected, host_paths


def pick_item(items: list[dict[str, Any]], field: str, priority: tuple[str, ...] = ()) -> dict[str, Any] | None:
    """Pick the winning extracted item: ``raw_text`` > docs, deterministic regex > LLM, then priority."""
    hits = [i for i in items if i["field"] == field and i["provenance_class"] == "user_stated"]
    if not hits:
        return None
    pool = [h for h in hits if h["source_ref"] == "raw_text"] or hits
    det = [h for h in pool if h.get("origin") == "deterministic"]
    if det:
        pool = det
    if field == "memory_strict":
        anchored = [h for h in pool if h.get("cap_anchored")]
        if anchored:
            pool = anchored
    for pval in priority:
        found = next((h for h in pool if h["value"] == pval), None)
        if found:
            return found
    return pool[0]

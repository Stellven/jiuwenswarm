"""Target-binding resolution, model/pack mention extraction, and fail-closed mismatch detection."""
from __future__ import annotations

from bisect import bisect_right
import copy
from dataclasses import dataclass, field
import re
from typing import Any, Literal, get_args

_VENDOR_PREFIXES = frozenset(
    "meta openai google anthropic nvidia microsoft alibaba xiaomi moonshot zhipu mistralai huggingface ggml".split()
)
GENERIC_ALIAS_STOP = frozenset(
    "model open flash base chat instruct spark dgx next test target on the for and with one nvidia meta local "
    "laptop pc gpu cpu gb tb ram vram gguf mxfp4 nvfp4 bf16 fp16 fp8 int4 iq2 iq3 xxs mopd measured reported "
    "env hw spec compact generic openai reference full".split()
)
_NON_VARIANT_SUFFIXES = frozenset(
    "gguf safetensors compact smoke baseline full preload improve deliver build target spec on dgx spark pc "
    "local laptop model weights pack quant uniform ud hf org ggml run test bench eval config profile harness".split()
)
_NON_MODEL_STOP = frozenset(
    "arm64 x86-64 linux-arm64 2-bit 4-bit 8-bit 16-bit 4k-context 8k-context pp512 tg32 tg64".split()
)
_ENG_PREFIX_STOP = frozenset(
    "align page hugetlb timeout buf cache stride block chunk ring ttl limit batch ctx mem kv seq tok step iter "
    "run port cpu gpu".split()
)
_UNKNOWN_PREFIX_STOP = _ENG_PREFIX_STOP | frozenset(
    "dgx spark cuda gb10 sm arm64 x86 linux ram vram gb tb mb kb gib mib kib tib hw pc laptop".split()
)
_PROSE_PREFIX_STOP = frozenset(
    "a about above active after all an and approx are around at baseline before below benchmark both build by "
    "cap check convert deploy down during each evaluate for from has have if improve in into is its just keep "
    "least less limit make max min model models more most my no not of on only onto open optimize or our over "
    "per plus quantize roughly run serve ship size start target test than that the this to total under up use "
    "using verify via was weights were when while with within without your".split()
)

_NON_MODEL_FILENAME_RE = re.compile(
    r"(?<![A-Za-z0-9._-])[A-Za-z0-9._-]+\.(?:toml|ya?ml|json|jsonl|csv|py|cpp|hpp|cc|c|h|sh|md|txt|pdf|log)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_IQ_CORE = r"iq[1-4](?:[_-](?:xxs|xs|nl|kl|s|m|l|k)(?:[_-]r\d+)?|\s+(?:xxs|xs|nl|kl|s|m|l|k))?"
_Q_CORE = r"q[2-8][_-](?:0|1|k(?:[_-](?:xxs|xs|s|m|l|xl))?|nl)"
_PACK_FORMAT_RE = re.compile(
    r"(?<![A-Za-z0-9])("
    rf"(?:(?:uniform|ud)[\s_-]+)?(?:{_IQ_CORE}|{_Q_CORE})"
    r"|mxfp4|nvfp4|fp8|fp4|bf16|fp16|int4|int8|w4a16|w8a8|awq|gptq|exl2|exl3|bpw\d+(?:\.\d+)?"
    r")(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_NON_WEIGHT_NOUN = (
    r"(?:kv(?:\s*(?:[-_/]\s*)?cache)?|cache(?:[-_]?type(?:[-_]?[kv])?)?|norms?|layernorms?|rmsnorms?|"
    r"activations?|accum(?:ulation|ulator)?|compute|matmul|gemm|attention|logits|softmax|rope|embeddings?)"
)
_NON_WEIGHT_DTYPE_BASE = r"fp8|fp4|bf16|fp16|int4|int8|q[458][_-](?:[01]|k[_-]m)|iq4[_-]nl"
_NON_WEIGHT_DTYPE_CANDIDATE_RE = re.compile(rf"^(?:{_NON_WEIGHT_DTYPE_BASE})$", re.IGNORECASE)
_NON_WEIGHT_DTYPE_TOK = rf"(?:{_NON_WEIGHT_DTYPE_BASE}|f16|f32)"
_NON_WEIGHT_SUFFIX_RE = re.compile(
    rf"\s*(?:[-/]\s*(?:{_NON_WEIGHT_DTYPE_TOK}\s*)?){{0,2}}"
    r"(?:for\s+(?:the\s+)?)?"
    r"(?:(?:flash|paged|fused|layer|rms|token|rotary|key[\s/-]*value|input|output|intermediate|dequantized|quantized)\s+){0,2}"
    + _NON_WEIGHT_NOUN + r"(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_NON_WEIGHT_PREFIX_RE = re.compile(
    _NON_WEIGHT_NOUN
    + r"(?:\s+(?:precision|dtype|type|format|quant(?:ization)?|in|at|as|to|of|with|using|kept|stay(?:s|ing)?)){0,4}"
    + r"\s*(?:[:=({\[]\s*)?"
    + rf"(?:{_NON_WEIGHT_DTYPE_TOK}\s*(?:/|,)\s*){{0,3}}$",
    re.IGNORECASE,
)
_CONVERT_DEST_PREFIX_RE = re.compile(
    r"(?:"
    r"(?<![A-Za-z0-9])(?:re-?quantize|quantize|convert|cast|compress)\b(?:(?![.!?;。！？；](?:\s|$)).){0,64}"
    r"(?:\b(?:to|into)\s+(?:an?\s+)?|->\s*)"
    r"|(?:(?:重新)?量化(?:成|为|到)|转(?:换)?(?:成|为|到))\s*"
    r")(?:(?:[1-9]\d?-bit\s+)?[A-Za-z0-9_-]+\s*(?:,|/|、|\bor\b|或)\s*)?(?:[1-9]\d?-bit\s+)?$",
    re.IGNORECASE,
)
_MEASUREMENT_UNIT_RE = re.compile(
    r"\s*(?:%|倍|秒|(?:x|times|sec(?:ond)?s?|ms|us|ns|s|hours?|hrs?|min(?:ute)?s?|epochs?|"
    r"tok(?:ens?)?(?:/s)?|percent|"
    r"gb|gib|mb|mib|tb|tib|kb|kib|bpw|bits?|threads?|gpus?|nodes?|runs?|steps?|"
    r"iters?|iterations?|layers?|experts?|prompts?|batches?|requests?|streams?)(?![A-Za-z0-9]))",
    re.IGNORECASE,
)
_VARIANT_QUAL_UNAMBIG_RE = re.compile(
    r"(\s+(pro|coder|omni|vl|turbo|nano|lite|mopd))(?![A-Za-z0-9-])",
    re.IGNORECASE,
)
_VARIANT_QUAL_AMBIG_RE = re.compile(
    r"(\s+(max|flash|mini|ultra))(?![A-Za-z0-9-])",
    re.IGNORECASE,
)
_AMBIG_PROSE_FOLLOW_RE: dict[str, re.Pattern[str]] = {
    "flash": re.compile(r"\s+(?:attention|attn|decod)", re.IGNORECASE),
    "max": re.compile(
        r"\s+(?:throughput|batch(?:es|ing)?|latency|ttft|tpot|tokens?|context|memory|mem|speed|rate|size|"
        r"perf(?:ormance)?|seq(?:uence)?|prompt|output|gen(?:eration)?|length|len|bandwidth|power|"
        r"temp(?:erature)?|util(?:ization)?|qps|rps|concurrency|workers?)(?![A-Za-z0-9])",
        re.IGNORECASE,
    ),
    "mini": re.compile(r"\s+batch(?:es|ing)?(?![A-Za-z0-9])", re.IGNORECASE),
    "ultra": re.compile(r"\s+(?:low|fast|high|long|short|wide|dense|sparse)(?![A-Za-z0-9])", re.IGNORECASE),
}
_MODEL_SIZE_NEXT_RE = re.compile(
    r"\s+(?:(?:\d+x)?\d+(?:\.\d+)?[bm])(?![A-Za-z0-9.-])",
    re.IGNORECASE,
)
_VARIANT_TAIL_STEP_RE = re.compile(
    r"(\s+(?:"
    r"(?:(?P<unambig>pro|coder|omni|vl|turbo|nano|lite|mopd)|(?P<ambig>max|flash|mini|ultra))(?![A-Za-z0-9-])"
    r"|(?P<ver>v\d+(?:\.\d+)*|(?:\d+x)?\d+(?:\.\d+)?[bm]|\d+\.\d+|\d{1,2})(?![A-Za-z0-9.-])"
    r"))",
    re.IGNORECASE,
)
_PART_SPLIT_RE = re.compile(r"[-_.\s]+")
_SIZE_ONLY_RE = re.compile(r"(?:\d+x)?\d+(?:\.\d+)?[bm]")
_TRAIL_NUM_RE = re.compile(r"\s\d+(?:\.\d+)?$")
_IDENT_TOK_RE = re.compile(r"[a-z0-9]+(?:\.[a-z0-9]+)*")
_HYPHEN_MODEL_RE = re.compile(
    r"(?<![A-Za-z0-9._-])([a-z][a-z0-9]*(?:[-_.][a-z0-9]+){0,8}[-_](?:\d+x)?\d+(?:\.\d+)?[bm](?:[-_][a-z0-9]+)?)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_SPACED_MODEL_RE = re.compile(
    r"(?<![A-Za-z0-9._-])([A-Za-z][A-Za-z0-9]*(?:[-_.][A-Za-z0-9]+){0,8}(?:\s+v?\d+(?:\.\d+)?)?\s+(?:\d+x)?\d+(?:\.\d+)?[BM])(?![A-Za-z0-9])",
)
_EXTERNAL_FAMILY_MODEL_RE = re.compile(
    r"(?<![A-Za-z0-9])((?:deepseek|kimi|glm|llama|mixtral|mistral|gemma|gpt|claude|gemini|grok|phi|"
    r"internlm|baichuan|nemotron|olmo|starcoder|codellama|vicuna|zephyr|dbrx|jamba|smollm|minimax|hunyuan|doubao)"
    r"(?:[-_\s]+(?:v\d+(?:\.\d+)*|[rkmg]\d+(?:\.\d+)*|\d+(?:\.\d+)+[a-z]?|\d+[a-z]?|(?:\d+x)?\d+(?:\.\d+)?[bm]|"
    r"scout|maverick|large|small|mini|nano|pro|ultra|flash|turbo|omni|coder|distill|sonnet|opus|haiku))"
    r"(?:[-_][a-z0-9]+(?:\.[0-9]+)*)*)(?![A-Za-z0-9])",
    re.IGNORECASE,
)


def _raw_val(cell: Any) -> Any:
    return cell["value"] if isinstance(cell, dict) and "value" in cell else cell


def _mask_non_model_filenames(text: str) -> str:
    s = str(text or "")
    return _NON_MODEL_FILENAME_RE.sub(lambda m: " " * len(m.group(0)), s) if "." in s else s


def _norm_pack_token(raw: str) -> str:
    return re.sub(r"[\s_-]+", "-", raw.strip().lower()).strip("-")


def _split_pack_modifier(norm: str) -> tuple[str | None, str]:
    for mod in ("uniform", "ud"):
        if norm.startswith(f"{mod}-"):
            return mod, norm[len(mod) + 1:]
    return None, norm


def _pack_compatible(req_norm: str, target_norm: str) -> bool:
    r_mod, r_base = _split_pack_modifier(req_norm)
    t_mod, t_base = _split_pack_modifier(target_norm)
    return r_base == t_base and (r_mod is None or t_mod is None or r_mod == t_mod)


def _packs_match_target(req_pack_norms: set[str] | frozenset[str], target_pack_norms: set[str] | frozenset[str]) -> bool:
    if not req_pack_norms or not target_pack_norms:
        return True
    return all(any(_pack_compatible(rn, tn) for tn in target_pack_norms) for rn in req_pack_norms)


def _model_family_from_id(model_id: str) -> str:
    stem = str(model_id or "").split("/", 1)[-1].lower()
    parts = [p for p in re.split(r"[-_]", stem) if p]
    if not parts:
        return ""
    first = (parts[1:] if len(parts) > 1 and parts[0] in _VENDOR_PREFIXES else parts)[0]
    m_fam = re.match(r"^([a-z]{3,})[0-9]", first)
    return m_fam.group(1) if m_fam else first


def extract_aliases(obj_id: str, *, checkpoint: str = "", include_hardware_tokens: bool = False) -> set[str]:
    """Derive case-insensitive aliases strictly from structured IDs and compound checkpoint tokens."""
    aliases: set[str] = set()
    stem = obj_id.split("/", 1)[-1].removesuffix("/target").lower()
    if not include_hardware_tokens and "-on-" in stem:
        stem = stem.split("-on-", 1)[0]
    if stem:
        aliases.add(stem)
    parts = [p for p in re.split(r"[-_]", stem) if p]
    if parts:
        seqs = [parts, parts[1:]] if (not include_hardware_tokens and len(parts) > 1 and parts[0] in _VENDOR_PREFIXES) else [parts]
        for seq in seqs:
            first = seq[0]
            if (
                len(first) >= 3
                and first not in GENERIC_ALIAS_STOP
                and (include_hardware_tokens or first not in _VENDOR_PREFIXES)
                and not first.isdigit()
            ):
                aliases.add(first)
            if (m_fam := re.match(r"^([a-z]{3,})[0-9]", first)) and m_fam.group(1) not in GENERIC_ALIAS_STOP:
                aliases.add(m_fam.group(1))
            for k in range(2, len(seq) + 1):
                cand = "-".join(seq[:k])
                if len(cand) >= 5 and cand not in GENERIC_ALIAS_STOP:
                    aliases.add(cand)
        if include_hardware_tokens:
            aliases.update(p for p in parts if len(p) >= 3 and not p.isdigit())
    ckpt_clean = " ".join(seg.rsplit("/", 1)[-1] for seg in str(checkpoint or "").split())
    for tok in re.findall(r"[A-Za-z0-9][A-Za-z0-9._-]{3,}", ckpt_clean):
        low = tok.lower().strip("._-")
        if low not in GENERIC_ALIAS_STOP and ("-" in low or "_" in low or any(ch.isdigit() for ch in low)) and not re.fullmatch(r"\d+(?:\.\d+)?[a-z]{1,2}", low):
            aliases.add(low)
    return aliases


def _extract_pack_mentions_cleaned(cleaned: str) -> list[tuple[str, str]]:
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    for m in _PACK_FORMAT_RE.finditer(cleaned):
        disp = " ".join(m.group(1).split())
        prefix = cleaned[max(0, m.start() - 80):m.start()]
        if _CONVERT_DEST_PREFIX_RE.search(prefix):
            continue
        if _NON_WEIGHT_DTYPE_CANDIDATE_RE.fullmatch(disp):
            short_prefix = cleaned[max(0, m.start() - 48):m.start()]
            short_suffix = cleaned[m.end():m.end() + 80]
            if _NON_WEIGHT_SUFFIX_RE.match(short_suffix) or _NON_WEIGHT_PREFIX_RE.search(short_prefix):
                continue
        norm = _norm_pack_token(disp)
        if norm and norm not in seen:
            seen.add(norm)
            out.append((norm, disp))
    return out


def extract_pack_mentions(raw_text: str) -> list[tuple[str, str]]:
    """Extract deduplicated ``(normalized, display)`` checkpoint weight-pack mentions."""
    return _extract_pack_mentions_cleaned(_mask_non_model_filenames(raw_text))


def _expand_ident_tokens(text_low: str) -> set[str]:
    tokens: set[str] = set()
    for tok in _IDENT_TOK_RE.findall(text_low):
        tokens.add(tok)
        if (mv := re.fullmatch(r"v(\d+(?:\.\d+)*)", tok)):
            tokens.add(mv.group(1))
        if (mfv := re.fullmatch(r"([a-z]{3,})(\d+(?:\.\d+)*)", tok)):
            tokens.update((mfv.group(1), mfv.group(2), f"v{mfv.group(2)}"))
    return tokens


def compute_target_identity(target: dict[str, Any]) -> dict[str, Any]:
    """Compute structured identity tokens and pinned pack formats once for a catalog target."""
    model_id = str(target.get("model") or "")
    model_stem = model_id.split("/", 1)[-1].lower()
    family = _model_family_from_id(model_id)
    id_stem = str(target.get("id") or "").split("/", 1)[-1].removesuffix("/target")
    if "-on-" in id_stem.lower():
        id_stem = id_stem[:id_stem.lower().index("-on-")]
    ckpt = re.sub(r"@\s*[0-9a-f]{7,}\b", "", str(target.get("checkpoint") or ""), flags=re.IGNORECASE)
    title_stem = re.split(r"[(,;]", str(target.get("model_title") or ""), maxsplit=1)[0].strip()
    id_blob = " ".join(s for s in (ckpt, title_stem, model_stem, id_stem) if s)
    packs = extract_pack_mentions(id_blob)
    tokens = _expand_ident_tokens(id_blob.lower())
    if family:
        tokens.add(family)
    return {"family": family, "tokens": tokens, "pack_norms": {n for n, _ in packs}, "pack_displays": [d for _, d in packs]}


def _target_identity(target: dict[str, Any]) -> dict[str, Any]:
    ident = target.get("identity")
    return ident if isinstance(ident, dict) and "family" in ident else compute_target_identity(target)


def build_binding_catalog(ws: Any) -> dict[str, Any]:
    """Build a lightweight target-binding catalog directly from ``ws`` with zero ``check_spec`` overhead."""
    models_by_id = {m["id"]: m for m in ws.of_kind("model")}
    hardwares = {
        h["id"]: {
            "id": h["id"],
            "title": h.get("title") or h["id"],
            "aliases": extract_aliases(h["id"], include_hardware_tokens=True),
        }
        for h in ws.of_kind("hardware")
    }
    targets: list[dict[str, Any]] = []
    for sp in sorted(ws.of_kind("engine_spec"), key=lambda x: x["id"]):
        if sp.get("spec_level") != "target":
            continue
        given = sp["given"]
        m_doc = models_by_id.get(given["model"])
        h_doc = hardwares.get(given["hardware"])
        raw_ckpt = _raw_val((sp.get("delivery") or {}).get("model_checkpoint")) if isinstance(sp.get("delivery"), dict) else ""
        ckpt = raw_ckpt if isinstance(raw_ckpt, str) else ""
        entry: dict[str, Any] = {
            "id": sp["id"], "model": given["model"],
            "model_title": (m_doc.get("title") or given["model"]) if m_doc else given["model"],
            "checkpoint": ckpt, "hardware": given["hardware"],
            "hardware_title": h_doc["title"] if h_doc else given["hardware"],
            "aliases": extract_aliases(sp["id"], checkpoint=ckpt) | extract_aliases(given["model"]),
        }
        entry["identity"] = compute_target_identity(entry)
        targets.append(entry)
    return {"targets": targets, "targets_by_id": {t["id"]: t for t in targets}, "hardwares": hardwares}


def _binding_entry(target: dict[str, Any], *, exact_match: bool) -> dict[str, Any]:
    info = _target_identity(target)
    entry: dict[str, Any] = {
        "target_id": target["id"], "model": target["model"], "model_title": target["model_title"],
        "checkpoint": target.get("checkpoint", ""), "packs": list(info["pack_displays"]), "exact_match": exact_match,
    }
    if hw_title := (target.get("hardware_title") or target.get("hardware")):
        entry["hardware_title"] = hw_title
    return entry


def _score_aliases(text_low: str, aliases: set[str]) -> int:
    return sum(
        len(al) for al in aliases
        if al in text_low and re.search(rf"(?<![a-z0-9]){re.escape(al)}(?![a-z0-9])", text_low)
    )


def _catalog_families_and_aliases(catalog: dict[str, Any]) -> tuple[set[str], set[str]]:
    targets = catalog.get("targets") or []
    families = {fam for t in targets if len(fam := _target_identity(t)["family"]) >= 3 and fam not in GENERIC_ALIAS_STOP}
    aliases = set().union(*(t.get("aliases") or set() for t in targets)) if targets else set()
    return families, aliases


def _is_ambig_prose_collocation_at(word_low: str, end_pos: int, cleaned: str) -> bool:
    follow_re = _AMBIG_PROSE_FOLLOW_RE.get(word_low)
    return follow_re is not None and follow_re.match(cleaned, end_pos, end_pos + 64) is not None


def _consume_variant_tail(cleaned: str, start: int, end: int) -> tuple[str, int]:
    span_lower = cleaned[start:end].islower()
    cur_end = end
    has_ver_or_size = False
    tail_match = _VARIANT_TAIL_STEP_RE.match
    meas_match = _MEASUREMENT_UNIT_RE.match
    size_match = _MODEL_SIZE_NEXT_RE.match
    unambig_match = _VARIANT_QUAL_UNAMBIG_RE.match
    ambig_match = _VARIANT_QUAL_AMBIG_RE.match
    while (m := tail_match(cleaned, cur_end)):
        after_pos = m.end(1)
        if m.group("unambig") is not None:
            # _VARIANT_TAIL_STEP_RE excludes trailing '.'; keep '-' guard matching _VARIANT_QUAL_UNAMBIG_RE.
            cur_end = after_pos
            has_ver_or_size = False
            continue
        if (word := m.group("ambig")) is not None:
            if _is_ambig_prose_collocation_at(word.lower(), after_pos, cleaned):
                break
            if not word.islower() or (span_lower and has_ver_or_size):
                cur_end = after_pos
                has_ver_or_size = False
                continue
            break
        tok = m.group("ver")
        if tok[0].isdigit():
            if "." in tok:
                if tok[-1].isdigit() and meas_match(cleaned, after_pos):
                    break
            elif tok.isascii() and tok.isdigit():
                mq_u_after = unambig_match(cleaned, after_pos)
                mq_a_after = None if mq_u_after else ambig_match(cleaned, after_pos)
                if not (
                    size_match(cleaned, after_pos)
                    or mq_u_after
                    or (mq_a_after and not mq_a_after.group(2).islower() and not _is_ambig_prose_collocation_at(mq_a_after.group(2).lower(), mq_a_after.end(1), cleaned))
                ):
                    break
        cur_end = after_pos
        has_ver_or_size = True
    return (cleaned[start:end] if cur_end == end else " ".join(cleaned[start:cur_end].split())), cur_end


def _extract_model_mentions_cleaned(cleaned: str, catalog: dict[str, Any]) -> list[dict[str, Any]]:
    families, target_aliases = _catalog_families_and_aliases(catalog)
    mentions: list[dict[str, Any]] = []
    starts: list[int] = []
    ends: list[int] = []
    seen_keys: set[str] = set()
    pass_added: list[tuple[int, int]] = []
    pass_last_end = -1

    def overlaps(s: int, e: int) -> bool:
        if s < pass_last_end:
            return True
        if not starts:
            return False
        idx = bisect_right(starts, s)
        if idx > 0 and ends[idx - 1] > s:
            return True
        return idx < len(starts) and starts[idx] < e

    def flush_pass() -> None:
        nonlocal pass_last_end
        if not pass_added:
            pass_last_end = -1
            return
        if not starts:
            starts.extend(ms for ms, _ in pass_added)
            ends.extend(me for _, me in pass_added)
            pass_added.clear()
            pass_last_end = -1
            return
        merged = sorted([*zip(starts, ends), *pass_added])
        starts.clear()
        ends.clear()
        for ms, me in merged:
            if starts and ms <= ends[-1]:
                if me > ends[-1]:
                    ends[-1] = me
            else:
                starts.append(ms)
                ends.append(me)
        pass_added.clear()
        pass_last_end = -1

    if families:
        fam_alt = "|".join(re.escape(f) for f in sorted(families, key=lambda f: (-len(f), f)))
        fam_pat = re.compile(
            rf"(?<![A-Za-z0-9])((?P<fam>{fam_alt})(?:\d+(?:\.\d+)*)?(?:[-_][A-Za-z0-9]+(?:\.[0-9]+)*)*)(?![A-Za-z0-9])",
            re.IGNORECASE,
        )
        for m in fam_pat.finditer(cleaned):
            s, e = m.start(1), m.end(1)
            if overlaps(s, e):
                continue
            disp, new_end = _consume_variant_tail(cleaned, s, e)
            pass_added.append((s, new_end))
            pass_last_end = new_end
            if (key := disp.lower()) not in seen_keys:
                seen_keys.add(key)
                mentions.append({"family": m.group("fam").lower(), "display": disp, "is_unknown": False})
        flush_pass()

    def push_unknown(s: int, e: int, raw_disp: str, accepted_raw: set[str], *, require_named_prefix: bool = False) -> None:
        nonlocal pass_last_end
        if overlaps(s, e):
            return
        if raw_disp in accepted_raw:
            pass_added.append((s, e))
            pass_last_end = e
            return
        disp = " ".join(raw_disp.split())
        low = disp.lower()
        parts = [p for p in _PART_SPLIT_RE.split(low) if p]
        if not parts or low in _NON_MODEL_STOP or _SIZE_ONLY_RE.fullmatch(low):
            return
        if parts[0] in _UNKNOWN_PREFIX_STOP:
            return
        if require_named_prefix:
            first_raw = disp.split()[0]
            if not any(ch in first_raw for ch in "-_.") and (parts[0] in _PROSE_PREFIX_STOP or not first_raw[0].isupper()):
                return
        if low in target_aliases or (set(parts) & families):
            return
        accepted_raw.add(raw_disp)
        pass_added.append((s, e))
        pass_last_end = e
        if low not in seen_keys:
            seen_keys.add(low)
            mentions.append({"family": "", "display": disp, "is_unknown": True})

    acc_h: set[str] = set()
    for m in _HYPHEN_MODEL_RE.finditer(cleaned):
        push_unknown(m.start(1), m.end(1), m.group(1), acc_h)
    flush_pass()
    acc_s: set[str] = set()
    for m in _SPACED_MODEL_RE.finditer(cleaned):
        push_unknown(m.start(1), m.end(1), m.group(1), acc_s, require_named_prefix=True)
    flush_pass()
    acc_e: set[str] = set()
    for m in _EXTERNAL_FAMILY_MODEL_RE.finditer(cleaned):
        raw_tok = m.group(1)
        if _TRAIL_NUM_RE.search(raw_tok) and _MEASUREMENT_UNIT_RE.match(cleaned, m.end(1)):
            continue
        push_unknown(m.start(1), m.end(1), raw_tok, acc_e)
    flush_pass()
    return mentions


@dataclass(frozen=True)
class _WrittenIntent:
    cleaned: str
    mentions: tuple[dict[str, Any], ...]
    pack_pairs: tuple[tuple[str, str], ...]
    pack_norms: frozenset[str]
    unknown_models: tuple[str, ...]

    @property
    def pack_displays(self) -> list[str]:
        return [d for _, d in self.pack_pairs]

    @property
    def requested_models(self) -> list[str]:
        return [m["display"] for m in self.mentions]


def _parse_written_intent(raw_text: str, catalog: dict[str, Any]) -> _WrittenIntent:
    cleaned = _mask_non_model_filenames(raw_text)
    mentions = tuple(_extract_model_mentions_cleaned(cleaned, catalog))
    pack_pairs = tuple(_extract_pack_mentions_cleaned(cleaned))
    return _WrittenIntent(
        cleaned=cleaned,
        mentions=mentions,
        pack_pairs=pack_pairs,
        pack_norms=frozenset(n for n, _ in pack_pairs),
        unknown_models=tuple(m["display"] for m in mentions if m["is_unknown"]),
    )


def _mention_matches_target(mention: dict[str, Any], target_info: dict[str, Any]) -> bool:
    if mention["is_unknown"] or mention["family"] != target_info["family"]:
        return False
    stripped = mention.get("_stripped_low")
    if stripped is None:
        disp = mention["display"]
        low = disp.lower()
        if "-on-" in low:
            low = low[:low.index("-on-")]
        stripped = _PACK_FORMAT_RE.sub(" ", low)
        mention["_stripped_low"] = stripped
    target_tokens = target_info["tokens"]
    for m in _IDENT_TOK_RE.finditer(stripped):
        tok = m.group(0)
        if tok not in _NON_VARIANT_SUFFIXES and tok not in target_tokens:
            return False
    return True


def _check_intent_against_target(intent: _WrittenIntent, target: dict[str, Any]) -> tuple[bool, bool]:
    if not intent.mentions and not intent.pack_pairs:
        return False, False
    t_info = _target_identity(target)
    model_bad = any(not _mention_matches_target(m, t_info) for m in intent.mentions)
    pack_bad = not _packs_match_target(intent.pack_norms, t_info["pack_norms"])
    return model_bad, pack_bad


def _build_mismatch_report(
    intent: _WrittenIntent,
    target: dict[str, Any],
    catalog: dict[str, Any],
    *,
    model_bad: bool,
    pack_bad: bool,
    base_intent: _WrittenIntent | None = None,
    uncaptured_hint: tuple[str, list[str]] | None = None,
) -> dict[str, Any]:
    t_info = _target_identity(target)
    req_models = intent.requested_models
    req_pack_displays = intent.pack_displays
    kind = "model_mismatch" if model_bad else "pack_mismatch"
    ambiguous_fields = ["target", *(["subject.model"] if model_bad else []), *(["subject.model.pack"] if pack_bad else [])]
    cand_base = base_intent if base_intent is not None else intent
    ranked: list[tuple[bool, bool, dict[str, Any]]] = []
    for cand in catalog.get("targets") or []:
        c_info = _target_identity(cand)
        c_intent = _intent_with_hint_check(cand_base, cand, uncaptured_hint)
        c_model_ok = bool(c_intent.mentions) and not c_intent.unknown_models and all(_mention_matches_target(m, c_info) for m in c_intent.mentions)
        c_pack_ok = _packs_match_target(c_intent.pack_norms, c_info["pack_norms"])
        exact = bool(c_model_ok and c_pack_ok)
        ranked.append((not exact, not c_model_ok, _binding_entry(cand, exact_match=exact)))
    ranked.sort(key=lambda r: (r[0], r[1], r[2]["target_id"]))

    t_pack_label = ", ".join(t_info["pack_displays"]) or "unspecified"
    if model_bad and pack_bad:
        detail = f"Written intent requests model {', '.join(req_models)} with pack {', '.join(req_pack_displays)}, which mismatches target '{target['id']}' ({target['model_title']}, pinned pack: {t_pack_label})."
    elif model_bad:
        detail = f"Written intent requests model {', '.join(req_models)}, which mismatches target '{target['id']}' ({target['model_title']})."
    else:
        detail = f"Written intent requests pack {', '.join(req_pack_displays)}, which mismatches target '{target['id']}' (pinned pack: {t_pack_label})."
    return {
        "kind": kind, "ambiguous_fields": ambiguous_fields,
        "requested_models": req_models, "requested_packs": req_pack_displays,
        "target_id": target["id"], "target_model": target["model"],
        "target_model_title": target["model_title"], "target_packs": list(t_info["pack_displays"]),
        "possible_bindings": [r[2] for r in ranked],
        "detail": f"{detail} Exact model/pack binding or clarification is required before locking.",
    }


TargetResolutionStatus = Literal["resolved", "mismatch", "ambiguous", "unknown", "default_ok"]
_VALID_STATUSES = frozenset(get_args(TargetResolutionStatus))


@dataclass(frozen=True)
class TargetResolution:
    status: TargetResolutionStatus
    target: dict[str, Any] | None = None
    candidates: list[dict[str, Any]] = field(default_factory=list)
    unknown_models: list[str] = field(default_factory=list)
    mismatch: dict[str, Any] | None = None
    requested_packs: list[str] = field(default_factory=list)
    possible_bindings: list[dict[str, Any]] = field(default_factory=list)
    detail: str = ""

    def __post_init__(self) -> None:
        if self.status not in _VALID_STATUSES:
            raise ValueError(f"TargetResolution invariant violated: invalid status={self.status!r}")
        if (self.status in ("resolved", "default_ok")) != (self.target is not None):
            raise ValueError(
                f"TargetResolution invariant violated: status={self.status!r}, target_present={self.target is not None}"
            )
        if (self.status == "mismatch") != (self.mismatch is not None):
            raise ValueError(
                f"TargetResolution invariant violated: status={self.status!r}, mismatch_present={self.mismatch is not None}"
            )

    def to_clarification(self) -> dict[str, Any] | None:
        if self.target is not None:
            return None
        if self.status == "mismatch" and self.mismatch is not None:
            mm = self.mismatch
            return {
                "disposition": "clarification", "kind": mm["kind"],
                "ambiguous_fields": list(mm["ambiguous_fields"]),
                "requested_models": list(mm["requested_models"]), "requested_packs": list(mm["requested_packs"]),
                "target_id": mm["target_id"], "target_model": mm["target_model"],
                "target_model_title": mm["target_model_title"], "target_packs": list(mm["target_packs"]),
                "possible_bindings": copy.deepcopy(mm["possible_bindings"]), "detail": mm["detail"],
            }
        is_ambig = self.status == "ambiguous"
        return {
            "disposition": "clarification", "kind": "ambiguous_target" if is_ambig else "unknown_model",
            "ambiguous_fields": ["target", "subject.model"],
            "requested_models": [] if is_ambig else list(self.unknown_models),
            "requested_packs": list(self.requested_packs),
            "target_id": None, "target_model": None, "target_model_title": None, "target_packs": [],
            "possible_bindings": (
                copy.deepcopy(self.possible_bindings)
                if self.possible_bindings or not is_ambig
                else [_binding_entry(c, exact_match=True) for c in self.candidates]
            ),
            "detail": self.detail or (
                "Multiple catalog targets match the written intent; pass --target explicitly to disambiguate."
                if is_ambig else (
                    f"Written intent references uncataloged model {', '.join(self.unknown_models)}; exact catalog target binding or clarification is required."
                    if self.unknown_models else "No catalog target matched the written intent; pass --target explicitly or clarify the model/pack."
                )
            ),
        }


def _uncaptured_model_hint(hint_str: str, catalog: dict[str, Any]) -> tuple[str, list[str]] | None:
    if not hint_str:
        return None
    hint_cleaned = _mask_non_model_filenames(hint_str).strip()
    if not hint_cleaned:
        return None
    mentions = _extract_model_mentions_cleaned(hint_cleaned, catalog)
    if any(m["is_unknown"] for m in mentions):
        return None
    low = hint_cleaned.lower()
    if "/" in low:
        after_slash = re.sub(r"^[a-z0-9._-]+/", "", low, count=1)
        if low.startswith("model/") or (mentions and any(m["display"].lower() in after_slash for m in mentions)):
            low = after_slash
    rem = _PACK_FORMAT_RE.sub(" ", low).strip()
    raw_toks = _IDENT_TOK_RE.findall(rem)
    ascii_toks = [t for t in raw_toks if t not in _NON_VARIANT_SUFFIXES] if mentions else raw_toks
    non_ascii = [w for w in re.findall(r"[^\W_\x00-\x7f]+", rem) if w]
    hint_toks = [*ascii_toks, *non_ascii]
    if not hint_toks:
        if not mentions and any(ch.isalnum() for ch in rem):
            return (hint_cleaned, [rem])
        return None
    covered: set[str] = set()
    for m in mentions:
        if m["family"]:
            covered.add(m["family"])
        covered.update(_expand_ident_tokens(_PACK_FORMAT_RE.sub(" ", m["display"]).lower()))
    if any(t not in covered for t in hint_toks):
        return (hint_cleaned, hint_toks)
    return None


def _intent_with_hint_check(
    intent: _WrittenIntent,
    target: dict[str, Any],
    uncaptured_hint: tuple[str, list[str]] | None,
) -> _WrittenIntent:
    if uncaptured_hint is None:
        return intent
    hint_disp, hint_toks = uncaptured_hint
    t_info = _target_identity(target)
    if hint_disp.lower() == str(target.get("model") or "").lower() or all(t in t_info["tokens"] for t in hint_toks):
        return intent
    mention = {"family": "", "display": hint_disp, "is_unknown": True}
    return _WrittenIntent(
        cleaned=intent.cleaned,
        mentions=(*intent.mentions, mention),
        pack_pairs=intent.pack_pairs,
        pack_norms=intent.pack_norms,
        unknown_models=(*intent.unknown_models, hint_disp),
    )


def resolve_target_binding(
    raw_text: str,
    hints: dict[str, Any],
    answers: dict[str, Any],
    catalog: dict[str, Any],
    *,
    default_target_id: str | None = None,
) -> TargetResolution:
    """Resolve a request against ``catalog`` and fail closed on any model/pack mismatch, ambiguity, or unknown model."""
    model_hint = hints.get("model")
    hint_str = model_hint.strip() if isinstance(model_hint, str) else ""
    search = f"{hint_str}; {raw_text}".strip("; ").strip() if hint_str else raw_text.strip()
    intent = _parse_written_intent(search, catalog)
    uncaptured_hint = _uncaptured_model_hint(hint_str, catalog)
    req_packs = intent.pack_displays
    all_targets = catalog.get("targets") or []

    def make_unknown(models: list[str], detail: str = "") -> TargetResolution:
        return TargetResolution(
            status="unknown", unknown_models=models, requested_packs=req_packs,
            possible_bindings=[_binding_entry(t, exact_match=False) for t in all_targets], detail=detail,
        )

    explicit_tid = answers.get("select_target") or hints.get("target")
    if explicit_tid:
        found = (catalog.get("targets_by_id") or {}).get(str(explicit_tid))
        if not found:
            return make_unknown([str(explicit_tid)], f"Target '{explicit_tid}' was not found in the local catalog.")
        eff_intent = _intent_with_hint_check(intent, found, uncaptured_hint)
        model_bad, pack_bad = _check_intent_against_target(eff_intent, found)
        if model_bad or pack_bad:
            mm = _build_mismatch_report(
                eff_intent, found, catalog, model_bad=model_bad, pack_bad=pack_bad,
                base_intent=intent, uncaptured_hint=uncaptured_hint,
            )
            return TargetResolution(status="mismatch", mismatch=mm, requested_packs=req_packs)
        return TargetResolution(status="resolved", target=found, requested_packs=req_packs)

    cleaned_low = intent.cleaned.lower()
    hardwares = catalog.get("hardwares") or {}

    def hw_bonus(target: dict[str, Any]) -> int:
        hw = hardwares.get(target["hardware"])
        return _score_aliases(cleaned_low, hw["aliases"]) if hw else 0

    scored: list[tuple[int, dict[str, Any]]] = []
    for t in all_targets:
        if (sc := _score_aliases(cleaned_low, t["aliases"])) > 0:
            scored.append((sc + hw_bonus(t), t))
    if not scored:
        mentioned_fams = {m["family"] for m in intent.mentions if not m["is_unknown"] and m["family"]}
        for t in all_targets:
            if (fam := _target_identity(t)["family"]) in mentioned_fams:
                scored.append((len(fam) + hw_bonus(t), t))
    scored.sort(key=lambda x: x[0], reverse=True)

    if scored:
        exact_scored: list[tuple[int, dict[str, Any]]] = []
        mismatches: list[tuple[int, dict[str, Any], _WrittenIntent, bool, bool]] = []
        for sc, t in scored:
            eff_intent = _intent_with_hint_check(intent, t, uncaptured_hint)
            model_bad, pack_bad = _check_intent_against_target(eff_intent, t)
            if not model_bad and not pack_bad:
                exact_scored.append((sc, t))
            else:
                mismatches.append((sc, t, eff_intent, model_bad, pack_bad))
        if exact_scored:
            top = exact_scored[0][0]
            group = [t for sc, t in exact_scored if sc == top or (sc >= top * 0.8 and t["model"] != exact_scored[0][1]["model"])]
            if len(group) == 1:
                return TargetResolution(status="resolved", target=group[0], requested_packs=req_packs)
            return TargetResolution(
                status="ambiguous", candidates=group, requested_packs=req_packs,
                possible_bindings=[_binding_entry(c, exact_match=True) for c in group],
            )
        _, best_t, best_intent, best_mb, best_pb = mismatches[0]
        mm = _build_mismatch_report(
            best_intent, best_t, catalog, model_bad=best_mb, pack_bad=best_pb,
            base_intent=intent, uncaptured_hint=uncaptured_hint,
        )
        return TargetResolution(status="mismatch", mismatch=mm, requested_packs=req_packs)

    if hint_str:
        return make_unknown([hint_str])

    if intent.unknown_models:
        return make_unknown(list(intent.unknown_models))

    if default_target_id and (default_entry := (catalog.get("targets_by_id") or {}).get(default_target_id)) is not None:
        model_bad, pack_bad = _check_intent_against_target(intent, default_entry)
        if model_bad or pack_bad:
            mm = _build_mismatch_report(intent, default_entry, catalog, model_bad=model_bad, pack_bad=pack_bad)
            return TargetResolution(status="mismatch", mismatch=mm, requested_packs=req_packs)
        return TargetResolution(status="default_ok", target=default_entry, requested_packs=req_packs)
    return make_unknown([])

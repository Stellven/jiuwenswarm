"""Verified Toronto Spark model-pack catalog loader and fail-closed route resolver (stdlib-only)."""
from __future__ import annotations

import copy
import hashlib
import json
import pathlib
import re
import threading
from typing import Any

DEFAULT_CATALOG_PATH = (
    pathlib.Path(__file__).resolve().parent.parent / "compiler" / "references" / "spark-pack-catalog.json"
)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_NORM_SPLIT_RE = re.compile(r"[^a-z0-9]+")

_CACHE_LOCK = threading.Lock()
_CATALOG_CACHE: dict[pathlib.Path, tuple[tuple[int, int], dict[str, Any]]] = {}


def _is_strict_pos_int(value: Any) -> bool:
    return type(value) is int and value > 0


def _clean_sha256(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip().lower()
    if cleaned.startswith("sha256:"):
        cleaned = cleaned[7:].strip()
    return cleaned if _SHA256_RE.fullmatch(cleaned) else None


def _norm_key(raw: str) -> str:
    return _NORM_SPLIT_RE.sub("-", raw.strip().lower()).strip("-")


def compute_pack_identity(files: list[dict[str, Any]]) -> str:
    """Compute canonical SHA-256 pack identity matching ``jiuwenswarm.factory.release.pack_identity``."""
    members = [
        {
            "name": str(f["name"]),
            "role": "shard",
            "sha256": str(f["sha256"]).lower(),
            "size": int(f["size"] if "size" in f else f["bytes"]),
        }
        for f in files
    ]
    payload = json.dumps(members, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def load_pack_catalog(catalog_path: pathlib.Path | str | None = None) -> dict[str, Any]:
    """Load the verified Spark pack catalog JSON (returns an isolated deep copy)."""
    path = pathlib.Path(catalog_path).resolve() if catalog_path is not None else DEFAULT_CATALOG_PATH.resolve()
    try:
        st = path.stat()
    except OSError as exc:
        raise FileNotFoundError(f"Spark pack catalog not found: {path.name}") from exc
    sig = (st.st_mtime_ns, st.st_size)
    with _CACHE_LOCK:
        cached = _CATALOG_CACHE.get(path)
        if cached is not None and cached[0] == sig:
            return copy.deepcopy(cached[1])
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("packs"), dict):
        raise ValueError("Invalid Spark pack catalog structure: expected top-level 'packs' mapping.")
    with _CACHE_LOCK:
        _CATALOG_CACHE[path] = (sig, raw)
    return copy.deepcopy(raw)


def _catalog_packs_map(catalog: dict[str, Any]) -> dict[str, dict[str, Any]]:
    packs = catalog.get("packs")
    if isinstance(packs, dict):
        return {str(k): v for k, v in packs.items() if isinstance(v, dict)}
    return {}


def _find_raw_pack(label: str, catalog: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    if not isinstance(label, str) or not label.strip():
        return None
    packs = _catalog_packs_map(catalog)
    stripped = label.strip()
    if stripped in packs:
        return stripped, packs[stripped]
    target_key = _norm_key(stripped)
    if not target_key:
        return None
    for pid, entry in packs.items():
        candidates = [pid]
        for field in ("pack_id", "label", "quant", "recipe", "model_id", "target_id"):
            val = entry.get(field)
            if isinstance(val, str) and val.strip():
                candidates.append(val)
        aliases = entry.get("aliases")
        if isinstance(aliases, list):
            candidates.extend(a for a in aliases if isinstance(a, str) and a.strip())
        for cand in candidates:
            if _norm_key(cand) == target_key:
                return pid, entry
    return None


def _validate_and_normalize_pack(
    pid: str,
    entry: dict[str, Any],
    *,
    default_physical_target: str = "",
) -> tuple[dict[str, Any] | None, str | None]:
    pack_id = str(entry.get("pack_id") or pid).strip()
    if not pack_id:
        return None, "Pack entry is missing a non-empty pack_id."

    label = str(entry.get("label") or pack_id).strip()
    quant = str(entry.get("quant") or "").strip()
    recipe = str(entry.get("recipe") or "").strip()
    if not quant or not recipe:
        return None, f"Pack '{pack_id}' is missing required quant/recipe metadata."

    manifest_sha = _clean_sha256(entry.get("manifest_sha256"))
    if manifest_sha is None:
        return None, f"Pack '{pack_id}' is missing a valid 64-hex manifest_sha256."

    verified_identity = _clean_sha256(entry.get("verified_pack_identity"))
    if verified_identity is None:
        return None, f"Pack '{pack_id}' is missing a valid 64-hex verified_pack_identity."

    physical_target = str(entry.get("physical_target") or default_physical_target).strip()
    if not physical_target:
        return None, f"Pack '{pack_id}' is missing physical_target."

    manifest = entry.get("manifest")
    raw_files = manifest.get("files") if isinstance(manifest, dict) else entry.get("files")
    if not isinstance(raw_files, list) or not raw_files:
        return None, f"Pack '{pack_id}' has no shard file entries."

    files: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    computed_total = 0
    for idx, fobj in enumerate(raw_files):
        if not isinstance(fobj, dict):
            return None, f"Pack '{pack_id}' shard[{idx}] is not a mapping."
        name = str(fobj.get("name") or "").strip()
        if not name or not _SAFE_FILENAME_RE.fullmatch(name) or ".." in name:
            return None, f"Pack '{pack_id}' shard[{idx}] has an invalid filename {name!r}."
        if name in seen_names:
            return None, f"Pack '{pack_id}' contains duplicate shard filename {name!r}."
        seen_names.add(name)
        raw_size = fobj.get("bytes") if "bytes" in fobj else fobj.get("size")
        if not _is_strict_pos_int(raw_size):
            return None, f"Pack '{pack_id}' shard '{name}' is missing a positive integer byte size."
        sha = _clean_sha256(fobj.get("sha256"))
        if sha is None:
            return None, f"Pack '{pack_id}' shard '{name}' is missing a valid 64-hex sha256 digest."
        files.append({"name": name, "size": raw_size, "sha256": sha})
        computed_total += raw_size

    declared_total = entry.get("total_bytes")
    if declared_total is not None and (not _is_strict_pos_int(declared_total) or declared_total != computed_total):
        return None, f"Pack '{pack_id}' total_bytes ({declared_total!r}) disagrees with shard sum ({computed_total})."

    if compute_pack_identity(files) != verified_identity:
        return None, f"Pack '{pack_id}' verified_pack_identity disagrees with its shard list."

    smoke_sha_raw = entry.get("smoke_report_sha256")
    smoke_sha: str | None = None
    if smoke_sha_raw is not None:
        smoke_sha = _clean_sha256(smoke_sha_raw)
        if smoke_sha is None:
            return None, f"Pack '{pack_id}' has an invalid smoke_report_sha256."

    staging_req = entry.get("staging_request")
    smoke_req = entry.get("smoke_request")
    return (
        {
            "pack_id": pack_id,
            "label": label,
            "quant": quant,
            "recipe": recipe,
            "manifest_sha256": manifest_sha,
            "verified_pack_identity": verified_identity,
            "physical_target": physical_target,
            "total_bytes": computed_total,
            "files": files,
            "staging_request": str(staging_req).strip() if isinstance(staging_req, str) and staging_req.strip() else None,
            "smoke_request": str(smoke_req).strip() if isinstance(smoke_req, str) and smoke_req.strip() else None,
            "smoke_report_sha256": smoke_sha,
        },
        None,
    )


def resolve_pack(label: str, catalog: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Resolve an alias or canonical pack ID to a verified normalized pack record, or ``None`` if invalid/unknown."""
    cat = catalog if catalog is not None else load_pack_catalog()
    hit = _find_raw_pack(label, cat)
    if hit is None:
        return None
    pid, entry = hit
    default_target = str(cat.get("physical_target") or "").strip()
    record, err = _validate_and_normalize_pack(pid, entry, default_physical_target=default_target)
    return None if err is not None else record


def list_packs(catalog: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Return all valid normalized packs from the catalog in deterministic pack_id order."""
    cat = catalog if catalog is not None else load_pack_catalog()
    default_target = str(cat.get("physical_target") or "").strip()
    out: list[dict[str, Any]] = []
    for pid in sorted(_catalog_packs_map(cat)):
        rec, err = _validate_and_normalize_pack(pid, _catalog_packs_map(cat)[pid], default_physical_target=default_target)
        if err is None and rec is not None:
            out.append(rec)
    return out


def _clarification(
    kind: str,
    detail: str,
    *,
    ambiguous_fields: list[str],
    requested_packs: list[str],
    reference_pack: str | None,
    available_packs: list[str],
) -> dict[str, Any]:
    return {
        "ok": False,
        "clarification": {
            "disposition": "clarification",
            "kind": kind,
            "ambiguous_fields": ambiguous_fields,
            "requested_packs": requested_packs,
            "reference_pack": reference_pack,
            "available_packs": available_packs,
            "detail": detail,
        },
    }


def _resolve_descriptor(item, catalog, default_target):
    fields = item if isinstance(item, dict) else {"label": item}
    key = next((fields[k] for k in ("pack_id", "id", "recipe", "quant", "label") if fields.get(k)), None)
    hit = _find_raw_pack(key, catalog)
    if hit is None:
        return None, "unknown_pack", f"Unknown catalog pack {key!r}."
    pid, entry = hit
    record, error = _validate_and_normalize_pack(pid, entry, default_physical_target=default_target)
    if error:
        return None, "missing_pack_digests", error
    if isinstance(item, dict):
        for field in ("pack_id", "id", "recipe", "quant"):
            if field in fields:
                if fields[field] == record.get(field):
                    continue
                match = _find_raw_pack(fields[field], catalog)
                if match is None or match[0] != pid:
                    return None, "pack_mismatch", f"{field} conflicts with verified pack {pid!r}."
        for field, value in fields.items():
            if field in {"arm", "label", "pack_id", "id", "recipe", "quant"}:
                continue
            if field not in record or value != record[field]:
                return None, "pack_mismatch", f"{field} disagrees with verified pack {pid!r}."
        for field in ("arm", "label"):
            if field in fields:
                if not isinstance(fields[field], str) or not fields[field].strip():
                    return None, "invalid_pack_routes", f"{field} must be a non-empty string."
                record[field] = fields[field]
    return record, None, None


def resolve_pack_routes(
    pack_labels: list[str | dict[str, Any]],
    *,
    reference_label: str | dict[str, Any] | None = None,
    catalog: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve multi-pack routes and optional reference pack; fail closed on unknown, duplicate, digest-less, or colliding packs."""
    cat = catalog if catalog is not None else load_pack_catalog()
    default_target = str(cat.get("physical_target") or "").strip()
    available = sorted(_catalog_packs_map(cat))

    if not isinstance(pack_labels, (list, tuple)) or not pack_labels:
        return _clarification(
            "invalid_pack_routes",
            "At least one cataloged pack label is required for pack route resolution.",
            ambiguous_fields=["subject.model.packs"],
            requested_packs=[],
            reference_pack=reference_label if isinstance(reference_label, str) else None,
            available_packs=available,
        )

    requested_display = [str(lbl).strip() if isinstance(lbl, str) else repr(lbl) for lbl in pack_labels]
    ref_display = reference_label.strip() if isinstance(reference_label, str) else None

    resolved_packs: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_manifests: set[str] = set()

    for raw_label in pack_labels:
        record, kind, error = _resolve_descriptor(raw_label, cat, default_target)
        if error:
            return _clarification(kind, error, ambiguous_fields=["subject.model.packs"],
                                  requested_packs=requested_display, reference_pack=ref_display, available_packs=available)
        if record["pack_id"] in seen_ids or record["manifest_sha256"] in seen_manifests:
            return _clarification(
                "duplicate_pack",
                f"Duplicate pack route {record['pack_id']!r} (via {raw_label!r}); each comparison route must name a distinct verified pack.",
                ambiguous_fields=["subject.model.packs"],
                requested_packs=requested_display,
                reference_pack=ref_display,
                available_packs=available,
            )
        seen_ids.add(record["pack_id"])
        seen_manifests.add(record["manifest_sha256"])
        resolved_packs.append(record)

    resolved_ref: dict[str, Any] | None = None
    if reference_label is not None:
        ref_rec, kind, error = _resolve_descriptor(reference_label, cat, default_target)
        if error:
            return _clarification(kind, error, ambiguous_fields=["subject.model.reference_pack"],
                                  requested_packs=requested_display, reference_pack=ref_display, available_packs=available)
        if ref_rec["pack_id"] in seen_ids or ref_rec["manifest_sha256"] in seen_manifests:
            return _clarification(
                "reference_pack_collision",
                f"Reference pack {ref_rec['pack_id']!r} collides with a staged treatment pack route; reference_pack must stay distinct.",
                ambiguous_fields=["subject.model.packs", "subject.model.reference_pack"],
                requested_packs=requested_display,
                reference_pack=ref_display,
                available_packs=available,
            )
        resolved_ref = ref_rec

    return {
        "ok": True,
        "packs": resolved_packs,
        "reference_pack": resolved_ref,
    }


def mask_pack_aliases_in_text(text, pack_recs, catalog, ref_pack=None):
    if not text or not pack_recs:
        return text
    ref_id = (ref_pack or {}).get('pack_id')
    raw_packs = catalog.get('packs') if isinstance(catalog.get('packs'), dict) else {}
    ref_phrases = {
        str(c).strip().lower() for c in (
            [ref_id, *(raw_packs.get(ref_id) or {}).get('aliases', [])]
            + [(raw_packs.get(ref_id) or {}).get(k) for k in ('label', 'quant', 'recipe')]
        ) if ref_id and isinstance(c, str) and c.strip()
    }
    phrases = []
    for rec in pack_recs:
        if (pid := rec['pack_id']) == ref_id:
            continue
        entry = raw_packs.get(pid) or {}
        lbl_words = str(entry.get('label') or '').strip().split()
        model_pfx = lbl_words[0].lower() if len(lbl_words) > 1 else ''
        for c in [pid, rec.get('quant'), rec.get('recipe'), *(entry.get('aliases') or [])]:
            if isinstance(c, str) and c.strip() and c.strip().lower() not in ref_phrases:
                if model_pfx and c.strip().lower().startswith(model_pfx):
                    continue
                phrases.append(c.strip())
        for tok in (rec.get('quant'), rec.get('recipe')):
            if isinstance(tok, str):
                phrases.extend(m for m in re.findall(r'\b(?:mxfp\d+|fp\d+|bpw[\d.]+|iq\d+(?:_[a-z0-9]+)?)\b', tok, flags=re.I) if m.lower() not in ref_phrases)
    masked = text
    for ph in sorted(set(phrases), key=len, reverse=True):
        masked = re.sub(r'(?<![A-Za-z0-9])' + re.escape(ph) + r'(?![A-Za-z0-9])', 'candidate-pack', masked, flags=re.I)
    return masked

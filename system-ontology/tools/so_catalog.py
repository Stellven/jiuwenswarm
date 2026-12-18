"""Stage-0 strict YAML/unit validation, non-mutating ``so_check`` JSON wrapper, and local catalog index."""
from __future__ import annotations

from collections import OrderedDict
import copy
import importlib.util
import math
import os
import pathlib
import re
import sys
import threading
from typing import Any

import yaml

TOOLS_DIR = pathlib.Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import so_check  # noqa: E402
import so_probe_harness  # noqa: E402
import so_security  # noqa: E402

from so_binding import (  # noqa: E402
    GENERIC_ALIAS_STOP,
    compute_target_identity,
    dynamic_target_aliases,
    extract_aliases,
    extract_hardware_aliases,
    merge_dynamic_models_into_workspace,
    sanitize_dynamic_model_entries,
)

GIB = float(so_check.UNIT_BYTES["GiB"])
DEC_GB = float(so_check.UNIT_BYTES["GB"])

DEFAULT_ENGINE_NAME = "llama.cpp"
DEFAULT_ENGINE_REPO = "https://github.com/ggml-org/llama.cpp"
DEFAULT_ENGINE_REV = "9048bad8d6e3a0f9f1726e238e451181c7e02613"
MAX_DELIVERIES = 4096

# Canonical Stage-0 strategy enum domains shared by extraction, advisor, and coordinator.
VALID_MODES = frozenset({"improve", "characterize", "adapt_quantize", "deliver", "build_smoke", "investigate"})
VALID_FREEDOMS = frozenset({"no_source_edits", "runtime_strategy_only", "weights_modifiable"})
VALID_SAFETY_BARS = frozenset({"L0_alive", "L1_sane_logits", "L2_greedy_exact", "L3_eval_non_regression"})

# Mirrors jiuwenswarm/factory/targets.PROFILES without touching frozen Planner code.
PLANNER_SUPPORTED_PROFILES = frozenset({"bluezone-sm89", "jetson-orin", "spark-gb10"})

EXTERNAL_MODEL_POLICY_QUESTION = {
    "id": "OQ-external-model-hub-policy",
    "topic": "External model resolution security & provenance policy",
    "status": "tracked_open_question",
    "summary": (
        "Wave 1a resolves models strictly against the local offline catalog. "
        "Open question for team security review: policy for resolving unknown/uncataloged models "
        "from external hubs (e.g. read-only HF config.json / GGUF header fetch vs internal registry only)."
    ),
}

AMBIGUOUS_BYTE_UNITS = frozenset(so_check.BINARY_OF.keys())
STRICT_BINARY_UNITS = frozenset({"B", *so_check.BINARY_OF.values()})
STRICT_DECIMAL_MAP = {f"dec{u}": u for u in so_check.BINARY_OF}
V061_TO_IEC = dict(so_check.BINARY_OF)
V061_TO_DEC = {u: f"dec{u}" for u in so_check.BINARY_OF}
CANONICAL_BYTE_UNITS = STRICT_BINARY_UNITS | frozenset(STRICT_DECIMAL_MAP.keys())

# Shared byte-unit regex groups reused identically across so_extract and so_advisor.
IEC_UNIT_GROUP = "KiB|MiB|GiB|TiB"
DEC_UNIT_GROUP = "decKB|decMB|decGB|decTB"
BARE_UNIT_GROUP = "KB|MB|GB|TB"

_CATALOG_CACHE_MAX = 8
_CATALOG_CACHE_LOCK = threading.Lock()
_CATALOG_CACHE: OrderedDict[tuple[Any, ...], dict[str, Any]] = OrderedDict()

_STRICT_MEM_RE = re.compile(r"^\s*([+-]?[0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]+)\s*$")
_SLUG_RE = re.compile(r"[^a-z0-9-]+")
_HARNESS_TOKEN_SPLIT_RE = re.compile(r"[-_./]")
_OUT_TOK_RE = re.compile(r"\b\d+[\s-]+(?:generated|output)[\s-]+tokens?\b", re.IGNORECASE)
_PROMPT_TOK_RE = re.compile(
    r"(\d+(?:\s*(?:,\s*(?:or|and)\b|,|/|\bor\b|\band\b)\s*\d+)*)[\s-]*(?:prompt[\s-]+)?tokens?\b",
    re.IGNORECASE,
)
_DIGITS_RE = re.compile(r"\d+")
_GEN_TOK_RE = re.compile(r"(\d+)\s+(?:generated|output)\s+tokens?", re.IGNORECASE)
_YAML_DUMPER = getattr(yaml, "CSafeDumper", yaml.SafeDumper)
_PLAIN_IMMUTABLE_TYPES = (str, int, float, bool, type(None), frozenset, bytes)
_GROUNDING_CHECKS: Any = None
_GROUNDING_CHECKS_LOCK = threading.Lock()


def _clone_plain(obj: Any) -> Any:
    """Fast deep clone for plain JSON/YAML-like nested containers with full mutation isolation."""
    t = type(obj)
    if t is str or t is int or t is bool or t is float or obj is None or t is frozenset or t is bytes:
        return obj
    if t is dict:
        return {k: _clone_plain(v) for k, v in obj.items()}
    if t is list:
        return [_clone_plain(v) for v in obj]
    if t is set:
        return set(obj)
    if t is tuple:
        return tuple(_clone_plain(v) for v in obj)
    if isinstance(obj, pathlib.PurePath):
        return obj
    return copy.deepcopy(obj)


def _clone_workspace(ws: so_check.Workspace) -> so_check.Workspace:
    """Fast exact clone of ``so_check.Workspace`` preserving complete mutation isolation."""
    if type(ws) is not so_check.Workspace:
        return copy.deepcopy(ws)
    cloned = so_check.Workspace.__new__(so_check.Workspace)
    cloned.root = ws.root
    cloned.schema = _clone_plain(ws.schema)
    cloned.quantities = _clone_plain(ws.quantities)
    cloned.rules = _clone_plain(ws.rules)
    cloned.predicates = _clone_plain(ws.predicates)
    cloned.objects = {k: _clone_plain(v) for k, v in ws.objects.items()}
    cloned.files = dict(ws.files)
    cloned.load_errors = [
        so_check.Issue(i.kind, i.blocking, i.about, i.message, i.owner)
        for i in ws.load_errors
    ]
    for extra_k, extra_v in ws.__dict__.items():
        if extra_k not in ("root", "schema", "quantities", "rules", "predicates", "objects", "files", "load_errors"):
            setattr(cloned, extra_k, _clone_plain(extra_v))
    return cloned


def _clone_catalog(entry: dict[str, Any]) -> dict[str, Any]:
    """Fast exact clone of a cached catalog index preserving ``doc is workspace.objects[id]``."""
    orig_ws = entry["workspace"]
    ws_clone = _clone_workspace(orig_ws)
    targets_clone: list[dict[str, Any]] = []
    for t in entry["targets"]:
        tc: dict[str, Any] = {}
        tid = t["id"]
        orig_doc = t.get("doc")
        for k, v in t.items():
            if k == "doc" and orig_doc is orig_ws.objects.get(tid):
                tc[k] = ws_clone.objects[tid]
            else:
                tc[k] = _clone_plain(v)
        targets_clone.append(tc)
    return {
        "targets": targets_clone,
        "targets_by_id": {t["id"]: t for t in targets_clone},
        "models": _clone_plain(entry["models"]),
        "hardwares": _clone_plain(entry["hardwares"]),
        "harnesses": _clone_plain(entry["harnesses"]),
        "workspace": ws_clone,
    }


def _get_grounding_checks() -> Any:
    """Lazily load sibling ``compiler/scripts/grounding_checks.py`` without touching ``sys.path`` or ``sys.modules``."""
    global _GROUNDING_CHECKS
    if _GROUNDING_CHECKS is not None:
        return _GROUNDING_CHECKS
    with _GROUNDING_CHECKS_LOCK:
        if _GROUNDING_CHECKS is not None:
            return _GROUNDING_CHECKS
        checks_path = TOOLS_DIR.parent / "compiler" / "scripts" / "grounding_checks.py"
        if not checks_path.is_file():
            raise RuntimeError("Unable to load sibling compiler/scripts/grounding_checks.py")
        spec = importlib.util.spec_from_file_location("_so_catalog_grounding_checks", checks_path)
        if spec is None or spec.loader is None:
            raise RuntimeError("Unable to load sibling compiler/scripts/grounding_checks.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _GROUNDING_CHECKS = mod
        return mod


def validate_compile_options(raw_options: dict[str, Any] | None) -> dict[str, Any] | None:
    """Validate Stage-0 ``compile_options`` delivery bounds (1..4096), ``dimension_shape``, and ``parent_winner``."""
    if raw_options is None:
        return None
    if not isinstance(raw_options, dict):
        raise Stage0ValidationError("compile_options must be an object", path="compile_options", code="invalid_compile_options")
    if not raw_options:
        return {}
    opts = _clone_plain(raw_options)
    if so_security.contains_host_path(opts):
        raise Stage0ValidationError("compile_options contains a local host path", path="compile_options", code="host_path")

    if "delivery_mode" in opts and opts["delivery_mode"] is not None:
        if opts["delivery_mode"] not in ("source_only", "built"):
            raise Stage0ValidationError(
                f"invalid delivery_mode {opts['delivery_mode']!r}",
                path="compile_options.delivery_mode", code="invalid_compile_options",
            )

    for key in ("delivery_count", "min_deliveries", "max_deliveries"):
        if key in opts and opts[key] is not None:
            val = opts[key]
            if type(val) is not int or not (1 <= val <= MAX_DELIVERIES):
                raise Stage0ValidationError(
                    f"{key} must be an integer in 1..{MAX_DELIVERIES} (got {val!r})",
                    path=f"compile_options.{key}", code="invalid_compile_options",
                )

    d_min = opts.get("min_deliveries")
    d_max = opts.get("max_deliveries")
    d_cnt = opts.get("delivery_count")
    if d_min is not None and d_max is not None and d_min > d_max:
        raise Stage0ValidationError(
            f"min_deliveries ({d_min}) must not exceed max_deliveries ({d_max})",
            path="compile_options.min_deliveries", code="invalid_compile_options",
        )
    if d_cnt is not None:
        if d_min is not None and d_cnt < d_min:
            raise Stage0ValidationError(
                f"delivery_count ({d_cnt}) is below min_deliveries ({d_min})",
                path="compile_options.delivery_count", code="invalid_compile_options",
            )
        if d_max is not None and d_cnt > d_max:
            raise Stage0ValidationError(
                f"delivery_count ({d_cnt}) exceeds max_deliveries ({d_max})",
                path="compile_options.delivery_count", code="invalid_compile_options",
            )

    if "dimension_shape" in opts and opts["dimension_shape"] is not None:
        shape = opts["dimension_shape"]
        if ds_err := _get_grounding_checks().dimension_shape_error(shape):
            raise Stage0ValidationError(
                ds_err,
                path="compile_options.dimension_shape", code="invalid_compile_options",
            )

    if "parent_winner" in opts and opts["parent_winner"] is not None:
        pw = opts["parent_winner"]
        if not isinstance(pw, dict) or not pw:
            raise Stage0ValidationError(
                "parent_winner must be a non-empty mapping of strings",
                path="compile_options.parent_winner", code="invalid_compile_options",
            )
        for k, v in pw.items():
            if not isinstance(k, str) or not k.strip() or not isinstance(v, str) or not v.strip():
                raise Stage0ValidationError(
                    "parent_winner entries require non-empty string keys and values",
                    path="compile_options.parent_winner", code="invalid_compile_options",
                )
    return opts


class Stage0ValidationError(ValueError):
    """Structured Stage-0 validation, strict unit, trust/status, or gate error."""

    def __init__(self, message: str, *, path: str = "(root)", code: str = "stage0_error", hint: str = ""):
        super().__init__(message)
        self.message = message
        self.path = path
        self.code = code
        self.hint = hint

    def to_dict(self) -> dict[str, str]:
        out = {"code": self.code, "path": self.path, "message": self.message}
        if self.hint:
            out["hint"] = self.hint
        return out


def default_ontology_root() -> pathlib.Path:
    return TOOLS_DIR.parent.resolve()


def slugify(text: str, fallback: str = "stage0-task") -> str:
    s = _SLUG_RE.sub("-", text.lower()).strip("-")
    return s[:48].strip("-") or fallback


def dump_yaml(doc: Any) -> str:
    return yaml.dump(doc, Dumper=_YAML_DUMPER, sort_keys=False, allow_unicode=True, width=4096)


def load_yaml_strict(text: str, *, label: str = "<yaml>") -> Any:
    """Parse YAML using ``so_check.UniqueKeyLoader`` so duplicate keys fail explicitly."""
    try:
        return yaml.load(text, Loader=so_check.UniqueKeyLoader)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        loc = f"{label}:{mark.line + 1}:{mark.column + 1}" if mark else label
        problem = getattr(exc, "problem", str(exc))
        raise Stage0ValidationError(
            f"YAML parse error at {loc}: {problem}",
            path=label,
            code="duplicate_key" if "written twice" in str(problem) else "yaml_error",
        ) from None


def unit_basis_pct_diff(bare_unit: str) -> float:
    """Return exact percentage by which the binary IEC unit exceeds the decimal SI unit."""
    u = bare_unit.upper()
    iec = so_check.BINARY_OF[u]
    return round((so_check.UNIT_BYTES[iec] / so_check.UNIT_BYTES[u] - 1.0) * 100.0, 1)


def parse_strict_byte_quantity(text: str, *, path: str = "memory_limit") -> dict[str, Any]:
    """Parse an unambiguous positive byte string into ``{value, unit, unit_basis}``; reject bare ``KB/MB/GB/TB``."""
    m = _STRICT_MEM_RE.fullmatch(str(text or ""))
    if not m:
        raise Stage0ValidationError(
            f"invalid byte quantity {text!r}",
            path=path,
            code="invalid_byte_quantity",
            hint="Write e.g. '108 GiB', '1 GiB', or '108 decGB'.",
        )
    raw_val = float(m.group(1))
    if not math.isfinite(raw_val) or raw_val <= 0:
        raise Stage0ValidationError(
            f"byte quantity must be positive (got {text!r})",
            path=path,
            code="invalid_byte_quantity",
            hint="Supply a strictly positive size such as '1 GiB' or '108 GiB'.",
        )
    val: int | float = int(raw_val) if raw_val.is_integer() else raw_val
    unit = m.group(2)
    upper_u = unit.upper()
    if upper_u in AMBIGUOUS_BYTE_UNITS:
        raise Stage0ValidationError(
            f"ambiguous byte unit '{unit}' is forbidden without explicit basis",
            path=path,
            code="ambiguous_byte_unit",
            hint=f"Use '{V061_TO_IEC[upper_u]}' (binary 2^N) or '{V061_TO_DEC[upper_u]}' (decimal 10^N).",
        )
    if unit == "B":
        return {"value": val, "unit": "B", "unit_basis": "binary"}
    if unit in STRICT_BINARY_UNITS:
        return {"value": val, "unit": unit, "unit_basis": "binary"}
    if unit in STRICT_DECIMAL_MAP:
        return {"value": val, "unit": STRICT_DECIMAL_MAP[unit], "unit_basis": "decimal"}
    raise Stage0ValidationError(
        f"unsupported byte unit '{unit}'",
        path=path,
        code="invalid_unit",
        hint="Expected B, KiB, MiB, GiB, TiB, decKB, decMB, decGB, or decTB.",
    )


def canonical_display_unit(cell: dict[str, Any]) -> str:
    """Return canonical strict display unit (e.g. ``GiB``, ``decGB``, ``B``) for a parsed or catalog byte cell."""
    unit = str(cell["unit"])
    basis = cell.get("unit_basis")
    if basis == "binary" and unit in V061_TO_IEC:
        return V061_TO_IEC[unit]
    if basis == "decimal" and unit in V061_TO_DEC:
        return V061_TO_DEC[unit]
    return unit


def format_catalog_byte_cell(cell: dict[str, Any]) -> str:
    """Render a catalog byte requirement cell without lossy GiB rounding (e.g. ``12 decGB``, ``108 GiB``)."""
    val = cell["value"]
    num: int | float = int(val) if isinstance(val, float) and val.is_integer() else val
    return f"{num} {canonical_display_unit(cell)}"


def byte_quantity_to_bytes(text: str, *, path: str = "memory_limit") -> float:
    cell = parse_strict_byte_quantity(text, path=path)
    n = so_check.to_bytes(cell)
    if n is None:
        raise Stage0ValidationError(f"cannot compute bytes for {text!r}", path=path, code="invalid_byte_quantity")
    return float(n)


def validate_no_status_required(node: Any, path: str = "") -> None:
    """Reject ``status: required`` (and ``trust: required``), directing authors to ``resolution: required``."""
    if isinstance(node, dict):
        for k, v in node.items():
            child = f"{path}.{k}" if path else str(k)
            if k in ("status", "trust") and v == "required":
                raise Stage0ValidationError(
                    f"'{k}: required' is not a valid epistemic status",
                    path=child,
                    code="invalid_status_required",
                    hint="'required' belongs to resolution (`resolution: required`), not status/trust.",
                )
            validate_no_status_required(v, child)
    elif isinstance(node, list):
        for i, item in enumerate(node):
            validate_no_status_required(item, f"{path}[{i}]")


def assess_planner_seam(hw_ref: str | None, hw_title: str = "") -> dict[str, Any]:
    """Honestly report whether ``hw_ref`` matches Stage-2 Planner's ``targets.PROFILES`` gate."""
    combined = f"{hw_ref or ''} {hw_title}".lower()
    if any(tok in combined for tok in ("dgx-spark", "dgx spark", "gb10")):
        profile = "spark-gb10"
    elif any(tok in combined for tok in ("bluezone-sm89", "bluezone", "sm89", "sm_89", "4080")):
        profile = "bluezone-sm89"
    elif any(tok in combined for tok in ("jetson-orin", "jetson orin", "orin", "jetson")):
        profile = "jetson-orin"
    else:
        profile = slugify((hw_ref or "unknown").removeprefix("hw/"), "unknown")
    compat = profile in PLANNER_SUPPORTED_PROFILES
    reason = (
        f"Hardware maps to supported Planner profile '{profile}'."
        if compat
        else (
            f"Hardware profile '{profile}' compiles cleanly at Stage-1, but Stage-2 Planner currently "
            f"supports only {sorted(PLANNER_SUPPORTED_PROFILES)}."
        )
    )
    return {"profile": profile, "planner_compatible": compat, "reason": reason}


def model_weight_bytes(model: dict[str, Any]) -> float:
    return float(sum(
        sz for d in (model.get("data") or [])
        if d.get("kind") == "weight" and (sz := so_check.to_bytes(d.get("size"))) is not None
    ))


def select_primary_misfit(misfits: list[dict[str, Any]], default_pool: str | None = None) -> dict[str, Any] | None:
    """Return the misfit matching ``default_pool``, falling back to the smallest overflowing direct pool."""
    if not misfits:
        return None
    if default_pool:
        hit = next((m for m in misfits if m.get("pool") == default_pool), None)
        if hit is not None:
            return hit
    return min(misfits, key=lambda m: (m.get("pool_capacity_bytes") or float("inf"), str(m.get("pool") or "")))


def _issue_dict(issue: so_check.Issue) -> dict[str, Any]:
    return {
        "kind": issue.kind, "blocking": bool(issue.blocking),
        "path": issue.about, "message": issue.message, "owner": issue.owner,
    }


def check_spec_json(
    onto_dir: pathlib.Path,
    target_id: str,
    *,
    ws: so_check.Workspace | None = None,
) -> dict[str, Any]:
    """Run ``so_check`` on a deep-copied spec (never mutating ``ws.objects``) and return typed JSON."""
    onto_dir = pathlib.Path(onto_dir).resolve()
    workspace = ws if ws is not None else so_check.Workspace(onto_dir)
    if workspace.load_errors:
        errs = [_issue_dict(i) for i in workspace.load_errors]
        return so_security.scrub_host_info({
            "target": target_id, "ok": False, "exit_code": 1,
            "conclusion": f"workspace load errors ({len(errs)})",
            "load_errors": errs, "schema_errors": [e for e in errs if e["kind"] == "schema"],
            "blocking_issues": errs, "nonblocking_issues": [], "left_open": [], "mechanisms": {}, "misfits": [],
        })

    orig = workspace.objects.get(target_id)
    if orig is None or orig.get("kind") != "engine_spec":
        return so_security.scrub_host_info({
            "target": target_id, "ok": False, "exit_code": 2,
            "conclusion": f"engine spec not found: {target_id}",
            "load_errors": [], "schema_errors": [],
            "blocking_issues": [{"kind": "unbound_term", "blocking": True, "path": "target", "message": f"unknown engine_spec {target_id}", "owner": "the requester"}],
            "nonblocking_issues": [], "left_open": [], "mechanisms": {}, "misfits": [],
        })

    spec_copy = _clone_plain(orig)
    issues, hw, model, budgets = so_check.check_spec(workspace, spec_copy)
    spec_copy.pop("_derived_budgets", None)
    opens = list(so_check.open_fields(spec_copy))

    mechs: dict[str, dict[str, Any]] = {}
    if hw is not None and model is not None and spec_copy.get("spec_level") == "target":
        for hyp in workspace.of_kind("mechanism"):
            verdict, rows, notes, _ = so_check.match_hypothesis(workspace, hyp, model, hw, budgets)
            mechs[hyp["id"]] = {
                "verdict": verdict,
                "family": hyp.get("family", ""),
                "equivalence": hyp.get("equivalence"),
                "preconditions": [
                    {
                        "state": outcome,
                        "predicate": str(cond.get("predicate") or ""),
                        "text": str(cond.get("text") or ""),
                        "essential": bool(cond.get("essential", True)),
                        "detail": str(detail or ""),
                    }
                    for cond, outcome, detail in (rows or [])
                ],
                **({"notes": [n for n in notes if n]} if verdict != "not_applicable" and notes else {}),
            }

    misfits: list[dict[str, Any]] = []
    if hw is not None and model is not None:
        direct_pools: dict[str, list[str]] = {}
        for uid in hw.units:
            for pid in hw.direct_pools(uid):
                direct_pools.setdefault(pid, []).append(uid)
        total_w = model_weight_bytes(model)
        for pid, units in sorted(direct_pools.items()):
            cap = hw.capacity(pid)
            if cap is not None and total_w > cap:
                slow = [sp for sp, pdoc in hw.pools.items() if sp != pid and pdoc.get("kind") in ("nvme", "host_ram")]
                misfits.append({
                    "pool": pid, "pool_kind": hw.pools[pid].get("kind"), "used_by": sorted(units),
                    "model_weight_bytes": round(total_w), "model_weight_gib": round(total_w / GIB, 2),
                    "model_weight_dec_gb": round(total_w / DEC_GB, 3),
                    "pool_capacity_bytes": round(cap), "pool_capacity_gib": round(cap / GIB, 2),
                    "pool_capacity_dec_gb": round(cap / DEC_GB, 3),
                    "capacity_is_allocatable": hw.has_allocatable(pid),
                    "deficit_bytes": round(total_w - cap), "deficit_gib": round((total_w - cap) / GIB, 2),
                    "slow_pools": slow,
                })

    blocking = [_issue_dict(i) for i in issues if i.blocking]
    nonblocking = [_issue_dict(i) for i in issues if not i.blocking]
    concl = f"{'cannot be finalised' if blocking else 'can be finalised'} (blocking {len(blocking)}, non-blocking {len(nonblocking)})"
    return so_security.scrub_host_info({
        "target": target_id, "ok": len(blocking) == 0, "exit_code": 1 if blocking else 0,
        "conclusion": concl, "load_errors": [],
        "schema_errors": [d for d in blocking + nonblocking if d["kind"] == "schema"],
        "blocking_issues": blocking, "nonblocking_issues": nonblocking,
        "left_open": opens, "mechanisms": mechs, "misfits": misfits,
    })


def _scan_yaml_stats(root: pathlib.Path) -> tuple[tuple[str, int, int], ...]:
    """Return sorted ``(rel_posix, st_mtime_ns, st_size)`` matching ``so_check.Workspace`` reads plus ``ontology/``."""
    entries: list[tuple[str, int, int]] = []
    stack: list[tuple[str, str, bool]] = [(str(root), "", False)]
    while stack:
        cur_dir, rel_prefix, in_ontology = stack.pop()
        try:
            with os.scandir(cur_dir) as it:
                for de in it:
                    name = de.name
                    rel = f"{rel_prefix}/{name}" if rel_prefix else name
                    try:
                        is_top_onto = (not rel_prefix) and name == "ontology"
                        if de.is_dir(follow_symlinks=is_top_onto):
                            if in_ontology or is_top_onto:
                                stack.append((de.path, rel, True))
                            elif name not in ("validation", "compiler", "_parts", "__pycache__"):
                                stack.append((de.path, rel, False))
                        elif name.lower().endswith(".yaml") and de.is_file(follow_symlinks=True):
                            if in_ontology or not name.startswith("_"):
                                st = de.stat(follow_symlinks=True)
                                entries.append((rel, st.st_mtime_ns, st.st_size))
                    except OSError:
                        entries.append((rel, -1, -1))
        except OSError:
            entries.append((rel_prefix or ".", -1, -1))
    entries.sort()
    return tuple(entries)


def _scan_harness_stats(onto_dir: pathlib.Path) -> tuple[str | None, tuple[tuple[str, int, int], ...]]:
    """Return ``(cfg_dir_str, sorted (name, st_mtime_ns, st_size))`` for IFBench ``.toml`` configs."""
    candidates = (
        onto_dir / "benchmarks" / "ifbench" / "configs",
        onto_dir.parent / "benchmarks" / "ifbench" / "configs",
    )
    cfg_dir = next((d for d in candidates if d.is_dir()), None)
    if cfg_dir is None:
        return (None, ())
    items: list[tuple[str, int, int]] = []
    try:
        with os.scandir(cfg_dir) as it:
            for de in it:
                if de.name.lower().endswith(".toml") and de.is_file(follow_symlinks=True):
                    try:
                        st = de.stat(follow_symlinks=True)
                        items.append((de.name, st.st_mtime_ns, st.st_size))
                    except OSError:
                        items.append((de.name, -1, -1))
    except OSError:
        return (str(cfg_dir), ((".", -1, -1),))
    items.sort()
    return (str(cfg_dir), tuple(items))


def clear_catalog_cache() -> None:
    """Clear the process-local catalog index cache."""
    with _CATALOG_CACHE_LOCK:
        _CATALOG_CACHE.clear()


def get_cached_workspace(onto_dir: pathlib.Path) -> so_check.Workspace | None:
    """Return a deep-copied cached ``Workspace`` if ``onto_dir``'s live YAML fingerprint is cached."""
    resolved = pathlib.Path(onto_dir).resolve()
    root_key = str(resolved)
    yaml_fp = _scan_yaml_stats(resolved)
    with _CATALOG_CACHE_LOCK:
        for key, entry in reversed(_CATALOG_CACHE.items()):
            if key[0] == root_key and key[1] == yaml_fp:
                _CATALOG_CACHE.move_to_end(key)
                ws = entry["workspace"]
                break
        else:
            return None
    return _clone_workspace(ws)


def build_catalog_index(
    onto_dir: pathlib.Path,
    *,
    ws: so_check.Workspace | None = None,
    harnesses: list[dict[str, Any]] | None = None,
    dynamic_models: Any = None,
) -> dict[str, Any]:
    """Index local catalog targets, models, hardware, environments, and IFBench configs with one Workspace load."""
    onto_dir = pathlib.Path(onto_dir).resolve()
    sanitized_dynamic = sanitize_dynamic_model_entries(dynamic_models) if dynamic_models else []
    if sanitized_dynamic:
        sanitized_dynamic = [
            entry for entry in sanitized_dynamic
            if not so_security.contains_host_path(entry)
        ]
    cache_key: tuple[Any, ...] | None = None
    if ws is None and harnesses is None and not sanitized_dynamic:
        cache_key = (
            str(onto_dir),
            _scan_yaml_stats(onto_dir),
            _scan_harness_stats(onto_dir),
            so_security.runtime_identity_tokens(),
        )
        with _CATALOG_CACHE_LOCK:
            cached = _CATALOG_CACHE.get(cache_key)
            if cached is not None:
                _CATALOG_CACHE.move_to_end(cache_key)
        if cached is not None:
            return _clone_catalog(cached)
    if sanitized_dynamic:
        base_ws = _clone_workspace(ws) if ws is not None else (get_cached_workspace(onto_dir) or so_check.Workspace(onto_dir))
        dynamic_target_meta = merge_dynamic_models_into_workspace(base_ws, sanitized_dynamic)
        workspace = base_ws
    else:
        workspace = ws if ws is not None else so_check.Workspace(onto_dir)
        dynamic_target_meta = {}
    h_list = harnesses if harnesses is not None else so_probe_harness.discover_ifbench_configs(onto_dir)

    models: dict[str, dict[str, Any]] = {}
    for m in workspace.of_kind("model"):
        total_b = model_weight_bytes(m)
        ops = m.get("operations") or []
        stmts = {s.get("property") for s in (m.get("statements") or [])}
        core = {"layers", "hidden_dim", "vocab_size", "context_length"}
        detail = "full" if (any(o.get("kind") == "selection" for o in ops) and core <= stmts) else (
            "partial" if (len(ops) > 1 or bool(stmts & core)) else "coarse"
        )
        models[m["id"]] = {
            "id": m["id"], "title": m.get("title") or m["id"],
            "weight_bytes": round(total_b) if total_b > 0 else None,
            "weight_gib": round(total_b / GIB, 2) if total_b > 0 else None,
            "weight_dec_gb": round(total_b / DEC_GB, 9) if total_b > 0 else None,
            "architecture_detail": detail, "aliases": extract_aliases(m["id"]),
        }

    hardwares = {
        h["id"]: {
            "id": h["id"], "title": h.get("title") or h["id"],
            "aliases": extract_hardware_aliases(h),
            "seam": assess_planner_seam(h["id"], h.get("title", "")),
        }
        for h in workspace.of_kind("hardware")
    }
    environments = {
        e["id"]: {
            "id": e["id"],
            "allocatable_bytes": {
                str(a["pool"]): float(b)
                for a in (e.get("allocatable") or [])
                if (b := so_check.to_bytes(a)) is not None
            },
        }
        for e in workspace.of_kind("environment")
    }

    harness_tokens: list[tuple[str, set[str]]] = [
        (
            hb["config_name"],
            {
                t for t in _HARNESS_TOKEN_SPLIT_RE.split(
                    f"{pathlib.Path(hb['config_name']).stem.lower()}-{(hb.get('server') or {}).get('model_alias', '').lower()}"
                )
                if len(t) >= 3 and t not in GENERIC_ALIAS_STOP
            },
        )
        for hb in h_list
    ]

    targets: list[dict[str, Any]] = []
    for sp in sorted(workspace.of_kind("engine_spec"), key=lambda x: x["id"]):
        if sp.get("spec_level") != "target":
            continue
        given = sp["given"]
        m_info = models.get(given["model"])
        h_info = hardwares.get(given["hardware"])
        e_info = environments.get(given["environment"]) if given["environment"] != "UNSET" else None
        ckpt = so_check.raw((sp.get("delivery") or {}).get("model_checkpoint")) if isinstance(sp.get("delivery"), dict) else ""
        diag = check_spec_json(onto_dir, sp["id"], ws=workspace)
        reqs = (sp.get("contract") or {}).get("requirements") or []
        default_pool = str(next((r.get("pool") for r in reqs if r.get("quantity") == "memory_budget" and r.get("pool")), "mem0"))
        primary_mf = select_primary_misfit(diag["misfits"], default_pool)
        ordered_misfits = ([primary_mf] + [m for m in diag["misfits"] if m is not primary_mf]) if primary_mf else []

        m_aliases = m_info["aliases"] if m_info else set()
        matched_h = [cfg_name for cfg_name, h_toks in harness_tokens if h_toks & m_aliases]
        # Pass exact {pool: bytes} dict to so_check.Hardware (NOT raw environment YAML dict!).
        exact_alloc = dict(e_info["allocatable_bytes"]) if e_info else None
        pool_alloc_b = exact_alloc.get(default_pool) if exact_alloc else None
        alloc_gib = round(pool_alloc_b / GIB, 2) if pool_alloc_b is not None else None
        hw_doc = workspace.objects.get(given["hardware"])
        hw_obj = so_check.Hardware(hw_doc, exact_alloc) if hw_doc else None
        pool_cap_b = hw_obj.capacity(default_pool) if (hw_obj and default_pool in hw_obj.pools) else pool_alloc_b
        seam = h_info["seam"] if h_info else assess_planner_seam(given["hardware"])
        dyn_meta = dynamic_target_meta.get(sp["id"])
        target_aliases = (
            dynamic_target_aliases(
                sp["id"],
                given["model"],
                label=str(dyn_meta.get("label") or ""),
                pack_id=str(dyn_meta.get("pack_id") or ""),
                checkpoint=str(ckpt or ""),
            )
            if dyn_meta is not None
            else (extract_aliases(sp["id"], checkpoint=str(ckpt or "")) | m_aliases)
        )
        target_entry: dict[str, Any] = {
            "id": sp["id"], "title": sp.get("title") or sp["id"],
            "model": given["model"], "model_title": m_info["title"] if m_info else given["model"],
            "model_weight_bytes": m_info["weight_bytes"] if m_info else None,
            "model_weight_gib": m_info["weight_gib"] if m_info else None,
            "model_weight_dec_gb": m_info["weight_dec_gb"] if m_info else None,
            "architecture_detail": m_info["architecture_detail"] if m_info else "coarse",
            "hardware": given["hardware"], "hardware_title": h_info["title"] if h_info else given["hardware"],
            "environment": given["environment"], "default_pool": default_pool,
            "default_pool_kind": str(hw_obj.pools[default_pool].get("kind") or "") if (hw_obj and default_pool in hw_obj.pools) else "",
            "allocatable_gib": alloc_gib,
            "pool_capacity_bytes": round(pool_cap_b) if pool_cap_b is not None else None,
            "pool_capacity_is_allocatable": bool(hw_obj.has_allocatable(default_pool)) if (hw_obj and default_pool in hw_obj.pools) else False,
            "spills_to_storage": bool(ordered_misfits), "misfits": ordered_misfits,
            "blocking_gaps": len(diag["blocking_issues"]), "conclusion": diag["conclusion"],
            "checkpoint": str(ckpt) if isinstance(ckpt, str) else "",
            "profile": seam["profile"], "planner_compatible": seam["planner_compatible"], "planner_seam": seam,
            "matching_harnesses": matched_h,
            "aliases": target_aliases,
            **({
                "dynamic": True,
                "dynamic_pack_id": dyn_meta.get("pack_id"),
                "dynamic_quant": dyn_meta.get("quant"),
                "dynamic_source": dyn_meta.get("source"),
            } if dyn_meta is not None else {}),
            "doc": sp, "diag": diag,
        }
        target_entry["identity"] = compute_target_identity(target_entry)
        targets.append(target_entry)

    result = {
        "targets": targets, "targets_by_id": {t["id"]: t for t in targets},
        "models": models, "hardwares": hardwares,
        "harnesses": {h["config_name"]: h for h in h_list},
        "workspace": workspace,
    }
    if cache_key is not None:
        with _CATALOG_CACHE_LOCK:
            _CATALOG_CACHE[cache_key] = result
            _CATALOG_CACHE.move_to_end(cache_key)
            while len(_CATALOG_CACHE) > _CATALOG_CACHE_MAX:
                _CATALOG_CACHE.popitem(last=False)
        return _clone_catalog(result)
    return result


def list_public_targets(onto_dir: pathlib.Path, *, catalog: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    idx = catalog if catalog is not None else build_catalog_index(onto_dir)
    keys = (
        "id", "title", "model", "model_title", "model_weight_gib", "model_weight_dec_gb",
        "architecture_detail", "hardware", "hardware_title", "environment", "default_pool", "allocatable_gib",
        "spills_to_storage", "blocking_gaps", "conclusion", "profile", "planner_compatible", "matching_harnesses",
    )
    return so_security.scrub_host_info([{k: t[k] for k in keys} for t in idx["targets"]])


def _extract_prompt_token_counts(workload_text: str) -> list[int]:
    """Extract prompt/context token sizes contextually (no hardcoded number whitelist)."""
    cleaned = so_security.strip_thousands_commas(workload_text)
    # Remove output/generated token phrases so they are not counted as prompt lengths.
    no_out = _OUT_TOK_RE.sub("", cleaned)
    found: list[int] = []
    # Match Oxford commas ("128, 512, and 2048-token prompts"), prose ("2000 tokens"), and slashes.
    for m in _PROMPT_TOK_RE.finditer(no_out):
        for n_s in _DIGITS_RE.findall(m.group(1)):
            n = int(n_s)
            if n >= 16 and n not in found:
                found.append(n)
    return found


def detect_harness_conflicts(target_doc: dict[str, Any], harness: dict[str, Any]) -> list[dict[str, Any]]:
    """Compare IFBench ``.toml`` against catalog ``target.yaml``; default recommends ``.toml``."""
    diffs: list[dict[str, Any]] = []
    reqs = target_doc.get("contract", {}).get("requirements") or []
    srv = harness.get("server") or {}
    perf = harness.get("primary_perf") or {}
    qtasks = so_probe_harness.quality_tasks_for_set(harness)

    t_ctx_req = next((r for r in reqs if r.get("quantity") == "context_length"), None)
    t_ctx = t_ctx_req.get("value") if isinstance(t_ctx_req, dict) and isinstance(t_ctx_req.get("value"), (int, float)) else None
    if t_ctx is not None and srv.get("context_length") is not None and int(t_ctx) != int(srv["context_length"]):
        diffs.append({"dimension": "context_length", "harness_value": f"{int(srv['context_length'])} tokens", "catalog_value": f"{int(t_ctx)} tokens"})

    t_ttft = so_security.strip_thousands_commas(str(next((r.get("workload") for r in reqs if r.get("quantity") == "ttft"), "") or ""))
    t_dec = so_security.strip_thousands_commas(str(next((r.get("workload") for r in reqs if r.get("quantity") == "decode_rate"), "") or ""))
    if perf:
        m_gen = _GEN_TOK_RE.search(t_dec)
        t_gen = int(m_gen.group(1)) if m_gen else None
        h_cache = str(perf.get("prompt_cache") or "").lower()
        t_reuse = "prefix reuse" in t_ttft.lower()
        t_prompts = _extract_prompt_token_counts(t_ttft)
        h_prompt = perf.get("prompt_tokens")
        h_gen = perf.get("max_tokens")
        prompt_mismatch = h_prompt is not None and (
            len(t_prompts) > 1 or (len(t_prompts) == 1 and t_prompts[0] != int(h_prompt))
        )
        gen_mismatch = t_gen is not None and h_gen is not None and int(t_gen) != int(h_gen)
        if gen_mismatch or (h_cache == "off" and t_reuse) or prompt_mismatch:
            cat_parts = [f"prompts={'/'.join(str(p) for p in t_prompts)}" if t_prompts else "prompts=unspecified"]
            if t_gen is not None:
                cat_parts.append(f"gen={t_gen} tok")
            if t_reuse:
                cat_parts.append("prefix reuse on")
            diffs.append({
                "dimension": "performance_workload",
                "harness_value": f"{perf['name']} ({so_probe_harness.format_perf_details(perf)})",
                "catalog_value": ", ".join(cat_parts),
            })

    t_qual = next((r for r in reqs if r.get("quantity") == "quality_score"), None)
    if qtasks and t_qual is None:
        diffs.append({"dimension": "quality_gate", "harness_value": ", ".join(qtasks), "catalog_value": "none (implicit bit-exact only)"})
    elif qtasks and t_qual is not None and so_check.is_unset(t_qual.get("threshold")):
        diffs.append({"dimension": "quality_gate", "harness_value": ", ".join(qtasks), "catalog_value": "threshold UNSET in catalog"})

    if not diffs:
        return []
    return [{
        "id": "harness_conflict", "kind": "harness_vs_catalog",
        "harness_config": harness["config_name"], "catalog_target": target_doc["id"],
        "recommended": "use_harness", "dimensions": diffs,
    }]

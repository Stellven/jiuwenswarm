"""1-step lowering from ``stage0.plan/1`` to ephemeral ``v0.6.1 target.yaml`` overlay + ``intent.task-input/1``."""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import shutil
import stat
import sys
import threading
from typing import Any

import jsonschema
import yaml

TOOLS_DIR = pathlib.Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import so_catalog  # noqa: E402
import so_check  # noqa: E402
import so_probe_harness  # noqa: E402
import so_security  # noqa: E402

FREEDOM_TO_TRANSFORMATIONS: dict[str, list[str] | str] = {
    "no_source_edits": [],
    "runtime_strategy_only": ["placement", "caching", "scheduling"],
    "weights_modifiable": ["placement", "caching", "scheduling", "numeric", "approximate"],
    "UNSET": "UNSET",
}
MODE_TO_KIND_HINT: dict[str, str] = {
    "improve": "improve",
    "characterize": "characterize",
    "adapt_quantize": "enable",
    "deliver": "deliver",
    "build_smoke": "deliver",
    "investigate": "characterize",
}
OVERLAY_COPY_SUBDIRS: tuple[str, ...] = ("ontology", "tools", "validation", "examples")
OVERLAY_REQUIRED_SUBDIRS: tuple[str, ...] = (*OVERLAY_COPY_SUBDIRS, "compiler")

_TASK_SCHEMA_CACHE_LOCK = threading.Lock()
_TASK_SCHEMA_CACHE: dict[tuple[str, str], jsonschema.Draft202012Validator] = {}


def _task_input_validator(schema_path: pathlib.Path) -> jsonschema.Draft202012Validator:
    raw = schema_path.read_bytes()
    key = (str(schema_path), hashlib.sha256(raw).hexdigest())
    with _TASK_SCHEMA_CACHE_LOCK:
        cached = _TASK_SCHEMA_CACHE.get(key)
        if cached is not None:
            return cached
    schema = json.loads(raw.decode("utf-8"))
    validator = jsonschema.Draft202012Validator(schema)
    with _TASK_SCHEMA_CACHE_LOCK:
        if len(_TASK_SCHEMA_CACHE) >= 32:
            _TASK_SCHEMA_CACHE.clear()
        _TASK_SCHEMA_CACHE[key] = validator
    return validator


def is_link(path: pathlib.Path) -> bool:
    """Return True for symlinks and Windows NTFS junctions."""
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def compute_overlay_tree_sha256(overlay_dir: pathlib.Path) -> str:
    """Compute canonical SHA-256 over all regular files in ``overlay_dir``, rejecting links and escapes."""
    raw_root = pathlib.Path(overlay_dir)
    if is_link(raw_root):
        raise so_catalog.Stage0ValidationError(
            "overlay directory must not be a symlink or junction",
            path="overlay_dir", code="overlay_integrity_error",
        )
    try:
        root_st = os.lstat(raw_root)
    except OSError as exc:
        raise so_catalog.Stage0ValidationError(
            f"cannot stat overlay directory: {exc}",
            path="overlay_dir", code="overlay_integrity_error",
        ) from None
    if not stat.S_ISDIR(root_st.st_mode):
        raise so_catalog.Stage0ValidationError(
            "overlay path is not a directory",
            path="overlay_dir", code="overlay_integrity_error",
        )
    resolved_overlay = raw_root.resolve()
    is_junction_custom = getattr(pathlib.Path, "is_junction", None) is not None

    entries: list[tuple[str, str]] = []
    stack: list[tuple[pathlib.Path, str]] = [(resolved_overlay, "")]
    try:
        while stack:
            cur_dir, rel_prefix = stack.pop()
            if is_link(cur_dir) or not cur_dir.resolve().is_relative_to(resolved_overlay):
                raise so_catalog.Stage0ValidationError(
                    "overlay contains a symlink, junction, or escaping directory",
                    path="overlay_dir", code="overlay_integrity_error",
                )
            dir_items: list[tuple[str, pathlib.Path, str]] = []
            file_items: list[tuple[str, os.DirEntry[str], str]] = []
            with os.scandir(cur_dir) as it:
                for de in it:
                    name = de.name
                    rel = f"{rel_prefix}/{name}" if rel_prefix else name
                    if de.is_symlink():
                        raise so_catalog.Stage0ValidationError(
                            f"overlay entry must not be a symlink or junction: {rel}",
                            path="overlay_dir", code="overlay_integrity_error",
                        )
                    st = de.stat(follow_symlinks=False)
                    mode = st.st_mode
                    if stat.S_ISDIR(mode):
                        dpath = cur_dir / name
                        if is_link(dpath):
                            raise so_catalog.Stage0ValidationError(
                                f"overlay subdirectory must not be a symlink or junction: {rel}",
                                path="overlay_dir", code="overlay_integrity_error",
                            )
                        dir_items.append((name, dpath, rel))
                    elif stat.S_ISREG(mode):
                        if is_junction_custom and hasattr(de, "is_junction") and de.is_junction():
                            raise so_catalog.Stage0ValidationError(
                                f"overlay file must not be a symlink or junction: {rel}",
                                path="overlay_dir", code="overlay_integrity_error",
                            )
                        file_items.append((name, de, rel))
                    else:
                        raise so_catalog.Stage0ValidationError(
                            f"overlay contains non-regular file: {rel}",
                            path="overlay_dir", code="overlay_integrity_error",
                        )
            dir_items.sort(key=lambda item: item[0], reverse=True)
            for _, dpath, rel_d in dir_items:
                stack.append((dpath, rel_d))
            for _, de, rel_f in file_items:
                with open(de.path, "rb") as fh:
                    digest = hashlib.file_digest(fh, "sha256").hexdigest()
                entries.append((rel_f, digest))
    except OSError as exc:
        raise so_catalog.Stage0ValidationError(
            f"failed reading overlay entry: {exc}",
            path="overlay_dir", code="overlay_integrity_error",
        ) from None

    entries.sort()
    tree_hash = hashlib.sha256()
    for rel_f, digest in entries:
        tree_hash.update(f"{rel_f}\0{digest}\0".encode("utf-8"))
    return tree_hash.hexdigest()


def _base_req(base_spec: dict[str, Any], quantity: str) -> dict[str, Any] | None:
    reqs = (base_spec.get("contract") or {}).get("requirements") or []
    return next((r for r in reqs if isinstance(r, dict) and r.get("quantity") == quantity), None)


def _req_id(base_spec: dict[str, Any], quantity: str) -> str:
    hit = _base_req(base_spec, quantity)
    if hit and isinstance(hit.get("id"), str) and hit["id"].strip():
        return hit["id"].strip()
    return f"req-{quantity.replace('_', '-')}"


def _is_device_vram_pool(hw_doc: dict[str, Any] | None, pool: str) -> bool:
    if not isinstance(hw_doc, dict):
        return False
    for p in hw_doc.get("memory_pools") or []:
        if isinstance(p, dict) and p.get("id") == pool:
            return str(p.get("kind") or "").lower() == "device_ram"
    return False


def _is_native_packaging(base_spec: dict[str, Any]) -> bool:
    b = base_spec.get("boundary")
    if isinstance(b, dict):
        pkg = so_check.raw(b.get("packaging"))
        return isinstance(pkg, str) and pkg not in ("UNSET", "open", "", "container")
    return False


def _build_requirements(
    base_spec: dict[str, Any],
    sf: dict[str, Any],
    ic: dict[str, Any],
    source_tag: str,
    pool: str,
    *,
    hw_doc: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    base_mem = _base_req(base_spec, "memory_budget")
    mem_id = _req_id(base_spec, "memory_budget")
    base_peak = _base_req(base_spec, "peak_memory")
    peak_id = _req_id(base_spec, "peak_memory")
    is_device_vram = _is_device_vram_pool(hw_doc, pool)
    is_native_pkg = _is_native_packaging(base_spec)
    default_acct = (
        "Per-GPU discrete VRAM sampled via nvidia_smi_sampled_process_vram."
        if is_device_vram
        else "The engine cgroup, including charged file cache, with swap disabled."
    )
    acct_bound = str((base_mem or {}).get("accounting_boundary") or default_acct)
    peak_bound = str((base_peak or {}).get("accounting_boundary") or f"The same engine boundary as {mem_id}.")

    harness = sf.get("harness") if ic.get("use_harness") else None
    h_seed = (harness.get("generation") or {}).get("seed") if isinstance(harness, dict) else None
    seed_val = h_seed if h_seed is not None else 1234
    qtasks = so_probe_harness.quality_tasks_for_set(harness) if isinstance(harness, dict) else []

    reqs: list[dict[str, Any]] = []
    if ic.get("memory_limit"):
        parsed_mem = so_catalog.parse_strict_byte_quantity(str(ic["memory_limit"]), path="intent_choices.memory_limit")
        smoke_bound = (
            "Per-GPU discrete VRAM during the bounded version probe."
            if is_device_vram
            else "The engine cgroup during the bounded version probe, with swap disabled."
        )
        reqs.append({
            "id": mem_id, "quantity": "memory_budget", "kind": "pass_fail",
            **parsed_mem, "pool": pool,
            "accounting_boundary": acct_bound if ic["mode"] != "build_smoke" else smoke_bound,
            "status": "proposed", "source": source_tag,
        })
    elif base_mem is not None and ic["mode"] != "build_smoke":
        reqs.append(so_catalog._clone_plain(base_mem))

    if ic["mode"] == "build_smoke":
        reqs.append({
            "id": peak_id, "quantity": "peak_memory", "kind": "report",
            "status": "proposed", "source": source_tag, "pool": pool,
            "accounting_boundary": peak_bound,
            "workload": "One version probe on the delivered runtime binary." if is_native_pkg else "One version probe on the delivered image.",
        })
        return reqs

    base_ctx = _base_req(base_spec, "context_length")
    if ic.get("context_length") is not None:
        reqs.append({
            "id": _req_id(base_spec, "context_length"), "quantity": "context_length", "kind": "pass_fail",
            "value": int(ic["context_length"]), "unit": "tokens", "status": "proposed", "source": source_tag,
        })
    elif base_ctx is not None:
        reqs.append(so_catalog._clone_plain(base_ctx))

    base_quals = [
        r for r in ((base_spec.get("contract") or {}).get("requirements") or [])
        if isinstance(r, dict) and r.get("quantity") == "quality_score"
    ]
    base_qual = base_quals[0] if base_quals else None
    qual_id = _req_id(base_spec, "quality_score")
    q_thresh = ic.get("quality_threshold")
    if qtasks:
        reqs.append({
            "id": qual_id, "quantity": "quality_score", "kind": "pass_fail",
            "status": "proposed", "source": source_tag,
            "baseline": f"Pinned reference engine with {sf['model']}, greedy (temperature=0), seed {seed_val}.",
            "taskset": ", ".join(qtasks),
            "comparison": "Non-regression vs pinned baseline on the harness taskset (within repeatability spread).",
            "threshold": str(q_thresh) if q_thresh else "no degradation beyond repeatability spread",
        })
    elif ic["mode"] == "adapt_quantize" or ic.get("safety_bar") == "L3_eval_non_regression":
        reqs.append({
            "id": qual_id, "quantity": "quality_score", "kind": "pass_fail",
            "status": "proposed", "source": source_tag,
            "baseline": f"Pinned reference engine with {sf['model']}, greedy seed {seed_val}.",
            "taskset": str((base_qual or {}).get("taskset") or "Agreed smoke and held-out comparison prompt set."),
            "comparison": "Non-regression vs reference on held-out prompts.",
            "threshold": str(q_thresh) if q_thresh else "no degradation beyond repeatability spread",
        })
        for extra_q in base_quals[1:]:
            reqs.append(so_catalog._clone_plain(extra_q))
    elif base_quals:
        for bq in base_quals:
            preserved_q = so_catalog._clone_plain(bq)
            if q_thresh and (len(base_quals) == 1 or so_check.is_unset(preserved_q.get("threshold"))):
                preserved_q["threshold"] = str(q_thresh)
                preserved_q["source"] = source_tag
            reqs.append(preserved_q)

    if harness and harness.get("primary_perf"):
        perf = harness["primary_perf"]
        ttft_details = so_probe_harness.format_perf_details(perf, include_prompt=True, include_gen=False)
        dec_details = so_probe_harness.format_perf_details(perf, include_prompt=False, include_gen=True)
        reqs.append({
            "id": _req_id(base_spec, "ttft"), "quantity": "ttft", "kind": "report",
            "status": "proposed", "source": source_tag,
            "timing_start": "Request submission after model load and warmup.",
            "timing_end": "First non-empty generated token arrives.",
            "workload": f"IFBench {perf['name']} ({ttft_details}).",
        })
        reqs.append({
            "id": _req_id(base_spec, "decode_rate"), "quantity": "decode_rate", "kind": "report",
            "status": "proposed", "source": source_tag, "includes_first_token": False,
            "workload": f"IFBench {perf['name']} ({dec_details}).",
        })
    else:
        for r in base_spec["contract"]["requirements"]:
            if r.get("kind") in ("report", "objective") and r.get("quantity") in ("ttft", "decode_rate"):
                reqs.append(so_catalog._clone_plain(r))

    reqs.append(
        so_catalog._clone_plain(base_peak) if base_peak else {
            "id": peak_id, "quantity": "peak_memory", "kind": "report", "status": "proposed",
            "source": source_tag, "pool": pool, "accounting_boundary": peak_bound, "workload": "Whole benchmark run.",
        }
    )
    for r in base_spec["contract"]["requirements"]:
        if r.get("kind") == "behavior":
            reqs.append(so_catalog._clone_plain(r))
    return reqs


def build_v061_target(
    plan: dict[str, Any],
    base_onto: pathlib.Path,
    *,
    ws: so_check.Workspace | None = None,
) -> dict[str, Any]:
    """Directly lower a confirmed ``stage0_plan.json`` into a ``v0.6.1`` target ``engine_spec``.

    Preserves catalog requirement IDs and unresolved ``UNSET`` requirements rather than
    hardcoding metric identifiers or silently dropping gaps.
    """
    sf = plan["system_facts"]
    ic = plan["intent_choices"]
    workspace = ws if ws is not None else so_check.Workspace(base_onto)
    base_tid = sf.get("target")
    base_spec = so_catalog._clone_plain(workspace.objects.get(base_tid)) if base_tid else None
    if base_spec is None or base_spec.get("kind") != "engine_spec":
        raise so_catalog.Stage0ValidationError(
            f"cannot lower without bound catalog target (got {base_tid!r})",
            path="system_facts.target", code="unbound_target",
        )

    source_tag = f"stage0:{plan['plan_id']}"
    spec_id = f"spec/{plan['slug']}/target"
    pool = str(sf.get("default_pool") or "mem0")
    hw_doc = workspace.objects.get((base_spec.get("given") or {}).get("hardware"))
    reqs = _build_requirements(base_spec, sf, ic, source_tag, pool, hw_doc=hw_doc)

    tx_val = FREEDOM_TO_TRANSFORMATIONS.get(str(ic.get("freedom")), "UNSET")
    allowed_tx: Any = "UNSET" if tx_val == "UNSET" else {"value": list(tx_val), "status": "proposed", "resolution": "required", "source": source_tag}

    iface = so_catalog._clone_plain(base_spec.get("interface")) if isinstance(base_spec.get("interface"), dict) else {
        "input": {"modality": "text", "resolution": "required"},
        "output": {"modality": "text", "resolution": "required"},
    }
    st_val = ic.get("streaming")
    iface["streaming"] = {"value": st_val, "status": "proposed", "resolution": "required"} if isinstance(st_val, bool) else "UNSET"

    delivery = so_catalog._clone_plain(base_spec.get("delivery")) if isinstance(base_spec.get("delivery"), dict) else {}
    delivery["deliverables"] = [{"item": d, "resolution": "required"} for d in (ic.get("deliverables") or [])]

    title_line = so_security.scrub_text(" ".join(plan["raw_text"].splitlines()[:1]))[:120]
    default_boundary = (
        {"form": {"value": "service", "status": "proposed"}, "packaging": {"value": "native_binary", "resolution": "required"}}
        if _is_device_vram_pool(hw_doc, pool)
        else {"form": {"value": "service", "status": "proposed"}, "packaging": {"value": "container", "resolution": "required"}}
    )
    spec = {
        "kind": "engine_spec", "id": spec_id, "title": title_line, "spec_level": "target",
        "ontology_version": str(base_spec.get("ontology_version") or "0.6.1"),
        "given": so_catalog._clone_plain(base_spec["given"]),
        "boundary": so_catalog._clone_plain(base_spec.get("boundary") or default_boundary),
        "interface": iface,
        "execution": "open", "state": "open", "composition": "open", "policy": "open", "binding": "open",
        "contract": {
            "requirements": reqs, "allowed_transformations": allowed_tx,
            "workload": {"value": str(ic["workload"]), "status": "proposed", "resolution": "required", "source": source_tag},
        },
        "delivery": delivery,
    }
    so_catalog.validate_no_status_required(spec)
    return so_security.scrub_host_info(spec)


def build_task_input(plan: dict[str, Any], spec_id: str, base_onto: pathlib.Path) -> dict[str, Any]:
    """Emit standard ``intent.task-input/1`` validated against ``compiler/references/task-input.schema.json``."""
    eng = (plan.get("system_facts") or {}).get("engine") or {}
    repo = eng.get("repository")
    if not isinstance(repo, str) or not repo.strip():
        raise so_catalog.Stage0ValidationError("engine repository is missing or invalid", path="system_facts.engine.repository", code="invalid_repository")
    ok_repo, reason = so_security.validate_repository_url(repo)
    if not ok_repo:
        raise so_catalog.Stage0ValidationError(reason, path="system_facts.engine.repository", code="invalid_repository")

    rev = str(eng.get("revision") or "").strip()
    ok_rev, rev_reason = so_security.validate_revision(rev)
    if not ok_rev:
        raise so_catalog.Stage0ValidationError(rev_reason, path="system_facts.engine.revision", code="invalid_revision")

    ic = plan["intent_choices"]
    clean_opts = so_catalog.validate_compile_options(plan.get("compile_options"))
    exec_constraints: dict[str, Any] = {}
    if isinstance(plan.get("execution_constraints"), dict):
        exec_constraints.update(so_catalog._clone_plain(plan["execution_constraints"]))
    if clean_opts:
        for ec_key in ("dimension_shape", "parent_winner"):
            if ec_key in clean_opts and clean_opts[ec_key] is not None and ec_key not in exec_constraints:
                exec_constraints[ec_key] = so_catalog._clone_plain(clean_opts[ec_key])
    doc: dict[str, Any] = {
        "schema": "intent.task-input/1",
        "task_id": plan["slug"],
        **({"compile_options": clean_opts} if clean_opts else {}),
        "intent": {
            "goal": so_security.scrub_text(plan["raw_text"]),
            "kind_hint": MODE_TO_KIND_HINT.get(str(ic["mode"]), "improve"),
            "desired_outcomes": [
                f"mode={ic['mode']}, freedom={ic['freedom']}, safety_bar={ic['safety_bar']}",
                *([f"memory_limit={ic['memory_limit']}"] if ic.get("memory_limit") else []),
                *([f"context_length={ic['context_length']} tokens"] if ic.get("context_length") and ic["mode"] != "build_smoke" else []),
            ],
        },
        "anchors": {"target_spec": spec_id, "engine": {"repository": repo.strip(), "revision": rev}},
        **({"execution_constraints": exec_constraints} if exec_constraints else {}),
    }
    schema_path = base_onto / "compiler" / "references" / "task-input.schema.json"
    errs = list(_task_input_validator(schema_path).iter_errors(doc))
    if errs:
        raise so_catalog.Stage0ValidationError(f"invalid intent.task-input/1: {errs[0].message}", code="task_input_schema_error")
    return so_security.scrub_host_info(doc)


def overlay_target_path(overlay_dir: pathlib.Path, spec_id: str) -> pathlib.Path:
    """Return the canonical overlay path where ``materialize_overlay`` writes ``spec_id``."""
    slug = so_catalog.slugify(spec_id.removeprefix("spec/").removesuffix("/target"))
    return pathlib.Path(overlay_dir) / "examples" / "specs" / f"{slug}.target.yaml"


def _strip_spec_id_from_file(existing: pathlib.Path, target_id: str) -> None:
    """Remove any YAML document with ``id == target_id`` from ``existing`` (multi-doc safe)."""
    if not existing.is_file():
        return
    try:
        docs = list(yaml.load_all(existing.read_text(encoding="utf-8"), Loader=so_check._BASE_LOADER))
    except (yaml.YAMLError, OSError):
        return
    if not any(isinstance(d, dict) and d.get("id") == target_id for d in docs):
        return
    remaining = [d for d in docs if d is not None and not (isinstance(d, dict) and d.get("id") == target_id)]
    if not remaining:
        existing.unlink()
    else:
        existing.write_text(
            yaml.dump_all(remaining, Dumper=so_catalog._YAML_DUMPER, sort_keys=False, allow_unicode=True, width=4096),
            encoding="utf-8", newline="\n",
        )


def _strip_conflicting_spec_id(
    examples_dir: pathlib.Path,
    target_id: str,
    *,
    base_onto: pathlib.Path | None = None,
    ws: so_check.Workspace | None = None,
) -> None:
    """Remove any existing doc with ``id == target_id`` (including inside multi-document YAML files).

    When an error-free ``ws`` loaded from ``base_onto`` is supplied, uses ``ws.files`` to target
    any known colliding file directly and falls back to ``yaml.load_all`` only for files absent
    from ``ws.files`` (e.g. non-description tables, ``_parts``/``_*.yaml``, or newly added files).
    """
    if (
        ws is not None
        and base_onto is not None
        and not ws.load_errors
        and pathlib.Path(ws.root).resolve() == base_onto
    ):
        base_examples = base_onto / "examples"
        tracked_rels: set[str] = set()
        for src_p in set(ws.files.values()):
            resolved_src = pathlib.Path(src_p).resolve()
            if resolved_src.is_relative_to(base_examples):
                tracked_rels.add(resolved_src.relative_to(base_examples).as_posix())
        candidates: list[pathlib.Path] = []
        hit_src = ws.files.get(target_id)
        if hit_src is not None:
            resolved_hit = pathlib.Path(hit_src).resolve()
            if resolved_hit.is_relative_to(base_examples):
                candidates.append(examples_dir / resolved_hit.relative_to(base_examples))
        for existing in sorted(examples_dir.rglob("*.yaml")):
            if existing.relative_to(examples_dir).as_posix() not in tracked_rels:
                candidates.append(existing)
        for cand in candidates:
            _strip_spec_id_from_file(cand, target_id)
        return

    for existing in sorted(examples_dir.rglob("*.yaml")):
        _strip_spec_id_from_file(existing, target_id)


def materialize_overlay(
    base_onto: pathlib.Path,
    overlay_dir: pathlib.Path,
    spec: dict[str, Any],
    *,
    ws: so_check.Workspace | None = None,
) -> pathlib.Path:
    """Create a self-contained run-scoped ephemeral ``v0.6.1`` overlay with zero mutation to ``base_onto``."""
    base_onto = base_onto.resolve()
    overlay_dir = overlay_dir.resolve()
    if (
        overlay_dir == base_onto
        or overlay_dir.is_relative_to(base_onto)
        or base_onto.is_relative_to(overlay_dir)
        or overlay_dir == overlay_dir.parent
    ):
        raise so_catalog.Stage0ValidationError(
            "overlay_dir must not equal, contain, be inside base ontology directory, or be a filesystem root",
            path="overlay_dir", code="unsafe_overlay",
        )
    if overlay_dir.exists():
        shutil.rmtree(overlay_dir)
    overlay_dir.mkdir(parents=True, exist_ok=True)

    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo")
    # Keep validation/ because ground_core/check_core read pinned engine inventories there; skip runs/.
    # Never hardlink: callers/tests may mutate overlay files in place and expect zero mutation to base_onto.
    for sub in OVERLAY_COPY_SUBDIRS:
        src = base_onto / sub
        if src.exists():
            shutil.copytree(src, overlay_dir / sub, dirs_exist_ok=True, ignore=ignore, copy_function=shutil.copyfile)
    comp_src = base_onto / "compiler"
    if comp_src.is_dir():
        comp_dst = overlay_dir / "compiler"
        comp_dst.mkdir(parents=True, exist_ok=True)
        for item in comp_src.iterdir():
            if item.name in ("examples", "__pycache__"):
                continue
            if item.is_dir():
                shutil.copytree(item, comp_dst / item.name, dirs_exist_ok=True, ignore=ignore, copy_function=shutil.copyfile)
            elif item.suffix not in (".pyc", ".pyo"):
                shutil.copyfile(item, comp_dst / item.name)

    examples_dir = overlay_dir / "examples"
    if examples_dir.is_dir():
        _strip_conflicting_spec_id(examples_dir, spec["id"], base_onto=base_onto, ws=ws)

    if ws is not None:
        dynamic_ids = getattr(ws, "_dynamic_object_ids", None) or set()
        given = spec.get("given") if isinstance(spec.get("given"), dict) else {}
        for ref_key in ("model", "hardware", "environment"):
            ref_id = given.get(ref_key)
            if (
                isinstance(ref_id, str)
                and ref_id not in ("", "UNSET")
                and ref_id in ws.objects
                and (ref_id in dynamic_ids or ref_id not in ws.files)
            ):
                ref_doc = so_security.scrub_host_info(so_catalog._clone_plain(ws.objects[ref_id]))
                if so_security.contains_host_path(ref_doc):
                    raise so_catalog.Stage0ValidationError(
                        f"dynamic ontology object '{ref_id}' contains a local host path",
                        path=f"given.{ref_key}", code="host_path",
                    )
                dyn_slug = so_catalog.slugify(ref_id.replace("/", "-"), f"dynamic-{ref_key}")
                dyn_path = overlay_dir / "examples" / "given" / f"dynamic-{dyn_slug}.yaml"
                dyn_path.parent.mkdir(parents=True, exist_ok=True)
                dyn_path.write_text(so_catalog.dump_yaml(ref_doc), encoding="utf-8", newline="\n")

    tpath = overlay_target_path(overlay_dir, spec["id"])
    tpath.parent.mkdir(parents=True, exist_ok=True)
    tpath.write_text(so_catalog.dump_yaml(spec), encoding="utf-8", newline="\n")
    return tpath

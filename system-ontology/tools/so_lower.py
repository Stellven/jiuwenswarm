"""1-step lowering from ``stage0.plan/1`` to ephemeral ``v0.6.1 target.yaml`` overlay + ``intent.task-input/1``."""
from __future__ import annotations

import copy
import json
import pathlib
import shutil
import sys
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


def _base_req(base_spec: dict[str, Any], quantity: str) -> dict[str, Any] | None:
    reqs = (base_spec.get("contract") or {}).get("requirements") or []
    return next((r for r in reqs if isinstance(r, dict) and r.get("quantity") == quantity), None)


def _req_id(base_spec: dict[str, Any], quantity: str) -> str:
    hit = _base_req(base_spec, quantity)
    if hit and isinstance(hit.get("id"), str) and hit["id"].strip():
        return hit["id"].strip()
    return f"req-{quantity.replace('_', '-')}"


def _build_requirements(
    base_spec: dict[str, Any],
    sf: dict[str, Any],
    ic: dict[str, Any],
    source_tag: str,
    pool: str,
) -> list[dict[str, Any]]:
    base_mem = _base_req(base_spec, "memory_budget")
    mem_id = _req_id(base_spec, "memory_budget")
    base_peak = _base_req(base_spec, "peak_memory")
    peak_id = _req_id(base_spec, "peak_memory")
    acct_bound = str((base_mem or {}).get("accounting_boundary") or "The engine cgroup, including charged file cache, with swap disabled.")
    peak_bound = str((base_peak or {}).get("accounting_boundary") or f"The same engine boundary as {mem_id}.")

    harness = sf.get("harness") if ic.get("use_harness") else None
    h_seed = (harness.get("generation") or {}).get("seed") if isinstance(harness, dict) else None
    seed_val = h_seed if h_seed is not None else 1234
    qtasks = so_probe_harness.quality_tasks_for_set(harness) if isinstance(harness, dict) else []

    reqs: list[dict[str, Any]] = []
    if ic.get("memory_limit"):
        parsed_mem = so_catalog.parse_strict_byte_quantity(str(ic["memory_limit"]), path="intent_choices.memory_limit")
        reqs.append({
            "id": mem_id, "quantity": "memory_budget", "kind": "pass_fail",
            **parsed_mem, "pool": pool,
            "accounting_boundary": acct_bound if ic["mode"] != "build_smoke" else "The engine cgroup during the bounded version probe, with swap disabled.",
            "status": "proposed", "source": source_tag,
        })
    elif base_mem is not None and ic["mode"] != "build_smoke":
        reqs.append(copy.deepcopy(base_mem))

    if ic["mode"] == "build_smoke":
        reqs.append({
            "id": peak_id, "quantity": "peak_memory", "kind": "report",
            "status": "proposed", "source": source_tag, "pool": pool,
            "accounting_boundary": peak_bound, "workload": "One version probe on the delivered image.",
        })
        return reqs

    base_ctx = _base_req(base_spec, "context_length")
    if ic.get("context_length") is not None:
        reqs.append({
            "id": _req_id(base_spec, "context_length"), "quantity": "context_length", "kind": "pass_fail",
            "value": int(ic["context_length"]), "unit": "tokens", "status": "proposed", "source": source_tag,
        })
    elif base_ctx is not None:
        reqs.append(copy.deepcopy(base_ctx))

    base_qual = _base_req(base_spec, "quality_score")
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
    elif base_qual is not None:
        preserved_q = copy.deepcopy(base_qual)
        if q_thresh:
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
            if r.get("kind") == "report" and r.get("quantity") in ("ttft", "decode_rate"):
                reqs.append(copy.deepcopy(r))

    reqs.append(
        copy.deepcopy(base_peak) if base_peak else {
            "id": peak_id, "quantity": "peak_memory", "kind": "report", "status": "proposed",
            "source": source_tag, "pool": pool, "accounting_boundary": peak_bound, "workload": "Whole benchmark run.",
        }
    )
    for r in base_spec["contract"]["requirements"]:
        if r.get("kind") == "behavior":
            reqs.append(copy.deepcopy(r))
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
    base_spec = copy.deepcopy(workspace.objects.get(base_tid)) if base_tid else None
    if base_spec is None or base_spec.get("kind") != "engine_spec":
        raise so_catalog.Stage0ValidationError(
            f"cannot lower without bound catalog target (got {base_tid!r})",
            path="system_facts.target", code="unbound_target",
        )

    source_tag = f"stage0:{plan['plan_id']}"
    spec_id = f"spec/{plan['slug']}/target"
    pool = str(sf.get("default_pool") or "mem0")
    reqs = _build_requirements(base_spec, sf, ic, source_tag, pool)

    tx_val = FREEDOM_TO_TRANSFORMATIONS.get(str(ic.get("freedom")), "UNSET")
    allowed_tx: Any = "UNSET" if tx_val == "UNSET" else {"value": list(tx_val), "status": "proposed", "resolution": "required", "source": source_tag}

    iface = copy.deepcopy(base_spec.get("interface")) if isinstance(base_spec.get("interface"), dict) else {
        "input": {"modality": "text", "resolution": "required"},
        "output": {"modality": "text", "resolution": "required"},
    }
    st_val = ic.get("streaming")
    iface["streaming"] = {"value": st_val, "status": "proposed", "resolution": "required"} if isinstance(st_val, bool) else "UNSET"

    delivery = copy.deepcopy(base_spec.get("delivery")) if isinstance(base_spec.get("delivery"), dict) else {}
    delivery["deliverables"] = [{"item": d, "resolution": "required"} for d in (ic.get("deliverables") or [])]

    title_line = so_security.scrub_text(" ".join(plan["raw_text"].splitlines()[:1]))[:120]
    spec = {
        "kind": "engine_spec", "id": spec_id, "title": title_line, "spec_level": "target",
        "ontology_version": str(base_spec.get("ontology_version") or "0.6.1"),
        "given": copy.deepcopy(base_spec["given"]),
        "boundary": copy.deepcopy(base_spec.get("boundary") or {
            "form": {"value": "service", "status": "proposed"},
            "packaging": {"value": "container", "resolution": "required"},
        }),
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
    doc: dict[str, Any] = {
        "schema": "intent.task-input/1",
        "task_id": plan["slug"],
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
    }
    schema_path = base_onto / "compiler" / "references" / "task-input.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    errs = list(jsonschema.Draft202012Validator(schema).iter_errors(doc))
    if errs:
        raise so_catalog.Stage0ValidationError(f"invalid intent.task-input/1: {errs[0].message}", code="task_input_schema_error")
    return so_security.scrub_host_info(doc)


def _strip_conflicting_spec_id(examples_dir: pathlib.Path, target_id: str) -> None:
    """Remove any existing doc with ``id == target_id`` (including inside multi-document YAML files)."""
    for existing in sorted(examples_dir.rglob("*.yaml")):
        try:
            docs = list(yaml.load_all(existing.read_text(encoding="utf-8"), Loader=so_check._BASE_LOADER))
        except (yaml.YAMLError, OSError):
            continue
        matched = any(isinstance(d, dict) and d.get("id") == target_id for d in docs)
        if not matched:
            continue
        remaining = [d for d in docs if d is not None and not (isinstance(d, dict) and d.get("id") == target_id)]
        if not remaining:
            existing.unlink()
        else:
            existing.write_text(
                yaml.safe_dump_all(remaining, sort_keys=False, allow_unicode=True, width=4096),
                encoding="utf-8", newline="\n",
            )


def materialize_overlay(base_onto: pathlib.Path, overlay_dir: pathlib.Path, spec: dict[str, Any]) -> pathlib.Path:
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
    for sub in ("ontology", "tools", "validation", "examples"):
        src = base_onto / sub
        if src.exists():
            shutil.copytree(src, overlay_dir / sub, dirs_exist_ok=True, ignore=ignore)
    comp_src = base_onto / "compiler"
    if comp_src.is_dir():
        comp_dst = overlay_dir / "compiler"
        comp_dst.mkdir(parents=True, exist_ok=True)
        for item in comp_src.iterdir():
            if item.name in ("examples", "__pycache__"):
                continue
            if item.is_dir():
                shutil.copytree(item, comp_dst / item.name, dirs_exist_ok=True, ignore=ignore)
            elif item.suffix not in (".pyc", ".pyo"):
                shutil.copy2(item, comp_dst / item.name)

    examples_dir = overlay_dir / "examples"
    if examples_dir.is_dir():
        _strip_conflicting_spec_id(examples_dir, spec["id"])

    slug = so_catalog.slugify(spec["id"].removeprefix("spec/").removesuffix("/target"))
    tpath = examples_dir / "specs" / f"{slug}.target.yaml"
    tpath.parent.mkdir(parents=True, exist_ok=True)
    tpath.write_text(so_catalog.dump_yaml(spec), encoding="utf-8", newline="\n")
    return tpath

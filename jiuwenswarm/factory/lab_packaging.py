"""Lab Manager source-to-image packaging, general model-pack transfer, and custody tracking (#127, #135).

Separates the five lifecycle stages cleanly:
  1. source_materialization (sealed handoff verification & durable custody ACK)
  2. compilation            (recipe resolution, native/target compilation, build receipt)
  3. image_assembly         (runnable Test Target: engine + benchmark/profiling/test tools + mounted model pack)
  4. model_readiness        (staged verification OR missing-only /blobs weight transfer with disk headroom check)
  5. runtime_evaluation     (submission to Lab Agent and correlated runtime report receipt)

Build outcomes and runtime outcomes are tracked and returned as separate,
correlated receipts under the same canonical request_id.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import tarfile
import tempfile
import threading
from typing import Any

from .blobstore import BlobStore, hash_file
from .lab_build import BuildError, SPARK_RUNTIME, build_oci_layout, load_recipes
from .lab_compiled_abi import (
    BLUEZONE_NATIVE_CUDA_SERIES,
    BLUEZONE_NATIVE_RECIPE,
    CompiledRuntimeError,
    compiled_profile_name,
    validate_compiled_runtime,
)
from .lab_mailbox import canonical, request_id_for, request_published
from . import release as release_mod
from . import targets as targets_mod

DELIVERY_SCHEMA = "factory.lab-source-delivery/1"
TARGET_BUNDLE_SCHEMA = "factory.lab-target-bundle/1"
PACKAGE_V2_SCHEMA = "factory.lab-package/2"
COMPILED_ENGINE_SCHEMA = "factory.compiled-engine/1"
ASSEMBLY_RECEIPT_SCHEMA = "factory.lab-assembly-receipt/1"
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
WAVE_COMPARISON_EXTENSION = "factory.wave-comparison"
_AMD64_TRANSPORT_BASE = "docker.io/library/debian@sha256:311f7a192fd9a92b165a86b32fa3aae9005b11849bfb1db2d4fd784559ee464f"

# Registered Lab Manager runtime image assembly recipes (executed on compiled_engine.archive).
ASSEMBLY_RECIPES: dict[str, dict[str, Any]] = {
    "llama-spark-runtime": {
        "schema": "factory.lab-assembly-recipe/1",
        "ref": "llama-spark-runtime",
        "runtime_base": SPARK_RUNTIME,
        "install_dir": "/opt/llamacpp",
        "platform": {"os": "linux", "architecture": "arm64"},
        "requires": {"profile": "spark-gb10", "cuda": "13", "sm": "121"},
        "pack_mount": {"role": "pack", "target": "/pack", "readonly": True},
        "tools_mount": {"role": "tools", "target": "/opt/lab-tools", "readonly": True},
    },
    "llama-cpu-runtime": {
        "schema": "factory.lab-assembly-recipe/1",
        "ref": "llama-cpu-runtime",
        "runtime_base": _AMD64_TRANSPORT_BASE,
        "install_dir": "/opt/llamacpp",
        "platform": {"os": "linux", "architecture": "amd64"},
        "requires": {"profile": "cpu-linux"},
        "pack_mount": {"role": "pack", "target": "/pack", "readonly": True},
        "tools_mount": {"role": "tools", "target": "/opt/lab-tools", "readonly": True},
    },
    BLUEZONE_NATIVE_RECIPE: {
        "schema": "factory.lab-assembly-recipe/1",
        "ref": BLUEZONE_NATIVE_RECIPE,
        "runtime_base": _AMD64_TRANSPORT_BASE,
        "install_dir": "/opt/llamacpp",
        "platform": {"os": "linux", "architecture": "amd64"},
        "requires": {
            "profile": "bluezone-sm89", "sm": "89", "execution_mode": "native_x86_64",
            "native_cuda_series": BLUEZONE_NATIVE_CUDA_SERIES,
        },
        "pack_mount": {"role": "pack", "target": "/pack", "readonly": True},
        "tools_mount": {"role": "tools", "target": "/opt/lab-tools", "readonly": True},
    },
}
STAGES = (
    "source_materialization",
    "compilation",
    "image_assembly",
    "model_readiness",
    "runtime_evaluation",
)
# Keep at least 2 GiB safety headroom when transferring weights to a target.
DISK_HEADROOM_BYTES = 2 * (1 << 30)


class DeliveryConflictError(ValueError):
    """Raised when an existing delivery key or request_id receives a different payload."""

    def __init__(self, message: str, *, code: str = "delivery_payload_conflict", details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.details = dict(details or {})
        self.http_status = 409

    def to_dict(self) -> dict:
        return {"error": str(self), "code": self.code, "details": self.details}


class StageError(RuntimeError):
    """Structured failure tied to one explicit packaging/readiness stage."""

    def __init__(self, stage: str, code: str, message: str, *, details: dict | None = None):
        super().__init__(message)
        self.stage = stage
        self.code = code
        self.details = dict(details or {})


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256_canonical(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def recipe_definition(recipe_name: str) -> dict:
    """Resolve a known Lab build recipe (including $FACTORY_LAB_RECIPES) and its canonical SHA-256."""
    recipes = load_recipes()
    spec = recipes.get(recipe_name)
    if spec is None:
        raise StageError(
            "compilation",
            "unknown_build_recipe",
            f"Unknown build recipe {recipe_name!r}; known recipes: {sorted(recipes)}",
            details={"recipe": recipe_name, "known_recipes": sorted(recipes)},
        )
    digest = hashlib.sha256(canonical(spec).encode("utf-8")).hexdigest()
    return {"name": recipe_name, "sha256": digest, "spec": dict(spec)}


def match_staged_model(models: dict, model: dict) -> tuple[str | None, dict | None]:
    """Match a pack by manifest, falling back to a logical ID only for unpinned requests.

    Prefer a readable copy when a worker has several entries for the same pack.
    Return an unready match only to explain why a staged-only request is blocked.
    """
    digest = model.get("pack_manifest_sha256")
    size = model.get("pack_manifest_size")
    name = str(model.get("model_id") or "").strip().lower()
    match = (None, None)
    for mid, entry in models.items():
        if not isinstance(entry, dict):
            continue
        if digest:
            if entry.get("pack_manifest_sha256") != digest:
                continue
            if size is not None and entry.get("pack_manifest_size", size) != size:
                continue
        else:
            aliases = [str(alias).lower() for alias in entry.get("aliases") or []]
            if not name or (mid.lower() != name and name not in aliases):
                continue
        match = (mid, entry)
        if entry.get("ready") is True and entry.get("readable", True) is True:
            break
    return match


def build_model_pack_descriptor(
    *,
    model_id: str,
    pack_manifest_sha256: str | None = None,
    quantization: str | None = None,
    pack_files: list[str | Path] | None = None,
    pack_manifest_path: str | Path | None = None,
    mount_target: str = "/pack",
) -> dict:
    """Build a content-addressed model-pack descriptor supporting staged or transferable weights."""
    members: list[dict[str, Any]] = []
    total_bytes = 0
    local_paths: dict[str, str] = {}

    if pack_manifest_sha256 is not None:
        _check_sha256(pack_manifest_sha256, "model.pack_manifest_sha256")
    if pack_manifest_path:
        mpath = Path(pack_manifest_path).expanduser().resolve()
        raw = mpath.read_bytes()
        msha = hashlib.sha256(raw).hexdigest()
        if pack_manifest_sha256 and pack_manifest_sha256 != msha:
            raise StageError("model_readiness", "model_pack_mismatch",
                             "Model pack manifest differs from the requested SHA-256")
        pack_manifest_sha256 = msha
        local_paths[msha] = str(mpath)
        members = release_mod.pack_manifest_members(json.loads(raw))
        for member in members:
            fpath = mpath.parent / member["name"]
            if fpath.is_file():
                fpath = release_mod.payload_path(fpath, mpath.parent)
                if hash_file(fpath) != (member["sha256"], member["size"]):
                    raise StageError("model_readiness", "model_pack_mismatch",
                                     f"Local model file differs from its manifest: {member['name']}")
                local_paths[member["sha256"]] = str(fpath)
            total_bytes += member["size"]
    elif pack_files:
        for raw in pack_files:
            fpath = Path(raw).expanduser().resolve()
            if not fpath.is_file():
                raise StageError(
                    "image_assembly",
                    "missing_model_pack_file",
                    f"Model pack file does not exist: {fpath}",
                    details={"path": str(fpath)},
                )
            fsha, fsize = hash_file(fpath)
            local_paths[fsha] = str(fpath)
            members.append({
                "name": fpath.name,
                "sha256": fsha,
                "size": fsize,
                "role": "shard",
            })
            total_bytes += fsize
        generated_sha = _sha256_canonical({
            "format": "factory.pack-manifest/1",
            "model_id": model_id,
            "members": members,
        })
        if pack_manifest_sha256 and pack_manifest_sha256 != generated_sha:
            raise StageError("model_readiness", "model_pack_mismatch",
                             "Model files differ from the requested pack. Supply the pinned manifest for an external pack.")
        pack_manifest_sha256 = generated_sha

    delivery_mode = "transfer_blobs" if local_paths else "staged"
    return {
        "model_id": model_id,
        "quantization": quantization,
        "pack_manifest_sha256": pack_manifest_sha256,
        "format": "gguf-split" if len(members) > 1 else "files",
        "first": members[0]["name"] if members else None,
        "members": members,
        "total_bytes": total_bytes,
        "delivery_mode": delivery_mode,
        "mount": {"role": "pack", "target": mount_target, "readonly": True},
        "_local_paths": local_paths,
    }


def assemble_target_bundle(
    *,
    request_id: str,
    candidate_revision: dict,
    compile_result: dict,
    model_pack: dict,
    target_profile: str,
    benchmark_tools: dict | None = None,
    profiling_tools: dict | None = None,
    test_tools: dict | None = None,
    base_image: str | None = None,
    arms: dict | None = None,
    tests: list[dict] | None = None,
) -> dict:
    """Assemble the sealed Test Target bundle for Lab Agent.

    Combines:
      - Inference engine (container image digest/layers + executable)
      - Benchmark testing tools (pinned suite + datasets)
      - Profiling tools (nsys/ncu/telemetry with strict profiled-pass separation)
      - Test tools (harness + parity/determinism checks)
      - Model weights / quantized model (read-only mounted content-addressed pack)
    """
    public_pack = {k: v for k, v in model_pack.items() if not k.startswith("_")}
    engine_section = {
        "image_digest": compile_result.get("image_digest") or compile_result.get("image_id"),
        "manifest_digest": compile_result.get("manifest_digest"),
        "config_digest": compile_result.get("config_digest"),
        "base_image": base_image or compile_result.get("base_image"),
        "executable": {
            "path": compile_result.get("executable_path") or "/opt/llamacpp/llama-server",
            "sha256": compile_result.get("executable_sha256"),
        },
        "platform": compile_result.get("platform") or {"os": "linux", "architecture": "arm64"},
        "requires": compile_result.get("requires") or {"profile": target_profile},
        "recipe": {
            "name": compile_result.get("recipe"),
            "sha256": compile_result.get("recipe_sha256"),
        },
    }
    bench_section = dict(
        {
            "suite": "ifbench",
            "version": "m2-default",
            "datasets": ["pp512_tg32", "gsm8k_sample", "ruler_sample"],
        },
        **(benchmark_tools or {}),
    )
    prof_section = dict(
        {
            "tools": ["nsys"],
            "profiled_pass_separated": True,
            "telemetry_tier": "T1+T2",
        },
        **(profiling_tools or {}),
    )
    test_section = dict(
        {
            "harness": "lab_adapter",
            "checks": ["smoke_gate", "greedy_parity", "exact_prefix_reuse", "memory_budget"],
        },
        **(test_tools or {}),
    )

    container_image_contents = {
        "inference_engine": engine_section,
        "benchmark_testing_tools": bench_section,
        "profiling_tools": prof_section,
        "test_tools": test_section,
    }
    # Deterministic assembled image digest binding engine + tool layers.
    assembled_image_digest = "sha256:" + _sha256_canonical(container_image_contents)
    if engine_section.get("image_digest") is None:
        engine_section["image_digest"] = assembled_image_digest

    bundle = {
        "schema": TARGET_BUNDLE_SCHEMA,
        "request_id": request_id,
        "target_profile": target_profile,
        "candidate_revision": dict(candidate_revision),
        "assembled_image_digest": assembled_image_digest,
        "container_image": container_image_contents,
        "model_pack": public_pack,
        "arms": dict(arms or {}),
        "tests": list(tests or []),
        "provenance": {
            "base_commit": candidate_revision.get("base_commit"),
            "head_tree": candidate_revision.get("head_tree"),
            "patch_sha256": candidate_revision.get("patch_sha256"),
            "recipe": compile_result.get("recipe"),
            "recipe_sha256": compile_result.get("recipe_sha256"),
            "executable_sha256": compile_result.get("executable_sha256"),
            "compile_log_sha256": compile_result.get("compile_log_sha256"),
        },
    }
    bundle["bundle_sha256"] = _sha256_canonical(bundle)
    return bundle


def inspect_custody_transition(
    request_id: str,
    *,
    package: dict | None,
    thread: dict | None,
    readiness: dict | None = None,
    delivery_record: dict | None = None,
    target_id: str | None = None,
) -> dict:
    """Inspect any retained Lab request without Factory recoding (#135).

    Identifies origin, last durable event, target readiness hold (e.g.
    waiting_prep / model_not_staged), and the exact missing next transition.
    """
    origin: dict[str, Any] = {}
    if isinstance(package, dict):
        raw_origin = package.get("origin") or {}
        origin["task_id"] = raw_origin.get("task_id")
        origin["node_id"] = raw_origin.get("node_id")
        origin["candidate_id"] = raw_origin.get("candidate_id")
        ext_run = (
            ((package.get("lab_task") or {}).get("extensions") or {})
            .get("factory.delivery-origin", {})
            .get("run_id")
        )
        origin["run_id"] = raw_origin.get("run_id") or ext_run
        origin["package_id"] = package.get("package_id")
        origin["contract_id"] = (package.get("contract") or {}).get("id")
        origin["contract_sha256"] = (package.get("contract") or {}).get("sha256")

    messages = list((thread or {}).get("messages") or [])
    last_event = None
    if messages:
        last = messages[-1]
        last_event = {
            "id": last.get("id"),
            "type": last.get("type"),
            "sender": last.get("sender"),
            "at": last.get("at"),
        }

    published = bool(thread and request_published(thread))
    state = (thread or {}).get("state") if published else ("staged" if package else "unknown")

    readiness_delivery = (readiness or {}).get("delivery") if isinstance(readiness, dict) and "delivery" in readiness else readiness
    readiness_state = None
    readiness_reason = None
    if isinstance(readiness_delivery, dict):
        readiness_state = readiness_delivery.get("readiness")
        readiness_reason = readiness_delivery.get("reason") or readiness_delivery.get("readiness_reason")
        if readiness_delivery.get("ready") is False and not readiness_state:
            readiness_state = "waiting_prep"

    if state == "unknown":
        missing_next = "package_open (request not found in mailbox)"
    elif state == "staged":
        missing_next = "request (factory publication message not committed)"
    elif state == "requested":
        if readiness_state == "waiting_prep" or readiness_reason:
            missing_next = f"accepted (blocked by target readiness: {readiness_state or 'waiting_prep'} / {readiness_reason or 'unready'})"
        else:
            missing_next = "accepted (waiting for Lab Agent claim)"
    elif state == "accepted":
        missing_next = "progress_or_report (claimed by Lab Agent; execution not reported yet)"
    elif state == "running":
        missing_next = "report (execution in progress)"
    elif state == "cancel_requested":
        missing_next = "cancelled (cancellation requested; awaiting Lab Agent confirmation)"
    else:
        missing_next = None

    return {
        "request_id": request_id,
        "target_id": target_id,
        "origin": origin,
        "published": published,
        "mailbox_state": state,
        "last_durable_event": last_event,
        "message_count": len(messages),
        "readiness": {
            "state": readiness_state,
            "reason": readiness_reason,
            "raw": readiness_delivery,
        },
        "missing_next_transition": missing_next,
        "stages": (delivery_record or {}).get("stages"),
        "build_receipt": (delivery_record or {}).get("build_receipt"),
        "runtime_receipt": (delivery_record or {}).get("runtime_receipt"),
    }


def _empty_stages() -> dict[str, dict[str, Any]]:
    return {
        stage: {
            "status": "pending",
            "started_at": None,
            "ended_at": None,
            "error_code": None,
            "error": None,
            "details": {},
        }
        for stage in STAGES
    }


class SourceDeliveryPipeline:
    """Durable Lab Manager coordinator for source-only compilation, target assembly, and model transfer."""

    def __init__(self, state_path: Path):
        self.state_path = Path(state_path)
        self._lock = threading.RLock()
        self._deliveries: dict[str, dict] = {}      # request_id -> delivery record
        self._key_to_req: dict[str, str] = {}       # "{task_id}\0{delivery_key}" -> request_id
        self._load()

    def _load(self):
        if not self.state_path.is_file():
            return
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(data, dict):
            self._deliveries = dict(data.get("deliveries") or {})
            self._key_to_req = dict(data.get("key_to_req") or {})

    def _save(self):
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(
                {
                    "schema": DELIVERY_SCHEMA,
                    "deliveries": self._deliveries,
                    "key_to_req": self._key_to_req,
                },
                indent=2,
                sort_keys=True,
            ) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, self.state_path)

    def get(self, request_id: str) -> dict | None:
        with self._lock:
            rec = self._deliveries.get(request_id)
            return json.loads(json.dumps(rec)) if rec is not None else None

    def list_deliveries(self, *, task_id: str | None = None, run_id: str | None = None) -> list[dict]:
        with self._lock:
            rows = list(self._deliveries.values())
        if task_id:
            rows = [r for r in rows if r.get("task_id") == task_id]
        if run_id:
            rows = [r for r in rows if r.get("run_id") == run_id]
        return [json.loads(json.dumps(r)) for r in sorted(rows, key=lambda r: r.get("created_at") or "")]

    def _mark_stage(
        self,
        request_id: str,
        stage: str,
        status: str,
        *,
        details: dict | None = None,
        error_code: str | None = None,
        error: str | None = None,
    ):
        now = _utc_now()
        with self._lock:
            rec = self._deliveries[request_id]
            st = rec["stages"][stage]
            if st["started_at"] is None:
                st["started_at"] = now
            st["status"] = status
            if status in ("completed", "failed", "blocked"):
                st["ended_at"] = now
            if details:
                st["details"].update(details)
            st["error_code"] = error_code
            st["error"] = error
            rec["current_stage"] = stage
            rec["updated_at"] = now
            self._save()

    def accept_source_handoff(self, handoff: dict) -> dict:
        """Stage 1: Verify sealed source handoff and return durable custody receipt (#75/#127).

        Retrying the exact same handoff returns the original request_id and custody receipt.
        A different payload under the same (task_id, delivery_key) raises DeliveryConflictError (409).
        """
        task_id = str(handoff.get("task_id") or "").strip()
        delivery_key = str(handoff.get("delivery_key") or handoff.get("idem_key") or "").strip()
        if not task_id or not delivery_key:
            raise ValueError("Source handoff requires task_id and delivery_key (or idem_key)")

        source = dict(handoff.get("source") or {})
        base_commit = str(source.get("base_commit") or handoff.get("base_commit") or "").strip()
        head_tree = str(source.get("head_tree") or handoff.get("head_tree") or "").strip()
        recipe = str(source.get("recipe") or handoff.get("recipe") or "llama-server-cuda-sm121").strip()
        patch_sha256 = source.get("patch_sha256") or handoff.get("patch_sha256")
        bundle_sha256 = source.get("bundle_sha256") or handoff.get("source_bundle_sha256")
        if not base_commit or not head_tree:
            raise ValueError("Source handoff requires exact base_commit and head_tree")

        model = dict(handoff.get("model") or {})
        target_profile = str(handoff.get("target_profile") or handoff.get("lab_profile") or "spark-gb10")
        contract = dict(handoff.get("contract") or {})
        canonical_payload = {
            "task_id": task_id,
            "node_id": handoff.get("node_id"),
            "run_id": handoff.get("run_id"),
            "candidate_id": handoff.get("candidate_id"),
            "role": handoff.get("role") or "candidate",
            "delivery_key": delivery_key,
            "source": {
                "base_commit": base_commit,
                "head_tree": head_tree,
                "patch_sha256": patch_sha256,
                "bundle_sha256": bundle_sha256,
                "recipe": recipe,
                "flags": list(source.get("flags") or []),
            },
            "target_profile": target_profile,
            "model": {
                "id": model.get("id") or model.get("name"),
                "quantization": model.get("quantization"),
                "pack_manifest_sha256": model.get("pack_manifest_sha256"),
            },
            "contract": {
                "id": contract.get("id"),
                "sha256": contract.get("sha256"),
            },
            "arms": handoff.get("arms") or {},
            "tests": handoff.get("tests") or [],
        }
        payload_sha256 = _sha256_canonical(canonical_payload)
        package_id = str(handoff.get("package_id") or ("labpkg-" + payload_sha256[:32]))
        request_id = str(handoff.get("request_id") or request_id_for(task_id, package_id, delivery_key))
        composite_key = f"{task_id}\0{delivery_key}"

        with self._lock:
            existing_req_id = self._key_to_req.get(composite_key)
            if existing_req_id is not None:
                existing = self._deliveries[existing_req_id]
                if existing["payload_sha256"] != payload_sha256 or (
                    handoff.get("request_id") and str(handoff["request_id"]) != existing_req_id
                ):
                    raise DeliveryConflictError(
                        f"Delivery key {delivery_key!r} for task {task_id!r} already bound to a different payload",
                        details={
                            "task_id": task_id,
                            "delivery_key": delivery_key,
                            "existing_request_id": existing_req_id,
                            "existing_payload_sha256": existing["payload_sha256"],
                            "incoming_payload_sha256": payload_sha256,
                        },
                    )
                return {
                    "reused": True,
                    "request_id": existing_req_id,
                    "custody_receipt": dict(existing["custody_receipt"]),
                    "delivery": json.loads(json.dumps(existing)),
                }

            if request_id in self._deliveries:
                existing = self._deliveries[request_id]
                if existing["payload_sha256"] != payload_sha256:
                    raise DeliveryConflictError(
                        f"Request {request_id!r} already bound to a different payload",
                        details={
                            "request_id": request_id,
                            "existing_payload_sha256": existing["payload_sha256"],
                            "incoming_payload_sha256": payload_sha256,
                        },
                    )
                return {
                    "reused": True,
                    "request_id": request_id,
                    "custody_receipt": dict(existing["custody_receipt"]),
                    "delivery": json.loads(json.dumps(existing)),
                }

            now = _utc_now()
            candidate_revision = {
                "base_commit": base_commit,
                "head_tree": head_tree,
                "patch_sha256": patch_sha256,
                "bundle_sha256": bundle_sha256,
                "recipe": recipe,
            }
            custody_receipt = {
                "schema": "factory.lab-custody-receipt/1",
                "request_id": request_id,
                "package_id": package_id,
                "payload_sha256": payload_sha256,
                "task_id": task_id,
                "node_id": handoff.get("node_id"),
                "run_id": handoff.get("run_id"),
                "candidate_id": handoff.get("candidate_id"),
                "role": handoff.get("role") or "candidate",
                "delivery_key": delivery_key,
                "candidate_revision": candidate_revision,
                "acknowledged_at": now,
            }
            stages = _empty_stages()
            stages["source_materialization"].update({
                "status": "completed",
                "started_at": now,
                "ended_at": now,
                "details": {
                    "package_id": package_id,
                    "payload_sha256": payload_sha256,
                    "base_commit": base_commit,
                    "head_tree": head_tree,
                    "recipe": recipe,
                },
            })
            record = {
                "schema": DELIVERY_SCHEMA,
                "request_id": request_id,
                "package_id": package_id,
                "payload_sha256": payload_sha256,
                "task_id": task_id,
                "node_id": handoff.get("node_id"),
                "run_id": handoff.get("run_id"),
                "candidate_id": handoff.get("candidate_id"),
                "role": handoff.get("role") or "candidate",
                "delivery_key": delivery_key,
                "target_profile": target_profile,
                "team_id": handoff.get("team_id"),
                "requested_target_id": handoff.get("target_id"),
                "target_id": None,
                "candidate_revision": candidate_revision,
                "model": dict(model),
                "contract": dict(contract),
                "arms": dict(handoff.get("arms") or {}),
                "tests": list(handoff.get("tests") or []),
                "created_at": now,
                "updated_at": now,
                "current_stage": "source_materialization",
                "custody_receipt": custody_receipt,
                "stages": stages,
                "build_receipt": None,
                "target_bundle": None,
                "runtime_receipt": None,
            }
            self._deliveries[request_id] = record
            self._key_to_req[composite_key] = request_id
            self._save()
            return {
                "reused": False,
                "request_id": request_id,
                "custody_receipt": dict(custody_receipt),
                "delivery": json.loads(json.dumps(record)),
            }

    def bind_source_target(self, request_id: str, target_id: str) -> str:
        """Give concurrent retries the first eligible worker bound to the source delivery."""
        with self._lock:
            bound = self._deliveries[request_id].get("target_id")
            if bound:
                return bound
            self.set_target_binding(request_id, target_id)
            return target_id

    def record_model_blocked(self, request_id: str, code: str, reason: str) -> None:
        """Keep a failed preflight visible in the source delivery readback."""
        with self._lock:
            stage = self._deliveries[request_id]["stages"]["model_readiness"]
            if stage["status"] in ("pending", "blocked"):
                self._mark_stage(request_id, "model_readiness", "blocked", error_code=code, error=reason)

    def run_compilation_and_assembly(
        self,
        request_id: str,
        *,
        compiler_fn,
        model_pack: dict,
        benchmark_tools: dict | None = None,
        profiling_tools: dict | None = None,
        test_tools: dict | None = None,
        base_image: str | None = None,
    ) -> dict:
        """Stages 2 & 3: Compile source revision under resolved recipe and assemble runnable Test Target."""
        rec = self.get(request_id)
        if rec is None:
            raise ValueError(f"Unknown delivery request {request_id!r}")

        # Idempotent reuse if already compiled & assembled cleanly.
        if (
            rec["stages"]["compilation"]["status"] == "completed"
            and rec["stages"]["image_assembly"]["status"] == "completed"
            and rec.get("build_receipt")
            and rec.get("target_bundle")
        ):
            return {
                "reused": True,
                "request_id": request_id,
                "build_receipt": rec["build_receipt"],
                "target_bundle": rec["target_bundle"],
            }

        rev = rec["candidate_revision"]
        recipe_name = rev["recipe"]
        self._mark_stage(request_id, "compilation", "running", details={"recipe": recipe_name})
        try:
            resolved_recipe = recipe_definition(recipe_name)
            raw_compile = compiler_fn(rec, resolved_recipe)
            if not isinstance(raw_compile, dict) or not raw_compile.get("executable_sha256"):
                raise StageError(
                    "compilation",
                    "invalid_compile_output",
                    "Compiler did not produce executable_sha256",
                )
            compile_result = dict(raw_compile)
            compile_result.setdefault("recipe", resolved_recipe["name"])
            compile_result.setdefault("recipe_sha256", resolved_recipe["sha256"])
            compile_result.setdefault("base_commit", rev["base_commit"])
            compile_result.setdefault("head_tree", rev["head_tree"])
            self._mark_stage(
                request_id,
                "compilation",
                "completed",
                details={
                    "recipe": compile_result["recipe"],
                    "recipe_sha256": compile_result["recipe_sha256"],
                    "executable_sha256": compile_result["executable_sha256"],
                    "compile_log_sha256": compile_result.get("compile_log_sha256"),
                    "warm": compile_result.get("warm"),
                    "seconds": compile_result.get("seconds"),
                },
            )
        except StageError as exc:
            self._mark_stage(request_id, exc.stage, "failed", error_code=exc.code, error=str(exc), details=exc.details)
            raise
        except Exception as exc:
            self._mark_stage(request_id, "compilation", "failed", error_code="compilation_failed", error=str(exc))
            raise StageError("compilation", "compilation_failed", str(exc)) from exc

        # Stage 3: Image / Test Target assembly (engine + benchmark/profiling/test tools + model pack ref).
        self._mark_stage(request_id, "image_assembly", "running")
        try:
            bundle = assemble_target_bundle(
                request_id=request_id,
                candidate_revision=rev,
                compile_result=compile_result,
                model_pack=model_pack,
                target_profile=rec["target_profile"],
                benchmark_tools=benchmark_tools,
                profiling_tools=profiling_tools,
                test_tools=test_tools,
                base_image=base_image,
                arms=rec.get("arms"),
                tests=rec.get("tests"),
            )
            build_receipt = {
                "schema": "factory.lab-build-receipt/1",
                "request_id": request_id,
                "task_id": rec["task_id"],
                "run_id": rec.get("run_id"),
                "candidate_id": rec.get("candidate_id"),
                "candidate_revision": rev,
                "recipe": compile_result["recipe"],
                "recipe_sha256": compile_result["recipe_sha256"],
                "executable_sha256": compile_result["executable_sha256"],
                "compile_log_sha256": compile_result.get("compile_log_sha256"),
                "image_digest": bundle["assembled_image_digest"],
                "bundle_sha256": bundle["bundle_sha256"],
                "completed_at": _utc_now(),
            }
            with self._lock:
                self._deliveries[request_id]["build_receipt"] = build_receipt
                self._deliveries[request_id]["target_bundle"] = bundle
                self._save()
            self._mark_stage(
                request_id,
                "image_assembly",
                "completed",
                details={
                    "image_digest": bundle["assembled_image_digest"],
                    "bundle_sha256": bundle["bundle_sha256"],
                    "model_delivery_mode": bundle["model_pack"].get("delivery_mode"),
                    "benchmark_suite": bundle["container_image"]["benchmark_testing_tools"].get("suite"),
                    "profiling_tools": bundle["container_image"]["profiling_tools"].get("tools"),
                },
            )
            return {
                "reused": False,
                "request_id": request_id,
                "build_receipt": build_receipt,
                "target_bundle": bundle,
            }
        except StageError as exc:
            self._mark_stage(request_id, exc.stage, "failed", error_code=exc.code, error=str(exc), details=exc.details)
            raise
        except Exception as exc:
            self._mark_stage(request_id, "image_assembly", "failed", error_code="image_assembly_failed", error=str(exc))
            raise StageError("image_assembly", "image_assembly_failed", str(exc)) from exc

    def ensure_model_readiness(
        self,
        request_id: str,
        *,
        model_pack: dict,
        target_capabilities: dict,
        transfer_fn=None,
    ) -> dict:
        """Stage 4: Verify staged model on target OR transfer missing model pack blobs.

        Supports both:
          - Fast path: model already staged on target (matches pack_manifest_sha256 or model_id)
          - General path: user selected a new/quantized model -> verify target disk headroom
            and transfer only missing shards via transfer_fn(request_id, members, local_paths)
        """
        self._mark_stage(request_id, "model_readiness", "running", details={
            "model_id": model_pack.get("model_id"),
            "pack_manifest_sha256": model_pack.get("pack_manifest_sha256"),
        })
        models_map = target_capabilities.get("models") if isinstance(target_capabilities, dict) else None
        wanted_sha = model_pack.get("pack_manifest_sha256")
        if isinstance(models_map, dict):
            mid, entry = match_staged_model(models_map, model_pack)
            if entry and entry.get("ready") is True and entry.get("readable", True) is True:
                result = {
                    "ready": True,
                    "mode": "staged",
                    "matched_model_id": mid,
                    "pack_manifest_sha256": entry.get("pack_manifest_sha256"),
                    "transferred_bytes": 0,
                    "uploaded_shards": 0,
                }
                self._mark_stage(request_id, "model_readiness", "completed", details=result)
                return result

        # Not staged on target -> attempt general-purpose missing-only weight transfer if local files exist.
        local_paths = model_pack.get("_local_paths") or {}
        members = model_pack.get("members") or []
        if local_paths and members and transfer_fn is not None:
            total_bytes = int(model_pack.get("total_bytes") or 0)
            disk_free = target_capabilities.get("disk_free_bytes") if isinstance(target_capabilities, dict) else None
            if isinstance(disk_free, int) and disk_free < total_bytes + DISK_HEADROOM_BYTES:
                err = StageError(
                    "model_readiness",
                    "insufficient_target_disk",
                    f"Target has {disk_free} bytes free, needs at least {total_bytes + DISK_HEADROOM_BYTES} bytes for model pack",
                    details={"disk_free_bytes": disk_free, "required_bytes": total_bytes + DISK_HEADROOM_BYTES},
                )
                self._mark_stage(request_id, "model_readiness", "failed", error_code=err.code, error=str(err), details=err.details)
                raise err
            try:
                transfer_stats = transfer_fn(request_id, members, local_paths)
            except StageError as exc:
                self._mark_stage(request_id, "model_readiness", "blocked", error_code=exc.code,
                                 error=str(exc), details=exc.details)
                raise
            result = {
                "ready": True,
                "mode": "transferred_blobs",
                "pack_manifest_sha256": wanted_sha,
                **dict(transfer_stats or {}),
            }
            self._mark_stage(request_id, "model_readiness", "completed", details=result)
            return result

        err = StageError(
            "model_readiness",
            "model_not_staged",
            f"Requested model {model_pack.get('model_id')!r} (pack={wanted_sha}) is not staged on target and no transferable pack files were supplied",
            details={
                "model_id": model_pack.get("model_id"),
                "pack_manifest_sha256": wanted_sha,
            },
        )
        self._mark_stage(request_id, "model_readiness", "blocked", error_code=err.code, error=str(err), details=err.details)
        raise err

    def record_cached_model_readiness(self, request_id: str, *, pack_manifest_sha256: str, shard_count: int) -> dict:
        """Record a target mailbox hit after the Manager verifies the sealed pack's blobs."""
        result = {
            "ready": True,
            "mode": "staged",
            "pack_manifest_sha256": pack_manifest_sha256,
            "transferred_bytes": 0,
            "uploaded_shards": 0,
            "reused_shards": shard_count,
        }
        with self._lock:
            stage = self._deliveries[request_id]["stages"]["model_readiness"]
            if (stage["status"] == "completed" and stage["details"].get("ready")
                    and stage["details"].get("pack_manifest_sha256") == pack_manifest_sha256):
                return dict(stage["details"])
            self._mark_stage(request_id, "model_readiness", "completed", details=result)
            return result

    def record_runtime_dispatch(
        self, request_id: str, *, target_id: str, mailbox_request_id: str | None = None, fenced_targets=(),
    ):
        """Move a running delivery only after the prior worker confirmed closure before claim."""
        with self._lock:
            delivery = self._deliveries[request_id]
            stage = delivery["stages"]["runtime_evaluation"]
            if stage["status"] not in ("pending", "running"):
                return
            if delivery.get("agent_request_id") and delivery["agent_request_id"] != mailbox_request_id:
                raise DeliveryConflictError("Dispatch does not match the assembled Agent request")
            if stage["status"] == "running":
                details = stage["details"]
                if details["target_id"] == target_id:
                    return
                if (details["target_id"] not in fenced_targets or target_id in fenced_targets
                        or not mailbox_request_id or details["mailbox_request_id"] != mailbox_request_id):
                    raise DeliveryConflictError("Prior runtime dispatch has not been released")
            delivery["target_id"] = target_id
            self._mark_stage(
                request_id,
                "runtime_evaluation",
                "running",
                details={"target_id": target_id, "mailbox_request_id": mailbox_request_id or request_id},
            )

    def record_runtime_outcome(
        self,
        request_id: str,
        *,
        report_sha256: str | None,
        outcome: str,
        valid: bool,
        verdict: str | None = None,
        summary: str | None = None,
        problems: list[str] | None = None,
    ) -> dict:
        """Stage 5: Store correlated runtime outcome separately from build receipt (#127)."""
        rec = self.get(request_id)
        if rec is None:
            raise ValueError(f"Unknown delivery request {request_id!r}")
        asm = rec.get("assembly_receipt") or {}
        runtime_receipt = {
            "schema": "factory.lab-runtime-receipt/1",
            "request_id": request_id,
            "agent_request_id": rec.get("agent_request_id") or asm.get("agent_request_id"),
            "task_id": rec["task_id"],
            "run_id": rec.get("run_id"),
            "candidate_id": rec.get("candidate_id"),
            "engine_id": rec.get("engine_id"),
            "build_image_digest": (rec.get("build_receipt") or {}).get("image_digest") or asm.get("image_digest"),
            "release_digest": asm.get("release_digest"),
            "report_sha256": report_sha256,
            "outcome": outcome,
            "valid": bool(valid),
            "verdict": verdict,
            "summary": summary,
            "problems": list(problems or []),
            "completed_at": _utc_now(),
        }
        stage_status = "completed" if (valid and outcome == "completed") else "failed"
        with self._lock:
            self._deliveries[request_id]["runtime_receipt"] = runtime_receipt
            self._save()
        self._mark_stage(
            request_id,
            "runtime_evaluation",
            stage_status,
            details={
                "report_sha256": report_sha256,
                "outcome": outcome,
                "valid": bool(valid),
                "verdict": verdict,
            },
            error_code=None if stage_status == "completed" else "runtime_evaluation_failed",
            error=None if stage_status == "completed" else (summary or "; ".join(problems or [])),
        )
        return runtime_receipt

    def accept_v2_compiled_package(
        self,
        package: dict,
        *,
        delivery_key: str | None = None,
        request_id: str | None = None,
    ) -> dict:
        """Accept a factory.lab-package/2 compiled-engine package and return durable custody ACK.

        Does NOT mark source_materialization or compilation completed until the declared
        archive and builder_receipt blobs have actually arrived and been verified.
        """
        parsed = validate_lab_package_v2(package)
        task_id = parsed["origin"]["task_id"]
        pkg_id = parsed["package_id"]
        key = str(delivery_key or pkg_id)
        payload_sha = _sha256_canonical(package)
        req_id = str(request_id or request_id_for(task_id, pkg_id, key))
        composite_key = f"{task_id}\0{key}"

        with self._lock:
            existing_req_id = self._key_to_req.get(composite_key)
            if existing_req_id is not None:
                existing = self._deliveries[existing_req_id]
                if existing["payload_sha256"] != payload_sha or (
                    request_id is not None and str(request_id) != existing_req_id
                ):
                    raise DeliveryConflictError(
                        f"Delivery key {key!r} for task {task_id!r} already bound to a different v2 package",
                        details={
                            "task_id": task_id,
                            "delivery_key": key,
                            "existing_request_id": existing_req_id,
                            "incoming_request_id": req_id,
                            "existing_payload_sha256": existing["payload_sha256"],
                            "incoming_payload_sha256": payload_sha,
                        },
                    )
                return {
                    "reused": True,
                    "request_id": existing_req_id,
                    "engine_id": existing.get("engine_id") or parsed["engine_id"],
                    "custody_receipt": dict(existing["custody_receipt"]),
                    "delivery": json.loads(json.dumps(existing)),
                }

            if req_id in self._deliveries:
                existing = self._deliveries[req_id]
                if existing["payload_sha256"] != payload_sha:
                    raise DeliveryConflictError(
                        f"Request {req_id!r} is already bound to a different v2 package payload",
                        details={
                            "request_id": req_id,
                            "task_id": existing.get("task_id"),
                            "existing_delivery_key": existing.get("delivery_key"),
                            "incoming_delivery_key": key,
                            "existing_package_id": existing.get("package_id"),
                            "incoming_package_id": pkg_id,
                            "existing_payload_sha256": existing["payload_sha256"],
                            "incoming_payload_sha256": payload_sha,
                        },
                    )
                return {
                    "reused": True,
                    "request_id": req_id,
                    "engine_id": existing.get("engine_id") or parsed["engine_id"],
                    "custody_receipt": dict(existing["custody_receipt"]),
                    "delivery": json.loads(json.dumps(existing)),
                }

            now = _utc_now()
            custody_receipt = {
                "schema": "factory.lab-custody-receipt/1",
                "package_schema": PACKAGE_V2_SCHEMA,
                "request_id": req_id,
                "package_id": pkg_id,
                "payload_sha256": payload_sha,
                "engine_id": parsed["engine_id"],
                "task_id": task_id,
                "node_id": parsed["origin"].get("node_id"),
                "run_id": parsed["origin"].get("run_id"),
                "candidate_id": parsed["origin"].get("candidate_id"),
                "arm_id": parsed["arm"]["id"],
                "role": parsed["role"],
                "delivery_key": key,
                "acknowledged_at": now,
            }
            stages = _empty_stages()
            stages["source_materialization"].update({
                "status": "awaiting_blobs",
                "started_at": now,
                "details": {
                    "package_schema": PACKAGE_V2_SCHEMA,
                    "package_id": pkg_id,
                    "engine_id": parsed["engine_id"],
                    "archive_sha256": parsed["compiled_engine"]["archive"]["sha256"],
                    "archive_size": parsed["compiled_engine"]["archive"]["size"],
                    "builder_receipt_sha256": parsed["compiled_engine"]["builder_receipt"]["sha256"],
                    "builder_receipt_size": parsed["compiled_engine"]["builder_receipt"]["size"],
                    "pack_manifest_sha256": parsed["model"]["pack_manifest_sha256"],
                    "pack_manifest_size": parsed["model"]["pack_manifest_size"],
                },
            })
            stages["compilation"].update({
                "status": "pending",
                "details": {
                    "compiled_by": "scheduler_builder",
                    "engine_id": parsed["engine_id"],
                    "builder_receipt_sha256": parsed["compiled_engine"]["builder_receipt"]["sha256"],
                    "builder_receipt_size": parsed["compiled_engine"]["builder_receipt"]["size"],
                },
            })
            record = {
                "schema": DELIVERY_SCHEMA,
                "package_schema": PACKAGE_V2_SCHEMA,
                "request_id": req_id,
                "package_id": pkg_id,
                "payload_sha256": payload_sha,
                "engine_id": parsed["engine_id"],
                "task_id": task_id,
                "node_id": parsed["origin"].get("node_id"),
                "run_id": parsed["origin"].get("run_id"),
                "candidate_id": parsed["origin"].get("candidate_id"),
                "lab_task_id": parsed["lab_task_id"],
                "purpose": parsed["purpose"],
                "role": parsed["role"],
                "delivery_key": key,
                "target_profile": parsed["lab_profile"],
                "target_id": None,
                "agent_request_id": None,
                "candidate_revision": {"engine_id": parsed["engine_id"], "candidate_id": parsed["origin"].get("candidate_id")},
                "compiled_engine": parsed["compiled_engine"],
                "assembly_recipe": parsed["assembly_recipe"],
                "model": parsed["model"],
                "contract": {
                    "id": parsed["contract"]["id"],
                    "sha256": parsed["contract"]["sha256"],
                    "document": parsed["contract"]["document"],
                },
                "arm": parsed["arm"],
                "tests": parsed["tests"],
                "extensions": parsed["extensions"],
                "created_at": now,
                "updated_at": now,
                "current_stage": "source_materialization",
                "custody_receipt": custody_receipt,
                "stages": stages,
                "build_receipt": None,
                "assembly_receipt": None,
                "target_bundle": None,
                "runtime_receipt": None,
            }
            self._deliveries[req_id] = record
            self._key_to_req[composite_key] = req_id
            self._save()
            return {
                "reused": False,
                "request_id": req_id,
                "engine_id": parsed["engine_id"],
                "custody_receipt": dict(custody_receipt),
                "delivery": json.loads(json.dumps(record)),
            }

    def set_target_binding(self, request_id: str, target_id: str, *, agent_request_id: str | None = None):
        with self._lock:
            rec = self._deliveries.get(request_id)
            if rec is None:
                return
            rec["target_id"] = target_id
            if agent_request_id is not None:
                rec["agent_request_id"] = agent_request_id
            rec["updated_at"] = _utc_now()
            self._save()

    def assemble_v2_package(
        self,
        request_id: str,
        *,
        archive_path: str | Path,
        builder_receipt_path: str | Path,
        pack_manifest_path: str | Path | None = None,
        pack_manifest_bytes: bytes | None = None,
        authorized_recipe_doc: dict | None = None,
        local_shard_paths: dict[str, str] | None = None,
        oci_output_dir: str | Path | None = None,
        on_release_built=None,
    ) -> dict:
        """Verify uploaded archive/builder_receipt/pack_manifest, advance custody stages, and build a real loadable OCI image."""
        rec = self.get(request_id)
        if rec is None:
            raise ValueError(f"Unknown v2 delivery request {request_id!r}")
        if rec.get("assembly_receipt") and rec["stages"]["image_assembly"]["status"] == "completed":
            receipt = rec["assembly_receipt"]
            if not receipt.get("runtime_base"):
                raise StageError("image_assembly", "legacy_runtime_assembly",
                                 "The historical receipt has no verified runtime base. Submit a new delivery key to assemble this package.")
            return {
                "reused": True,
                "request_id": request_id,
                "assembly_receipt": receipt,
                "target_bundle": rec["target_bundle"],
                "model_pack": {**rec["target_bundle"]["model_pack"], "_local_paths": dict(local_shard_paths or {})},
                "release_digest": receipt.get("release_digest"),
                "agent_request_id": rec.get("agent_request_id"),
            }

        try:
            ce = rec["compiled_engine"]
            # 1. Verify builder_receipt exact digest and size (marks compilation verified).
            br_path = Path(builder_receipt_path).expanduser().resolve()
            if not br_path.is_file():
                raise StageError("source_materialization", "missing_builder_receipt", f"Builder receipt not found: {br_path}")
            br_sha, br_size = hash_file(br_path)
            if br_sha != ce["builder_receipt"]["sha256"] or br_size != int(ce["builder_receipt"]["size"]):
                raise StageError(
                    "compilation",
                    "builder_receipt_digest_mismatch",
                    "Builder receipt digest or size does not match package",
                    details={"expected": ce["builder_receipt"], "actual": {"sha256": br_sha, "size": br_size}},
                )
            try:
                builder_receipt_doc = json.loads(br_path.read_text(encoding="utf-8"))
            except ValueError as exc:
                raise StageError("compilation", "invalid_builder_receipt", "Builder receipt must be JSON") from exc

            # 2. Verify compiled_engine.archive binary tarball & factory.compiled-engine/1 manifest.json.
            verified_archive = verify_compiled_engine_archive(
                archive_path,
                expected_sha256=ce["archive"]["sha256"],
                expected_size=int(ce["archive"]["size"]),
            )
            if rec["target_profile"] == "x86-64-cpu":
                manifest = verified_archive["manifest"]
                executable = verified_archive["executable"]
                if (manifest.get("target"), manifest.get("platform"), PurePosixPath(executable["path"]).name) != (
                    "x86-64-cpu", "linux/amd64", "llama-server"
                ) or executable["sha256"] != (builder_receipt_doc.get("executable") or {}).get("sha256"):
                    raise StageError("compilation", "native_executable_mismatch",
                                     "The compiled x86-64 executable differs from its target or Builder receipt")
            self._mark_stage(
                request_id,
                "source_materialization",
                "completed",
                details={
                    "package_schema": PACKAGE_V2_SCHEMA,
                    "package_id": rec["package_id"],
                    "engine_id": rec["engine_id"],
                    "archive_sha256": verified_archive["archive_sha256"],
                    "archive_size": verified_archive["archive_size"],
                    "builder_receipt_sha256": br_sha,
                    "builder_receipt_size": br_size,
                    "verified": True,
                },
            )
            recipe_ref = rec["assembly_recipe"]["ref"]
            recipe_sha = rec["assembly_recipe"]["sha256"]
            resolved_recipe = assembly_recipe_definition(
                recipe_ref,
                expected_sha256=recipe_sha,
                authorized_recipe_doc=authorized_recipe_doc,
            )
            if recipe_ref == BLUEZONE_NATIVE_RECIPE:
                comparison = _wave_comparison(rec) or {}
                if not comparison.get("screening_stage") and _native_paired_fixture(rec) is None:
                    raise StageError("image_assembly", "native_recipe_requires_stage1",
                                     "The Bluezone native transport recipe requires a screening contract")
            try:
                validate_compiled_runtime(verified_archive, builder_receipt_doc, resolved_recipe,
                                          rec["target_profile"], archive_path)
            except CompiledRuntimeError as exc:
                raise StageError("compilation", exc.code, str(exc), details=exc.details) from exc

            self._mark_stage(
                request_id,
                "compilation",
                "completed",
                details={
                    "compiled_by": "scheduler_builder",
                    "engine_id": rec["engine_id"],
                    "builder_receipt_sha256": br_sha,
                    "builder_receipt_size": br_size,
                    "executable": verified_archive["executable"],
                    "verified": True,
                },
            )

            self._mark_stage(request_id, "image_assembly", "running")

            # 4. Verify factory.pack-manifest/1 first (if bytes/path supplied) so Lab Manager
            #    authorizes and negotiates only missing blobs using manifest digests & sizes.
            model_spec = rec["model"]
            verified_pack: dict[str, Any] = {
                "model_id": model_spec.get("id") or model_spec.get("name") or model_spec["pack_manifest_sha256"][:16],
                "pack_manifest_sha256": model_spec["pack_manifest_sha256"],
                "pack_manifest_size": model_spec.get("pack_manifest_size"),
                "source_ref": model_spec.get("source_ref"),
                "format": "files",
                "first": None,
                "members": [],
                "total_bytes": 0,
                "delivery_mode": "staged",
                "mount": resolved_recipe["spec"].get("pack_mount") or {"role": "pack", "target": "/pack", "readonly": True},
                "_local_paths": dict(local_shard_paths or {}),
            }
            if pack_manifest_path is not None or pack_manifest_bytes is not None:
                manifest_info = verify_pack_manifest_blob(
                    pack_manifest_path if pack_manifest_path is not None else pack_manifest_bytes,
                    expected_sha256=model_spec["pack_manifest_sha256"],
                    expected_size=model_spec.get("pack_manifest_size"),
                )
                verified_pack.update({
                    "model_id": manifest_info.get("model_id") or verified_pack["model_id"],
                    "format": manifest_info["format"],
                    "first": manifest_info["first"],
                    "members": manifest_info["members"],
                    "total_bytes": manifest_info["total_bytes"],
                })
                if pack_manifest_path is not None:
                    verified_pack["_local_paths"].setdefault(
                        model_spec["pack_manifest_sha256"], str(Path(pack_manifest_path).expanduser().resolve())
                    )
                if verified_pack["_local_paths"]:
                    verified_pack["delivery_mode"] = "transfer_blobs"

            # 5. Build a REAL loadable OCI Image Layout from the verified archive and recipe.
            pinned_benchmarks = [
                {"test_id": t["id"], "profiled": bool(t.get("profiled", False)),
                 "benchmark": t.get("benchmark"), "workload": t.get("workload"), "repeats": t.get("repeats")}
                for t in (rec.get("tests") or [])
            ]
            has_profiled_pass = any(bool(t.get("profiled")) for t in (rec.get("tests") or []))
            oci_root = Path(oci_output_dir) if oci_output_dir is not None else (self.state_path.parent / "oci-images" / request_id)
            oci_built = build_oci_image_from_archive(
                archive_path=archive_path,
                verified_archive=verified_archive,
                resolved_recipe=resolved_recipe,
                output_dir=oci_root,
                pinned_tools=pinned_benchmarks,
                target_profile=rec["target_profile"],
            )
            container_entrypoint = oci_built["container_entrypoint"]
            engine_sec = oci_built["engine_section"]
            oci_sources = oci_built["sources"]
            image_digest = engine_sec["manifest"]["digest"]

            # Build real M2 factory.release/1 document bound to the real OCI engine, pack, launch, contract.
            pack_sec = None
            if verified_pack["members"] and verified_pack["first"]:
                pack_sec = {
                    "format": verified_pack["format"],
                    "first": verified_pack["first"],
                    "bytes": int(verified_pack["total_bytes"]),
                    "members": verified_pack["members"],
                }
                if verified_pack.get("pack_manifest_sha256") and verified_pack.get("pack_manifest_size"):
                    pack_sec["manifest"] = {
                        "name": "pack-manifest.json",
                        "sha256": verified_pack["pack_manifest_sha256"],
                        "size": int(verified_pack["pack_manifest_size"]),
                    }
            arm = rec["arm"]
            pack_mount = resolved_recipe["spec"].get("pack_mount") or {"role": "pack", "target": "/pack", "readonly": True}
            launch_arms = {
                arm["id"]: {
                    "argv": list(arm.get("args") or []),
                    "env": dict(arm.get("env") or {}),
                    "mounts": [dict(pack_mount)] if pack_sec else [],
                }
            }
            if fixture := _native_paired_fixture(rec):
                from .lab_manager import PAIRED_VERIFICATION_EXTENSION

                stock, extension = fixture
                if not pack_sec or release_mod.pack_identity(pack_sec)["sha256"] != extension["pack_sha256"]:
                    raise StageError("image_assembly", "native_model_mismatch",
                                     f"The model pack differs from {PAIRED_VERIFICATION_EXTENSION}")
                if stock is not None:
                    candidate = launch_arms[arm["id"]]
                    workload = rec["contract"]["document"]["workload"]
                    launch_arms[stock] = dict(candidate, argv=workload.get("argv") or candidate["argv"],
                                              env={**candidate["env"], extension["env_gate"]: "0"})
            if comparison := _wave_comparison(rec):
                stock = comparison["baseline"]
                launch_arms[stock["id"]] = dict(
                    argv=stock["args"], env=stock["env"], mounts=[dict(pack_mount)] if pack_sec else [],
                )
            launch_sec = release_mod.launch_section(launch_arms)
            contract_sec = {"id": rec["contract"]["id"], "sha256": rec["contract"]["sha256"]}
            release_doc, release_digest = release_mod.make(
                engine=engine_sec,
                pack=pack_sec,
                launch=launch_sec,
                contract=contract_sec,
            )

            # Verify local OCI image integrity (executable inside tar layer + oci_view loadability).
            local_store = BlobStore(oci_root.parent / ".oci-v")
            for sha, src_path in oci_sources.items():
                if not local_store.has(sha):
                    local_store.put_file(src_path, sha)
            found_exec_sha = release_mod.executable_in_layers(local_store, engine_sec, container_entrypoint)
            if found_exec_sha != verified_archive["executable"]["sha256"]:
                raise StageError(
                    "image_assembly",
                    "oci_executable_verification_failed",
                    f"Built OCI layer executable digest {found_exec_sha!r} differs from archive executable {verified_archive['executable']['sha256']!r}",
                )
            oci_view_dir = release_mod.oci_view(local_store, engine_sec, image_digest.split(":", 1)[1][:16])
            if not (oci_view_dir / "oci-layout").is_file() or not (oci_view_dir / "index.json").is_file():
                raise StageError("image_assembly", "oci_view_invalid", "Built OCI layout view is missing oci-layout or index.json")

            exec_package = build_v2_execution_package(
                rec=rec,
                release_doc=release_doc,
                release_digest=release_digest,
                container_entrypoint=container_entrypoint,
                image_digest=image_digest,
            )

            hook_result: dict[str, Any] = {}
            if on_release_built is not None:
                hook_result = on_release_built(
                    release_doc=release_doc,
                    release_digest=release_digest,
                    oci_sources=oci_sources,
                    exec_package=exec_package,
                    verified_pack=verified_pack,
                    oci_layout_dir=oci_built["oci_layout_dir"],
                ) or {}

            bundle = assemble_target_bundle(
                request_id=request_id,
                candidate_revision={"engine_id": rec["engine_id"], "candidate_id": rec.get("candidate_id")},
                compile_result={
                    "image_digest": image_digest,
                    "base_image": resolved_recipe["spec"].get("runtime_base"),
                    "executable_path": container_entrypoint,
                    "executable_sha256": verified_archive["executable"]["sha256"],
                    "platform": engine_sec.get("platform"),
                    "requires": engine_sec.get("requires"),
                    "recipe": resolved_recipe["ref"],
                    "recipe_sha256": resolved_recipe["sha256"],
                },
                model_pack=verified_pack,
                target_profile=rec["target_profile"],
                benchmark_tools={"pinned": pinned_benchmarks},
                profiling_tools={"profiled_pass_separated": True, "has_profiled_tests": has_profiled_pass},
                test_tools={"entrypoint": container_entrypoint, "arm": rec["arm"]},
                arms={rec["arm"]["id"]: rec["arm"]},
                tests=rec.get("tests") or [],
            )
            assembly_receipt = {
                "schema": ASSEMBLY_RECEIPT_SCHEMA,
                "request_id": request_id,
                "agent_request_id": hook_result.get("agent_request_id"),
                "package_id": rec["package_id"],
                "engine_id": rec["engine_id"],
                "task_id": rec["task_id"],
                "run_id": rec.get("run_id"),
                "candidate_id": rec.get("candidate_id"),
                "assembly_recipe": {"ref": resolved_recipe["ref"], "sha256": resolved_recipe["sha256"]},
                "builder_receipt_sha256": br_sha,
                "archive_sha256": verified_archive["archive_sha256"],
                "executable": verified_archive["executable"],
                "container_entrypoint": container_entrypoint,
                "image_digest": image_digest,
                "runtime_base": oci_built["runtime_base"],
                "oci_config_digest": engine_sec["config"]["digest"],
                "oci_layer_digests": [l["digest"] for l in engine_sec["layers"]],
                "oci_layout_dir": str(oci_built["oci_layout_dir"]),
                "release_digest": release_digest,
                "admission_decision": hook_result.get("admission_decision") or "verified_local_oci",
                "bundle_sha256": bundle["bundle_sha256"],
                "pack_manifest_sha256": model_spec["pack_manifest_sha256"],
                "assembled_at": _utc_now(),
            }
            with self._lock:
                self._deliveries[request_id]["build_receipt"] = {
                    "schema": "factory.builder-receipt-ref/1",
                    "sha256": br_sha,
                    "size": br_size,
                    "document": builder_receipt_doc,
                    "image_digest": image_digest,
                }
                self._deliveries[request_id]["assembly_receipt"] = assembly_receipt
                self._deliveries[request_id]["target_bundle"] = bundle
                self._deliveries[request_id]["release"] = {"digest": release_digest, "document": release_doc}
                if hook_result.get("agent_request_id"):
                    self._deliveries[request_id]["agent_request_id"] = hook_result["agent_request_id"]
                self._mark_stage(request_id, "image_assembly", "completed", details={
                    "image_digest": image_digest,
                    "oci_config_digest": engine_sec["config"]["digest"],
                    "oci_layer_digests": [l["digest"] for l in engine_sec["layers"]],
                    "release_digest": release_digest,
                    "agent_request_id": hook_result.get("agent_request_id"),
                    "container_entrypoint": container_entrypoint,
                    "executable_sha256": verified_archive["executable"]["sha256"],
                    "assembly_recipe_ref": resolved_recipe["ref"],
                    "assembly_recipe_sha256": resolved_recipe["sha256"],
                    "pack_manifest_sha256": model_spec["pack_manifest_sha256"],
                    "pack_member_count": len(verified_pack["members"]),
                    "admission_decision": assembly_receipt["admission_decision"],
                })
            return {
                "reused": False,
                "request_id": request_id,
                "agent_request_id": hook_result.get("agent_request_id"),
                "assembly_receipt": assembly_receipt,
                "release_digest": release_digest,
                "release_document": release_doc,
                "exec_package": exec_package,
                "oci_sources": oci_sources,
                "target_bundle": bundle,
                "model_pack": verified_pack,
            }
        except StageError as exc:
            self._mark_stage(request_id, exc.stage, "failed", error_code=exc.code, error=str(exc), details=exc.details)
            raise
        except Exception as exc:
            self._mark_stage(request_id, "image_assembly", "failed", error_code="image_assembly_failed", error=str(exc))
            raise StageError("image_assembly", "image_assembly_failed", str(exc)) from exc


def _check_sha256(val: Any, field: str) -> str:
    if not isinstance(val, str) or not SHA256_RE.fullmatch(val):
        raise ValueError(f"{field} must be a 64-char lowercase hex SHA-256")
    return val


def compute_v2_package_id(package: dict) -> str:
    """Compute canonical sealed package_id for a factory.lab-package/2 document (excluding package_id)."""
    unsigned = {k: v for k, v in package.items() if k != "package_id"}
    return "labpkg-" + hashlib.sha256(canonical(unsigned).encode("utf-8")).hexdigest()[:32]


def seal_lab_package_v2(package: dict) -> dict:
    """Return a copy of a factory.lab-package/2 package with canonical contract.sha256 and package_id."""
    sealed = json.loads(json.dumps(package))
    contract = sealed.get("contract")
    if isinstance(contract, dict) and isinstance(contract.get("document"), dict) and not contract.get("sha256"):
        contract["sha256"] = hashlib.sha256(canonical(contract["document"]).encode("utf-8")).hexdigest()
    sealed.pop("package_id", None)
    sealed["package_id"] = compute_v2_package_id(sealed)
    return sealed


def _runtime_path(value: str, field: str) -> str:
    posix = PurePosixPath(value) if isinstance(value, str) else None
    if (posix is None or not re.fullmatch(r"/[a-zA-Z0-9._/-]+", value)
            or str(posix) != value or ".." in posix.parts or value.startswith("//")):
        raise StageError("image_assembly", "invalid_runtime_path", f"Invalid recipe path for {field}", details={"field": field})
    return value


def _stage_compiled_files(archive_path, verified_archive, rootfs, install_dir):
    executable = verified_archive["executable"]["path"]
    with tarfile.open(archive_path, mode="r:*") as archive:
        members_by_path = {_safe_tar_path(member.name): member for member in archive.getmembers() if member.isfile()}
        for entry in verified_archive["files"]:
            name = entry["path"]
            if name == executable:
                dest_name = PurePosixPath(name).name
            elif name.startswith("bin/"):
                dest_name = name.removeprefix("bin/")
            else:
                dest_name = name
            dest = rootfs / install_dir.lstrip("/") / dest_name
            dest.parent.mkdir(parents=True, exist_ok=True)
            member = members_by_path.get(name)
            if member is None or member.size != entry["size"]:
                raise StageError("image_assembly", "archive_member_changed", f"Archive member was changed: {name}")
            with archive.extractfile(member) as stream, dest.open("xb") as output:
                shutil.copyfileobj(stream, output, 1 << 20)
            if hash_file(dest) != (entry["sha256"], entry["size"]):
                raise StageError("image_assembly", "archive_member_changed", f"Archive member was changed: {name}")
            dest.chmod(0o755 if name == executable or name.startswith("bin/") else 0o644)


def build_oci_image_from_archive(
    *,
    archive_path: str | Path,
    verified_archive: dict,
    resolved_recipe: dict,
    output_dir: str | Path,
    pinned_tools: list[dict] | None = None,
    target_profile: str | None = None,
) -> dict:
    """Assemble verified binaries on the recipe's immutable runtime base."""
    spec = resolved_recipe["spec"]
    base = spec.get("runtime_base")
    if not isinstance(base, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]*@sha256:[a-f0-9]{64}", base):
        raise StageError("image_assembly", "runtime_base_not_pinned",
                         "The runtime base must be pinned by an OCI image digest",
                         details={"field": "assembly_recipe.runtime_base"})
    install_dir = _runtime_path(spec.get("install_dir", "/opt/llamacpp"), "install_dir")
    tools_dir = _runtime_path((spec.get("tools_mount") or {}).get("target", "/opt/lab-tools"), "tools_mount.target")
    exec_name = PurePosixPath(verified_archive["executable"]["path"]).name
    entrypoint = f"{install_dir}/{exec_name}"
    platform = spec.get("platform") or {}
    os_name, arch = platform.get("os"), platform.get("architecture")
    if os_name != "linux" or arch not in {"arm64", "amd64"}:
        raise StageError("image_assembly", "unsupported_runtime_platform",
                         "The assembly recipe must name linux/arm64 or linux/amd64")
    platform_name = f"{os_name}/{arch}"
    requires = dict(spec.get("requires") or {})
    if target_profile:
        recipe_profile = requires.get("profile")
        if recipe_profile and compiled_profile_name(recipe_profile) != compiled_profile_name(target_profile):
            raise StageError("image_assembly", "compiled_abi_mismatch", "The assembly recipe requires a different target profile",
                             details={"field": "recipe.requires.profile", "expected": target_profile, "observed": recipe_profile})
        # The recipe digest still binds the original profile. The release names the lab that will admit it.
        requires["profile"] = target_profile

    labels = {
        "factory.assembly.recipe": resolved_recipe["ref"],
        "factory.assembly.recipe_sha256": resolved_recipe["sha256"],
        "factory.engine.archive_sha256": verified_archive["archive_sha256"],
        "factory.assembly.runtime_base": base,
    }
    if target_profile in targets_mod.PROFILES:
        labels.update(targets_mod.labels(target_profile))
    elif target_profile:
        labels["campaign.target.profile"] = target_profile
    if resolved_recipe["ref"] == BLUEZONE_NATIVE_RECIPE:
        labels.pop("factory.target.cuda", None)
        labels.update({
            "factory.assembly.execution_mode": requires["execution_mode"],
            "factory.assembly.native_cuda_series": requires["native_cuda_series"],
        })

    out_dir = Path(output_dir).expanduser().resolve()
    out_dir.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".compiled-oci-", dir=out_dir.parent) as temporary:
        context = Path(temporary) / "context"
        rootfs = context / "rootfs"
        _stage_compiled_files(archive_path, verified_archive, rootfs, install_dir)
        tools_manifest = rootfs / tools_dir.lstrip("/") / "assembly-manifest.json"
        tools_manifest.parent.mkdir(parents=True, exist_ok=True)
        tools_meta = {
            "schema": "factory.lab-assembly-tools/1",
            "assembly_recipe": {"ref": resolved_recipe["ref"], "sha256": resolved_recipe["sha256"]},
            "runtime_base": base,
            "archive_sha256": verified_archive["archive_sha256"],
            "executable": {"path": entrypoint, "sha256": verified_archive["executable"]["sha256"]},
            "pinned_tools": list(pinned_tools or []),
        }
        with tools_manifest.open("x", encoding="utf-8") as stream:
            stream.write(canonical(tools_meta) + "\n")
        for path in rootfs.rglob("*"):
            os.utime(path, (0, 0))
        os.utime(rootfs, (0, 0))

        env = [
            f"PATH={install_dir}:$PATH",
            f"LD_LIBRARY_PATH={install_dir}:{install_dir}/lib" + "${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}",
        ]
        dockerfile = [
            f"FROM {base}", "USER root", "COPY rootfs/ /", f"WORKDIR {install_dir}",
            *(f"ENV {value}" for value in env),
            *(f"LABEL {key}={json.dumps(value)}" for key, value in sorted(labels.items())),
            f"ENTRYPOINT {json.dumps([entrypoint])}",
        ]
        (context / "Dockerfile").write_text("\n".join(dockerfile) + "\n", encoding="utf-8")
        layout = Path(temporary) / "layout"
        try:
            build_oci_layout(context, layout, platform_name, reproducible=True)
        except (BuildError, OSError) as exc:
            raise StageError("image_assembly", "runtime_image_build_failed", str(exc),
                             details={"runtime_base": base, "platform": platform_name}) from exc
        executable = {"path": entrypoint, "sha256": verified_archive["executable"]["sha256"]}
        engine, sources = release_mod.engine_section(
            layout, platform_name, requires or None, executable=executable,
        )
        if engine.get("entrypoint") != [entrypoint] or len(engine["layers"]) < 2:
            raise StageError("image_assembly", "invalid_runtime_image",
                             "The OCI image must include the runtime filesystem and use the compiled entrypoint")
        if out_dir.exists():
            retained, _ = release_mod.engine_section(out_dir, platform_name)
            if retained["manifest"]["digest"] != engine["manifest"]["digest"]:
                raise StageError("image_assembly", "assembly_output_conflict",
                                 "The request already has a different assembled image")
        else:
            os.replace(layout, out_dir)
        sources = {sha: out_dir / file.relative_to(layout) for sha, file in sources.items()}
    return {
        "oci_layout_dir": out_dir,
        "container_entrypoint": entrypoint,
        "engine_section": engine,
        "sources": sources,
        "manifest_digest": engine["manifest"]["digest"],
        "config_digest": engine["config"]["digest"],
        "layer_digest": engine["layers"][-1]["digest"],
        "runtime_base": base,
    }


def _native_paired_fixture(rec):
    from .lab_manager import PAIRED_VERIFICATION_EXTENSION
    from .lab_screening import HANDOFF_FIELDS, gate_policy

    contract = rec["contract"].get("document") or {}
    if isinstance(contract, str):
        contract = json.loads(contract)
    extension = (contract.get("extensions") or {}).get(PAIRED_VERIFICATION_EXTENSION)
    if rec["target_profile"] not in ("x86-64-cpu", "bluezone-sm89") or extension is None:
        return None
    try:
        gate_policy(extension)
    except ValueError as exc:
        raise StageError("image_assembly", "invalid_stage1_policy", str(exc)) from exc
    policy_declared = bool((HANDOFF_FIELDS | {"gate_policy"}).intersection(extension))
    roles = {arm["role"]: arm["id"] for arm in contract.get("arms", [])}
    allowed_roles = ({"baseline", "candidate"}, {"candidate"}) if policy_declared else ({"baseline", "candidate"},)
    if set(roles) not in allowed_roles or rec["arm"]["id"] != roles.get("candidate"):
        raise StageError("image_assembly", "native_pair_requires_candidate",
                         "Stage 1 requires the compiled candidate and any planned stock arm")
    return roles.get("baseline"), extension


def _wave_comparison(rec):
    """Resolve a Bluezone delivery's sealed baseline launch and screening policy.

    By default both arms use the admitted runtime with their own args and env.
    A baseline executable digest pins a separately staged stock executable.
    """
    from .lab_manager import PAIRED_VERIFICATION_EXTENSION

    comparison = (rec.get("extensions") or {}).get(WAVE_COMPARISON_EXTENSION)
    if comparison is None:
        return None
    contract = rec["contract"]["document"]
    arms = contract.get("arms", [])
    stock = comparison.get("baseline") if isinstance(comparison, dict) else None
    if (rec["target_profile"] != "bluezone-sm89"
            or PAIRED_VERIFICATION_EXTENSION in (contract.get("extensions") or {})
            or not isinstance(stock, dict)
            or not isinstance(stock.get("id"), str) or not stock["id"]
            or comparison.get("gate_policy") not in ("bit_exact", "quality_non_inferiority")
            or [arm["id"] for arm in arms if arm["role"] == "baseline"] != [stock.get("id")]
            or not any(arm["id"] == rec["arm"]["id"] and arm["role"] == "candidate" for arm in arms)
            or not isinstance(stock.get("args"), list) or any(not isinstance(arg, str) for arg in stock["args"])
            or not isinstance(stock.get("env"), dict)
            or any(not isinstance(k, str) or not isinstance(v, str) for k, v in stock["env"].items())
            or ("executable_sha256" in stock and not SHA256_RE.fullmatch(str(stock["executable_sha256"])))):
        raise ValueError("A Bluezone wave comparison requires one pinned baseline launch, candidate, and gate policy")
    if "screening_stage" in comparison:
        from .lab_screening import performance_panel

        if "executable_sha256" not in stock:
            raise ValueError("Screening requires a separately pinned stock executable")
        performance_panel(contract, rec["tests"], comparison["screening_stage"])
    return comparison


def compiled_workload_requests(contract: dict, workload_ref: str) -> list[dict]:
    """Return the ordered contract requests bound to the compiled test's workload input."""
    return [
        request for request in ((contract.get("workload") or {}).get("requests") or [])
        if isinstance(request, dict) and isinstance(request.get("id"), str)
        and request.get("input", request["id"]) == workload_ref
    ]


def build_v2_execution_package(
    *,
    rec: dict,
    release_doc: dict,
    release_digest: str,
    container_entrypoint: str,
    image_digest: str,
) -> dict:
    """Build a real M2 factory.lab-package/1 execution package carrying the assembled factory.release/1."""
    from .lab_manager import contract_view

    contract_doc = rec["contract"]["document"]
    if isinstance(contract_doc, str):
        # Deliveries accepted by older Managers can still hold the serialized contract.
        contract_doc = json.loads(contract_doc)
        if not isinstance(contract_doc, dict) or contract_doc.get("contract_id", rec["contract"]["id"]) != rec["contract"]["id"]:
            raise ValueError("Retained contract document does not match its sealed identity")
    view = contract_view(contract_doc) if contract_doc else {}
    arm = rec["arm"]
    arm_id = arm["id"]
    subject_name = f"engine-{arm_id}"

    # Map v2 tests into M2 lab-task/1 test entries so LabAgent + return_problems() validate reports seamlessly.
    contract_metrics = sorted((view.get("metrics") or {}).keys())
    m2_tests = []
    for t in rec.get("tests") or []:
        t_entry: dict[str, Any] = {
            "id": t["id"],
            "arms": [arm_id],
        }
        if contract_metrics:
            t_entry["measure"] = contract_metrics
        if requests := compiled_workload_requests(contract_doc, t["workload"]["ref"]):
            t_entry["requests"] = [request["id"] for request in requests]
        if t.get("repeats"):
            t_entry["repeats"] = int(t["repeats"])
        m2_tests.append(t_entry)

    lab_task = {
        "schema": "factory.lab-task/1",
        "lab_task_id": rec.get("lab_task_id") or f"{rec['task_id']}-lab",
        "purpose": rec.get("purpose") or "acceptance",
        "contract": {"id": rec["contract"]["id"]},
        "constraints": {"lab_profile": rec["target_profile"]},
        "subjects": {
            subject_name: {
                "kind": "container_image",
                "transfer": "reference",
                "identity": {
                    "image_digest": image_digest,
                    "engine_id": rec["engine_id"],
                    "entrypoint": container_entrypoint,
                },
            }
        },
        "arms": {
            arm_id: {
                "subject": subject_name,
                "args": list(arm.get("args") or []),
                "env": dict(arm.get("env") or {}),
                **({"role": rec["role"]} if rec.get("role") else {}),
            }
        },
        "tests": m2_tests,
        "extensions": {
            **(rec.get("extensions") or {}),
            "factory.lab-package-v2": {
                "v2_request_id": rec["request_id"],
                "v2_package_id": rec["package_id"],
                "engine_id": rec["engine_id"],
                "candidate_id": rec.get("candidate_id"),
                "role": rec.get("role"),
                "pack_manifest_sha256": (rec.get("model") or {}).get("pack_manifest_sha256"),
                "tests": rec.get("tests") or [],
            },
        },
    }
    if comparison := _wave_comparison({**rec, "contract": {"document": contract_doc}}):
        stock = comparison["baseline"]
        base_id = stock["id"]
        base_subject = subject_name
        if stock_sha := stock.get("executable_sha256"):
            base_subject = f"engine-{base_id}"
            lab_task["subjects"][base_subject] = dict(kind="stock", identity=dict(id=f"sha256:{stock_sha}"))
        lab_task["arms"][base_id] = dict(subject=base_subject, args=stock["args"], env=stock["env"], role="baseline")
        for test in m2_tests:
            test.update(arms=[base_id, arm_id], compare=dict(base=base_id, candidate=arm_id))
            if comparison["gate_policy"] == "quality_non_inferiority" and "bit_exact_parity" in test.get("measure", []):
                test["measure"].remove("bit_exact_parity")
                if not test["measure"]:
                    raise ValueError("A quality non-inferiority test requires a measurement besides exact parity")
    if fixture := _native_paired_fixture(rec):
        from .contract_v2 import arms_for
        from .lab_screening import QUALITY, gate_policy

        contract_requests = list(view.get("requests") or [])
        stock, extension = fixture
        policy = gate_policy(extension, launch=release_doc["launch"]["arms"][arm_id])
        if stock is not None:
            stock_spec = release_doc["launch"]["arms"][stock]
            stock_subject = f"engine-{stock}"
            lab_task["subjects"][stock_subject] = dict(kind="stock", identity=dict(id=extension["baseline_image_id"]))
            lab_task["arms"][stock] = dict(subject=stock_subject, args=stock_spec.get("argv", []),
                                          env=stock_spec.get("env", {}))
        lab_task["subjects"][subject_name]["identity"]["id"] = image_digest
        for test in m2_tests:
            test["measure"] = [metric for metric in test.get("measure", ())
                               if metric not in {"warm_decode_tok_s", "bit_exact_parity"}]
            test["arms"] = [stock, arm_id] if stock is not None else [arm_id]
        correctness_checks = contract_doc["correctness"]["checks"]
        requested_ids = {test["id"] for test in m2_tests}
        explicit_checks = [check for check in correctness_checks if check["id"] in requested_ids]
        check_tests = [
            dict(id=check["id"], check=check["id"], arms=arms_for(contract_doc, check["applies_to"]))
            for check in explicit_checks or correctness_checks
        ]
        # Shared-prefix throughput and token parity have narrower sample sets.
        metrics = [
            dict(id=f"measure-{metric}", measure=[metric], arms=[arm_id], requests=requests)
            for metric, requests in (
                ("warm_decode_tok_s", contract_requests[-1:]),
                ("bit_exact_parity", contract_requests),
            ) if metric in contract_metrics
            and (metric != "bit_exact_parity" or policy != QUALITY)
        ]
        paired_tests = {test["id"]: test for test in check_tests + metrics}
        for test in m2_tests:
            if test.get("measure"):
                paired_tests.setdefault(test["id"], test)
        lab_task["tests"] = list(paired_tests.values())
        lab_task["deliverables"] = dict(raw_samples=True, sections=["setup", "results", "deviations"])
        if extension.get("promote_warmed_on_smoke_pass"):
            lab_task["deliverables"]["sections"] += ["smoke", "warmed_benchmark"]
    exec_pkg = {
        "schema": "factory.lab-package/1",
        "origin": {
            "task_id": rec["task_id"],
            **({"node_id": rec["node_id"]} if rec.get("node_id") else {}),
            **({"run_id": rec["run_id"]} if rec.get("run_id") else {}),
            **({"candidate_id": rec["candidate_id"]} if rec.get("candidate_id") else {}),
            "v2_request_id": rec["request_id"],
            "v2_package_id": rec["package_id"],
        },
        "contract": {
            "id": rec["contract"]["id"],
            "sha256": rec["contract"]["sha256"],
            "format": view.get("format", 2),
            "document": contract_doc,
        },
        "lab_task": lab_task,
        "subjects": dict(lab_task["subjects"]),
        "release": {
            "digest": release_digest,
            "document": release_doc,
            "fetch": {"blobs": "lab-manager"},
        },
    }
    exec_pkg["package_id"] = "labpkg-" + hashlib.sha256(canonical(exec_pkg).encode("utf-8")).hexdigest()[:32]
    return exec_pkg


def assembly_recipe_definition(
    ref: str,
    *,
    expected_sha256: str | None = None,
    authorized_recipe_doc: dict | None = None,
) -> dict:
    """Resolve lab_task.assembly_recipe.{ref, sha256} against registered recipes or an authorized blob."""
    if authorized_recipe_doc is not None:
        doc = dict(authorized_recipe_doc)
        actual_sha = _sha256_canonical(doc)
    else:
        spec = ASSEMBLY_RECIPES.get(ref)
        if spec is None:
            raise StageError(
                "image_assembly",
                "unknown_assembly_recipe",
                f"Unknown assembly recipe {ref!r}; registered: {sorted(ASSEMBLY_RECIPES)}",
                details={"ref": ref, "registered": sorted(ASSEMBLY_RECIPES)},
            )
        doc = dict(spec)
        actual_sha = _sha256_canonical(doc)
    if expected_sha256 is not None and actual_sha != expected_sha256:
        raise StageError(
            "image_assembly",
            "assembly_recipe_digest_mismatch",
            f"Assembly recipe {ref!r} digest mismatch (expected {expected_sha256}, got {actual_sha})",
            details={"ref": ref, "expected_sha256": expected_sha256, "actual_sha256": actual_sha},
        )
    return {"ref": ref, "sha256": actual_sha, "spec": doc}


def _matches_registered_contract(document: str, expected_sha256: str) -> bool:
    """Verify an original byte pin against a locally registered contract snapshot."""
    from .contract import CONTRACTS
    from .extensions import contract_dirs

    # Canonical HTTP transport loses original layout and key order. Use the local
    # snapshot's bytes for the file pin and compare its canonical content to the wire
    # document. Revision files can share a contract ID, so select by digest.
    for directory in (CONTRACTS, *contract_dirs()):
        for path in Path(directory).glob("*.json"):
            try:
                raw = path.read_bytes()
                if hashlib.sha256(raw).hexdigest() == expected_sha256 and canonical(json.loads(raw)) == document:
                    return True
            except (OSError, ValueError):
                continue
    return False


def validate_lab_package_v2(package: dict) -> dict:
    """Validate finalized factory.lab-package/2, verifying full package seal and identity bindings.

    Verifies:
      - `package_id` matches the canonical SHA-256 of the package excluding `package_id`
        (`labpkg-<32-hex>`, `labpkg-<64-hex>`, or `<64-hex>`).
      - `contract.sha256` binds the document canonically or to verified snapshot bytes.
      - `lab_task.model.pack_manifest_size` is present and a positive integer.
      - `compiled_engine.archive.sha256` is the canonical `engine_id`.
      - `arm.role` is optional (falls back to `contract.document.arms` when omitted).
    """
    if not isinstance(package, dict) or package.get("schema") != PACKAGE_V2_SCHEMA:
        raise ValueError(f"Expected {PACKAGE_V2_SCHEMA} package")
    if "factory.kernel-profile" in ((package.get("lab_task") or {}).get("extensions") or {}):
        raise ValueError("Only the Manager may derive diagnostics from scored deliveries")
    pkg_id = str(package.get("package_id") or "").strip()
    if not pkg_id:
        raise ValueError("factory.lab-package/2 requires package_id")

    origin = package.get("origin")
    if not isinstance(origin, dict):
        raise ValueError("factory.lab-package/2 requires origin object")
    for req_k in ("run_id", "task_id", "node_id", "candidate_id"):
        if not isinstance(origin.get(req_k), str) or not origin[req_k].strip():
            raise ValueError(f"origin.{req_k} must be a non-empty string")

    contract = package.get("contract")
    if not isinstance(contract, dict) or not contract.get("id") or "document" not in contract:
        raise ValueError("factory.lab-package/2 requires contract.{id, sha256, document}")
    contract_sha = _check_sha256(contract.get("sha256"), "contract.sha256")
    contract_doc = contract.get("document")
    if isinstance(contract_doc, dict):
        candidates = (
            canonical(contract_doc),
            json.dumps(contract_doc, indent=2),
            json.dumps(contract_doc, indent=2, sort_keys=True),
            json.dumps(contract_doc, ensure_ascii=False, indent=2),
            json.dumps(contract_doc),
        )
        allowed_contract_digests = set()
        for text in candidates:
            for variant in (text, text + "\n", text.replace("\n", "\r\n"), (text + "\n").replace("\n", "\r\n")):
                allowed_contract_digests.add(hashlib.sha256(variant.encode("utf-8")).hexdigest())
        if contract_sha not in allowed_contract_digests and not _matches_registered_contract(candidates[0], contract_sha):
            raise ValueError(
                f"contract.sha256 ({contract_sha[:16]}) does not match contract.document; "
                "use the canonical JSON digest or provide the exact contract snapshot"
            )
    elif isinstance(contract_doc, str):
        c_raw = contract_doc.encode("utf-8")
        allowed_contract_digests = {
            hashlib.sha256(c_raw).hexdigest(),
            hashlib.sha256(c_raw + b"\n").hexdigest(),
        }
        if contract_sha not in allowed_contract_digests:
            raise ValueError(
                f"contract.sha256 ({contract_sha[:16]}) does not match contract.document"
            )
        contract_doc = json.loads(contract_doc)
    if not isinstance(contract_doc, dict):
        raise ValueError("contract.document must be a contract object or encoded JSON object")
    if contract_doc.get("contract_id") and contract_doc["contract_id"] != contract["id"]:
        raise ValueError(
            f"contract.id ({contract['id']!r}) differs from contract.document.contract_id ({contract_doc['contract_id']!r})"
        )

    ce = package.get("compiled_engine")
    if not isinstance(ce, dict):
        raise ValueError("factory.lab-package/2 requires compiled_engine")
    for part in ("archive", "builder_receipt"):
        desc = ce.get(part)
        if not isinstance(desc, dict):
            raise ValueError(f"compiled_engine.{part} is required")
        _check_sha256(desc.get("sha256"), f"compiled_engine.{part}.sha256")
        sz = desc.get("size")
        if type(sz) is not int or sz <= 0:
            raise ValueError(f"compiled_engine.{part}.size must be a positive integer")
    engine_id = ce["archive"]["sha256"]

    lt = package.get("lab_task")
    if not isinstance(lt, dict):
        raise ValueError("factory.lab-package/2 requires lab_task")
    for req_k in ("lab_task_id", "purpose", "lab_profile"):
        if not isinstance(lt.get(req_k), str) or not lt[req_k].strip():
            raise ValueError(f"lab_task.{req_k} must be a non-empty string")

    recipe = lt.get("assembly_recipe")
    if not isinstance(recipe, dict) or not isinstance(recipe.get("ref"), str) or not recipe["ref"].strip():
        raise ValueError("lab_task.assembly_recipe requires ref and sha256")
    _check_sha256(recipe.get("sha256"), "lab_task.assembly_recipe.sha256")

    model = lt.get("model")
    if not isinstance(model, dict):
        raise ValueError("lab_task.model is required")
    _check_sha256(model.get("pack_manifest_sha256"), "lab_task.model.pack_manifest_sha256")
    msz = model.get("pack_manifest_size")
    if type(msz) is not int or msz <= 0:
        raise ValueError("lab_task.model.pack_manifest_size is required and must be a positive integer")

    arm = lt.get("arm")
    if not isinstance(arm, dict) or not isinstance(arm.get("id"), str) or not arm["id"].strip():
        raise ValueError("lab_task.arm requires id, args, env")
    if not isinstance(arm.get("args"), list) or any(not isinstance(a, str) for a in arm["args"]):
        raise ValueError("lab_task.arm.args must be a list of strings")
    if not isinstance(arm.get("env"), dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in arm["env"].items()):
        raise ValueError("lab_task.arm.env must be a string-to-string map")

    # Resolve role: explicit arm.role (if present), else lookup arm.id in contract.document.arms.
    role = arm.get("role")
    if not role and isinstance(contract_doc, dict):
        for c_arm in contract_doc.get("arms") or []:
            if isinstance(c_arm, dict) and c_arm.get("id") == arm["id"] and c_arm.get("role"):
                role = c_arm["role"]
                break

    tests = lt.get("tests")
    if not isinstance(tests, list) or not tests:
        raise ValueError("lab_task.tests must be a non-empty list")
    test_ids = set()
    for idx, t in enumerate(tests):
        if not isinstance(t, dict) or not isinstance(t.get("id"), str) or not t["id"].strip():
            raise ValueError(f"lab_task.tests[{idx}] requires id")
        if t["id"] in test_ids:
            raise ValueError(f"lab_task.tests[{idx}].id is already declared")
        test_ids.add(t["id"])
        if type(t.get("profiled")) is not bool:
            raise ValueError(f"lab_task.tests[{idx}].profiled must be a boolean")
        for ref_key in ("workload", "benchmark"):
            ref_obj = t.get(ref_key)
            if not isinstance(ref_obj, dict) or not isinstance(ref_obj.get("ref"), str) or not ref_obj["ref"].strip():
                raise ValueError(f"lab_task.tests[{idx}].{ref_key} requires ref and sha256")
            _check_sha256(ref_obj.get("sha256"), f"lab_task.tests[{idx}].{ref_key}.sha256")
        rep = t.get("repeats")
        if type(rep) is not int or rep < 1:
            raise ValueError(f"lab_task.tests[{idx}].repeats must be an integer >= 1")

    extensions = lt.get("extensions")
    if extensions is None:
        extensions = {}
    elif not isinstance(extensions, dict):
        raise ValueError("lab_task.extensions must be an object")

    # Verify sealed package_id matches the canonical digest of the package without package_id.
    unsigned = {k: v for k, v in package.items() if k != "package_id"}
    sealed_digest = hashlib.sha256(canonical(unsigned).encode("utf-8")).hexdigest()
    expected_pkg_id = "labpkg-" + sealed_digest[:32]
    if pkg_id not in {expected_pkg_id, sealed_digest, "labpkg-" + sealed_digest}:
        raise ValueError(
            f"package_id {pkg_id!r} does not match sealed package digest (expected {expected_pkg_id!r})"
        )

    return {
        "package_id": pkg_id,
        "engine_id": engine_id,
        "origin": dict(origin),
        "contract": dict(contract, document=contract_doc),
        "compiled_engine": {
            "archive": {"sha256": ce["archive"]["sha256"], "size": int(ce["archive"]["size"])},
            "builder_receipt": {"sha256": ce["builder_receipt"]["sha256"], "size": int(ce["builder_receipt"]["size"])},
        },
        "lab_task_id": lt["lab_task_id"],
        "purpose": lt["purpose"],
        "lab_profile": lt["lab_profile"],
        "assembly_recipe": {"ref": recipe["ref"], "sha256": recipe["sha256"]},
        "model": dict(model),
        "arm": dict(arm),
        "role": role,
        "tests": list(tests),
        "extensions": dict(extensions),
    }


def _safe_tar_path(name: str) -> str:
    clean = PurePosixPath(name)
    if clean.is_absolute() or ".." in clean.parts or not clean.parts:
        raise StageError("image_assembly", "unsafe_archive_path", f"Unsafe path inside compiled archive: {name!r}")
    return clean.as_posix()


def verify_compiled_engine_archive(
    archive_path: str | Path,
    *,
    expected_sha256: str,
    expected_size: int,
) -> dict:
    """Verify compiled_engine.archive tarball + its factory.compiled-engine/1 manifest.json."""
    path = Path(archive_path).expanduser().resolve()
    if not path.is_file():
        raise StageError("image_assembly", "missing_compiled_archive", f"Compiled engine archive not found: {path}")
    actual_sha, actual_size = hash_file(path)
    if actual_sha != expected_sha256 or actual_size != int(expected_size):
        raise StageError(
            "image_assembly",
            "compiled_archive_digest_mismatch",
            "Compiled engine archive digest or size does not match package",
            details={
                "expected": {"sha256": expected_sha256, "size": int(expected_size)},
                "actual": {"sha256": actual_sha, "size": actual_size},
            },
        )

    members_by_path: dict[str, tuple[str, int]] = {}
    manifest_doc: dict | None = None
    try:
        with tarfile.open(path, mode="r:*") as tf:
            for member in tf.getmembers():
                if not member.isfile():
                    continue
                rel = _safe_tar_path(member.name)
                if rel in members_by_path:
                    raise StageError("image_assembly", "duplicate_archive_member", f"Duplicate compiled archive member: {rel}")
                with tf.extractfile(member) as fp:
                    if rel == "manifest.json":
                        raw = fp.read()
                        manifest_doc = json.loads(raw.decode("utf-8"))
                        msha = hashlib.sha256(raw).hexdigest()
                    else:
                        msha = hashlib.file_digest(fp, "sha256").hexdigest()
                members_by_path[rel] = (msha, member.size)
    except StageError:
        raise
    except Exception as exc:
        raise StageError("image_assembly", "corrupt_compiled_archive", f"Could not read compiled archive: {exc}") from exc

    if not isinstance(manifest_doc, dict) or manifest_doc.get("schema") != COMPILED_ENGINE_SCHEMA:
        raise StageError(
            "image_assembly",
            "invalid_compiled_engine_manifest",
            f"Compiled archive must contain manifest.json with schema={COMPILED_ENGINE_SCHEMA!r}",
        )

    raw_files = manifest_doc.get("files")
    if not isinstance(raw_files, (list, dict)) or not raw_files:
        raise StageError("image_assembly", "invalid_compiled_engine_manifest", "manifest.json requires non-empty files")

    normalized_files: list[dict[str, Any]] = []
    if isinstance(raw_files, dict):
        for rel_path, meta in sorted(raw_files.items()):
            norm_path = _safe_tar_path(str(rel_path))
            sha = meta["sha256"] if isinstance(meta, dict) else str(meta)
            size = meta.get("size") if isinstance(meta, dict) else None
            normalized_files.append({"path": norm_path, "sha256": sha, "size": size})
    else:
        for entry in raw_files:
            if not isinstance(entry, dict) or not entry.get("path") or not entry.get("sha256"):
                raise StageError("image_assembly", "invalid_compiled_engine_manifest", "Each manifest file entry needs path and sha256")
            normalized_files.append({
                "path": _safe_tar_path(str(entry["path"])),
                "sha256": str(entry["sha256"]),
                "size": entry.get("size"),
            })

    verified_files: dict[str, dict[str, Any]] = {}
    for entry in normalized_files:
        fpath = entry["path"]
        # Early Builder archives keyed their manifest by basename and stored the files under bin/.
        if "/" not in fpath and fpath not in members_by_path and f"bin/{fpath}" in members_by_path:
            fpath = f"bin/{fpath}"
        actual = members_by_path.get(fpath)
        if actual is None:
            raise StageError("image_assembly", "missing_archive_member", f"Archive missing declared file {fpath!r}")
        if fpath in verified_files:
            raise StageError("image_assembly", "duplicate_archive_member", f"Compiled manifest lists {fpath} more than once")
        fsha, fsize = actual
        if fsha != entry["sha256"] or (entry["size"] is not None and fsize != int(entry["size"])):
            raise StageError(
                "image_assembly",
                "archive_member_digest_mismatch",
                f"Archive member {fpath!r} digest or size differs from manifest.json",
                details={"path": fpath, "expected": entry, "actual": {"sha256": fsha, "size": fsize}},
            )
        verified_files[fpath] = {"path": fpath, "sha256": fsha, "size": fsize}

    exec_decl = manifest_doc.get("executable")
    exec_name = exec_decl.get("path") or exec_decl.get("name") if isinstance(exec_decl, dict) else str(exec_decl or "")
    if not exec_name:
        raise StageError("image_assembly", "missing_manifest_executable", "manifest.json does not name an executable")
    exec_name = _safe_tar_path(exec_name)
    exec_entry = verified_files.get(exec_name)
    if exec_entry is None:
        # Resolve bare name (e.g. "llama-server") against verified files (e.g. "bin/llama-server").
        matches = [row for p, row in verified_files.items() if p == f"bin/{exec_name}" or PurePosixPath(p).name == exec_name]
        if len(matches) != 1:
            raise StageError(
                "image_assembly",
                "unresolved_manifest_executable",
                f"Could not uniquely resolve executable {exec_name!r} inside archive files",
                details={"executable": exec_name, "files": sorted(verified_files)},
            )
        exec_entry = matches[0]
    if isinstance(exec_decl, dict):
        for field in ("sha256", "size"):
            if field in exec_decl and exec_decl[field] != exec_entry[field]:
                raise StageError(
                    "image_assembly", "archive_executable_digest_mismatch",
                    f"Executable {field} differs from the verified archive member",
                    details={"field": f"archive.manifest.executable.{field}",
                             "expected": exec_entry[field], "observed": exec_decl[field]},
                )

    return {
        "schema": COMPILED_ENGINE_SCHEMA,
        "archive_sha256": actual_sha,
        "archive_size": actual_size,
        "manifest": manifest_doc,
        "executable": dict(exec_entry),
        "files": list(verified_files.values()),
    }


def verify_pack_manifest_blob(
    source: str | Path | bytes,
    *,
    expected_sha256: str,
    expected_size: int | None = None,
) -> dict:
    """Verify factory.pack-manifest/1 bytes/file first, then return authorized shard descriptors."""
    if isinstance(source, (bytes, bytearray)):
        raw = bytes(source)
    else:
        path = Path(source).expanduser().resolve()
        if not path.is_file():
            raise StageError("model_readiness", "missing_pack_manifest", f"Pack manifest not found: {path}")
        raw = path.read_bytes()

    actual_sha = hashlib.sha256(raw).hexdigest()
    actual_size = len(raw)
    if actual_sha != expected_sha256 or (expected_size is not None and actual_size != int(expected_size)):
        raise StageError(
            "model_readiness",
            "pack_manifest_digest_mismatch",
            "Pack manifest digest or size does not match package",
            details={
                "expected": {"sha256": expected_sha256, "size": expected_size},
                "actual": {"sha256": actual_sha, "size": actual_size},
            },
        )
    try:
        doc = json.loads(raw.decode("utf-8"))
        members = release_mod.pack_manifest_members(doc)
        first = doc.get("first") or members[0]["name"]
        if first != members[0]["name"] or members[0]["role"] != "shard":
            raise ValueError("The first pack manifest member must be the model shard to open")
    except ValueError as exc:
        raise StageError("model_readiness", "invalid_pack_manifest", str(exc)) from exc

    return {
        "format": "gguf-split" if sum(m["role"] == "shard" for m in members) > 1 else "files",
        "pack_manifest_sha256": actual_sha,
        "pack_manifest_size": actual_size,
        "model_id": doc.get("model_id") or doc.get("model") or doc.get("name"),
        "first": first,
        "members": members,
        "total_bytes": sum(member["size"] for member in members),
    }

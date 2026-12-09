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
import tarfile
import threading
from typing import Any

from .blobstore import hash_file
from .lab_build import SPARK_RUNTIME, load_recipes
from .lab_mailbox import canonical, request_id_for, request_published

DELIVERY_SCHEMA = "factory.lab-source-delivery/1"
TARGET_BUNDLE_SCHEMA = "factory.lab-target-bundle/1"
PACKAGE_V2_SCHEMA = "factory.lab-package/2"
COMPILED_ENGINE_SCHEMA = "factory.compiled-engine/1"
PACK_MANIFEST_SCHEMA = "factory.pack-manifest/1"
ASSEMBLY_RECEIPT_SCHEMA = "factory.lab-assembly-receipt/1"
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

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
        "runtime_base": "debian:bookworm-slim",
        "install_dir": "/opt/llamacpp",
        "platform": {"os": "linux", "architecture": "amd64"},
        "requires": {"profile": "cpu-linux"},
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

    if pack_manifest_path:
        mpath = Path(pack_manifest_path).expanduser().resolve()
        manifest_doc = json.loads(mpath.read_text(encoding="utf-8"))
        msha, msize = hash_file(mpath)
        pack_manifest_sha256 = pack_manifest_sha256 or msha
        local_paths[msha] = str(mpath)
        root = mpath.parent
        for entry in manifest_doc.get("files") or manifest_doc.get("members") or []:
            rel = str(entry.get("name") or entry.get("path") or "")
            if not rel:
                continue
            fpath = (root / rel).resolve()
            if fpath.is_file():
                fsha, fsize = hash_file(fpath)
                local_paths[fsha] = str(fpath)
            else:
                fsha = str(entry.get("sha256") or "")
                fsize = int(entry.get("size") or 0)
            members.append({
                "name": rel,
                "sha256": fsha,
                "size": fsize,
                "role": entry.get("role") or "shard",
            })
            total_bytes += fsize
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
        if not pack_manifest_sha256:
            pack_manifest_sha256 = _sha256_canonical({
                "format": "factory.pack-manifest/1",
                "model_id": model_id,
                "members": members,
            })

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
                if existing["payload_sha256"] != payload_sha256:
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
                "target_id": handoff.get("target_id"),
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
        wanted_id = str(model_pack.get("model_id") or "").strip().lower()

        if isinstance(models_map, dict):
            for mid, entry in models_map.items():
                if not isinstance(entry, dict):
                    continue
                if not (entry.get("ready") and entry.get("readable", True)):
                    continue
                entry_sha = entry.get("pack_manifest_sha256") or entry.get("sha256")
                aliases = [str(a).lower() for a in (entry.get("aliases") or [])]
                sha_match = bool(wanted_sha and entry_sha and entry_sha == wanted_sha)
                name_match = bool(not wanted_sha and wanted_id and (mid.lower() == wanted_id or wanted_id in aliases))
                if sha_match or name_match:
                    result = {
                        "ready": True,
                        "mode": "staged",
                        "matched_model_id": mid,
                        "pack_manifest_sha256": entry_sha or wanted_sha,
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
            transfer_stats = transfer_fn(request_id, members, local_paths)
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

    def record_runtime_dispatch(self, request_id: str, *, target_id: str, mailbox_request_id: str | None = None):
        with self._lock:
            self._deliveries[request_id]["target_id"] = target_id
            self._save()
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
        runtime_receipt = {
            "schema": "factory.lab-runtime-receipt/1",
            "request_id": request_id,
            "task_id": rec["task_id"],
            "run_id": rec.get("run_id"),
            "candidate_id": rec.get("candidate_id"),
            "build_image_digest": (rec.get("build_receipt") or {}).get("image_digest"),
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
        """Accept a factory.lab-package/2 compiled-engine package and return durable custody ACK."""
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
                if existing["payload_sha256"] != payload_sha:
                    raise DeliveryConflictError(
                        f"Delivery key {key!r} for task {task_id!r} already bound to a different v2 package",
                        details={
                            "task_id": task_id,
                            "delivery_key": key,
                            "existing_request_id": existing_req_id,
                            "existing_payload_sha256": existing["payload_sha256"],
                            "incoming_payload_sha256": payload_sha,
                        },
                    )
                return {
                    "reused": True,
                    "request_id": existing_req_id,
                    "engine_id": parsed["engine_id"],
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
                "status": "completed",
                "started_at": now,
                "ended_at": now,
                "details": {
                    "package_schema": PACKAGE_V2_SCHEMA,
                    "package_id": pkg_id,
                    "engine_id": parsed["engine_id"],
                    "archive_sha256": parsed["compiled_engine"]["archive"]["sha256"],
                    "builder_receipt_sha256": parsed["compiled_engine"]["builder_receipt"]["sha256"],
                },
            })
            # On the compiled-engine route, Scheduler/Builder owns compilation; record builder_receipt binding.
            stages["compilation"].update({
                "status": "completed",
                "started_at": now,
                "ended_at": now,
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
                "role": parsed["role"],
                "delivery_key": key,
                "target_profile": parsed["lab_profile"],
                "target_id": None,
                "candidate_revision": {"engine_id": parsed["engine_id"], "candidate_id": parsed["origin"].get("candidate_id")},
                "compiled_engine": parsed["compiled_engine"],
                "assembly_recipe": parsed["assembly_recipe"],
                "model": parsed["model"],
                "contract": {"id": parsed["contract"]["id"], "sha256": parsed["contract"]["sha256"]},
                "arm": parsed["arm"],
                "tests": parsed["tests"],
                "extensions": parsed["extensions"],
                "created_at": now,
                "updated_at": now,
                "current_stage": "compilation",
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
    ) -> dict:
        """Stage 3 for factory.lab-package/2: verify archive/builder_receipt/pack_manifest & execute assembly_recipe."""
        rec = self.get(request_id)
        if rec is None:
            raise ValueError(f"Unknown v2 delivery request {request_id!r}")
        if rec.get("assembly_receipt") and rec["stages"]["image_assembly"]["status"] == "completed":
            return {
                "reused": True,
                "request_id": request_id,
                "assembly_receipt": rec["assembly_receipt"],
                "target_bundle": rec["target_bundle"],
                "model_pack": rec.get("_verified_model_pack"),
            }

        self._mark_stage(request_id, "image_assembly", "running")
        try:
            ce = rec["compiled_engine"]
            # 1. Verify builder_receipt exact digest and size.
            br_path = Path(builder_receipt_path).expanduser().resolve()
            if not br_path.is_file():
                raise StageError("image_assembly", "missing_builder_receipt", f"Builder receipt not found: {br_path}")
            br_sha, br_size = hash_file(br_path)
            if br_sha != ce["builder_receipt"]["sha256"] or br_size != int(ce["builder_receipt"]["size"]):
                raise StageError(
                    "image_assembly",
                    "builder_receipt_digest_mismatch",
                    "Builder receipt digest or size does not match package",
                    details={"expected": ce["builder_receipt"], "actual": {"sha256": br_sha, "size": br_size}},
                )
            builder_receipt_doc = json.loads(br_path.read_text(encoding="utf-8"))

            # 2. Verify compiled_engine.archive binary tarball & factory.compiled-engine/1 manifest.json.
            verified_archive = verify_compiled_engine_archive(
                archive_path,
                expected_sha256=ce["archive"]["sha256"],
                expected_size=int(ce["archive"]["size"]),
            )

            # 3. Resolve & pin lab_task.assembly_recipe.{ref, sha256}.
            recipe_ref = rec["assembly_recipe"]["ref"]
            recipe_sha = rec["assembly_recipe"]["sha256"]
            resolved_recipe = assembly_recipe_definition(
                recipe_ref,
                expected_sha256=recipe_sha,
                authorized_recipe_doc=authorized_recipe_doc,
            )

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

            # 5. Assemble runnable OCI image descriptor & assembly_receipt.
            install_dir = resolved_recipe["spec"].get("install_dir", "/opt/llamacpp").rstrip("/")
            exec_name = PurePosixPath(verified_archive["executable"]["path"]).name
            container_entrypoint = f"{install_dir}/{exec_name}"
            pinned_benchmarks = [
                {"test_id": t["id"], "profiled": bool(t.get("profiled", False)),
                 "benchmark": t.get("benchmark"), "workload": t.get("workload"), "repeats": t.get("repeats")}
                for t in (rec.get("tests") or [])
            ]
            has_profiled_pass = any(bool(t.get("profiled")) for t in (rec.get("tests") or []))
            image_inputs = {
                "assembly_recipe": {"ref": resolved_recipe["ref"], "sha256": resolved_recipe["sha256"]},
                "runtime_base": resolved_recipe["spec"].get("runtime_base"),
                "engine_archive_sha256": verified_archive["archive_sha256"],
                "executable": verified_archive["executable"],
                "files": verified_archive["files"],
                "container_entrypoint": container_entrypoint,
                "pinned_tools": pinned_benchmarks,
            }
            image_digest = "sha256:" + _sha256_canonical(image_inputs)

            bundle = assemble_target_bundle(
                request_id=request_id,
                candidate_revision={"engine_id": rec["engine_id"], "candidate_id": rec.get("candidate_id")},
                compile_result={
                    "image_digest": image_digest,
                    "base_image": resolved_recipe["spec"].get("runtime_base"),
                    "executable_path": container_entrypoint,
                    "executable_sha256": verified_archive["executable"]["sha256"],
                    "platform": resolved_recipe["spec"].get("platform"),
                    "requires": resolved_recipe["spec"].get("requires"),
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
                self._save()
            self._mark_stage(
                request_id,
                "image_assembly",
                "completed",
                details={
                    "image_digest": image_digest,
                    "container_entrypoint": container_entrypoint,
                    "executable_sha256": verified_archive["executable"]["sha256"],
                    "assembly_recipe_ref": resolved_recipe["ref"],
                    "assembly_recipe_sha256": resolved_recipe["sha256"],
                    "pack_manifest_sha256": model_spec["pack_manifest_sha256"],
                    "pack_member_count": len(verified_pack["members"]),
                },
            )
            return {
                "reused": False,
                "request_id": request_id,
                "assembly_receipt": assembly_receipt,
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


def validate_lab_package_v2(package: dict) -> dict:
    """Validate finalized factory.lab-package/2 and extract normalized fields.

    Uses compiled_engine.archive.sha256 as canonical engine_id, supports optional
    arm.role (falling back to contract.document.arms when omitted), and validates
    assembly_recipe.{ref, sha256}, model.{pack_manifest_sha256, pack_manifest_size,
    source_ref?}, and tests[].{id, profiled, workload, benchmark, repeats}.
    """
    if not isinstance(package, dict) or package.get("schema") != PACKAGE_V2_SCHEMA:
        raise ValueError(f"Expected {PACKAGE_V2_SCHEMA} package")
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
    _check_sha256(contract.get("sha256"), "contract.sha256")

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
    if "pack_manifest_size" in model:
        msz = model["pack_manifest_size"]
        if type(msz) is not int or msz <= 0:
            raise ValueError("lab_task.model.pack_manifest_size must be a positive integer")

    arm = lt.get("arm")
    if not isinstance(arm, dict) or not isinstance(arm.get("id"), str) or not arm["id"].strip():
        raise ValueError("lab_task.arm requires id, args, env")
    if not isinstance(arm.get("args"), list) or any(not isinstance(a, str) for a in arm["args"]):
        raise ValueError("lab_task.arm.args must be a list of strings")
    if not isinstance(arm.get("env"), dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in arm["env"].items()):
        raise ValueError("lab_task.arm.env must be a string-to-string map")

    # Resolve role: explicit arm.role (if present), else lookup arm.id in contract.document.arms.
    role = arm.get("role")
    if not role and isinstance(contract.get("document"), dict):
        for c_arm in contract["document"].get("arms") or []:
            if isinstance(c_arm, dict) and c_arm.get("id") == arm["id"] and c_arm.get("role"):
                role = c_arm["role"]
                break

    tests = lt.get("tests")
    if not isinstance(tests, list) or not tests:
        raise ValueError("lab_task.tests must be a non-empty list")
    for idx, t in enumerate(tests):
        if not isinstance(t, dict) or not isinstance(t.get("id"), str) or not t["id"].strip():
            raise ValueError(f"lab_task.tests[{idx}] requires id")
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

    return {
        "package_id": pkg_id,
        "engine_id": engine_id,
        "origin": dict(origin),
        "contract": dict(contract),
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
    clean = PurePosixPath(name.lstrip("./") if name.startswith("./") else name)
    if clean.is_absolute() or ".." in clean.parts or not str(clean) or str(clean) == ".":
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
                fp = tf.extractfile(member)
                if fp is None:
                    continue
                raw = fp.read()
                msha = hashlib.sha256(raw).hexdigest()
                members_by_path[rel] = (msha, len(raw))
                if rel == "manifest.json":
                    manifest_doc = json.loads(raw.decode("utf-8"))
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
        actual = members_by_path.get(fpath)
        if actual is None:
            raise StageError("image_assembly", "missing_archive_member", f"Archive missing declared file {fpath!r}")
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
    doc = json.loads(raw.decode("utf-8"))
    if not isinstance(doc, dict) or (doc.get("format") or doc.get("schema")) != PACK_MANIFEST_SCHEMA:
        raise StageError(
            "model_readiness",
            "invalid_pack_manifest",
            f"Expected pack manifest with format={PACK_MANIFEST_SCHEMA!r}",
        )
    entries = doc.get("files") or doc.get("members") or []
    if not isinstance(entries, list) or not entries:
        raise StageError("model_readiness", "invalid_pack_manifest", "Pack manifest lists no model files/shards")

    members: list[dict[str, Any]] = []
    total_bytes = 0
    for row in entries:
        if not isinstance(row, dict) or not row.get("name") or not row.get("sha256") or row.get("size") is None:
            raise StageError("model_readiness", "invalid_pack_manifest", "Each pack manifest file requires name, sha256, size")
        _check_sha256(row["sha256"], "pack_manifest.file.sha256")
        sz = int(row["size"])
        members.append({
            "name": str(row["name"]),
            "sha256": str(row["sha256"]),
            "size": sz,
            "role": str(row.get("role") or "shard"),
        })
        total_bytes += sz

    return {
        "format": "gguf-split" if len(members) > 1 else "files",
        "pack_manifest_sha256": actual_sha,
        "pack_manifest_size": actual_size,
        "model_id": doc.get("model_id") or doc.get("model") or doc.get("name"),
        "first": doc.get("first") or members[0]["name"],
        "members": members,
        "total_bytes": total_bytes,
    }

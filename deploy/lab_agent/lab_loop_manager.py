#!/usr/bin/env python3
"""N-Spark Lab Manager & M2 HTTP Mailbox Gateway on Software Factory PC (tpcbluezone2).

Provides BOTH:
1) Native M2 HTTP Mailbox Gateway (100% compatible with unmodified RemoteMailbox / LabManager /
   Scheduler / Studio / RSI reproduce / RSI iterate / PR #72 RSI diagnosis inbox) routed
   transparently across N DGX Sparks defined in sparks.json:
     GET  /v1/health
     GET  /v1/requests
     GET  /v1/queue
     GET  /v1/queue/<id> (Factory device queue admission)
     GET/PUT  /v1/requests/<id>/package
     GET/POST /v1/requests/<id>/messages
     HEAD/GET/PUT /v1/requests/<id>/files/<sha256>
     POST /v1/requests/<id>/blobs
     HEAD/GET/PUT /v1/requests/<id>/blobs/<sha256>
     GET  /v1/requests/<id>/diagnoses
2) High-level N-Spark Lab Manager Control API:
     GET  /v1/targets
     GET  /v1/runs  &  GET /v1/runs/<run_id>
     GET  /v1/experiments     (RSI -> Lab Manager: inspect active experiments & optional diagnostics)
     GET  /v1/diagnostics     (RSI -> Lab Manager: inspect optional diagnostic tests catalog)
     POST /v1/experiments     (RSI -> Lab Manager: submit new inference engine / standalone diagnostic run)
     POST /v1/investigations  (Lab Manager -> RSI: request report-linked diagnosis)
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import hmac
import http.client
from http.server import ThreadingHTTPServer
import inspect
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from weakref import WeakValueDictionary

from deploy.lab_agent.device_dispatch import DeviceDispatcher
from deploy.lab_agent.device_queue import QueueFull
from deploy.lab_agent.diagnostic_params import STREAMING_LIMITS, VARIANCE_LIMITS, validate_probe_params
from jiuwenswarm.factory import release as release_mod
from jiuwenswarm.factory.blobstore import BlobStore, _fsync_dir
from jiuwenswarm.factory.contract_v2 import file_sha256
from jiuwenswarm.factory.lab_agent import LabAgent, lab_profile
from jiuwenswarm.factory.lab_baseline_reuse import BaselineReuseRegistry, compute_metric_comparison
from jiuwenswarm.factory.lab_collect import record_terminal
from jiuwenswarm.factory.lab_control.targets import Target, TargetRegistry
from jiuwenswarm.factory.lab_discord import DiscordReportNotifier, DiscordWebhookConfig
from jiuwenswarm.factory.lab_discord_outbox import DiscordNotificationOutbox
from jiuwenswarm.factory.lab_http import DELIVERY_RECEIPT_HEADER, RemoteError, RemoteMailbox, read_token
from jiuwenswarm.factory.lab_http import _Handler as MailboxHandler
from jiuwenswarm.factory.lab_mailbox import MailboxError, TERMINAL, canonical, request_id_for, request_published
from jiuwenswarm.factory.lab_manager import (
    LabManager,
    delivery_report_message,
    package_run_id,
    return_problems,
    verdict_of,
)
from jiuwenswarm.factory.lab_packaging import (
    DeliveryConflictError,
    SourceDeliveryPipeline,
    StageError,
    WAVE_COMPARISON_EXTENSION,
    build_model_pack_descriptor,
    inspect_custody_transition,
    match_staged_model,
    validate_lab_package_v2,
)
from jiuwenswarm.factory.lab_screening_wave import LabScreenings
from jiuwenswarm.factory.redact import sanitize
from jiuwenswarm.factory.store import FactoryError, NotFound, Store


def _derive_request_id(task_id: str, package_id: str, idem_key: str, run_id: str | None = None) -> str:
    """Derive canonical request_id compatible with both M2 and run-aware request_id_for()."""
    if run_id is not None:
        try:
            params = inspect.signature(request_id_for).parameters
            if "run_id" in params:
                return request_id_for(task_id, package_id, idem_key, run_id=run_id)
        except (TypeError, ValueError):
            pass
    return request_id_for(task_id, package_id, idem_key)


def _package_contract_document(package: dict) -> dict:
    document = (package.get("contract") or {}).get("document")
    if isinstance(document, str):
        document = json.loads(document)
    return document if isinstance(document, dict) else {}


def _subject_manifest_sha256(contract_doc: dict) -> str | None:
    """Read direct contract pins without inferring a choice from a list of arm-specific packs."""
    subject = contract_doc.get("subject")
    model = subject.get("model") if isinstance(subject, dict) else None
    if not isinstance(model, dict):
        return None
    digest = None
    for key in ("pack_manifest_sha256", "manifest_sha256"):
        if model.get(key) is None:
            continue
        pin = str(model[key]).strip().lower().removeprefix("sha256:")
        if not re.fullmatch(r"[a-f0-9]{64}", pin) or (digest and pin != digest):
            raise TargetConfigError("Invalid or conflicting model manifest pins", code="model_pack_mismatch")
        digest = pin
    return digest


def _package_custody_summary(package: dict) -> dict:
    """Extract canonical custody metadata from v1 or forward-compatible v2 lab packages."""
    pkg_sha = hashlib.sha256(canonical(package).encode("utf-8")).hexdigest()
    origin = package.get("origin") if isinstance(package.get("origin"), dict) else {}
    lab_task = package.get("lab_task") if isinstance(package.get("lab_task"), dict) else {}
    compiled = package.get("compiled_engine") if isinstance(package.get("compiled_engine"), dict) else {}
    subjects = package.get("subjects") if isinstance(package.get("subjects"), dict) else {}
    base_commit = None
    head_tree = None
    recipe = None
    for sub in subjects.values():
        if not isinstance(sub, dict):
            continue
        payload = sub.get("payload") if isinstance(sub.get("payload"), dict) else {}
        if payload.get("format") == "source-bundle":
            base_commit = payload.get("base_commit")
            head_tree = payload.get("head_tree")
            recipe = payload.get("recipe")
            break
    contract = package.get("contract") if isinstance(package.get("contract"), dict) else {}
    contract_doc = _package_contract_document(package)
    loop_ext = ((contract_doc.get("extensions") or {}).get("factory.lab-loop")) or {}
    v2_ext = ((lab_task.get("extensions") or {}).get("factory.lab-package-v2")) or {}
    model_v2 = lab_task.get("model") if isinstance(lab_task.get("model"), dict) else {}
    arm_v2 = lab_task.get("arm") if isinstance(lab_task.get("arm"), dict) else {}
    assembly_v2 = lab_task.get("assembly_recipe") if isinstance(lab_task.get("assembly_recipe"), dict) else {}
    release_pack = (((package.get("release") or {}).get("document") or {}).get("pack")) or {}
    pack_sha = (
        model_v2.get("pack_manifest_sha256")
        or v2_ext.get("pack_manifest_sha256")
        or (release_pack.get("manifest") or {}).get("sha256")
        or _subject_manifest_sha256(contract_doc)
        or loop_ext.get("pack_manifest_sha256")
    )
    resolved_role = arm_v2.get("role") or v2_ext.get("role") or origin.get("role") or loop_ext.get("role")
    if not resolved_role and arm_v2.get("id") and isinstance(contract_doc.get("arms"), list):
        for c_arm in contract_doc["arms"]:
            if isinstance(c_arm, dict) and c_arm.get("id") == arm_v2["id"] and c_arm.get("role"):
                resolved_role = c_arm["role"]
                break
    archive_sha = (compiled.get("archive") or {}).get("sha256") if isinstance(compiled.get("archive"), dict) else None
    return {
        "package_id": package.get("package_id"),
        "package_sha256": pkg_sha,
        "schema": package.get("schema"),
        "task_id": origin.get("task_id"),
        "node_id": origin.get("node_id"),
        "run_id": origin.get("run_id") or package_run_id(package),
        "candidate_id": origin.get("candidate_id") or v2_ext.get("candidate_id") or loop_ext.get("candidate_id"),
        "role": resolved_role,
        "engine_id": archive_sha or v2_ext.get("engine_id") or compiled.get("id") or compiled.get("pack_id") or loop_ext.get("engine_id"),
        "pack_manifest_sha256": pack_sha,
        "pack_manifest_size": model_v2.get("pack_manifest_size"),
        "model_source_ref": model_v2.get("source_ref"),
        "assembly_recipe_ref": assembly_v2.get("ref"),
        "assembly_recipe_sha256": assembly_v2.get("sha256"),
        "base_commit": base_commit,
        "head_tree": head_tree,
        "recipe": recipe or assembly_v2.get("ref"),
        "contract_id": contract.get("id"),
        "contract_sha256": contract.get("sha256"),
    }


class TargetConfigError(ValueError):
    """Raised when no eligible target satisfies hardware/model/readiness requirements."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "target_not_ready",
        target_id: str | None = None,
        issues: list[str] | None = None,
        details: dict | None = None,
        http_status: int = 412,
    ):
        super().__init__(message)
        self.code = code
        self.target_id = target_id
        self.issues = list(issues or [])
        self.details = dict(details or {})
        self.http_status = http_status

    def to_dict(self) -> dict:
        return {
            "error": str(self),
            "code": self.code,
            "target_id": self.target_id,
            "issues": self.issues,
            "details": self.details,
        }


def _normalize_models_map(raw_models) -> dict[str, dict] | None:
    if not isinstance(raw_models, dict):
        return None
    normalized: dict[str, dict] = {}
    for model_id, entry in raw_models.items():
        key = str(model_id).strip()
        if not key:
            continue
        if isinstance(entry, str):
            normalized[key] = {
                "aliases": [],
                "ready": True,
                "readable": True,
                "path": entry,
                "reason": None,
            }
            continue
        if not isinstance(entry, dict):
            continue
        aliases = [str(a).strip() for a in (entry.get("aliases") or []) if str(a).strip()]
        readable = entry.get("readable", True) is True
        ready = entry.get("ready", readable) is True
        norm = dict(entry)
        norm["aliases"] = aliases
        norm["readable"] = readable
        norm["ready"] = ready and readable
        norm["reason"] = entry.get("reason")
        normalized[key] = norm
    return normalized


def _normalize_target_capabilities(cfg: dict, health_body: dict | None) -> tuple[dict, dict, dict]:
    """Merge optional static target capabilities with live target /v1/health capabilities."""
    live = health_body if isinstance(health_body, dict) else {}
    live_target = live.get("target") if isinstance(live.get("target"), dict) else {}
    live_caps = live.get("capabilities") if isinstance(live.get("capabilities"), dict) else None
    live_readiness = live.get("readiness") if isinstance(live.get("readiness"), dict) else None
    cfg_caps = cfg.get("capabilities") if isinstance(cfg.get("capabilities"), dict) else None
    cfg_readiness = cfg.get("readiness") if isinstance(cfg.get("readiness"), dict) else None

    target_meta = {
        "lab_id": live_target.get("lab_id") or cfg["target_id"],
        "profile": live_target.get("profile") or cfg.get("profile"),
        "arch": live_target.get("arch") or cfg.get("arch"),
    }

    merged_caps: dict = {}
    if cfg_caps:
        merged_caps.update(cfg_caps)
    if live_caps:
        merged_caps.update(live_caps)

    if "recipes" in merged_caps and isinstance(merged_caps["recipes"], list):
        merged_caps["recipes"] = [str(r) for r in merged_caps["recipes"] if str(r).strip()]
    if "models" in merged_caps:
        norm_models = _normalize_models_map(merged_caps["models"])
        if norm_models is not None:
            merged_caps["models"] = norm_models

    advertised = bool(live_caps is not None or live_readiness is not None or cfg_caps is not None or cfg_readiness is not None)
    issues: list[str] = []
    ready = True

    if cfg_readiness is not None and live_readiness is None:
        if cfg_readiness.get("ready") is False:
            ready = False
        issues.extend(str(i) for i in (cfg_readiness.get("issues") or []) if str(i).strip())

    if live_readiness is not None:
        if live_readiness.get("ready") is False:
            ready = False
        issues.extend(str(i) for i in (live_readiness.get("issues") or []) if str(i).strip())

    if merged_caps.get("build_cache_ready") is False:
        ready = False
        if not any("build_cache" in i.lower() for i in issues):
            issues.append("build_cache_not_ready")

    readiness = {
        "ready": ready,
        "advertised": advertised,
        "issues": issues,
    }
    return target_meta, merged_caps, readiness


def _match_model_capability(
    models_map: dict[str, dict], requested: str, manifest_sha256: str | None = None,
) -> tuple[str | None, dict | None]:
    needle = requested.strip().lower()
    if not needle:
        return None, None
    for model_id, entry in models_map.items():
        if manifest_sha256:
            # The native worker resolves an exact ID or alias. Its own entry
            # must carry the pin, even if another local pack has that digest.
            if requested == model_id or requested in (entry.get("aliases") or []):
                if entry.get("pack_manifest_sha256") == manifest_sha256:
                    return model_id, entry
                return None, None
            continue
        if model_id.lower() == needle:
            return model_id, entry
        for sha_key in ("pack_manifest_sha256", "sha256"):
            sha_val = entry.get(sha_key)
            if isinstance(sha_val, str) and sha_val.strip().lower() == needle:
                return model_id, entry
        for alias in entry.get("aliases") or []:
            if str(alias).lower() == needle:
                return model_id, entry
        path_val = entry.get("path")
        if path_val and Path(str(path_val)).name.lower() == needle:
            return model_id, entry
    return None, None


def _extract_package_requirements(package: dict) -> dict:
    """Extract generic target profile, build recipes, and logical model requirements from a v1 or v2 package."""
    contract_doc = _package_contract_document(package)
    extensions = contract_doc.get("extensions") or {}
    ctrl_ext = extensions.get("factory.lab-control") if isinstance(extensions.get("factory.lab-control"), dict) else {}
    loop_ext = extensions.get("factory.lab-loop") if isinstance(extensions.get("factory.lab-loop"), dict) else {}
    lab_task_obj = package.get("lab_task") if isinstance(package.get("lab_task"), dict) else {}

    target_field = contract_doc.get("target")
    contract_profile = target_field.get("profile") if isinstance(target_field, dict) else target_field
    if lab_task_obj.get("lab_profile"):
        req_profile = lab_task_obj.get("lab_profile")
    elif "lab_task" in package:
        req_profile = lab_profile(package)
        if isinstance(req_profile, dict):
            req_profile = req_profile.get("profile")
    else:
        req_profile = contract_profile or None
    if contract_profile and req_profile != contract_profile:
        raise TargetConfigError(
            "Lab task profile differs from the sealed contract", code="target_profile_mismatch",
            details={"required_profile": contract_profile, "task_profile": req_profile},
        )
    affinity = ctrl_ext.get("target_affinity")
    team_id = ctrl_ext.get("team_id")
    simulate_failure = bool(loop_ext.get("simulate_failure", False))

    subjects = package.get("subjects") if isinstance(package.get("subjects"), dict) else {}
    recipes: list[str] = []
    source_subjects: list[str] = []
    for sub_name, sub_spec in subjects.items():
        if not isinstance(sub_spec, dict):
            continue
        payload = sub_spec.get("payload") if isinstance(sub_spec.get("payload"), dict) else {}
        if payload.get("format") == "source-bundle":
            source_subjects.append(str(sub_name))
            recipe = payload.get("recipe")
            if recipe and str(recipe) not in recipes:
                recipes.append(str(recipe))

    release = package.get("release") if isinstance(package.get("release"), dict) else {}
    release_doc = release.get("document") if isinstance(release.get("document"), dict) else {}
    engine = release_doc.get("engine") or {}
    release_profile = (engine.get("requires") or {}).get("profile") if isinstance(engine, dict) else None
    if release_profile and req_profile and release_profile != req_profile:
        raise TargetConfigError("Release and task profiles conflict", code="target_profile_mismatch")
    req_profile = req_profile or release_profile
    eligible = ctrl_ext.get("eligible_profiles")
    if eligible is not None and (not isinstance(eligible, list) or not eligible
                                 or any(p not in ("bluezone-sm89", "spark-gb10") for p in eligible)
                                 or (req_profile and req_profile not in eligible)):
        raise TargetConfigError("Invalid or conflicting eligible profiles", code="target_profile_mismatch")
    headroom = ctrl_ext.get("min_free_vram_bytes", 0)
    if type(headroom) is not int or headroom < 0:
        raise ValueError("min_free_vram_bytes must be a nonnegative integer")
    has_attached_pack = bool(release_doc.get("pack"))

    contract_subject = contract_doc.get("subject")
    model = contract_subject.get("model") if isinstance(contract_subject, dict) else None
    model = model if isinstance(model, dict) else {}
    digest = _subject_manifest_sha256(contract_doc)
    models: list[str] = []
    pack = {}
    if package.get("schema") == "factory.lab-package/2":
        # V2 weights can arrive after custody. An exact cache hit is a preference,
        # never a substitute for the release and blob checks at dispatch.
        task_model = lab_task_obj.get("model") or {}
        pack = {key: task_model.get(key) for key in ("pack_manifest_sha256", "pack_manifest_size")}
        compiled = extensions.get("factory.compiled-lab-task", {})
        if not isinstance(compiled, dict):
            raise ValueError("The pinned compiled delivery settings must be an object")
        if ("model" in compiled and compiled["model"] != task_model) or (
            digest and digest != pack.get("pack_manifest_sha256")
        ):
            raise TargetConfigError("Lab task model differs from the sealed contract", code="model_pack_mismatch")
        task_ext = lab_task_obj.get("extensions") or {}
        affinity = task_ext.get("target_affinity") or affinity
        if team_id and task_ext.get("team_id") and task_ext["team_id"] != team_id:
            raise TargetConfigError("Lab task team differs from the sealed contract", code="target_team_mismatch")
        team_id = team_id or task_ext.get("team_id")
    elif not simulate_failure and not has_attached_pack:
        sealed_name = model.get("name") if source_subjects else None
        if source_subjects and digest:
            pack = {"pack_manifest_sha256": digest, "delivery_mode": "staged"}
        explicit_model = sealed_name or loop_ext.get("model_id") or loop_ext.get("model_ref")
        if isinstance(explicit_model, str) and explicit_model.strip():
            models.append(explicit_model.strip())
        elif source_subjects:
            arms = (lab_task_obj.get("arms")) or {}
            arm_subjects = [
                str(arm.get("subject"))
                for arm in arms.values()
                if isinstance(arm, dict) and arm.get("subject") in source_subjects
            ]
            for s in (arm_subjects or source_subjects):
                if s not in models:
                    models.append(s)

    return {
        "profile": req_profile,
        "eligible_profiles": eligible,
        "min_free_vram_bytes": headroom,
        "target_affinity": affinity,
        "team_id": team_id,
        "recipes": recipes,
        "models": models,
        "pack": pack,
        "simulate_failure": simulate_failure,
        "has_attached_pack": has_attached_pack,
    }

STREAM_BLOCK = 1 << 20
HTTP_TIMEOUT = float(os.environ.get("FACTORY_LAB_HTTP_TIMEOUT", "300"))
M2_REQ_ROUTE = re.compile(
    r"^/v1/requests/(?P<id>labreq-[a-f0-9]{16,64})(?:/(?P<what>package|messages|files|blobs|diagnoses|readiness)(?:/(?P<sha>[^/]+))?)?$"
)
CUSTODY_ROUTE = re.compile(r"^/v1/requests/(?P<id>labreq-[a-f0-9]{16,64})/custody$")
DELIVERY_ROUTE = re.compile(r"^/v1/deliveries/(?P<id>labreq-[a-f0-9]{16,64})$")
PACKAGE_V2_ACTION_ROUTE = re.compile(
    r"^/v1/packages/v2/(?P<id>labreq-[a-f0-9]{16,64})/(?P<action>assemble|dispatch|collect)$"
)
RUN_ROUTE = re.compile(r"^/v1/runs/(?P<id>[A-Za-z0-9._-]+)$")

# Shared vocabulary mapping aligned with RSI-Lab integration brief (one unified term per measurement + boundary).
SHARED_VOCABULARY = {
    "decode": {
        "unified_term": "decode_rate",
        "default_unit": "tokens/s",
        "default_timing_source": "client_stream_tokens",
        "default_boundary": "client_stream_first_to_last_token",
        "default_memory_pool": None,
    },
    "decode_rate": {
        "unified_term": "decode_rate",
        "default_unit": "tokens/s",
        "default_timing_source": "server_timings.predicted_per_second",
        "default_boundary": "server_decode_after_first_token",
        "default_memory_pool": None,
    },
    "decode_tokens_per_second": {
        "unified_term": "decode_rate",
        "default_unit": "tokens/s",
        "default_timing_source": "server_timings.predicted_per_second",
        "default_boundary": "server_decode_after_first_token",
        "default_memory_pool": None,
    },
    "prefill": {
        "unified_term": "prefill_rate",
        "default_unit": "tokens/s",
        "default_timing_source": "server_timings.prompt_per_second",
        "default_boundary": "server_prompt_eval",
        "default_memory_pool": None,
    },
    "prefill_rate": {
        "unified_term": "prefill_rate",
        "default_unit": "tokens/s",
        "default_timing_source": "server_timings.prompt_per_second",
        "default_boundary": "server_prompt_eval",
        "default_memory_pool": None,
    },
    "prefill_tokens_per_second": {
        "unified_term": "prefill_rate",
        "default_unit": "tokens/s",
        "default_timing_source": "server_timings.prompt_per_second",
        "default_boundary": "server_prompt_eval",
        "default_memory_pool": None,
    },
    "ttft": {
        "unified_term": "ttft",
        "default_unit": "ms",
        "default_timing_source": "server_timings.prompt_ms",
        "default_boundary": "server_prompt_eval_ms",
        "default_memory_pool": None,
    },
    "ttft_ms": {
        "unified_term": "ttft",
        "default_unit": "ms",
        "default_timing_source": "server_timings.prompt_ms",
        "default_boundary": "server_prompt_eval_ms",
        "default_memory_pool": None,
    },
    "client_ttft_ms": {
        "unified_term": "ttft",
        "default_unit": "ms",
        "default_timing_source": "client_stream_first_token",
        "default_boundary": "client_request_to_first_token",
        "default_memory_pool": None,
    },
    "total_request_duration_ms": {
        "unified_term": "whole_request_latency",
        "default_unit": "ms",
        "default_timing_source": "client_request_wall_clock",
        "default_boundary": "client_request_start_to_response_complete",
        "default_memory_pool": None,
    },
    "server_prompt_eval_ms": {
        "unified_term": "server_prompt_eval_time",
        "default_unit": "ms",
        "default_timing_source": "server_timings.prompt_ms",
        "default_boundary": "server_prompt_eval_ms",
        "default_memory_pool": None,
    },
    "server_prompt_eval_time": {
        "unified_term": "server_prompt_eval_time",
        "default_unit": "ms",
        "default_timing_source": "server_timings.prompt_ms",
        "default_boundary": "server_prompt_eval_ms",
        "default_memory_pool": None,
    },
    "whole_request_latency": {
        "unified_term": "whole_request_latency",
        "default_unit": "ms",
        "default_timing_source": "client_whole_request_fallback",
        "default_boundary": "client_whole_request_elapsed_ms",
        "default_memory_pool": None,
    },
    "peak_memory": {
        "unified_term": "peak_memory",
        "default_unit": "bytes",
        "default_timing_source": "container_cgroup_v2",
        "default_boundary": "container_cgroup_memory_peak",
        "default_memory_pool": None,
    },
    "decode_rate_cv_pct": {
        "unified_term": "decode_rate_cv_pct",
        "default_unit": "%",
        "default_timing_source": "server_timings.predicted_per_second",
        "default_boundary": "repeat_variance_cv_pct",
        "default_memory_pool": None,
    },
    "client_ttft_cv_pct": {
        "unified_term": "client_ttft_cv_pct",
        "default_unit": "%",
        "default_timing_source": "client_stream_first_token",
        "default_boundary": "repeat_variance_cv_pct",
        "default_memory_pool": None,
    },
    "ttft_cv_pct": {  # Historical server-side variance records.
        "unified_term": "ttft_cv_pct",
        "default_unit": "%",
        "default_timing_source": "server_timings.prompt_ms",
        "default_boundary": "repeat_variance_cv_pct",
        "default_memory_pool": None,
    },
    "server_prompt_eval_cv_pct": {
        "unified_term": "server_prompt_eval_cv_pct",
        "default_unit": "%",
        "default_timing_source": "server_timings.prompt_ms",
        "default_boundary": "repeat_variance_cv_pct",
        "default_memory_pool": None,
    },
    "total_request_duration_cv_pct": {
        "unified_term": "total_request_duration_cv_pct",
        "default_unit": "%",
        "default_timing_source": "client_request_wall_clock",
        "default_boundary": "repeat_variance_cv_pct",
        "default_memory_pool": None,
    },
    "p99_tail_latency_ms": {
        "unified_term": "p99_tail_latency",
        "default_unit": "ms",
        "default_timing_source": "client_stream_first_token",
        "default_boundary": "cold_req_1_tail",
        "default_memory_pool": None,
    },
    "bit_exact_parity": {
        "unified_term": "bit_exact_parity",
        "default_unit": "ratio",
        "default_timing_source": "deterministic_greedy_parity",
        "default_boundary": "greedy_flags_off",
        "default_memory_pool": None,
    },
}

# Optional standalone diagnostic tests (off by default; RSI discovers via GET /v1/experiments and runs via POST /v1/experiments).
OPTIONAL_DIAGNOSTIC_TESTS: dict[str, dict] = {
    "streaming_latency": {
        "id": "streaming_latency",
        "title": "Streaming Latency",
        "description": "Time one short stream from send to first nonempty content and completion. Report server prompt evaluation separately.",
        "default_enabled": False,
        "default_params": {"n_predict": 12},
        "limits": STREAMING_LIMITS,
        "metrics": ["client_ttft_ms", "total_request_duration_ms", "server_prompt_eval_ms"],
        "requires_tools": [],
    },
    "repeat_variance": {
        "id": "repeat_variance",
        "title": "Repeat Variance Probe",
        "description": "Warm up once, then measure repeated requests with the same prompt, fixed seed and prompt caching disabled.",
        "default_enabled": False,
        "default_params": {"repeats": 5, "n_predict": 32},
        "limits": VARIANCE_LIMITS,
        "metrics": ["decode_rate_cv_pct", "client_ttft_cv_pct", "server_prompt_eval_cv_pct", "total_request_duration_cv_pct"],
        "requires_tools": [],
    },
    "long_context_probe": {
        "id": "long_context_probe",
        "title": "Long-Context Prefill & Decode Probe",
        "description": "Evaluate prefill throughput, TTFT, and decode speed on a longer synthetic prompt bounded to the target context window.",
        "default_enabled": False,
        "default_params": {"target_prompt_words": 512, "n_predict": 32},
        "metrics": [
            "long_context_prefill_tokens_per_second",
            "long_context_decode_tokens_per_second",
            "long_context_client_ttft_ms",
            "long_context_server_prompt_eval_ms",
            "long_context_total_request_duration_ms",
        ],
        "requires_tools": [],
    },
    "prefill_sweep": {
        "id": "prefill_sweep",
        "title": "Prefill Prompt-Length Sweep",
        "description": "Sweep multiple prompt depths with cache_prompt=false to map prefill throughput and TTFT scaling.",
        "default_enabled": False,
        "default_params": {"prompt_word_lengths": [64, 256, 512], "n_predict": 8},
        "metrics": ["prefill_sweep_min_tps", "prefill_sweep_max_tps", "prefill_sweep_max_ttft_ms", "prefill_sweep_max_server_prompt_eval_ms"],
        "requires_tools": [],
    },
    "nsys_profile": {
        "id": "nsys_profile",
        "title": "Nsight Systems Profile Capture",
        "description": "Run a separate bounded nsys profile capture after the unprofiled speed run when nsys is installed on the target.",
        "default_enabled": False,
        "default_params": {"n_predict": 16},
        "metrics": ["nsys_profile_duration_ms"],
        "requires_tools": ["nsys"],
    },
}


def _resolve_physical_device_id(
    *,
    run_ctx: dict,
    telemetry: dict,
    body: dict,
    target_id: str,
    target_profile: str,
) -> str | None:
    """Resolve one stable physical-device ID without falling back to routing names (target_id/target_profile)."""
    setup_text = str((body.get("sections") or {}).get("setup") or "")
    m_phys = re.search(r"\bphysical_device_id=([^\s,;]+)", setup_text)
    for candidate in (
        run_ctx.get("physical_device_id"),
        run_ctx.get("hardware"),
        telemetry.get("physical_device_id"),
        telemetry.get("hardware"),
        m_phys.group(1) if m_phys else None,
    ):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()

    host = telemetry.get("host")
    if isinstance(host, str) and host.strip():
        host_clean = host.strip()
        return f"{host_clean}/{target_profile}" if target_profile else host_clean

    m_host = re.search(r"\bhost=([^\s,;]+)", setup_text)
    if m_host:
        host_clean = m_host.group(1).strip()
        return f"{host_clean}/{target_profile}" if target_profile else host_clean

    return None


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def factory_run_id(source_home: str, task_id: str) -> str:
    return hashlib.sha256(f"{source_home}\0{task_id}".encode()).hexdigest()[:24]


class MeasurementIndex:
    """Rebuildable SQLite measurement index over immutable Factory Store reports."""

    def __init__(self, db_path: Path, factory_home: Path):
        self.db_path = db_path
        self.factory_home = factory_home
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _init_schema(self):
        with self._lock, self._connect() as db:
            cols = {row[1]: row for row in db.execute("PRAGMA table_info(measurements)").fetchall()}
            required_cols = {"timing_source", "aggregation", "sample_count", "measurement_status"}
            if cols and (not required_cols.issubset(cols) or cols.get("value", (None, None, None, 0))[3] == 1):
                db.execute("DROP TABLE measurements")
            db.execute("""
                CREATE TABLE IF NOT EXISTS measurements (
                    id TEXT PRIMARY KEY,
                    unified_metric TEXT NOT NULL,
                    original_metric TEXT NOT NULL,
                    value REAL,
                    unit TEXT NOT NULL,
                    timing_source TEXT,
                    boundary TEXT,
                    memory_pool TEXT,
                    aggregation TEXT,
                    sample_count INTEGER,
                    measurement_status TEXT NOT NULL DEFAULT 'measured',
                    arm TEXT NOT NULL,
                    test_id TEXT NOT NULL,
                    workload TEXT,
                    model TEXT,
                    hardware TEXT,
                    target_id TEXT,
                    target_profile TEXT,
                    environment TEXT,
                    protocol TEXT,
                    baseline TEXT,
                    engine_revision TEXT,
                    release_digest TEXT,
                    admitted_release_digest TEXT,
                    launch_digest TEXT,
                    outcome TEXT,
                    factory_run_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    report_sha256 TEXT NOT NULL,
                    report_pointer TEXT NOT NULL,
                    supporting_files_json TEXT NOT NULL,
                    samples_json TEXT,
                    recorded_at TEXT NOT NULL
                )
            """)
            db.execute("CREATE INDEX IF NOT EXISTS idx_meas_unified ON measurements(unified_metric, workload, model, hardware)")
            db.execute("CREATE INDEX IF NOT EXISTS idx_meas_req ON measurements(request_id, factory_run_id)")
            db.execute("CREATE INDEX IF NOT EXISTS idx_meas_pool ON measurements(unified_metric, memory_pool, boundary)")
            db.execute("CREATE INDEX IF NOT EXISTS idx_meas_status ON measurements(unified_metric, measurement_status, boundary)")
            existing_cols = {row[1] for row in db.execute("PRAGMA table_info(measurements)").fetchall()}
            for extra_col in ("engine_id", "candidate_id", "role", "pack_manifest_sha256"):
                if extra_col not in existing_cols:
                    db.execute(f"ALTER TABLE measurements ADD COLUMN {extra_col} TEXT")
            db.execute("CREATE INDEX IF NOT EXISTS idx_meas_task_role ON measurements(task_id, role, engine_id)")

    def _index_single_report(self, db: sqlite3.Connection, store: Store, task_id: str, request_id: str) -> int:
        report_aid = f"{request_id}:report.json"
        try:
            # Invalid receipts can still have stored attachments. Keep them out of rebuilds too.
            receipt = store.read(task_id, f"{request_id}:report")
            if receipt["kind"] != "lab_report" or receipt["values"].get("valid") is not True:
                return 0
            rep_art = store.read_artifact(task_id, report_aid)
            envelope = json.loads((self.factory_home / rep_art["location"]).read_bytes().decode("utf-8"))
        except Exception:
            return 0
        body = envelope.get("body")
        if not isinstance(body, dict) or body.get("schema") != "factory.lab-report/1":
            return 0

        report_sha = rep_art["sha256"]
        f_run_id = factory_run_id(str(self.factory_home), task_id)
        pkg_id = body.get("package_id")
        pkg = {}
        if pkg_id:
            try:
                pkg = json.loads(store.artifact_bytes(task_id, f"lab-package:{pkg_id}").decode("utf-8"))
            except Exception:
                pkg = {}
        contract_doc = _package_contract_document(pkg)
        target_profile = ((contract_doc.get("target") or {}).get("profile")) or ((body.get("setup") or {}).get("profile")) or ""
        target_id = ((body.get("lab") or {}).get("name")) or ""
        protocol = json.dumps(((contract_doc.get("measurement") or {}).get("protocol")) or {}, sort_keys=True, separators=(",", ":"))
        baseline_arms = [a["id"] for a in (contract_doc.get("arms") or []) if isinstance(a, dict) and a.get("role") == "baseline"]
        baseline = ",".join(baseline_arms) if baseline_arms else None
        engine_cfg = ((contract_doc.get("subject") or {}).get("engine")) or {}
        engine_rev = f"{engine_cfg.get('name', '')}@{engine_cfg.get('revision', '')}".strip("@") or None
        release_digest = ((pkg.get("release") or {}).get("digest")) or None
        admission = body.get("admission") or {}
        admitted_release_digest = admission.get("release_digest")
        launch_digest = admission.get("launch_digest")
        custody_meta = _package_custody_summary(pkg) if pkg else {}
        engine_id = custody_meta.get("engine_id")
        candidate_id = custody_meta.get("candidate_id")
        role_tag = custody_meta.get("role")
        pack_manifest_sha256 = (
            custody_meta.get("pack_manifest_sha256")
            or ((admission.get("pack") or {}).get("manifest_sha256"))
        )

        supporting_files = []
        telemetry = {}
        measurement_record = {}
        with sqlite3.connect(self.factory_home / "factory.sqlite") as fdb:
            frows = fdb.execute(
                "SELECT artifact_id, sha256, size, media_type, location FROM artifacts WHERE task_id=? AND artifact_id LIKE ?",
                (task_id, f"{request_id}:file:%"),
            ).fetchall()
        for aid, sha, sz, mtype, loc in frows:
            fname = aid.split(":")[-1]
            supporting_files.append({"name": fname, "artifact_id": aid, "sha256": sha, "size": sz, "media_type": mtype})
            if fname in ("spark-telemetry.json", "lab-telemetry.json", "telemetry.json"):
                try:
                    telemetry = json.loads((self.factory_home / loc).read_bytes().decode("utf-8"))
                except Exception:
                    telemetry = {}
            elif fname == "measurement-record.json":
                try:
                    rec_doc = json.loads((self.factory_home / loc).read_bytes().decode("utf-8"))
                    if isinstance(rec_doc, dict) and rec_doc.get("schema") == "factory.lab-measurement-record/1":
                        measurement_record = rec_doc
                except Exception:
                    measurement_record = {}

        semantics_map = telemetry.get("measurement_semantics") if isinstance(telemetry.get("measurement_semantics"), dict) else {}
        exec_info = telemetry.get("execution") if isinstance(telemetry.get("execution"), dict) else {}
        run_ctx = measurement_record.get("run_context") if isinstance(measurement_record.get("run_context"), dict) else {}
        if run_ctx.get("target_profile"):
            target_profile = str(run_ctx["target_profile"])
        hardware = _resolve_physical_device_id(
            run_ctx=run_ctx,
            telemetry=telemetry,
            body=body,
            target_id=target_id,
            target_profile=target_profile,
        )
        model = run_ctx.get("model") or telemetry.get("model") or exec_info.get("pack_dir_mounted") or ((contract_doc.get("subject") or {}).get("model") or {}).get("name")
        env_parts = [exec_info.get("execution_mode"), telemetry.get("host"), exec_info.get("image_id", "")[:19] if exec_info.get("image_id") else None]
        environment = run_ctx.get("environment") or "|".join([p for p in env_parts if p]) or ((body.get("setup") or {}).get("runner")) or None
        if run_ctx.get("baseline") is not None:
            baseline = run_ctx.get("baseline")
        workload_tool = ((contract_doc.get("workload") or {}).get("tool")) or ""

        count = 0
        recorded_at = envelope.get("at") or utc_now()
        supporting_files_json = json.dumps(supporting_files, sort_keys=True)
        body_results = body.get("results") or []

        def _upsert_row(
            row_id: str, unified: str, orig_metric: str, val: float | None, unit: str,
            timing_source: str | None, boundary: str | None, memory_pool: str | None,
            aggregation: str | None, sample_count: int, measurement_status: str,
            arm: str, test_id: str, workload: str | None, pointer: str, samples_obj,
        ):
            db.execute(
                """
                INSERT OR REPLACE INTO measurements (
                    id, unified_metric, original_metric, value, unit, timing_source, boundary, memory_pool,
                    aggregation, sample_count, measurement_status,
                    arm, test_id, workload, model, hardware, target_id, target_profile,
                    environment, protocol, baseline, engine_revision, release_digest,
                    admitted_release_digest, launch_digest, outcome, factory_run_id,
                    task_id, request_id, report_sha256, report_pointer,
                    supporting_files_json, samples_json, recorded_at,
                    engine_id, candidate_id, role, pack_manifest_sha256
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    row_id, unified, orig_metric, val, unit, timing_source, boundary, memory_pool,
                    aggregation, sample_count, measurement_status,
                    arm, test_id, workload, model, hardware,
                    target_id, target_profile, environment, protocol, baseline, engine_rev,
                    release_digest, admitted_release_digest, launch_digest, body.get("outcome"),
                    f_run_id, task_id, request_id, report_sha, pointer,
                    supporting_files_json,
                    json.dumps(samples_obj) if samples_obj is not None else None,
                    recorded_at,
                    engine_id, candidate_id, role_tag, pack_manifest_sha256,
                ),
            )

        rec_entries = measurement_record.get("measurements")
        if isinstance(rec_entries, list) and rec_entries:
            for rec in rec_entries:
                if not isinstance(rec, dict) or not rec.get("original_metric"):
                    continue
                orig_metric = str(rec["original_metric"])
                vocab = SHARED_VOCABULARY.get(orig_metric, {})
                unified = str(rec.get("unified_metric") or vocab.get("unified_term") or orig_metric)
                unit = str(rec.get("unit") or vocab.get("default_unit") or "unit")
                m_status = str(rec.get("measurement_status") or "measured")
                raw_val = rec.get("value")
                val = float(raw_val) if (m_status == "measured" and isinstance(raw_val, (int, float))) else None
                timing_source = rec.get("timing_source")
                boundary = rec.get("boundary")
                memory_pool = rec.get("memory_pool") if "memory_pool" in rec else vocab.get("default_memory_pool")
                aggregation = rec.get("aggregation")
                sample_count = int(rec.get("sample_count") or 0)
                arm = str(rec.get("arm") or "")
                test_id = str(rec.get("test_id") or "")
                workload = rec.get("workload")
                pointer = str(rec.get("report_pointer") or "")
                samples_obj = rec.get("samples") if isinstance(rec.get("samples"), list) else None
                if pointer.startswith("/body/results/"):
                    try:
                        r_idx = int(pointer.rsplit("/", 1)[-1])
                        if 0 <= r_idx < len(body_results) and isinstance(body_results[r_idx], dict):
                            body_samples = body_results[r_idx].get("samples")
                            if body_samples is not None:
                                samples_obj = body_samples
                    except (ValueError, IndexError):
                        pass
                    row_id = hashlib.sha256(f"{f_run_id}\0{request_id}\0{report_sha}\0{pointer}".encode()).hexdigest()[:32]
                else:
                    row_id = hashlib.sha256(
                        f"{f_run_id}\0{request_id}\0{report_sha}\0{pointer}\0{test_id}\0{orig_metric}\0{arm}\0{workload or ''}".encode()
                    ).hexdigest()[:32]
                _upsert_row(
                    row_id, unified, orig_metric, val, unit, timing_source, boundary, memory_pool,
                    aggregation, sample_count, m_status, arm, test_id, workload, pointer, samples_obj,
                )
                count += 1
            return count

        loop_ext = ((contract_doc.get("extensions") or {}).get("factory.lab-loop")) or {}
        deviations_text = str((body.get("sections") or {}).get("deviations") or "").lower()
        is_legacy_sim = (
            exec_info.get("execution_mode") == "simulated_failure"
            or bool(loop_ext.get("simulate_failure"))
            or "simulated failure" in deviations_text
        )
        for idx, row in enumerate(body_results):
            if not isinstance(row, dict) or "metric" not in row:
                continue
            orig_metric = str(row["metric"])
            raw_val = row.get("value")
            if raw_val is None and isinstance(row.get("samples"), list) and row["samples"]:
                raw_val = row["samples"][0]
            if not is_legacy_sim and not isinstance(raw_val, (int, float)):
                continue

            sem = semantics_map.get(orig_metric) if isinstance(semantics_map.get(orig_metric), dict) else {}
            vocab = SHARED_VOCABULARY.get(orig_metric, {})
            unified = sem.get("unified_term") or vocab.get("unified_term") or orig_metric
            unit = str(row.get("unit") or sem.get("unit") or vocab.get("default_unit") or "unit")
            memory_pool = sem.get("memory_pool") if "memory_pool" in sem else vocab.get("default_memory_pool")
            samples_list = row.get("samples") if isinstance(row.get("samples"), list) else None

            if is_legacy_sim:
                m_status = "simulated"
                val = None
                timing_source = None
                boundary = None
                aggregation = None
                sample_count = 0
                samples_list = None
            else:
                m_status = "measured"
                val = float(raw_val)
                timing_source = sem.get("timing_source") or vocab.get("default_timing_source")
                boundary = sem.get("boundary") or vocab.get("default_boundary")
                sample_count = len(samples_list) if samples_list is not None else 1
                aggregation = row.get("statistic") or (
                    "max" if orig_metric == "peak_memory"
                    else ("p99" if orig_metric == "p99_tail_latency_ms"
                          else ("single" if sample_count == 1 else "median"))
                )

            req_tag = row.get("request") or ""
            workload = f"{workload_tool}:{req_tag}" if workload_tool and req_tag else (req_tag or workload_tool or None)
            pointer = f"/body/results/{idx}"
            row_id = hashlib.sha256(f"{f_run_id}\0{request_id}\0{report_sha}\0{pointer}".encode()).hexdigest()[:32]
            _upsert_row(
                row_id, unified, orig_metric, val, unit, timing_source, boundary, memory_pool,
                aggregation, sample_count, m_status,
                str(row.get("arm") or ""), str(row.get("test_id") or ""), workload, pointer, samples_list,
            )
            count += 1
        return count

    def rebuild_from_store(self) -> dict:
        """Rebuild the entire SQLite index deterministically from immutable Factory artifacts."""
        started = datetime.now(timezone.utc)
        indexed_reports = 0
        indexed_rows = 0
        with self._lock, self._connect() as db:
            db.execute("DELETE FROM measurements")
            if (self.factory_home / "factory.sqlite").is_file():
                with sqlite3.connect(self.factory_home / "factory.sqlite") as fdb:
                    obs_rows = fdb.execute(
                        "SELECT task_id, obs_id FROM observations WHERE kind='lab_report' ORDER BY rowid"
                    ).fetchall()
                with Store(self.factory_home) as store:
                    for task_id, obs_id in obs_rows:
                        m = re.fullmatch(r"(labreq-[a-f0-9]{16,64}):report", obs_id or "")
                        if not m:
                            continue
                        n = self._index_single_report(db, store, task_id, m.group(1))
                        if n > 0:
                            indexed_reports += 1
                            indexed_rows += n
        elapsed_ms = round((datetime.now(timezone.utc) - started).total_seconds() * 1000.0, 2)
        return {
            "status": "rebuilt",
            "db_path": str(self.db_path),
            "factory_home": str(self.factory_home),
            "reports_indexed": indexed_reports,
            "measurements_indexed": indexed_rows,
            "elapsed_ms": elapsed_ms,
        }

    def index_request(self, task_id: str, request_id: str) -> int:
        with self._lock, self._connect() as db, Store(self.factory_home) as store:
            return self._index_single_report(db, store, task_id, request_id)

    def query(self, params: dict[str, str]) -> dict:
        clauses = []
        args = []
        metric = params.get("metric") or params.get("unified_metric")
        if metric:
            clauses.append("(unified_metric = ? OR original_metric = ?)")
            args.extend([metric, metric])
        m_status = params.get("measurement_status") or params.get("status")
        if m_status:
            clauses.append("measurement_status = ?")
            args.append(m_status)
        if params.get("physical_device_id") and not params.get("hardware"):
            clauses.append("hardware = ?")
            args.append(params["physical_device_id"])
        for col in (
            "timing_source", "boundary", "memory_pool", "aggregation", "arm", "workload",
            "model", "hardware", "target_id", "target_profile", "protocol", "baseline",
            "outcome", "request_id", "task_id", "release_digest",
            "engine_id", "candidate_id", "role", "pack_manifest_sha256",
        ):
            if col in params and params[col] != "":
                clauses.append(f"{col} = ?")
                args.append(params[col])
        if params.get("run_id"):
            clauses.append("factory_run_id = ?")
            args.append(params["run_id"])
        limit = min(max(int(params.get("limit", "100")), 1), 1000)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"SELECT * FROM measurements {where} ORDER BY recorded_at DESC, id ASC LIMIT ?"
        args.append(limit)
        with self._lock, self._connect() as db:
            rows = [dict(r) for r in db.execute(sql, args).fetchall()]
        for r in rows:
            r["physical_device_id"] = r.get("hardware")
            r["supporting_files"] = json.loads(r.pop("supporting_files_json"))
            raw_s = r.pop("samples_json")
            r["samples"] = json.loads(raw_s) if raw_s else None
        return {
            "schema": "lab-loop.measurements/1",
            "db_path": str(self.db_path),
            "count": len(rows),
            "filters": params,
            "measurements": rows,
        }


class NSparkLabManager:
    def __init__(self, config_path: Path):
        self.config_path = config_path
        self.config = json.loads(config_path.read_text(encoding="utf-8"))
        self.factory_home = Path(self.config["factory_home"]).expanduser().resolve()
        self.factory_home.mkdir(parents=True, exist_ok=True)
        self.contracts_dir = self.factory_home / "contracts"
        self.contracts_dir.mkdir(parents=True, exist_ok=True)
        self.state_file = self.factory_home.parent / "manager-runs.json"
        self.index_db_path = self.factory_home.parent / "measurement-index.sqlite"
        self.rsi_token_file = Path(self.config["rsi_token_file"]).expanduser()
        self.factory_token_file = Path(self.config["factory_token_file"]).expanduser()
        self._lock = threading.RLock()
        self._retry_lock = threading.Lock()
        self._v2_assembly_locks = WeakValueDictionary()
        self._rr_index = 0
        self._changed = threading.Condition(self._lock)
        self._stop = threading.Event()

        self.targets_cfg: dict[str, dict] = {}
        enabled_targets = []
        for entry in self.config.get("targets", []):
            tid = entry["target_id"]
            self.targets_cfg[tid] = dict(entry)
            if entry.get("enabled"):
                enabled_targets.append(Target(target_id=tid, team_id=entry["team_id"]))
        if not enabled_targets:
            raise ValueError("At least one Lab target must be enabled in config")

        self.registry = TargetRegistry(
            enabled_targets,
            allow_spillover=bool(self.config.get("allow_spillover", True)),
        )
        with Store(self.factory_home):
            pass

        self.runs: dict[str, dict] = {}
        self.req_to_target: dict[str, str] = {}
        self.req_custody: dict[str, dict] = {}
        self.profile_waves: dict[str, dict] = {}
        self.profile_bindings: dict[str, str] = {}
        self.delivery_views: dict[str, dict] = {}
        self.retries: dict[str, dict] = {}
        self.retry_intents: dict[str, dict] = {}
        self._load_state()
        self.baselines = BaselineReuseRegistry(self.factory_home.parent / "baseline-reuse.json")
        self.deliveries = SourceDeliveryPipeline(self.factory_home.parent / "source-deliveries.json")
        self.screenings = LabScreenings(self, self.factory_home / "lab-screenings")
        dispatch = self.config.get("device_queue", {})
        if not isinstance(dispatch, dict) or type(dispatch.get("enabled", False)) is not bool:
            raise ValueError("device_queue.enabled must be a boolean")
        self.dispatcher = DeviceDispatcher(self, dispatch) if dispatch.get("enabled") else None
        self.index = MeasurementIndex(self.index_db_path, self.factory_home)
        self.index.rebuild_from_store()

        raw_discord = self.config.get("discord")
        discord_cfg = DiscordWebhookConfig.optional(
            config_block=raw_discord,
            config_dir=self.config_path.parent,
            allow_local=isinstance(raw_discord, dict) and bool(raw_discord.get("allow_local", False)),
        )
        self.discord = DiscordReportNotifier(
            discord_cfg,
            state_file=self.factory_home / "discord-notifications.json",
        )
        self.discord_outbox = DiscordNotificationOutbox(self.discord, self.factory_home)

    def _load_state(self):
        if self.state_file.exists():
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            self.runs = data.get("runs", {})
            self.req_to_target = data.get("req_to_target", {})
            self.req_custody = data.get("req_custody", {})
            self.profile_waves = data.get("profile_waves", {})
            self.profile_bindings = data.get("profile_bindings", {})
            self.delivery_views = data.get("delivery_views", {})
            self.retries = data.get("retries", {})
            self.retry_intents = data.get("retry_intents", {})

    def _save_state(self):
        tmp = self.state_file.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as output:
            json.dump({"runs": self.runs, "req_to_target": self.req_to_target,
                       "req_custody": self.req_custody, "profile_waves": self.profile_waves,
                       "profile_bindings": self.profile_bindings,
                       "delivery_views": self.delivery_views, "retries": self.retries,
                       "retry_intents": self.retry_intents}, output)
            output.flush()
            os.fsync(output.fileno())
        tmp.replace(self.state_file)
        _fsync_dir(self.state_file.parent)

    def _bind_request_custody(
        self,
        request_id: str,
        target_id: str,
        package: dict,
        *,
        published: bool = False,
    ) -> dict:
        """Record or verify canonical package custody for request_id (#145).

        Raises DeliveryConflictError (409) if an existing request_id receives a
        changed payload, while preserving target and revision binding on retries.
        """
        summary = _package_custody_summary(package)
        with self._lock:
            existing = self.req_custody.get(request_id)
            if existing is not None:
                if existing.get("package_sha256") and existing["package_sha256"] != summary["package_sha256"]:
                    raise DeliveryConflictError(
                        f"Request {request_id} is already bound to a different sealed package payload",
                        details={
                            "request_id": request_id,
                            "target_id": existing.get("target_id"),
                            "existing_package_id": existing.get("package_id"),
                            "existing_package_sha256": existing.get("package_sha256"),
                            "incoming_package_id": summary.get("package_id"),
                            "incoming_package_sha256": summary.get("package_sha256"),
                        },
                    )
                existing["published"] = bool(existing.get("published") or published)
                existing["updated_at"] = utc_now()
                self.req_to_target[request_id] = existing.get("target_id") or target_id
                self._save_state()
                return dict(existing)

            entry = {
                "request_id": request_id,
                "target_id": target_id,
                **summary,
                "published": bool(published),
                "updated_at": utc_now(),
            }
            self.req_custody[request_id] = entry
            self.req_to_target[request_id] = target_id
            self._save_state()
            return dict(entry)

    def bind_dispatch(self, job, package):
        """Project an acknowledged queue publication into the existing custody records."""
        rid, tid, payload = job["request_id"], job["target_id"], job["payload"]
        with self._lock:
            prior = self.req_custody.get(rid)
            if prior and prior["target_id"] != tid:
                if (prior["target_id"] not in job["fenced_targets"]
                        or prior["package_sha256"] != payload["package_sha256"]):
                    raise DeliveryConflictError("Prior request custody has not been released")
                prior["target_id"] = tid
            self._bind_request_custody(rid, tid, package, published=True)
            if payload["kind"] == "mailbox":
                self.req_custody[rid]["_forwarded_notification_authorized"] = True
                self._save_state()
        if delivery_id := payload.get("delivery_id"):
            self.deliveries.record_runtime_dispatch(delivery_id, target_id=tid, mailbox_request_id=rid,
                                                    fenced_targets=job["fenced_targets"])

    def reconcile_gateway_state(self) -> dict:
        """Reconcile gateway target/custody mapping and local runs against remote targets after restart (#145)."""
        recovered_requests: list[str] = []
        reconciled_runs: list[str] = []
        for tid in self.enabled_target_ids():
            try:
                mb = self._mailbox(tid, "factory")
                if self.dispatcher:
                    mb.timeout_s, mb.retries = 3, 1
                remote_ids = mb.requests()
            except Exception:
                continue
            for rid in remote_ids:
                # A preflight can leave a package on a worker that never received
                # a request. Only the dispatch journal may pick its owner.
                if self.dispatcher and self.dispatcher.metadata(rid):
                    continue
                try:
                    pkg = mb.package(rid)
                    thread = mb.thread(rid)
                except Exception:
                    continue
                is_pub = request_published(thread)
                with self._lock:
                    was_missing = rid not in self.req_to_target or rid not in self.req_custody
                try:
                    self._bind_request_custody(rid, tid, pkg, published=is_pub)
                except DeliveryConflictError:
                    continue
                if was_missing:
                    recovered_requests.append(rid)

                # Reconcile any queued local run whose package_id matches this remote published request.
                if is_pub:
                    pkg_id = pkg.get("package_id")
                    with self._changed:
                        for run_id, rec in self.runs.items():
                            if rec.get("state") == "queued" and rec.get("package_id") and rec.get("package_id") == pkg_id:
                                prior_rid = rec.get("request_id")
                                if prior_rid and prior_rid != rid and self.req_to_target.get(prior_rid) == tid:
                                    self.req_to_target.pop(prior_rid, None)
                                self.req_to_target[rid] = tid
                                self._update_run(run_id, request_id=rid, target_id=tid, state="requested", error=None)
                                reconciled_runs.append(run_id)
        return {
            "recovered_requests": sorted(set(recovered_requests)),
            "reconciled_runs": sorted(set(reconciled_runs)),
            "tracked_requests": len(self.req_to_target),
        }

    def enabled_target_ids(self) -> list[str]:
        return [tid for tid, cfg in self.targets_cfg.items() if cfg.get("enabled")]

    def auth_role(self, auth_header: str) -> str | None:
        if not auth_header.startswith("Bearer "):
            return None
        supplied = auth_header[7:].strip()
        if not supplied:
            return None
        for role, path in (("factory", self.factory_token_file), ("rsi", self.rsi_token_file)):
            expected = read_token(path=path)
            if expected and hmac.compare_digest(supplied.encode(), expected.encode()):
                return role
        return None

    def _mailbox(self, target_id: str, role: str) -> RemoteMailbox:
        cfg = self.targets_cfg[target_id]
        tok_path = cfg.get(f"{role}_token_file")
        if not tok_path:
            raise ValueError(f"Target {target_id!r} has no {role}_token_file configured")
        token = read_token(path=tok_path)
        cache_dir = self.factory_home / "lab-cache" / target_id
        cache_dir.mkdir(parents=True, exist_ok=True)
        return RemoteMailbox(cfg["mailbox_url"], token=token, cache=cache_dir)

    def _check_target_eligibility(
        self,
        target_id: str,
        reqs: dict,
        probe: dict | None = None,
    ) -> tuple[bool, str | None, list[str], int, dict]:
        """Validate whether target_id is reachable, ready, and satisfies profile/recipe/model requirements."""
        if target_id not in self.targets_cfg:
            return False, "unknown_target", [f"Unknown target {target_id!r}"], 412, {}
        cfg = self.targets_cfg[target_id]
        if not cfg.get("enabled"):
            return False, "target_disabled", [f"Target {target_id!r} is disabled"], 412, {}
        team_id = reqs.get("team_id")
        if team_id and not self.registry.allow_spillover and team_id != cfg.get("team_id"):
            return (False, "target_team_mismatch", [f"Target {target_id!r} belongs to another team"], 412,
                    {"required_team": team_id, "target_team": cfg.get("team_id")})

        info = probe or self.probe_target(target_id)
        health = info.get("health") or {}
        if not health.get("reachable"):
            err = health.get("error") or health.get("reason") or "unreachable"
            return False, "target_unreachable", [f"Target {target_id!r} is unreachable: {err}"], 503, {"health": health}

        target_meta = info.get("target") or {}
        effective_profile = target_meta.get("profile") or info.get("profile") or cfg.get("profile")
        req_profile = reqs.get("profile")
        if req_profile and (effective_profile != req_profile or cfg.get("profile") not in (None, req_profile)):
            return (
                False,
                "target_profile_mismatch",
                [f"Target {target_id!r} does not support the requested Lab profile {req_profile!r}"],
                412,
                {"target_profile": effective_profile, "configured_profile": cfg.get("profile"),
                 "required_profile": req_profile},
            )

        readiness = info.get("readiness") or {}
        caps = info.get("capabilities") or {}

        if readiness.get("ready") is False:
            issues = list(readiness.get("issues") or [f"Target {target_id!r} advertised ready=false"])
            return False, "target_not_ready", issues, 412, {"readiness": readiness}

        if self.config.get("require_advertised_readiness") and not readiness.get("advertised"):
            return (
                False,
                "readiness_not_advertised",
                [f"Target {target_id!r} did not advertise capabilities/readiness on /v1/health"],
                412,
                {"readiness": readiness},
            )

        req_recipes = reqs.get("recipes") or []
        if req_recipes:
            if caps.get("build_cache_ready") is False:
                return (
                    False,
                    "build_cache_not_ready",
                    [f"Target {target_id!r} build cache is not ready for recipes {req_recipes}"],
                    412,
                    {"required_recipes": req_recipes},
                )
            avail_recipes = caps.get("recipes")
            if isinstance(avail_recipes, list) and avail_recipes:
                missing_recipes = [r for r in req_recipes if r not in avail_recipes]
                if missing_recipes:
                    return (
                        False,
                        "unsupported_recipe",
                        [
                            f"Target {target_id!r} does not support build recipe(s) {missing_recipes}; "
                            f"supported recipes: {avail_recipes}"
                        ],
                        412,
                        {"missing_recipes": missing_recipes, "supported_recipes": avail_recipes},
                    )

        req_models = reqs.get("models") or []
        avail_models = caps.get("models")
        pack = reqs.get("pack") or {}
        staged = False
        if pack:
            inventory = avail_models if isinstance(avail_models, dict) else {}
            mid, entry = match_staged_model(inventory, pack)
            staged = bool(entry and entry.get("ready") is True and entry.get("readable", True) is True)
            if not staged and pack.get("delivery_mode") == "staged":
                wanted = pack.get("pack_manifest_sha256") or pack.get("model_id")
                code = "model_not_ready" if entry else "model_not_staged"
                reason = (entry.get("reason") or "not readable/ready") if entry else "not staged"
                return (
                    False, code, [f"Model pack {wanted!r} is {reason} on target {target_id!r}"], 412,
                    {"requested_model": wanted, "matched_model": mid, "reason": reason},
                )

        if req_models and isinstance(avail_models, dict):
            ready_models = [mid for mid, entry in avail_models.items() if entry.get("ready") and entry.get("readable")]
            for req_model in req_models:
                matched_id, entry = _match_model_capability(avail_models, req_model, pack.get("pack_manifest_sha256"))
                if not matched_id or not entry:
                    return (
                        False,
                        "model_not_staged",
                        [
                            f"Model {req_model!r} is not staged on target {target_id!r}; "
                            f"ready models: {ready_models}"
                        ],
                        412,
                        {"requested_model": req_model, "ready_models": ready_models},
                    )
                if not entry.get("ready") or not entry.get("readable"):
                    reason = entry.get("reason") or "not readable/ready by target service"
                    return (
                        False,
                        "model_not_ready",
                        [f"Model {req_model!r} (matched {matched_id!r}) on target {target_id!r} is not ready: {reason}"],
                        412,
                        {"requested_model": req_model, "matched_model": matched_id, "reason": reason},
                    )

        return True, None, [], 200, {"profile": effective_profile, "readiness": readiness, "pack_staged": staged}

    def _require_eligible_target(self, target_id: str, reqs: dict, *, probe: dict | None = None) -> None:
        if not isinstance(target_id, str):
            raise ValueError("target_id must be a string")
        ok, code, issues, status, details = self._check_target_eligibility(target_id, reqs, probe)
        if not ok:
            raise TargetConfigError("; ".join(issues), code=code, target_id=target_id,
                                    issues=issues, details=details, http_status=status)

    def _select_target_for_package(self, package: dict, *, check_readiness: bool = True) -> str:
        reqs = _extract_package_requirements(package)
        return self._select_target(
            profile=reqs["profile"],
            affinity=reqs["target_affinity"],
            team_id=reqs["team_id"],
            reqs=reqs,
            check_readiness=check_readiness,
        )

    def _select_target(
        self,
        *,
        profile: str | None = None,
        affinity: str | None = None,
        team_id: str | None = None,
        reqs: dict | None = None,
        check_readiness: bool = True,
    ) -> str:
        """Keep requested profiles mandatory; validate live readiness/capabilities and prefer affinity/team."""
        eff_reqs = dict(reqs or {})
        eff_reqs.setdefault("profile", profile)
        eff_reqs.setdefault("target_affinity", affinity)
        eff_reqs["team_id"] = eff_reqs.get("team_id") or team_id
        eff_reqs.setdefault("recipes", [])
        eff_reqs.setdefault("models", [])

        with self._lock:
            enabled = self.enabled_target_ids()
            if profile is not None:
                candidates = [
                    tid for tid in enabled
                    if self.targets_cfg[tid].get("profile") in (profile, None)
                ]
                if not candidates:
                    avail_profiles = sorted({str(self.targets_cfg[t].get("profile")) for t in enabled})
                    raise TargetConfigError(
                        f"No enabled Spark target supports Lab profile {profile!r} (available: {avail_profiles})",
                        code="target_profile_mismatch",
                        issues=[f"No enabled Spark target supports Lab profile {profile!r}"],
                        details={"required_profile": profile, "available_profiles": avail_profiles},
                        http_status=412,
                    )
            else:
                candidates = list(enabled)

            pinned_affinity = False
            if affinity and affinity in candidates:
                candidates = [affinity]
                pinned_affinity = True
            elif affinity and profile is None:
                if affinity not in self.targets_cfg:
                    raise TargetConfigError(
                        f"Requested target_affinity {affinity!r} is not configured",
                        code="unknown_target",
                        target_id=affinity,
                        issues=[f"Unknown target {affinity!r}"],
                        http_status=412,
                    )
                if affinity not in enabled:
                    raise TargetConfigError(
                        f"Requested target_affinity {affinity!r} is disabled",
                        code="target_disabled",
                        target_id=affinity,
                        issues=[f"Target {affinity!r} is disabled"],
                        http_status=412,
                    )
            if team_id and not self.registry.allow_spillover:
                candidates = [tid for tid in candidates if self.targets_cfg[tid].get("team_id") == team_id]
                if not candidates:
                    raise TargetConfigError(f"No compatible target belongs to team {team_id!r}",
                                            code="target_team_mismatch", details={"required_team": team_id})

        staged = set()
        if check_readiness:
            eligible: list[str] = []
            rejections: dict[str, dict] = {}
            all_issues: list[str] = []
            codes: list[str] = []
            statuses: list[int] = []
            for tid in candidates:
                ok, code, issues, status, details = self._check_target_eligibility(tid, eff_reqs)
                if ok:
                    eligible.append(tid)
                    if details.get("pack_staged"):
                        staged.add(tid)
                else:
                    rejections[tid] = {"code": code, "issues": issues, "details": details}
                    all_issues.extend(issues)
                    if code:
                        codes.append(code)
                    statuses.append(status)
            if not eligible:
                primary_code = codes[0] if len(set(codes)) == 1 else "target_not_ready"
                http_status = 503 if statuses and all(s == 503 for s in statuses) else 412
                summary = "; ".join(all_issues) or "No eligible target is ready for this request"
                raise TargetConfigError(
                    summary,
                    code=primary_code,
                    target_id=affinity if pinned_affinity else (candidates[0] if len(candidates) == 1 else None),
                    issues=all_issues,
                    details={"rejections": rejections, "requirements": eff_reqs},
                    http_status=http_status,
                )
            candidates = eligible

        with self._lock:
            if pinned_affinity:
                return candidates[0]
            if team_id:
                team_eligible = [tid for tid in candidates if self.targets_cfg[tid].get("team_id") == team_id]
                if team_eligible:
                    candidates = team_eligible
            snap = self.registry.snapshot()
            ready = [tid for tid in candidates if snap.get(tid, {}).get("state") == "ready"]
            pool = ready or candidates
            pool = [tid for tid in pool if tid in staged] or pool
            chosen = pool[self._rr_index % len(pool)]
            self._rr_index += 1
            return chosen

    def _upstream_connection(self, target_id: str) -> tuple[http.client.HTTPConnection, str]:
        parsed = urllib.parse.urlsplit(self.targets_cfg[target_id]["mailbox_url"])
        cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        base = parsed.path.rstrip("/")
        return cls(parsed.hostname, port, timeout=HTTP_TIMEOUT), base

    def _target_token(self, target_id: str, role: str) -> str:
        tok_path = self.targets_cfg[target_id].get(f"{role}_token_file")
        if not tok_path:
            raise ValueError(f"Target {target_id!r} has no {role}_token_file")
        tok = read_token(path=tok_path)
        if not tok:
            raise ValueError(f"Empty {role} token for target {target_id!r}")
        return tok

    def _poll_targets(self, targets, fetch):
        """Keep one slow worker from multiplying the gateway's response time."""
        if not self.dispatcher or len(targets) < 2:
            return {tid: fetch(tid) for tid in targets}
        with ThreadPoolExecutor(max_workers=min(16, len(targets))) as pool:
            return dict(zip(targets, pool.map(fetch, targets)))

    def _request_index(self, tid, role, request_id=None):
        if not self.targets_cfg[tid].get(f"{role}_token_file"):
            return None
        conn, base = self._upstream_connection(tid)
        try:
            if self.dispatcher:
                conn.timeout = min(HTTP_TIMEOUT, 2)
            path = f"{base}/v1/requests"
            if request_id:
                path += f"/{request_id}/{'diagnoses' if role == 'rsi' else 'package'}"
            token = self._target_token(tid, role)
            conn.request("GET", path, headers={"Authorization": f"Bearer {token}"})
            resp = conn.getresponse()
            raw = resp.read()
            if resp.status == 200:
                return True if request_id else json.loads(raw.decode("utf-8")).get("requests", [])
        except (OSError, ValueError, http.client.HTTPException):
            return None
        finally:
            conn.close()
        return None

    def resolve_request_target(self, request_id: str, role: str) -> str | None:
        if self.dispatcher and self.dispatcher.metadata(request_id):
            job = self.dispatcher.queue.get(request_id)
            if job and job["state"] in ("active", "completed", "failed", "cancelled"):
                tid = job["target_id"]
                if self.targets_cfg.get(tid, {}).get("enabled"):
                    return tid
            return None
        with self._lock:
            if request_id in self.req_to_target:
                tid = self.req_to_target[request_id]
                return tid if self.targets_cfg.get(tid, {}).get("enabled") else None
        targets = self.enabled_target_ids()

        def lookup(tid):
            return self._request_index(tid, role, request_id)

        known = self._poll_targets(targets, lookup) if self.dispatcher else None
        for tid in targets:
            found = known[tid] if known is not None else lookup(tid)
            if found:
                with self._lock:
                    self.req_to_target[request_id] = tid
                    self._save_state()
                return tid
        return None

    def list_all_requests(self, role: str) -> dict:
        merged = []
        seen = set()
        indexes = self._poll_targets(self.enabled_target_ids(), lambda tid: self._request_index(tid, role))
        for tid, items in indexes.items():
            for item in items or ():
                rid = item.get("request_id") if isinstance(item, dict) else item
                if not isinstance(rid, str) or not re.fullmatch(r"labreq-[a-f0-9]{16,64}", rid):
                    continue
                if self.dispatcher and self.dispatcher.metadata(rid):
                    if self.resolve_request_target(rid, role) != tid:
                        continue
                if rid not in seen:
                    seen.add(rid)
                    merged.append(item)
                with self._lock:
                    self.req_to_target.setdefault(rid, tid)
        with self._lock:
            self._save_state()
        if self.dispatcher and role == "factory":
            merged.extend(rid for rid in self.dispatcher.inbox.requests() if rid not in seen)
        return {"requests": merged}

    def _remember_deliveries(self, target_id: str, rows: list[dict], through: int):
        """Persist pending rows while holding the gateway state lock."""
        view = dict(pending=[row for row in rows if row["state"] not in TERMINAL], through=through)
        previous = self.delivery_views.get(target_id)
        if view == previous:
            return
        self.delivery_views[target_id] = view
        try:
            self._save_state()
        except OSError:
            if previous is None:
                self.delivery_views.pop(target_id, None)
            else:
                self.delivery_views[target_id] = previous
            raise

    def _remember_publication(self, target_id: str, request_id: str, header: str):
        try:
            row = json.loads(header)
        except ValueError:
            return
        if (not isinstance(row, dict) or row.get("request_id") != request_id
                or type(row.get("receipt_sequence")) is not int or not isinstance(row.get("state"), str)):
            return
        with self._lock:
            view = self.delivery_views.get(target_id, {})
            rows, through = view.get("pending", []), view.get("through", 0)
            # A live poll may already have observed this publication finish before its acknowledgement arrived.
            if row["receipt_sequence"] > through and all(current["request_id"] != request_id for current in rows):
                ordered = sorted([*rows, row], key=lambda item: item["receipt_sequence"])
                self._remember_deliveries(target_id, ordered, through)

    def list_delivery_queue(self, target_id: str | None = None) -> dict:
        enabled = self.enabled_target_ids()
        with self._lock:
            targets = [tid for tid in self.targets_cfg
                       if tid in enabled or self.delivery_views.get(tid, {}).get("pending")]
        if target_id is not None:
            if target_id not in targets:
                raise ValueError(f"Unknown or disabled target {target_id!r}")
            targets = [target_id]
        def fetch(tid):
            with self._lock:
                previous = self.delivery_views.get(tid)
            rows = None
            try:
                if tid in enabled:
                    mailbox = self._mailbox(tid, "factory")
                    mailbox.timeout_s, mailbox.retries = 3.0, 1
                    rows = mailbox.delivery_queue()
            except (OSError, ValueError, MailboxError, NotImplementedError):
                pass
            return previous, rows

        # Run the health and receipt reads in parallel to fit the Cockpit deadline.
        if self.dispatcher:
            with ThreadPoolExecutor(max_workers=1) as background:
                probes = background.submit(self.dispatcher.probes)
                views = self._poll_targets(targets, fetch)
        else:
            views = self._poll_targets(targets, fetch)
        deliveries, unavailable = [], []
        for tid, (previous, rows) in views.items():
            if rows is None:
                unavailable.append(tid)
                with self._lock:
                    deliveries.extend(dict(row, target_id=tid, stale=True)
                                      for row in self.delivery_views.get(tid, {}).get("pending", []))
            else:
                with self._lock:
                    # A successful publication or newer poll may have updated the view in flight.
                    if self.delivery_views.get(tid) is previous:
                        through = max((row["receipt_sequence"] for row in rows), default=0)
                        self._remember_deliveries(tid, rows, through)
                deliveries.extend(dict(row, target_id=tid) for row in rows)
        result = dict(deliveries=deliveries, unavailable_targets=unavailable)
        return self.dispatcher.snapshot(result, probes.result(), target_id) if self.dispatcher else result

    def probe_target(self, target_id: str) -> dict:
        cfg = self.targets_cfg[target_id]
        info = {
            "target_id": target_id,
            "team_id": cfg["team_id"],
            "profile": cfg.get("profile"),
            "mailbox_url": cfg["mailbox_url"],
            "enabled": bool(cfg.get("enabled")),
            "registry_state": self.registry.snapshot(target_id) if cfg.get("enabled") else {"state": "disabled"},
        }
        if not cfg.get("enabled"):
            info["health"] = {"reachable": False, "reason": "disabled"}
            info["target"] = {"lab_id": target_id, "profile": cfg.get("profile"), "arch": cfg.get("arch")}
            info["capabilities"] = {}
            info["readiness"] = {"ready": False, "advertised": False, "issues": ["target_disabled"]}
            return info
        try:
            tok = read_token(path=cfg["factory_token_file"])
            req = urllib.request.Request(
                cfg["mailbox_url"].rstrip("/") + "/v1/health",
                headers={"Authorization": f"Bearer {tok}"},
            )
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                body = json.loads(resp.read().decode())
                info["health"] = {"reachable": True, "status": resp.status, "body": body}
                target_meta, capabilities, readiness = _normalize_target_capabilities(cfg, body)
                if target_meta.get("profile"):
                    info["profile"] = target_meta["profile"]
                info["target"] = target_meta
                info["capabilities"] = capabilities
                info["readiness"] = readiness
        except Exception as exc:
            info["health"] = {"reachable": False, "error": str(exc)}
            info["target"] = {"lab_id": target_id, "profile": cfg.get("profile"), "arch": cfg.get("arch")}
            info["capabilities"] = {}
            info["readiness"] = {"ready": False, "advertised": False, "issues": [f"target_unreachable: {exc}"]}
        return info

    def targets_readiness_summary(self) -> tuple[dict[str, dict], bool]:
        summary: dict[str, dict] = {}
        all_ready = True
        for tid, probed in self._poll_targets(self.enabled_target_ids(), self.probe_target).items():
            rd = probed.get("readiness") or {"ready": False, "advertised": False, "issues": ["unknown"]}
            summary[tid] = {
                "profile": probed.get("profile"),
                "reachable": bool((probed.get("health") or {}).get("reachable")),
                "ready": bool(rd.get("ready")),
                "advertised": bool(rd.get("advertised")),
                "issues": list(rd.get("issues") or []),
            }
            if not summary[tid]["ready"]:
                all_ready = False
        return summary, all_ready

    def list_targets(self) -> dict:
        return {
            "schema": "lab-loop.targets/1",
            "factory_home": str(self.factory_home),
            "measurement_index_db": str(self.index_db_path),
            "allow_spillover": self.registry.allow_spillover,
            "targets": list(self._poll_targets(self.targets_cfg, self.probe_target).values()),
        }

    def optional_diagnostics_catalog(self) -> dict[str, dict]:
        catalog = {k: dict(v) for k, v in OPTIONAL_DIAGNOSTIC_TESTS.items()}
        custom = self.config.get("optional_diagnostics")
        if isinstance(custom, dict):
            for diag_id, spec in custom.items():
                if isinstance(spec, dict):
                    merged = dict(catalog.get(diag_id, {"id": diag_id, "default_enabled": False}))
                    merged.update(spec)
                    merged["id"] = str(diag_id)
                    merged["default_enabled"] = False
                    catalog[str(diag_id)] = merged
        return catalog

    def list_optional_diagnostics(self) -> list[dict]:
        catalog = self.optional_diagnostics_catalog()
        return [dict(catalog[k]) for k in catalog]

    def _normalize_diagnostic_tests(self, payload: dict) -> list[dict]:
        raw = payload.get("diagnostic_tests")
        if raw is None:
            raw = payload.get("diagnostics")
        if raw is None:
            lab_loop_ext = payload.get("lab_loop_ext")
            if isinstance(lab_loop_ext, dict):
                raw = lab_loop_ext.get("diagnostic_tests")
        if raw is None:
            return []
        if not isinstance(raw, list):
            raise ValueError("diagnostic_tests must be a list of optional diagnostic IDs or {id, params} objects")
        if len(raw) > 4:
            raise ValueError("At most 4 optional diagnostic tests may be requested in one standalone run")

        catalog = self.optional_diagnostics_catalog()
        extra_params = payload.get("diagnostic_params")
        if extra_params is not None and not isinstance(extra_params, dict):
            raise ValueError("diagnostic_params must be a JSON object keyed by diagnostic test id")
        extra_params = extra_params or {}

        normalized: list[dict] = []
        seen: set[str] = set()
        for item in raw:
            if isinstance(item, str):
                diag_id = item.strip()
                item_params = {}
            elif isinstance(item, dict):
                diag_id = str(item.get("id") or "").strip()
                raw_p = item.get("params")
                if raw_p is not None and not isinstance(raw_p, dict):
                    raise ValueError(f"diagnostic_tests[{diag_id!r}].params must be an object")
                item_params = dict(raw_p or {})
            else:
                raise ValueError("Each diagnostic_tests entry must be a string id or {id, params} object")
            if diag_id not in catalog:
                raise ValueError(
                    f"Unknown optional diagnostic test {diag_id!r}; available: {sorted(catalog.keys())}"
                )
            if diag_id in seen:
                continue
            seen.add(diag_id)
            merged_params = dict(catalog[diag_id].get("default_params") or {})
            if diag_id in extra_params:
                if not isinstance(extra_params[diag_id], dict):
                    raise ValueError(f"diagnostic_params[{diag_id!r}] must be an object")
                merged_params.update(extra_params[diag_id])
            merged_params.update(item_params)
            validate_probe_params(diag_id, merged_params)
            normalized.append({"id": diag_id, "params": merged_params})
        return normalized

    def list_experiments(self, *, include_completed: bool = False, include_deliveries: bool = False) -> dict:
        with self._lock:
            all_runs = [self.run(run_id) for run_id in self.runs]
        active_runs = sorted(
            [r for r in all_runs if r and r.get("state") not in TERMINAL],
            key=lambda r: (r.get("created_at") or "", r.get("run_id") or ""),
        )
        result = {
            "schema": "lab-loop.experiments/1",
            "active_experiments": active_runs,
            "active_count": len(active_runs),
            "active_deliveries_authorized": bool(include_deliveries),
            "optional_diagnostics": self.list_optional_diagnostics(),
            "submit_endpoint": "POST /v1/experiments",
        }
        if include_deliveries:
            queue_snapshot = self.list_delivery_queue()
            result["active_deliveries"] = [
                row for row in queue_snapshot.get("deliveries") or []
                if row.get("state") not in TERMINAL
            ]
            result["unavailable_targets"] = list(queue_snapshot.get("unavailable_targets") or [])
        if include_completed:
            completed_runs = sorted(
                [r for r in all_runs if r and r.get("state") in TERMINAL],
                key=lambda r: (r.get("created_at") or "", r.get("run_id") or ""),
                reverse=True,
            )
            result["completed_experiments"] = completed_runs[:50]
        return result

    def _build_contract(self, contract_id: str, purpose: str, profile: str, lab_loop_ext: dict, sol_execbench=None) -> tuple[Path, str]:
        target_label = profile or "lab-target"
        default_engine = f"llama-server-{target_label}"
        stream_enabled = bool(lab_loop_ext.get("stream", False))
        req_params: dict = {"n_predict": int(lab_loop_ext.get("n_predict", 32))}
        if "stream" in lab_loop_ext:
            req_params["stream"] = stream_enabled
        if stream_enabled:
            metrics = {
                "decode_tokens_per_second": {"unit": "tokens/s", "better": "higher", "how": "Median server decode rate after first token (unified: decode_rate)."},
                "prefill_tokens_per_second": {"unit": "tokens/s", "better": "higher", "how": "Median server prompt eval rate (unified: prefill_rate)."},
                "client_ttft_ms": {"unit": "ms", "better": "lower", "how": "Median client-observed latency from request start to first nonempty streamed token (unified: ttft)."},
                "total_request_duration_ms": {"unit": "ms", "better": "lower", "how": "Median client wall-clock duration from request start to response completion (unified: whole_request_latency)."},
                "server_prompt_eval_ms": {"unit": "ms", "better": "lower", "how": "Median server-reported prompt evaluation time timings.prompt_ms (unified: server_prompt_eval_time)."},
                "peak_memory": {"unit": "bytes", "better": "lower", "how": "Peak container cgroup memory usage in bytes (memory pool unspecified)."},
            }
        else:
            metrics = {
                "decode_tokens_per_second": {"unit": "tokens/s", "better": "higher", "how": "Median server decode rate after first token (unified: decode_rate)."},
                "prefill_tokens_per_second": {"unit": "tokens/s", "better": "higher", "how": "Median server prompt eval rate (unified: prefill_rate)."},
                "ttft_ms": {"unit": "ms", "better": "lower", "how": "Median prompt evaluation latency before first token (unified: ttft)."},
                "peak_memory": {"unit": "bytes", "better": "lower", "how": "Peak container cgroup memory usage in bytes (memory pool unspecified)."},
            }
        req_id = f"short-{req_params['n_predict']}" if "n_predict" in lab_loop_ext and int(lab_loop_ext["n_predict"]) != 32 else "short-32"
        contract_doc = {
            "schema": "factory.contract/2",
            "contract_id": contract_id,
            "version": 1,
            "title": f"Lab live inference loop ({target_label}, {purpose})",
            "purpose": f"Run {purpose} live inference evaluation on target profile {target_label} and return verified evidence.",
            "scope": {
                "covers": [f"Live inference engine boot on {target_label}, decode/prefill/TTFT measurement, smoke check, and teardown."],
                "excludes": ["Formal multi-hour acceptance promotion."],
            },
            "target": {"profile": target_label},
            "subject": {
                "engine": {
                    "name": lab_loop_ext.get("engine_id", default_engine),
                    "revision": lab_loop_ext.get("engine_revision", "target-local-build"),
                },
            },
            "workload": {
                "tool": lab_loop_ext.get("workload_tool", "lab_command_adapter"),
                "argv": ["--live"],
                "requests": [
                    {"id": req_id, "params": req_params},
                ],
            },
            "arms": [
                {"id": "candidate", "role": "candidate", "summary": f"Inference engine under test on {target_label}"},
            ],
            "measurement": {
                "primary": "decode_tokens_per_second",
                "metrics": metrics,
                "protocol": {"repeats": 1, "order": "sequential"},
            },
            "correctness": {
                "equivalence": "approximate",
                "checks": [
                    {"id": "smoke", "does": "Verify live inference server boots, responds cleanly, and tears down.", "applies_to": ["candidate"]},
                ],
            },
            "execution": {"by": "lab_agent"},
            "extensions": {"factory.lab-loop": lab_loop_ext},
        }
        if sol_execbench is not None:
            from deploy.lab_agent.sol_lab import add_contract_tests
            add_contract_tests(contract_doc, sol_execbench)
        cpath = self.contracts_dir / f"{contract_id}.json"
        cpath.write_text(json.dumps(contract_doc, indent=2) + "\n", encoding="utf-8")
        return cpath, file_sha256(cpath)

    def run(self, run_id):
        with self._lock:
            record = self.runs.get(run_id)
            snapshot = {k: v for k, v in record.items() if not k.startswith("_")} if record else None
            trusted = record and record.get("_notification_authorized")
        if snapshot and trusted and snapshot.get("request_id"):
            notification = self.discord_outbox.status(snapshot["task_id"], snapshot["request_id"])
            if notification:
                snapshot["discord_notification"] = notification
        return snapshot

    def list_runs(self):
        with self._lock:
            return [self.run(run_id) for run_id in self.runs]

    def _update_run(self, run_id, **values):
        with self._changed:
            self.runs[run_id].update(values)
            self._save_state()
            self._changed.notify_all()

    def _diagnostic_source(self, payload, tests, purpose):
        """Link an investigation to a verified Manager receipt without replaying its launch settings."""
        if not {"source_request_id", "source_report_sha256", "diagnostic_question"}.intersection(payload):
            return None
        if purpose != "diagnostic_profiling" or not 1 <= len(tests) <= 2:
            raise ValueError("A report-linked experiment requires one or two diagnostic tests")
        rid = payload.get("source_request_id")
        digest = payload.get("source_report_sha256")
        question = payload.get("diagnostic_question")
        if (not isinstance(rid, str) or not re.fullmatch(r"labreq-[a-f0-9]{16,64}", rid)
                or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)
                or not isinstance(question, str) or not question.strip() or len(question) > 600):
            raise ValueError("Expected source_request_id, source_report_sha256 and a question of 1–600 characters")
        question = question.strip()
        if sanitize(question) != question:
            raise ValueError("Remove sensitive content from diagnostic_question")
        # The public report SHA covers the stored message envelope, including file references.
        with self._lock:
            task_id = self.req_custody.get(rid, {}).get("task_id")
            if not task_id:
                task_id = next((r["task_id"] for r in self.runs.values() if r.get("request_id") == rid), None)
        if not task_id:
            raise ValueError("Unknown diagnostic source request")
        try:
            with Store(self.factory_home) as store:
                observation = store.read(task_id, rid + ":report")
                envelope = store.read_artifact(task_id, rid + ":report.json")
        except (FactoryError, OSError) as exc:
            raise ValueError("Diagnostic source report is unavailable or damaged") from exc
        if (observation["kind"] != "lab_report" or observation["values"].get("valid") is not True
                or observation["values"].get("request_id") != rid
                or envelope["artifact_id"] not in observation["source_artifacts"]
                or envelope["sha256"] != digest):
            raise ValueError("Diagnostic source does not match a verified Lab report")
        return {"request_id": rid, "report_sha256": digest, "question": question}

    def submit_experiment(self, payload: dict) -> dict:
        if not isinstance(payload, dict) or not isinstance(payload.get("lab_loop_ext", {}), dict):
            raise ValueError("Experiment and lab_loop_ext must be JSON objects")
        if "diagnostic_source" in payload or "diagnostic_source" in payload.get("lab_loop_ext", {}):
            raise ValueError("Use the source report fields to link a diagnostic")
        if "sol_execbench" in payload:
            from deploy.lab_agent.sol_lab import normalize_submission
            payload = {**payload, "sol_execbench": normalize_submission(payload["sol_execbench"])}
        diagnostic_tests = self._normalize_diagnostic_tests(payload)
        default_purpose = "diagnostic_profiling" if diagnostic_tests else "fast_screening"
        purpose = payload.get("purpose", default_purpose)
        if purpose not in {"fast_screening", "diagnostic_profiling", "acceptance_validation"}:
            raise ValueError("Unknown experiment purpose")
        wait = payload.get("wait", True)
        timeout_s = float(payload.get("timeout_s", 180))
        if not isinstance(wait, bool) or not math.isfinite(timeout_s) or timeout_s < 0:
            raise ValueError("wait must be boolean and timeout_s must be finite and nonnegative")
        instructions = {k: v for k, v in payload.items() if k not in {"wait", "timeout_s"}}
        idem_key = payload.get("idem_key") or uuid.uuid4().hex
        team_id = payload.get("team_id", "team-b")
        run_id = "labrun-" + hashlib.sha256(json.dumps([team_id, idem_key]).encode()).hexdigest()[:24]
        for name in ("task_id", "contract_id"):
            if name in payload and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}", payload[name]):
                raise ValueError(f"Invalid {name}")
        with self._changed:
            existing = self.runs.get(run_id)
            if existing:
                if existing.get("_instructions") != instructions:
                    raise ValueError("The experiment key already names different inputs")
                if wait:
                    self._changed.wait_for(lambda: self.runs[run_id]["state"] in TERMINAL, timeout=timeout_s)
                return self.run(run_id)
            task_id = payload.get("task_id") or f"labloop-{run_id[7:]}"
            contract_id = payload.get("contract_id") or task_id
            if any(r["task_id"] == task_id or r["contract_id"] == contract_id for r in self.runs.values()):
                raise ValueError("The experiment task or contract id is already in use")

        source = self._diagnostic_source(payload, diagnostic_tests, purpose)
        lab_loop_hint = dict(payload.get("lab_loop_ext") or {})
        for key in ("model_id", "model_ref", "simulate_failure"):
            if key in payload and key not in lab_loop_hint:
                lab_loop_hint[key] = payload[key]
        doc_hint = {
            "extensions": {
                "factory.lab-control": {
                    "target_affinity": payload.get("target_affinity"),
                    "team_id": team_id,
                },
                "factory.lab-loop": lab_loop_hint,
            },
        }
        if payload.get("target_profile"):
            doc_hint["target"] = {"profile": payload["target_profile"]}
        selection_pkg = {
            "lab_task": {},
            "contract": {"document": doc_hint},
        }
        if payload.get("pack_files"):
            selection_pkg["release"] = {"document": {"pack": {"files": payload["pack_files"]}}}
        # An explicit supported profile can be sealed before a device is idle.
        queued = (self.dispatcher and isinstance(payload.get("target_profile"), str)
                  and self.dispatcher.supports({"profile": payload["target_profile"]}))
        if queued:
            doc_hint["extensions"]["factory.lab-control"]["min_free_vram_bytes"] = payload.get("min_free_vram_bytes", 0)
            requirements = _extract_package_requirements(selection_pkg)
            self.dispatcher.require_match(requirements)
            target_id = None
        else:
            target_id = self._select_target_for_package(selection_pkg)

        with self._changed:
            record = self.runs.get(run_id)
            if record:
                if record.get("_instructions") != instructions:
                    raise ValueError("The experiment key already names different inputs")
            else:
                if any(r["task_id"] == task_id or r["contract_id"] == contract_id for r in self.runs.values()):
                    raise ValueError("The experiment task or contract id is already in use")
                if queued:
                    queue = self.dispatcher.queue
                    # Include experiments accepted by this API but awaiting the asynchronous publisher.
                    pending = {row["request_id"] for row in queue.pending()}
                    awaiting = sum(1 for r in self.runs.values() if r.get("_device_requirements")
                                   and r["state"] == "queued" and r["request_id"] not in pending
                                   and (not r["request_id"] or queue.get(r["request_id"]) is None))
                    if len(pending) + awaiting >= queue.capacity:
                        raise QueueFull("Lab device queue is full")
                self.runs[run_id] = dict(run_id=run_id, task_id=task_id, contract_id=contract_id,
                    factory_run_id=factory_run_id(str(self.factory_home), task_id),
                    target_id=target_id, team_id=team_id, purpose=purpose, idem_key=idem_key,
                    proposal_id=payload.get("proposal_id") or run_id,
                    hypothesis_id=payload.get("hypothesis_id") or run_id,
                    diagnostic_tests=[d["id"] for d in diagnostic_tests],
                    _diagnostic_plan=diagnostic_tests,
                    state="queued", created_at=utc_now(), request_id=None,
                    release_digest=None, report_sha256=None, report_valid=None,
                    outcome=None, summary=None, diagnosis_request=None, _instructions=instructions,
                    _notification_authorized=True)
                if source:
                    self.runs[run_id].update(source_request_id=source["request_id"],
                                             source_report_sha256=source["report_sha256"],
                                             _diagnostic_source=source)
                if queued:
                    self.runs[run_id]["_device_requirements"] = requirements
                self._save_state()
                self._changed.notify_all()
            if wait:
                self._changed.wait_for(lambda: self.runs[run_id]["state"] in TERMINAL, timeout=timeout_s)
            return self.run(run_id)

    def _prepare(self, record, store, mgr):
        payload = record["_instructions"]
        task_id, target_id, contract_id = (record[k] for k in ("task_id", "target_id", "contract_id"))
        purpose, proposal_id, hypothesis_id = (record[k] for k in ("purpose", "proposal_id", "hypothesis_id"))
        lab_loop_ext = dict(payload.get("lab_loop_ext") or {})
        for key in (
            "simulate_failure", "failure_reason", "n_predict", "ngl", "prompts", "prompt",
            "stream", "min_decode_tps", "model_path", "model_id", "model_ref", "llama_server",
            "context", "engine_id", "engine_revision", "workload_tool",
        ):
            if key in payload and key not in lab_loop_ext:
                lab_loop_ext[key] = payload[key]
        # Honor the settings admitted before queueing even if the catalog changed on restart.
        diagnostic_tests = record.get("_diagnostic_plan")
        if diagnostic_tests is None:
            diagnostic_tests = self._normalize_diagnostic_tests(payload)
        lab_loop_ext.pop("diagnostic_tests", None)
        lab_loop_ext.pop("diagnostic_source", None)
        if diagnostic_tests:
            lab_loop_ext["diagnostic_tests"] = diagnostic_tests
            if source := record.get("_diagnostic_source"):
                lab_loop_ext["diagnostic_source"] = source
        profile = payload.get("target_profile") or self.targets_cfg[target_id].get("profile") or "lab-target"
        contract_path, contract_sha = self._build_contract(contract_id, purpose, profile, lab_loop_ext, payload.get("sol_execbench"))
        try:
            task = store.get_task(task_id)
        except NotFound:
            store.create_task(dict(task_id=task_id,
                objective=f"Lab loop experiment ({purpose}) proposal={proposal_id} hypothesis={hypothesis_id}",
                contract_id=str(contract_path), constraints={"contract_sha256": contract_sha}))
        else:
            if task["contract_id"] != str(contract_path) or task["constraints"].get("contract_sha256") != contract_sha:
                raise ValueError("The experiment task already owns another contract")
        release_digest = None
        engine_oci_layout = payload.get("engine_oci_layout")
        if engine_oci_layout:
            engine_spec = {
                "oci_layout": str(Path(engine_oci_layout).expanduser().resolve()),
                "platform": payload.get("engine_platform", "linux/arm64"),
                "profile": profile,
                "repository": payload.get("engine_repository", "factory/llamacpp"),
            }
            if payload.get("engine_executable"):
                engine_spec["executable"] = payload["engine_executable"]
            rel = mgr.release(
                task_id,
                engine=engine_spec,
                pack_files=payload.get("pack_files") or (),
                launch=payload.get("launch"),
                contract_id=contract_id,
                shard_parts=False,
            )
            release_digest = rel["release_digest"]
            cfg_digest = rel["document"]["engine"]["config"]["digest"]
            subjects = {
                "engine_candidate": {
                    "kind": "container_image",
                    "identity": {"id": cfg_digest, "tag": payload.get("engine_tag", "factory/llamacpp:candidate")},
                }
            }
        else:
            subjects = {
                "engine_candidate": {
                    "kind": "stock",
                    "identity": {
                        "name": lab_loop_ext.get("engine_id", f"llama-server-{profile}"),
                        "revision": lab_loop_ext.get("engine_revision", "target-local-build"),
                    },
                }
            }
        draft = mgr.draft_task(
            task_id,
            arm_subjects={"candidate": "engine_candidate"},
            subjects=subjects,
            contract_id=contract_id,
            lab_task_id=f"{task_id}-lab",
            purpose=f"{purpose}: {proposal_id}",
        )
        if payload.get("sol_execbench") is not None:
            from deploy.lab_agent.sol_lab import add_lab_tests
            add_lab_tests(draft["lab_task"], payload["sol_execbench"])
        composed = mgr.compose(task_id, draft["lab_task"], contract_id=contract_id, release=release_digest)
        package_id = composed["package_id"]
        composed_pkg = json.loads(store.artifact_bytes(task_id, "lab-package:" + package_id).decode("utf-8"))
        pkg_run_id = composed.get("run_id") or package_run_id(composed_pkg)

        request_id = _derive_request_id(task_id, package_id, record["idem_key"], pkg_run_id)
        if routing := record.get("_device_requirements"):
            requirements = _extract_package_requirements(composed_pkg)
            if requirements["profile"] != routing["profile"]:
                raise ValueError("Experiment package differs from the selected profile")
            for key in ("target_affinity", "team_id", "min_free_vram_bytes"):
                requirements[key] = routing[key]
            self.dispatcher.stage(request_id, composed_pkg, requirements, kind="experiment")
        else:
            self._bind_request_custody(request_id, target_id, composed_pkg, published=False)
        with self._changed:
            if not routing:
                self.req_to_target[request_id] = target_id
            self._update_run(record["run_id"], package_id=package_id, release_digest=release_digest,
                             contract_sha256=contract_sha, request_id=request_id)

    def _publish_experiment(self, record):
        run_id, task_id, target_id = (record[k] for k in ("run_id", "task_id", "target_id"))
        queued = bool(record.get("_device_requirements"))
        if queued:
            if not self.dispatcher:
                raise OSError("Device queue is disabled for a staged experiment")
            rid = record.get("request_id")
            job = self.dispatcher.queue.get(rid) if rid else None
            if job:
                # Reconcile without republishing to a worker, including after a lost acknowledgement.
                state = job["state"]
                if state == "cancelled" and not job["target_id"]:
                    self._update_run(run_id, state="cancelled", target_id=None, summary=job["reason"], error=None)
                elif state in {"active", "completed", "failed", "cancelled"}:
                    self._update_run(run_id, state="requested", target_id=job["target_id"], error=None)
                else:
                    error = job["reason"] if state == "blocked" else None
                    if record.get("error") != error or record["state"] != "queued" or target_id is not None:
                        self._update_run(run_id, state="queued", target_id=None, error=error)
                return
        mailbox = self.dispatcher.inbox if queued else self._mailbox(target_id, "factory")
        with Store(self.factory_home) as store:
            mgr = LabManager(store, mailbox, route="mailbox")
            if not record.get("package_id"):
                self._prepare(record, store, mgr)
                record = self.run(run_id)
            sent = mgr.send(task_id, record["package_id"], record["idem_key"])
            if queued:
                rid = sent["request_id"]
                if rid != record["request_id"]:
                    raise MailboxError("Experiment receipt differs from its staged request")
                message = mailbox.latest(rid, "request")
                self.dispatcher.submit(rid, message["body"], message["files"])
                return
            pkg = json.loads(store.artifact_bytes(task_id, "lab-package:" + record["package_id"]).decode("utf-8"))
        published_request_id = (sent or {}).get("request_id") or record.get("request_id")
        prior_req_id = record.get("request_id")
        if published_request_id:
            self._bind_request_custody(published_request_id, target_id, pkg, published=True)
        with self._changed:
            if published_request_id:
                if prior_req_id and prior_req_id != published_request_id and self.req_to_target.get(prior_req_id) == target_id:
                    self.req_to_target.pop(prior_req_id, None)
                    self.req_custody.pop(prior_req_id, None)
                self.req_to_target[published_request_id] = target_id
            # Even if Spark ran fast enough to report during publication, leave result
            # collection to the independent collector.
            self._update_run(run_id, request_id=published_request_id, state="requested", error=None)

    def _register_discord_experiment(self, record):
        if not record.get("_notification_authorized"):
            return {"status": "skipped", "reason": "untrusted_legacy_admission"}
        return self.discord_outbox.register(
            record["task_id"], record["request_id"], target_id=record["target_id"],
            factory_run_id=record.get("factory_run_id"), run_id=record["run_id"],
        )

    def _collect_experiment(self, record):
        run_id, task_id, target_id, request_id = (
            record[k] for k in ("run_id", "task_id", "target_id", "request_id"))
        if record.get("_device_requirements"):
            if not self.dispatcher:
                raise OSError("Device queue is disabled for a staged experiment")
            with self._lock:
                current = self.runs[run_id]
                if current["state"] in TERMINAL or current["target_id"] != target_id:
                    return
            job = self.dispatcher.queue.get(request_id)
            if not job:
                raise OSError("Assigned experiment has no device queue entry")
            if (job["state"] not in {"active", "completed", "failed", "cancelled"}
                    or not target_id or job["target_id"] != target_id):
                self._publish_experiment(record)
                return
            # Before acceptance, a fence can cancel this copy and move the request.
            # Never record that cancellation as the experiment's result.
            if job["state"] == "active":
                thread = self._mailbox(target_id, "factory").thread(request_id)
                if not any(m["type"] == "accepted" for m in thread["messages"]):
                    return
        discord_receipt = self._register_discord_experiment(record)
        with Store(self.factory_home) as store:
            mgr = LabManager(store, self._mailbox(target_id, "factory"), route="mailbox")
            collected = mgr.report(task_id, request_id)
            state = collected["state"]
            if state != "reported":
                if state != record["state"] and state != "staged":
                    if state in TERMINAL:
                        receipt = store.read(task_id, request_id + ":request")["values"]
                        record_terminal(mgr, task_id, receipt, collected)
                        self.discord_outbox.cancel(task_id, request_id)
                    self._update_run(run_id, state=state, problems=collected.get("problems", []),
                                     summary=collected.get("note"), error=None)
                return
            body = collected["report"]
            valid = collected["valid"]
            report_sha = store.read_artifact(task_id, collected["report_artifact_id"])["sha256"]
            accepted = valid and body["verdict"] == "pass"
            summary = body.get("summary") or "; ".join(collected["problems"])
            diagnostic = record.get("purpose") == "diagnostic_profiling"
            if not diagnostic and store.get_task(task_id)["current_decision_rev"] == 0:
                store.advance_decision(task_id, 0, dict(action={"type": "accept" if accepted else "reject"},
                                                       evidence_ids=[collected["evidence_id"]],
                                                       reason_for_change=summary))
            indexed = self.index.index_request(task_id, request_id)
            instructions = record.get("_instructions", {})
            question = instructions.get("diagnosis_question")
            diagnosis = record.get("diagnosis_request")
            if (valid and not diagnostic and instructions.get("auto_request_diagnosis", True)
                    and (not accepted or question) and not diagnosis):
                try:
                    diagnosis = self.request_diagnosis(request_id=request_id, run_id=record["factory_run_id"],
                        report_sha256=report_sha, question=(question or summary)[:590], target_id=target_id)
                except (ValueError, MailboxError, OSError) as exc:
                    print(f"{run_id}: diagnosis unavailable: {exc}", file=sys.stderr)
            if discord_receipt.get("status") == "failed":
                print(f"{run_id}: discord registration failed: {discord_receipt.get('error')}", file=sys.stderr)
            self._update_run(run_id, state="reported", outcome=body.get("outcome"), summary=summary,
                             report_valid=valid, report_sha256=report_sha, problems=collected["problems"],
                             results=body.get("results", []), checks=body.get("checks", []),
                             files=body.get("files", []), indexed_measurements=indexed,
                             diagnosis_request=diagnosis, discord_notification=discord_receipt, error=None)
            self.discord_outbox.wake()

    def _work_experiments(self, publish):
        while not self._stop.is_set():
            with self._lock:
                records = [dict(record) for record in self.runs.values()
                           if record["state"] not in TERMINAL and
                           (record["state"] == "queued" if publish else
                            record["state"] != "queued" and record.get("request_id"))]
            for record in sorted(records, key=lambda row: (row["created_at"], row["run_id"])):
                if self._stop.is_set():
                    return
                run_id = record["run_id"]
                try:
                    if publish:
                        self._publish_experiment(record)
                    else:
                        self._collect_experiment(record)
                except (QueueFull, RemoteError, OSError, sqlite3.Error) as exc:
                    if record.get("error") != str(exc):
                        self._update_run(run_id, error=str(exc))
                except (ValueError, FactoryError, MailboxError) as exc:
                    self._update_run(run_id, state="failed", summary=str(exc))
            self._stop.wait(1)

    def _collect_forwarded_reports(self):
        """Collect authenticated native deliveries sharing the Factory Store.

        Historical custody alone never grants notification authority. The normal
        LabManager verifies the sealed package and immutable send receipt.
        """
        with self._lock:
            records = [dict(row) for row in self.req_custody.values()
                       if row.get("_forwarded_notification_authorized") is True and row.get("published")
                       and not row.get("forwarded_collection_complete")]
        for row in records:
            rid, task_id, target_id = row["request_id"], row.get("task_id"), row["target_id"]
            try:
                if self.dispatcher and self.dispatcher.metadata(rid):
                    # Do not persist a notification destination until failover is impossible.
                    job = self.dispatcher.queue.get(rid)
                    if (job["target_id"] != target_id
                            or job["state"] not in {"completed", "failed", "cancelled"}):
                        continue
                with Store(self.factory_home) as store:
                    store.get_task(task_id)
                    registration = self.discord_outbox.register(
                        task_id, rid, authorized=True, target_id=target_id, factory_run_id=row.get("run_id"))
                    with self._lock:
                        self.req_custody[rid]["forwarded_notification"] = registration
                        if registration.get("status") not in ("pending", "sent", "already_sent", "disabled"):
                            self.req_custody[rid].update(
                                forwarded_collection_complete=False,
                                forwarded_collection_error=registration.get("reason") or registration.get("error")
                                or "notification_registration_incomplete")
                            self._save_state()
                            continue
                        self._save_state()
                    collected = LabManager(store, self._mailbox(target_id, "factory"), route="mailbox").report(
                        task_id, rid, expected_node_id=row.get("node_id"))
                if collected["state"] == "reported":
                    self.index.index_request(task_id, rid)
                    self.discord_outbox.wake()
                elif collected["state"] in TERMINAL:
                    self.discord_outbox.cancel(task_id, rid)
                else:
                    continue
                with self._lock:
                    self.req_custody[rid].update(
                        forwarded_collection_complete=True,
                        forwarded_report_state=collected["state"])
                    self.req_custody[rid].pop("forwarded_collection_error", None)
                    self._save_state()
            except NotFound:
                # The Actor may still be committing its receipt after HTTP publication.
                continue
            except Exception as exc:
                with self._lock:
                    self.req_custody[rid]["forwarded_collection_error"] = type(exc).__name__
                    self._save_state()

    def track_profile(self, rid, state):
        with self._lock:
            row = self.req_custody[rid]
            if not row.get("profile_archived"):
                row["profile_pending"] = state not in TERMINAL or state == "reported"
                self._save_state()

    def archive_profile(self, rid, package, message, data, summary):
        from jiuwenswarm.factory import kernel_profile as kp
        task_id = package["origin"]["task_id"]
        parent = package["lab_task"]["extensions"][kp.EXTENSION]["parent_request_id"]
        with self._lock, Store(self.factory_home) as store:
            if self.req_custody[rid].get("profile_archived"):
                return
            if hashlib.sha256(store.artifact_bytes(task_id, parent + ":report.json")).hexdigest() != (
                    summary["context"]["parent_sha256"]):
                raise ValueError("Profile parent report changed")
            aid = rid + ":" + kp.FILE
            report_id = rid + ":report.json"
            store.put_artifact(task_id, aid, data, "application/json", None)
            store.put_artifact(task_id, report_id, (canonical(message) + "\n").encode(), "application/json", None)
            obs_id = rid + ":kernel-profile"
            try:
                store._get("observations", task_id, obs_id)
            except NotFound:
                store.append_observation(task_id, dict(
                    obs_id=obs_id, kind="kernel_profile",
                    values=dict(summary, request_id=parent, diagnostic_request_id=rid),
                    source_artifacts=[aid, report_id, parent + ":report.json"],
                    limitations="Diagnostic replay. Excluded from scored measurement rows.",
                ))
            self.req_custody[rid].pop("profile_error", None)
            self.req_custody[rid].update(profile_pending=False, profile_archived=True)
            self._save_state()

    def _collect_profiles(self):
        from jiuwenswarm.factory.kernel_delivery import collect
        with self._lock:
            pending = [dict(row) for row in self.req_custody.values() if row.get("profile_pending")]
        for row in pending:
            rid = row["request_id"]
            try:
                mb = self._mailbox(row["target_id"], "factory")
                thread = mb.thread(rid)
                if thread["state"] == "reported":
                    package = mb.package(rid)
                    if _package_custody_summary(package)["package_sha256"] != row["package_sha256"]:
                        raise ValueError("Diagnostic package changed")
                    collect(self, mb, rid, package, thread)
                elif thread["state"] in TERMINAL:
                    self.track_profile(rid, thread["state"])
            except Exception as exc:
                # No score changes or notifications. Reconciliation can retry transport failures.
                with self._lock:
                    if self.req_custody[rid].get("profile_error") != type(exc).__name__:
                        self.req_custody[rid]["profile_error"] = type(exc).__name__
                        if isinstance(exc, (KeyError, ValueError, TypeError)):
                            self.req_custody[rid]["profile_pending"] = False
                        self._save_state()

    def _work_forwarded_reports(self):
        while not self._stop.is_set():
            self._collect_forwarded_reports()
            self._collect_profiles()
            self._stop.wait(1.0)

    def _work_screenings(self):
        while not self._stop.is_set():
            try:
                self.screenings.tick()
            except (OSError, ValueError, RuntimeError) as exc:
                print(f"Lab screening reconciliation failed: {exc}", file=sys.stderr)
            self._stop.wait(1.0)

    def start(self):
        for record in list(self.runs.values()):
            if (record.get("request_id") and record.get("_notification_authorized")
                    and not record.get("_device_requirements")):
                self._register_discord_experiment(record)
        for record in self.deliveries.list_deliveries():
            request_id = record.get("agent_request_id")
            if request_id and not (self.dispatcher and self.dispatcher.metadata(request_id)):
                self.discord_outbox.register(record["task_id"], request_id, authorized=True, target_id=record.get("target_id"),
                                             factory_run_id=record.get("run_id"), run_id=record["request_id"])
        self.discord_outbox.start()
        try:
            self.reconcile_gateway_state()
        except Exception:
            pass
        if self.dispatcher:
            threading.Thread(target=self.dispatcher.run, name="lab-device-dispatch", daemon=True).start()
        for publish in (True, False):
            threading.Thread(target=self._work_experiments, args=(publish,), daemon=True).start()
        threading.Thread(target=self._work_forwarded_reports, daemon=True).start()
        threading.Thread(target=self._work_screenings, daemon=True).start()

    def close(self):
        self._stop.set()
        self.screenings.close()
        self.discord_outbox.close()

    def inspect_request_custody(self, request_id: str) -> dict:
        """Inspect any retained Lab request (origin, last durable event, readiness, stages) (#135)."""
        tid = self.resolve_request_target(request_id, "factory")
        package = None
        thread = None
        readiness = None
        if tid:
            mb = self._mailbox(tid, "factory")
            try:
                package = mb.package(request_id)
            except Exception:
                package = None
            try:
                thread = mb.thread(request_id)
            except Exception:
                thread = None
            conn, base = self._upstream_connection(tid)
            try:
                tok = self._target_token(tid, "factory")
                conn.request("GET", f"{base}/v1/requests/{request_id}/readiness",
                             headers={"Authorization": f"Bearer {tok}"})
                resp = conn.getresponse()
                raw = resp.read()
                if resp.status == 200 and raw:
                    readiness = json.loads(raw.decode("utf-8"))
            except Exception:
                readiness = None
            finally:
                conn.close()
        delivery_rec = self.deliveries.get(request_id)
        if not tid and self.dispatcher and self.dispatcher.metadata(request_id):
            package = self.dispatcher.inbox.package(request_id)
            thread = self.dispatcher.inbox.thread(request_id)
            readiness = {"delivery": self.dispatcher.inbox.delivery_receipt(request_id)}
        if tid is None and delivery_rec is None and package is None:
            raise ValueError(f"Unknown request_id {request_id!r}")
        report = inspect_custody_transition(
            request_id,
            package=package,
            thread=thread,
            readiness=readiness,
            delivery_record=delivery_rec,
            target_id=tid or (delivery_rec or {}).get("target_id"),
        )
        with self._lock:
            custody = self.req_custody.get(request_id)
        if custody:
            report["gateway_custody"] = dict(custody)
        return report

    def transfer_model_pack_blobs(
        self,
        target_id: str | None,
        request_id: str,
        members: list[dict],
        local_paths: dict[str, str],
    ) -> dict:
        """Upload only missing shards to the bound worker or the Manager's staging mailbox."""
        mb = self._mailbox(target_id, "factory") if target_id is not None else self.dispatcher.inbox
        descriptors = [
            {"sha256": m["sha256"], "size": int(m["size"]), "name": m.get("name") or m["sha256"][:16]}
            for m in members if m.get("sha256")
        ]
        missing = mb.blobs_missing(request_id, [{"sha256": d["sha256"], "size": d["size"]} for d in descriptors])
        missing_shas = {row["sha256"] for row in missing}
        uploaded_bytes = 0
        uploaded_count = 0
        reused_count = 0
        for row in descriptors:
            sha = row["sha256"]
            if sha not in missing_shas:
                reused_count += 1
                continue
            src = local_paths.get(sha)
            if not src or not Path(src).is_file():
                raise StageError(
                    "model_readiness",
                    "missing_local_model_shard",
                    f"Model shard {sha} is missing on target and unavailable locally",
                    details={"sha256": sha},
                )
            mb.blob_upload(request_id, row, Path(src))
            uploaded_bytes += int(row["size"])
            uploaded_count += 1
        return {
            "uploaded_shards": uploaded_count,
            "reused_shards": reused_count,
            "transferred_bytes": uploaded_bytes,
            "total_shards": len(descriptors),
        }

    def _route_source_delivery(self, delivery: dict, payload: dict) -> tuple[str, dict, dict]:
        model_spec = dict(payload.get("model") or {})
        model_pack = build_model_pack_descriptor(
            model_id=str(model_spec.get("id") or model_spec.get("name") or "unspecified-model"),
            pack_manifest_sha256=model_spec.get("pack_manifest_sha256"),
            quantization=model_spec.get("quantization"),
            pack_files=model_spec.get("pack_files"),
            pack_manifest_path=model_spec.get("pack_manifest_path"),
        )
        reqs = {
            "profile": delivery["target_profile"],
            "team_id": delivery.get("team_id") or payload.get("team_id"),
            "recipes": [delivery["candidate_revision"]["recipe"]],
            "pack": {k: model_pack[k] for k in ("model_id", "pack_manifest_sha256", "delivery_mode")},
        }
        if model_pack["delivery_mode"] == "staged" and (model_spec.get("id") or model_spec.get("name")):
            reqs["models"] = [model_pack["model_id"]]
        target_id = delivery.get("target_id") or payload.get("target_id") or delivery.get("requested_target_id")
        if target_id:
            self._require_eligible_target(target_id, reqs)
        else:
            target_id = self._select_target(
                profile=reqs["profile"], affinity=payload.get("target_affinity"),
                team_id=reqs["team_id"], reqs=reqs,
            )
        bound = self.deliveries.bind_source_target(delivery["request_id"], target_id)
        if bound != target_id:
            self._require_eligible_target(bound, reqs)
        return bound, reqs, model_pack

    def submit_source_delivery(self, payload: dict, *, compiler_fn=None) -> dict:
        """Accept a source-only Factory delivery (#127), returning durable custody ACK immediately.

        Optionally runs compilation, runnable Test Target assembly (engine + model pack +
        benchmark/profiling/test tools), and model readiness/blob transfer when auto_prepare=True.
        """
        accepted = self.deliveries.accept_source_handoff(payload)
        request_id = accepted["request_id"]
        if not payload.get("auto_prepare"):
            return accepted

        try:
            target_id, reqs, model_pack = self._route_source_delivery(accepted["delivery"], payload)
        except (TargetConfigError, StageError) as exc:
            if exc.code in ("model_not_ready", "model_not_staged", "model_pack_mismatch"):
                self.deliveries.record_model_blocked(request_id, exc.code, str(exc))
            raise

        if compiler_fn is None:
            def _default_compiler(rec, resolved_recipe):
                from jiuwenswarm.factory.lab_build import assemble
                bundle_path = payload.get("source_bundle_path")
                if not bundle_path:
                    raise StageError(
                        "compilation",
                        "missing_source_bundle_path",
                        "auto_prepare requires source_bundle_path or a compiler backend",
                    )
                cache = os.environ.get("FACTORY_LAB_BUILD_CACHE", str(self.factory_home / "lab-build-cache"))
                built = assemble(bundle_path, cache, image=bool(payload.get("build_docker_image", False)))
                return {
                    "recipe": resolved_recipe["name"],
                    "recipe_sha256": resolved_recipe["sha256"],
                    "executable_sha256": built["executable_sha256"],
                    "image_digest": built.get("image_id"),
                    "warm": built.get("warm"),
                    "seconds": built.get("seconds"),
                }
            compiler_fn = _default_compiler

        built = self.deliveries.run_compilation_and_assembly(
            request_id,
            compiler_fn=compiler_fn,
            model_pack=model_pack,
            benchmark_tools=payload.get("benchmark_tools"),
            profiling_tools=payload.get("profiling_tools"),
            test_tools=payload.get("test_tools"),
            base_image=payload.get("base_image"),
        )

        # Stage 4: Recheck the bound worker after compilation, before any transfer.
        if built["target_bundle"]["model_pack"]["pack_manifest_sha256"] != model_pack["pack_manifest_sha256"]:
            raise DeliveryConflictError("Requested model pack differs from the assembled source delivery")
        probe = self.probe_target(target_id)
        try:
            self._require_eligible_target(target_id, reqs, probe=probe)
        except TargetConfigError as exc:
            self.deliveries.record_model_blocked(request_id, exc.code, str(exc))
            raise
        caps = probe.get("capabilities") or {}

        # If model weights need to be transferred to the target via /blobs, ensure the
        # request's release pack manifest is opened on the target so /blobs authorizes its digests.
        if model_pack.get("delivery_mode") == "transfer_blobs" and model_pack.get("members"):
            mb = self._mailbox(target_id, "factory")
            try:
                mb.package(request_id)
            except Exception:
                public_pack = {k: v for k, v in model_pack.items() if not k.startswith("_")}
                staging_pkg = {
                    "schema": "factory.lab-package/1",
                    "package_id": accepted["delivery"]["package_id"],
                    "origin": {
                        "task_id": accepted["delivery"]["task_id"],
                        **({"node_id": accepted["delivery"]["node_id"]} if accepted["delivery"].get("node_id") else {}),
                    },
                    "contract": {
                        "id": (accepted["delivery"].get("contract") or {}).get("id") or "source-delivery",
                        "sha256": (accepted["delivery"].get("contract") or {}).get("sha256") or ("0" * 64),
                        "format": 2,
                        "document": {},
                    },
                    "lab_task": {
                        "schema": "factory.lab-task/1",
                        "lab_task_id": f"{accepted['delivery']['task_id']}-lab",
                        "purpose": str(payload.get("purpose") or "acceptance"),
                        "contract": {"id": (accepted["delivery"].get("contract") or {}).get("id") or "source-delivery"},
                        "subjects": {},
                        "arms": dict(accepted["delivery"].get("arms") or {}),
                        "tests": list(accepted["delivery"].get("tests") or []),
                    },
                    "subjects": {},
                    "release": {
                        "digest": built["target_bundle"]["bundle_sha256"],
                        "document": {
                            "schema": "factory.release/1",
                            "pack": {
                                "format": public_pack["format"],
                                "first": public_pack["first"],
                                "bytes": public_pack["total_bytes"],
                                "members": public_pack["members"],
                            },
                        },
                    },
                }
                mb.open_request(request_id, staging_pkg)
                self._bind_request_custody(request_id, target_id, staging_pkg, published=False)

        readiness_result = self.deliveries.ensure_model_readiness(
            request_id,
            model_pack=model_pack,
            target_capabilities=caps,
            transfer_fn=lambda rid, members, paths: self.transfer_model_pack_blobs(target_id, rid, members, paths),
        )
        return {
            **accepted,
            "target_id": target_id,
            "build_receipt": built["build_receipt"],
            "target_bundle": built["target_bundle"],
            "model_readiness": readiness_result,
            "delivery": self.deliveries.get(request_id),
        }

    def _v2_staging(self, request_id: str, payload: dict | None = None) -> dict | None:
        """A staged delivery keeps its original intake mailbox even after dispatch."""
        if getattr(self, "dispatcher", None) is None:
            return None
        metadata = self.dispatcher.metadata(request_id)
        if metadata and metadata["kind"] != "v2":
            raise DeliveryConflictError("This request ID already belongs to another delivery")
        if metadata and payload:
            for key in ("team_id", "target_id", "target_affinity"):
                pin = "target_affinity" if key == "target_id" else key
                if payload.get(key) and payload[key] != metadata["requirements"].get(pin):
                    raise DeliveryConflictError(f"Cannot change {key} after staging a compiled delivery")
        return metadata

    def submit_v2_package(self, payload: dict) -> dict:
        """Accept a sealed factory.lab-package/2 and authorize its declared blobs for upload.

        When auto_prepare=True is passed, also runs real OCI image assembly and model readiness.
        """
        package = payload.get("package") if isinstance(payload.get("package"), dict) else payload
        parsed = validate_lab_package_v2(package)
        delivery_key = payload.get("delivery_key") or payload.get("idem_key")
        explicit_req_id = payload.get("request_id")
        task_id = parsed["origin"]["task_id"]
        pkg_id = parsed["package_id"]
        key = str(delivery_key or pkg_id)
        req_id = str(explicit_req_id or request_id_for(task_id, pkg_id, key))

        from jiuwenswarm.factory.lab_manager import PAIRED_VERIFICATION_EXTENSION

        existing_rec = self.deliveries.get(req_id)
        extensions = parsed["contract"]["document"].get("extensions") or {}
        if not isinstance(extensions, dict):
            raise ValueError("Compiled delivery contract extensions must be an object")
        control = extensions.get("factory.lab-control") or {}
        paired = extensions.get(PAIRED_VERIFICATION_EXTENSION) or {}
        comparison = parsed["extensions"].get(WAVE_COMPARISON_EXTENSION) or {}
        if not all(isinstance(entry, dict) for entry in (control, paired, comparison)):
            raise ValueError("Compiled delivery routing and screening extensions must be objects")
        reqs = _extract_package_requirements(package)
        pins = (reqs["target_affinity"], control.get("target_affinity"),
                payload.get("target_id"), payload.get("target_affinity"))
        if any(pin and not isinstance(pin, str) for pin in pins) or len({pin for pin in pins if pin}) > 1:
            raise TargetConfigError("Conflicting compiled delivery target pins", code="target_affinity_mismatch")
        if payload.get("team_id") and reqs["team_id"] and payload["team_id"] != reqs["team_id"]:
            raise TargetConfigError("Compiled delivery team differs from the package", code="target_team_mismatch")
        reqs["team_id"] = reqs["team_id"] or payload.get("team_id")
        reqs["target_affinity"] = next((pin for pin in pins if pin), None)
        # A screening campaign checks the same worker across all stages before
        # dispatch. Its initial handoff has no wave-comparison extension yet.
        campaign = "handoff_manifest" in paired or "screening_stage" in comparison
        staged = self._v2_staging(req_id, payload)
        if staged:
            target_id = None
        elif existing_rec is not None and existing_rec.get("target_id"):
            target_id = existing_rec["target_id"]
        elif self.dispatcher is not None and not campaign and self.dispatcher.supports(reqs):
            self.dispatcher.require_match(reqs)
            target_id = None
        elif target_id := payload.get("target_id"):
            self._require_eligible_target(target_id, reqs)
        else:
            target_id = self._select_target(
                profile=parsed["lab_profile"],
                affinity=reqs["target_affinity"],
                team_id=reqs["team_id"],
                reqs=reqs,
                check_readiness=True,
            )

        accepted = self.deliveries.accept_v2_compiled_package(
            package,
            delivery_key=delivery_key,
            request_id=explicit_req_id,
        )
        request_id = accepted["request_id"]
        bound_target = accepted["delivery"].get("target_id") or target_id
        if not bound_target or staged:
            self.dispatcher.stage(request_id, package, staged["requirements"] if staged else reqs, kind="v2")
            if payload.get("auto_prepare"):
                return self.assemble_v2_delivery(request_id, payload)
            return {**accepted, "target_id": bound_target}

        # Open the v2 package on the bound target mailbox NOW so POST/PUT /v1/requests/<id>/blobs
        # resolves immediately (200) and authorizes archive, builder_receipt, pack_manifest, and shards.
        mb = self._mailbox(bound_target, "factory")
        custody = self._bind_request_custody(request_id, bound_target, package, published=False)
        if custody["target_id"] != bound_target:
            bound_target = custody["target_id"]
            mb = self._mailbox(bound_target, "factory")
        self.deliveries.set_target_binding(request_id, bound_target)
        mb.open_request(request_id, package)

        if not payload.get("auto_prepare"):
            return {
                **accepted,
                "target_id": bound_target,
                "delivery": self.deliveries.get(request_id),
            }

        return self.assemble_v2_delivery(request_id, payload)

    def _ensure_v2_blob_local(
        self,
        mb: RemoteMailbox,
        request_id: str,
        desc: dict,
        mgr_blobs: BlobStore,
        local_override: str | Path | None = None,
    ) -> Path:
        """Resolve a v2 declared blob: upload local_override if supplied, else fetch from target mailbox /blobs."""
        sha = desc["sha256"]
        size = int(desc["size"])
        name = desc.get("name") or sha[:16]
        if local_override is not None:
            src = Path(local_override).expanduser().resolve()
            if not src.is_file():
                raise StageError("source_materialization", f"missing_{name}", f"Required file not found: {src}")
            missing = mb.blobs_missing(request_id, [{"sha256": sha, "size": size}])
            if missing:
                mb.blob_upload(request_id, {"sha256": sha, "size": size, "name": name}, src)
            return src
        if mgr_blobs.has(sha, size):
            return mgr_blobs.path(sha)
        try:
            mb.blob_download(request_id, {"sha256": sha, "size": size, "name": name}, mgr_blobs)
        except (MailboxError, RemoteError, OSError) as exc:
            raise StageError(
                "source_materialization",
                "missing_required_blob",
                f"Blob {name} ({sha[:16]}) has not been uploaded for request {request_id}: {exc}",
                details={"request_id": request_id, "name": name, "sha256": sha, "size": size},
            ) from exc
        return mgr_blobs.path(sha)

    def assemble_v2_delivery(self, request_id: str, payload: dict | None = None) -> dict:
        """Verify uploaded v2 blobs, build a real loadable OCI image + factory.release/1,
        bind it to an Agent execution request, upload OCI blobs, and verify release.admit().
        """
        with self._lock:
            assembly_lock = self._v2_assembly_locks.setdefault(request_id, threading.Lock())
        with assembly_lock:
            return self._assemble_v2_delivery(request_id, dict(payload or {}))

    def _assemble_v2_delivery(self, request_id: str, payload: dict) -> dict:
        rec = self.deliveries.get(request_id)
        if rec is None:
            raise ValueError(f"Unknown v2 delivery request {request_id!r}")
        staged = self._v2_staging(request_id, payload)
        if staged:
            target_id = None
            mb = self.dispatcher.inbox
            mgr_blobs = mb.blobs
        else:
            target_id = rec.get("target_id") or payload.get("target_id") or self.resolve_request_target(request_id, "factory")
            if not target_id:
                raise ValueError(f"No bound target found for v2 delivery request {request_id!r}")
            mb = self._mailbox(target_id, "factory")
            mgr_blobs = BlobStore(self.factory_home / "lab-blobs")

        ce = rec["compiled_engine"]
        archive_path = self._ensure_v2_blob_local(
            mb, request_id,
            {"sha256": ce["archive"]["sha256"], "size": ce["archive"]["size"], "name": "compiled-engine.tar"},
            mgr_blobs,
            local_override=payload.get("archive_path"),
        )
        builder_receipt_path = self._ensure_v2_blob_local(
            mb, request_id,
            {"sha256": ce["builder_receipt"]["sha256"], "size": ce["builder_receipt"]["size"], "name": "builder-receipt.json"},
            mgr_blobs,
            local_override=payload.get("builder_receipt_path"),
        )
        model_spec = rec["model"]
        try:
            pack_manifest_path = self._ensure_v2_blob_local(
                mb, request_id,
                {"sha256": model_spec["pack_manifest_sha256"], "size": model_spec["pack_manifest_size"], "name": "pack-manifest.json"},
                mgr_blobs,
                local_override=payload.get("pack_manifest_path"),
            )
        except StageError as exc:
            raise StageError("model_readiness", "missing_pack_manifest", str(exc), details=exc.details) from exc

        def _bind_and_upload_oci(
            *,
            release_doc: dict,
            release_digest: str,
            oci_sources: dict[str, Path],
            exec_package: dict,
            verified_pack: dict,
            oci_layout_dir: Path,
        ) -> dict:
            agent_req_id = request_id_for(request_id, release_digest, "agent-exec")
            if staged:
                self.dispatcher.stage(agent_req_id, exec_package, staged["requirements"], kind="execution")
            else:
                mb.open_request(agent_req_id, exec_package)
                self._bind_request_custody(agent_req_id, target_id, exec_package, published=False)
                self.deliveries.set_target_binding(request_id, target_id, agent_request_id=agent_req_id)

            # Upload ONLY missing OCI blobs (manifest, config, layers) to the target mailbox.
            all_rel_blobs = release_mod.blobs(release_doc)
            oci_rows = [b for b in all_rel_blobs if b.get("role", "").startswith("oci-")]
            if oci_rows:
                missing_oci = {m["sha256"] for m in mb.blobs_missing(agent_req_id, oci_rows)}
                for row in oci_rows:
                    if row["sha256"] in missing_oci:
                        src = oci_sources.get(row["sha256"])
                        if src is None:
                            raise StageError("image_assembly", "missing_oci_blob", f"Built OCI blob missing: {row['sha256']}")
                        mb.blob_upload(agent_req_id, row, src)

            # Verify engine OCI image via M2 release.admit() (executable_in_layers + manifest/config/platform).
            verify_store = mgr_blobs
            for sha, src in oci_sources.items():
                if not verify_store.has(sha):
                    verify_store.put_file(src, sha)
            engine_only_doc = {k: v for k, v in release_doc.items() if k != "pack"}
            if "launch" in engine_only_doc:
                cleaned_arms = {
                    aid: {**aspec, "mounts": [m for m in aspec.get("mounts", []) if m.get("role") != "pack"]}
                    for aid, aspec in engine_only_doc["launch"]["arms"].items()
                }
                engine_only_doc["launch"] = release_mod.launch_section(cleaned_arms)
            engine_only_digest = release_mod.digest_of(engine_only_doc)
            admission = release_mod.admit(
                engine_only_doc,
                engine_only_digest,
                verify_store,
                profile=rec["target_profile"],
                request_id=agent_req_id,
                package_id=exec_package["package_id"],
                contract_sha256=rec["contract"]["sha256"],
            )
            if admission.get("decision") != "admitted":
                raise StageError(
                    "image_assembly",
                    "oci_admission_rejected",
                    "Assembled OCI image failed release admission: " + "; ".join(admission.get("problems") or []),
                    details={"admission": admission},
                )
            return {
                "agent_request_id": agent_req_id,
                "admission_decision": admission["decision"],
                "admission_receipt": admission,
            }

        assembled = self.deliveries.assemble_v2_package(
            request_id,
            archive_path=archive_path,
            builder_receipt_path=builder_receipt_path,
            pack_manifest_path=pack_manifest_path,
            authorized_recipe_doc=payload.get("authorized_recipe_doc"),
            local_shard_paths=payload.get("local_shard_paths"),
            oci_output_dir=self.factory_home / "oci-images" / request_id,
            on_release_built=_bind_and_upload_oci,
        )
        rec_now = self.deliveries.get(request_id)
        agent_req_id = rec_now["agent_request_id"]
        if rec_now["stages"]["runtime_evaluation"]["status"] == "pending":
            release_blobs = self._v2_execution_blobs(rec_now, mb.package(agent_req_id))
            readiness_result = self._prepare_v2_model(
                request_id, target_id, agent_req_id, mb, release_blobs, assembled["model_pack"],
                pack_manifest_path, payload.get("local_shard_paths"),
            )
        else:
            readiness_result = rec_now["stages"]["model_readiness"]["details"]

        dispatch_info = None
        if payload.get("publish"):
            dispatch_info = self.dispatch_v2_delivery(request_id)

        rec_now = self.deliveries.get(request_id)
        return {
            "reused": bool(assembled.get("reused")),
            "request_id": request_id,
            "agent_request_id": agent_req_id,
            "engine_id": rec["engine_id"],
            "target_id": rec_now.get("target_id"),
            "custody_receipt": rec["custody_receipt"],
            "assembly_receipt": assembled["assembly_receipt"],
            "release_digest": assembled["assembly_receipt"].get("release_digest"),
            "target_bundle": assembled["target_bundle"],
            "model_readiness": readiness_result,
            **({"dispatch": dispatch_info} if dispatch_info is not None else {}),
            "delivery": rec_now,
        }

    @staticmethod
    def _v2_execution_blobs(record: dict, exec_package: dict) -> list[dict]:
        """Bind the target package to the assembled release and exact manifest in custody."""
        stored = record.get("release") or {}
        release = exec_package.get("release") or {}
        document = stored.get("document")
        digest = stored.get("digest")
        if (not isinstance(document, dict) or digest != record["assembly_receipt"]["release_digest"]
                or release.get("digest") != digest or release.get("document") != document
                or release_mod.digest_of(document) != digest):
            raise StageError("image_assembly", "assembly_release_mismatch", "Target package differs from the assembled release")
        pack = document.get("pack") or {}
        manifest = pack.get("manifest") or {}
        model = record["model"]
        if (manifest.get("sha256") != model["pack_manifest_sha256"]
                or manifest.get("size") != model["pack_manifest_size"] or not pack.get("members")):
            raise StageError("model_readiness", "assembly_pack_mismatch", "Assembled release lacks the exact pinned model pack")
        return release_mod.blobs(document)

    def _prepare_v2_model(
        self, request_id, target_id, agent_req_id, mb, release_blobs, model_pack, manifest_path, local_shard_paths,
    ) -> dict:
        model_blobs = [row for row in release_blobs if row["role"] in {"pack", "pack-manifest"}]
        missing = {row["sha256"] for row in mb.blobs_missing(agent_req_id, model_blobs)}
        manifest_sha = model_pack["pack_manifest_sha256"]
        if not missing:
            return self.deliveries.record_cached_model_readiness(
                request_id, pack_manifest_sha256=manifest_sha, shard_count=len(model_pack["members"]),
            )

        paths = {**(model_pack.get("_local_paths") or {}), **(local_shard_paths or {}), manifest_sha: str(manifest_path)}
        if target_id is None:
            from shutil import disk_usage

            disk_free = disk_usage(mb.root).free
        else:
            disk_free = (self.probe_target(target_id).get("capabilities") or {}).get("disk_free_bytes")

        def transfer_missing(_rid, members, local_paths):
            manifest = next(row for row in model_blobs if row["role"] == "pack-manifest")
            manifest_bytes = mb.blob_upload(agent_req_id, manifest, manifest_path) if manifest_sha in missing else 0
            result = self.transfer_model_pack_blobs(target_id, agent_req_id, members, local_paths)
            if remaining := mb.blobs_missing(agent_req_id, model_blobs):
                raise StageError("model_readiness", "target_release_blobs_missing", "Target is missing model blobs",
                                 details={"missing": remaining})
            return {**result, "transferred_bytes": result["transferred_bytes"] + manifest_bytes}

        # Space checks apply to the missing bytes. Cache hits need no additional pack space.
        missing_bytes = sum(row["size"] for row in model_blobs if row["sha256"] in missing)
        return self.deliveries.ensure_model_readiness(
            request_id,
            model_pack=dict(model_pack, total_bytes=missing_bytes, _local_paths=paths),
            target_capabilities={"disk_free_bytes": disk_free},
            transfer_fn=transfer_missing,
        )

    @staticmethod
    def _v2_dispatch_status(delivery: dict, job: dict) -> dict:
        # A fenced attempt can leave a historical binding on the delivery.
        # Only the current job identifies a confirmed publication.
        target = job["target_id"] if job["state"] in {"active", "completed", "failed", "cancelled"} else None
        return dict(request_id=delivery["request_id"], agent_request_id=job["request_id"], target_id=target,
                    state=job["state"], published=target is not None, delivery=delivery)

    def dispatch_v2_delivery(self, request_id: str, *, screening_id: str | None = None) -> dict:
        """Queue the verified execution package, or publish directly for a fixed worker."""
        rec = self.deliveries.get(request_id)
        if rec is None:
            raise ValueError(f"Unknown v2 delivery request {request_id!r}")
        owner = self.screenings.owner(request_id)
        comparison = (rec.get("extensions") or {}).get(WAVE_COMPARISON_EXTENSION) or {}
        if (owner is not None or "screening_stage" in comparison) and (owner is None or owner != screening_id):
            raise ValueError("A screening delivery can only be dispatched by its Lab screening campaign")
        asm = rec.get("assembly_receipt")
        agent_req_id = rec.get("agent_request_id") or (asm or {}).get("agent_request_id")
        target_id = rec.get("target_id")
        staged = self._v2_staging(request_id)
        if not asm or not agent_req_id or not (target_id or staged):
            raise StageError(
                "runtime_evaluation",
                "assembly_required_before_dispatch",
                f"Request {request_id} must complete OCI assembly before dispatching to Lab Agent",
            )
        if staged and (job := self.dispatcher.queue.get(agent_req_id)):
            return self._v2_dispatch_status(rec, job)
        mb = self.dispatcher.inbox if staged else self._v2_delivery_mailbox(target_id)
        published = not staged and request_published(mb.thread(agent_req_id))
        if not published:
            if rec["stages"]["image_assembly"]["status"] != "completed":
                raise StageError("runtime_evaluation", "assembly_required_before_dispatch",
                                 f"Request {request_id} must complete OCI assembly before dispatching to Lab Agent")
            if not asm.get("runtime_base"):
                raise StageError("runtime_evaluation", "runtime_base_required_before_dispatch",
                                 f"Request {request_id} was assembled without a verified runtime base")
            if rec["stages"]["model_readiness"]["status"] != "completed":
                raise StageError("model_readiness", "model_readiness_required_before_dispatch",
                                 f"Request {request_id} must verify its model pack before dispatching to Lab Agent")
            exec_pkg = mb.package(agent_req_id)
            release_blobs = self._v2_execution_blobs(rec, exec_pkg)
            if missing := mb.blobs_missing(agent_req_id, release_blobs):
                raise StageError("model_readiness", "target_release_blobs_missing", "Target is missing release blobs",
                                 details={"missing": missing})
            message = {
                "package_id": exec_pkg["package_id"],
                "v2_request_id": request_id,
                "v2_package_id": rec["package_id"],
                "engine_id": rec["engine_id"],
                "release_digest": asm["release_digest"],
                "lab_profile": rec["target_profile"],
            }
            if staged:
                job = self.dispatcher.submit(agent_req_id, message, delivery_id=request_id)
                return self._v2_dispatch_status(self.deliveries.get(request_id), job)
            # Direct deliveries recheck the original worker. Queued ones are
            # checked by the dispatcher against the immutable intake requirements.
            reqs = _extract_package_requirements({
                "schema": rec["package_schema"], "contract": rec["contract"],
                "lab_task": {"lab_profile": rec["target_profile"], "model": rec["model"],
                             "extensions": rec["extensions"]},
            })
            self._require_eligible_target(target_id, reqs)
            try:
                mb.post(agent_req_id, "factory", "request", message)
            except MailboxError:
                # Another send may have won the race, or the response may have been lost.
                posted = mb.latest(agent_req_id, "request")
                if not posted or posted.get("body") != message:
                    raise
        with self._lock:
            custody = self.req_custody.get(agent_req_id)
            if custody is not None and not custody.get("published"):
                custody["published"] = True
                custody["updated_at"] = utc_now()
                self._save_state()
        if not published or rec["stages"]["runtime_evaluation"]["status"] == "pending":
            self.deliveries.record_runtime_dispatch(request_id, target_id=target_id, mailbox_request_id=agent_req_id)
        return {
            "request_id": request_id,
            "agent_request_id": agent_req_id,
            "target_id": target_id,
            "published": True,
            "delivery": self.deliveries.get(request_id),
        }

    def profile_wave(self, body):
        """Register once, re-post to collect. Scores are read exclusively from Manager custody."""
        from jiuwenswarm.factory.kernel_delivery import dispatch, verify_wave
        if not isinstance(body, dict) or set(body) != {"wave_handoff", "requests"}:
            raise ValueError("Expected wave_handoff and requests")
        wave, requests = body["wave_handoff"], body["requests"]
        try:
            verify_wave(wave)
            key = wave["sha256"]
            with self._lock:
                if self.profile_waves.get(key, body) != body:
                    raise ValueError("Wave already bound to other deliveries")
                if not isinstance(requests, dict) or set(requests) != {r["combo_id"] for r in wave["deliveries"][1:]}:
                    raise ValueError("Expected all candidate requests")
                for candidate, rid in requests.items():
                    if not isinstance(rid, str) or (self.deliveries.get(rid) or {}).get("candidate_id") != candidate:
                        raise ValueError("Invalid profile delivery")
                binding = hashlib.sha256(canonical(requests).encode()).hexdigest()
                if self.profile_bindings.get(key, binding) != binding:
                    raise ValueError("Wave already bound to other deliveries")
                self.profile_bindings[key] = binding
                self.profile_waves[key] = body
                self._save_state()
            result = dispatch(self, wave, requests)
            if result["state"] != "waiting":
                with self._lock:
                    self.profile_waves.pop(key, None)
                    self._save_state()
            return result
        except (TypeError, KeyError, AttributeError) as exc:
            raise ValueError("Malformed profiling request or evidence") from exc

    def collect_v2_delivery(self, request_id: str) -> dict:
        """Collect and validate the Lab Agent's report for a v2 delivery, index measurements,
        and record a separate correlated runtime_receipt.
        """
        rec = self.deliveries.get(request_id)
        if rec is None:
            raise ValueError(f"Unknown v2 delivery request {request_id!r}")
        asm = rec.get("assembly_receipt") or {}
        agent_req_id = rec.get("agent_request_id") or asm.get("agent_request_id")
        target_id = rec.get("target_id")
        if agent_req_id and self._v2_staging(request_id):
            job = self.dispatcher.queue.get(agent_req_id)
            if job:
                status = self._v2_dispatch_status(rec, job)
                if not status["published"]:
                    return dict(status, reported=False)
                target_id = status["target_id"]
        if not agent_req_id or not target_id:
            raise ValueError(f"Delivery {request_id!r} has not been assembled/dispatched to a Lab Agent")

        mb = self._v2_delivery_mailbox(target_id)
        thread = mb.thread(agent_req_id)
        state = thread.get("state")
        if state != "reported":
            return {
                "request_id": request_id,
                "agent_request_id": agent_req_id,
                "target_id": target_id,
                "state": state,
                "reported": False,
                "delivery": self.deliveries.get(request_id),
            }

        exec_pkg = mb.package(agent_req_id)
        message = delivery_report_message(agent_req_id, exec_pkg, thread)
        body = message["body"]
        attached = list(message.get("files") or [])
        problems = return_problems(body, exec_pkg, agent_req_id, attached)
        valid = len(problems) == 0
        verdict = verdict_of(body) if valid else "fail"
        envelope_bytes = (canonical(message) + "\n").encode("utf-8")
        report_sha256 = hashlib.sha256(envelope_bytes).hexdigest()

        task_id = rec["task_id"]
        with Store(self.factory_home) as store:
            try:
                store.get_task(task_id)
            except NotFound:
                store.create_task({
                    "task_id": task_id,
                    "objective": f"v2 delivery {request_id} ({rec['package_id']})",
                    "contract_id": rec["contract"]["id"],
                    "constraints": {"contract_sha256": rec["contract"]["sha256"]},
                })
            discord_receipt = self.discord_outbox.register(
                task_id, agent_req_id, authorized=True, target_id=target_id,
                factory_run_id=rec.get("run_id"), run_id=request_id,
            )
            pkg_art_id = f"lab-package:{exec_pkg['package_id']}"
            store.put_artifact(task_id, pkg_art_id, (canonical(exec_pkg) + "\n").encode("utf-8"), "application/json", None)
            report_art_id = f"{agent_req_id}:report.json"
            store.put_artifact(task_id, report_art_id, envelope_bytes, "application/json", None)
            file_art_ids = [report_art_id]
            for ref in attached:
                fpath = mb.file_path(agent_req_id, ref)
                aid = f"{agent_req_id}:file:{ref['sha256'][:16]}:{ref['name']}"
                store.put_artifact(task_id, aid, fpath, ref.get("media_type") or "application/octet-stream", None)
                file_art_ids.append(aid)
            obs_id = f"{agent_req_id}:report"
            try:
                store._get("observations", task_id, obs_id)
            except NotFound:
                store.append_observation(task_id, {
                    "obs_id": obs_id,
                    "kind": "lab_report",
                    "values": {
                        "request_id": agent_req_id,
                        "v2_request_id": request_id,
                        "report_sha256": report_sha256,
                        "package_id": exec_pkg["package_id"],
                        "engine_id": rec["engine_id"],
                        "valid": valid,
                        "verdict": verdict,
                        "outcome": body.get("outcome"),
                        "problems": problems,
                    },
                    "source_artifacts": file_art_ids,
                })

        indexed_rows = self.index.index_request(task_id, agent_req_id)
        runtime_receipt = self.deliveries.record_runtime_outcome(
            request_id,
            report_sha256=report_sha256,
            outcome=str(body.get("outcome") or "completed"),
            valid=valid,
            verdict=verdict,
            summary=str(body.get("summary") or f"verdict={verdict}"),
            problems=problems,
        )
        discord_receipt = dict(discord_receipt, report_sha256=report_sha256)
        self.discord_outbox.wake()
        with self._lock:
            waves = [w for w in self.profile_waves.values() if request_id in w["requests"].values()]
        diagnostics = []
        for wave in waves:
            try:
                diagnostics.append(self.profile_wave(wave))
            except Exception as exc:
                # A failed optional diagnostic cannot invalidate the committed parent receipt.
                diagnostics.append({"state": "unavailable", "reason": type(exc).__name__})
        return {
            **({"profiling": diagnostics} if waves else {}),
            "request_id": request_id,
            "agent_request_id": agent_req_id,
            "target_id": target_id,
            "state": "reported",
            "reported": True,
            "valid": valid,
            "verdict": verdict,
            "problems": problems,
            "report_sha256": report_sha256,
            "indexed_measurements": indexed_rows,
            "runtime_receipt": runtime_receipt,
            "discord_notification": discord_receipt,
            "delivery": self.deliveries.get(request_id),
        }

    def _v2_delivery_mailbox(self, target_id: str) -> RemoteMailbox:
        if target_id not in self.targets_cfg:
            raise MailboxError(f"Delivery target {target_id!r} is not configured")
        return self._mailbox(target_id, "factory")

    def screening_report(self, request_id: str, stage: str) -> dict:
        result = self.collect_v2_delivery(request_id)
        if not result.get("reported") or not result.get("valid"):
            return result
        name = "activation-parity-prefix.json" if stage == "stage1" else "summary.json"
        report_id = result["agent_request_id"]
        task_id = result["delivery"]["task_id"]
        with Store(self.factory_home) as store:
            raw = store.artifact_bytes(task_id, f"{report_id}:report.json")
            if hashlib.sha256(raw).hexdigest() != result["report_sha256"]:
                return dict(result, valid=False)
            envelope = json.loads(raw)
            refs = [ref for ref in envelope.get("files", []) if ref["name"] == name]
            if len(refs) != 1 or refs[0]["size"] > 8 * 1024 * 1024:
                return dict(result, valid=False)
            ref, = refs
            evidence = store.artifact_bytes(task_id, f"{report_id}:file:{ref['sha256'][:16]}:{name}")
        try:
            evidence = json.loads(evidence)
        except (TypeError, ValueError):
            return dict(result, valid=False)
        return dict(result, evidence=evidence, body=envelope["body"])

    def compare_task_reports(self, params: dict[str, str]) -> dict:
        """Compare candidate vs baseline reports sharing a task_id or explicit reference (#143 & v2 IR)."""
        task_id = params.get("task_id")
        cand_req = params.get("candidate_request_id")
        ref_req = params.get("reference_request_id")
        ref_role = params.get("reference_role") or "stock"

        q_params: dict[str, str] = {"limit": "1000"}
        if task_id:
            q_params["task_id"] = task_id
        rows = self.index.query(q_params)["measurements"]
        by_req: dict[str, dict] = {}
        for row in rows:
            # A short diagnostic stream cannot stand in for the measured workload.
            if (row.get("workload") or "").startswith("diagnostic:"):
                continue
            if row.get("measurement_status") != "measured" or row.get("value") is None:
                continue
            rid = row["request_id"]
            bucket = by_req.setdefault(rid, {
                "request_id": rid,
                "task_id": row.get("task_id"),
                "report_sha256": row.get("report_sha256"),
                "engine_id": row.get("engine_id"),
                "candidate_id": row.get("candidate_id"),
                "role": row.get("role"),
                "model": row.get("model"),
                "pack_manifest_sha256": row.get("pack_manifest_sha256"),
                "hardware": row.get("hardware"),
                "metrics": {},
            })
            bucket["metrics"][row["unified_metric"]] = float(row["value"])

        if not ref_req:
            for rid, info in by_req.items():
                if info.get("role") == "baseline":
                    ref_req = rid
                    break
        if not cand_req:
            for rid, info in by_req.items():
                if rid != ref_req and info.get("role") != "baseline":
                    cand_req = rid
                    break

        ref_entry = by_req.get(ref_req) if ref_req else None
        cand_entry = by_req.get(cand_req) if cand_req else None
        comparison = None
        if ref_entry and cand_entry:
            comparison = compute_metric_comparison(
                cand_entry["metrics"],
                ref_entry["metrics"],
                reference_role=ref_role,
                reference_report_sha256=ref_entry.get("report_sha256"),
            )
        return {
            "schema": "lab-loop.comparisons/1",
            "task_id": task_id,
            "reference": ref_entry,
            "candidate": cand_entry,
            "comparison": comparison,
            "reports_found": list(by_req.values()),
        }

    def request_diagnosis(
        self,
        *,
        request_id: str,
        question: str,
        run_id: str | None = None,
        report_sha256: str | None = None,
        target_id: str | None = None,
    ) -> dict:
        with self._lock:
            matched = next((r for r in self.runs.values() if r.get("request_id") == request_id), None)
            tid = target_id or self.req_to_target.get(request_id) or (matched["target_id"] if matched else None)
            if not tid:
                raise ValueError(f"Unknown request_id {request_id!r}; supply target_id")
            f_run_id = run_id or (matched["factory_run_id"] if matched else None)
            r_sha = report_sha256 or (matched["report_sha256"] if matched else None)
        if not f_run_id or not r_sha:
            raise ValueError("run_id (factory_run_id) and report_sha256 are required")

        lab_mailbox = self._mailbox(tid, "lab")
        agent = LabAgent(lab_mailbox, name=tid, kind="operator", profile=self.targets_cfg[tid].get("profile"))
        body = dict(run_id=f_run_id, report_sha256=r_sha, question=question.strip())
        msg = next((item for item in lab_mailbox.thread(request_id)["messages"]
                    if item["type"] == "request_diagnosis" and item["body"] == body), None)
        if not msg:
            msg = agent.request_diagnosis(request_id, f_run_id, r_sha, question)
        result = {
            "target_id": tid,
            "request_id": request_id,
            "factory_run_id": f_run_id,
            "report_sha256": r_sha,
            "question": question,
            "message": msg,
        }
        with self._lock:
            if matched:
                matched["diagnosis_request"] = result
                self._save_state()
        return result

    def list_retries(self, original_request_id: str | None = None) -> list[dict]:
        with self._lock:
            items = [dict(v) for v in self.retries.values()]
        if original_request_id:
            items = [r for r in items if r.get("original_request_id") == original_request_id]
        return sorted(items, key=lambda r: (r.get("created_at", ""), r.get("retry_request_id", "")))

    @staticmethod
    def _match_retry(records, original_request_id, target_id, retry_key):
        for record in records:
            if record["original_request_id"] != original_request_id:
                continue
            destination = target_id or record["original_target_id"]
            key = str(retry_key or f"retry:{original_request_id}:{destination}")
            if record["retry_key"] == key:
                if target_id is not None and record["target_id"] != target_id:
                    raise ValueError("The retry key already names a different Lab target")
                return record
        return None

    def retry_request(
        self,
        *,
        original_request_id: str,
        target_id: str | None = None,
        reason: str = "re-evaluate archived package after target configuration restore",
        retry_key: str | None = None,
    ) -> dict:
        """Re-submit an archived mailbox package under a new request_id while preserving and linking the original."""
        if not isinstance(original_request_id, str) or not re.fullmatch(r"labreq-[a-f0-9]{16,64}", original_request_id):
            raise ValueError(f"Invalid original_request_id {original_request_id!r}")
        if target_id is not None and (not isinstance(target_id, str) or not target_id):
            raise ValueError("A retry target must be a nonempty target ID")
        # Keep concurrent calls from publishing the same retry on different targets.
        with self._retry_lock:
            with self._lock:
                existing = self._match_retry(self.retries.values(), original_request_id, target_id, retry_key)
                if existing is not None:
                    return dict(existing)
                pending = self._match_retry(
                    (intent["record"] for intent in self.retry_intents.values()),
                    original_request_id, target_id, retry_key,
                )
                intent = self.retry_intents[pending["retry_request_id"]] if pending is not None else None
            original_package = None
            if intent is None:
                intent, original_package = self._prepare_retry(original_request_id, target_id, reason, retry_key)
            return self._publish_retry(intent, original_package)

    def _check_retry_target(self, target_id, package):
        self._require_eligible_target(target_id, _extract_package_requirements(package))

    def _prepare_retry(self, original_request_id, target_id, reason, retry_key):
        source_target = self.resolve_request_target(original_request_id, "factory")
        if not source_target:
            raise ValueError(f"Unknown original_request_id {original_request_id!r}")

        src_mailbox = self._mailbox(source_target, "factory")
        original_package = src_mailbox.package(original_request_id)
        if not isinstance(original_package, dict):
            raise ValueError(f"Original package missing for {original_request_id!r}")
        dest_target = target_id or source_target
        package_id = str(original_package.get("package_id") or original_request_id)
        idem = str(retry_key or f"retry:{original_request_id}:{dest_target}")
        new_request_id = request_id_for(original_request_id, package_id, idem)

        self._check_retry_target(dest_target, original_package)

        orig_thread = src_mailbox.thread(original_request_id)
        if orig_thread["state"] not in TERMINAL:
            raise ValueError("Only a terminal archived request can be retried")
        orig_report_sha = None
        orig_outcome = None
        if orig_thread["state"] == "reported":
            message = delivery_report_message(original_request_id, original_package, orig_thread)
            orig_report_sha = hashlib.sha256((canonical(message) + "\n").encode("utf-8")).hexdigest()
            orig_outcome = message["body"].get("outcome")

        source_digests: dict[str, str] = {}
        attached_refs: list[tuple[str, dict]] = []
        for sub_name, sub_spec in (original_package.get("subjects") or {}).items():
            if not isinstance(sub_spec, dict):
                continue
            payload = sub_spec.get("payload") if isinstance(sub_spec.get("payload"), dict) else {}
            sha = payload.get("sha256")
            if sha:
                source_digests[str(sub_name)] = str(sha)
                ref = {
                    "name": str(payload.get("name") or f"{sub_name}.bin"),
                    "media_type": str(payload.get("media_type") or "application/octet-stream"),
                    "sha256": str(sha),
                    "size": int(payload.get("size") or src_mailbox.file_size(original_request_id, str(sha)) or 0),
                }
                attached_refs.append((str(sub_name), ref))

        record = {
            "schema": "lab-loop.retry/1",
            "retry_request_id": new_request_id,
            "original_request_id": original_request_id,
            "original_target_id": source_target,
            "target_id": dest_target,
            "package_id": package_id,
            "original_report_sha256": orig_report_sha,
            "original_outcome": orig_outcome,
            "source_digests": source_digests,
            "retry_key": idem,
            "reason": reason,
            "created_at": utc_now(),
        }
        return {
            "record": record,
            "package_sha256": hashlib.sha256(canonical(original_package).encode("utf-8")).hexdigest(),
            "attachments": attached_refs,
        }, original_package

    def _publish_retry(self, intent, original_package):
        record = intent["record"]
        request_id = record["retry_request_id"]
        target_id = record["target_id"]
        original_request_id = record["original_request_id"]
        with self._lock:
            bound_target = self.req_to_target.get(request_id)
            if bound_target is not None and bound_target != target_id:
                raise ValueError("The retry request is already bound to a different Lab target")
            self.retry_intents[request_id] = intent
            self.req_to_target[request_id] = target_id
            # Save on every attempt in case the previous reservation failed to reach disk.
            self._save_state()

        dest_mailbox = self._mailbox(target_id, "factory")
        link_body = {
            "retry_of": original_request_id,
            "original_target_id": record["original_target_id"],
            "original_package_id": record["package_id"],
            "original_report_sha256": record["original_report_sha256"],
            "original_outcome": record["original_outcome"],
            "source_digests": record["source_digests"],
            "reason": record["reason"],
        }
        if not self._retry_published(dest_mailbox, intent, link_body):
            src_mailbox = self._mailbox(record["original_target_id"], "factory")
            if original_package is None:
                original_package = src_mailbox.package(original_request_id)
                actual_sha = hashlib.sha256(canonical(original_package).encode("utf-8")).hexdigest()
                if actual_sha != intent["package_sha256"]:
                    raise ValueError(f"Archived package has changed for {original_request_id!r}")
                self._check_retry_target(target_id, original_package)
            dest_mailbox.open_request(request_id, original_package)
            uploaded_files: list[dict] = []
            for sub_name, ref in intent["attachments"]:
                sha = ref["sha256"]
                cached_path = src_mailbox.file_path(original_request_id, ref)
                actual_sha = file_sha256(cached_path)
                if actual_sha != sha:
                    raise ValueError(
                        f"Archived subject {sub_name!r} digest mismatch for {original_request_id!r}: "
                        f"expected {sha}, got {actual_sha}"
                    )
                uploaded = dest_mailbox.attach(
                    request_id, cached_path, ref["name"], media_type=ref["media_type"], sha256=sha,
                )
                if uploaded != ref:
                    raise ValueError(f"Uploaded subject {sub_name!r} differs from the archived reference")
                uploaded_files.append(uploaded)
            try:
                dest_mailbox.post(request_id, "factory", "request", link_body, files=uploaded_files)
            except RemoteError as exc:
                if (exc.status != 409 and not exc.retryable) or not self._retry_published(dest_mailbox, intent, link_body):
                    raise

        with self._lock:
            self.retries[request_id] = record
            self.retry_intents.pop(request_id)
            try:
                self._save_state()
            except Exception:
                self.retries.pop(request_id)
                self.retry_intents[request_id] = intent
                raise
        return dict(record)

    @staticmethod
    def _retry_published(mailbox, intent, link_body):
        request_id = intent["record"]["retry_request_id"]
        try:
            message = mailbox.latest(request_id, "request")
        except RemoteError as exc:
            if exc.status == 404:
                return False
            raise
        if message is None:
            return False
        package_sha = hashlib.sha256(canonical(mailbox.package(request_id)).encode("utf-8")).hexdigest()
        if (package_sha != intent["package_sha256"] or message["sender"] != "factory"
                or message["body"] != link_body
                or message["files"] != [ref for _, ref in intent["attachments"]]):
            raise ValueError(f"Published retry {request_id!r} differs from its saved intent")
        return True


LabLoopManager = NSparkLabManager


def make_handler(manager: NSparkLabManager):
    class Handler(MailboxHandler):
        protocol_version = "HTTP/1.1"
        timeout = HTTP_TIMEOUT

        @property
        def mailbox_io(self):
            return manager.dispatcher.io

        def _role(self):
            return manager.auth_role(self.headers.get("Authorization", ""))

        def log_message(self, fmt, *args):
            pass

        def _send_json(self, status: int, data: dict):
            raw = (json.dumps(data, indent=2) + "\n").encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(raw)

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            return json.loads(self.rfile.read(length).decode("utf-8"))

        def _proxy_stream(self, target_id: str, role: str, method: str, path_and_query: str,
                          preloaded_body: bytes | None = None, receipt_request_id: str | None = None):
            conn, base = manager._upstream_connection(target_id)
            try:
                if (getattr(manager, "dispatcher", None) and method == "GET"
                        and path_and_query.split("?", 1)[0].endswith(("/diagnoses", "/readiness"))):
                    conn.timeout = min(HTTP_TIMEOUT, 2)
                tok = manager._target_token(target_id, role)
                fwd_headers = {"Authorization": f"Bearer {tok}"}
                for h in ("Content-Type", "Range"):
                    val = self.headers.get(h)
                    if val:
                        fwd_headers[h] = val

                if preloaded_body is not None:
                    fwd_headers["Content-Length"] = str(len(preloaded_body))
                    conn.request(method, base + path_and_query, body=preloaded_body, headers=fwd_headers)
                else:
                    cl_header = self.headers.get("Content-Length")
                    length = int(cl_header) if cl_header is not None else 0
                    if method in ("PUT", "POST"):
                        fwd_headers["Content-Length"] = str(length)
                        conn.putrequest(method, base + path_and_query)
                        for k, v in fwd_headers.items():
                            conn.putheader(k, v)
                        conn.endheaders()
                        remaining = length
                        while remaining > 0:
                            chunk = self.rfile.read(min(STREAM_BLOCK, remaining))
                            if not chunk:
                                break
                            conn.send(chunk)
                            remaining -= len(chunk)
                    else:
                        conn.request(method, base + path_and_query, headers=fwd_headers)

                resp = conn.getresponse()
                if receipt_request_id is not None and resp.status == 201:
                    receipt = resp.getheader(DELIVERY_RECEIPT_HEADER)
                    if receipt is not None:
                        manager._remember_publication(target_id, receipt_request_id, receipt)
                        with manager._lock:
                            if receipt_request_id in manager.req_custody:
                                manager.req_custody[receipt_request_id]["published"] = True
                                manager.req_custody[receipt_request_id]["updated_at"] = utc_now()
                                manager._save_state()
                self.send_response(resp.status)
                for h in ("Content-Type", "Content-Length", "Accept-Ranges", "Content-Range", "X-Partial-Size"):
                    val = resp.getheader(h)
                    if val is not None:
                        self.send_header(h, val)
                self.end_headers()
                if method != "HEAD":
                    while True:
                        chunk = resp.read(STREAM_BLOCK)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                else:
                    resp.read()
            finally:
                conn.close()

        def _staged_request(self, method, path, rid, what, meta):
            dispatcher = manager.dispatcher
            if method == "PUT" and what == "package":
                package = self._json_body()
                if dispatcher.inbox.package(rid) != package:
                    raise MailboxError("Request already staged with a different package")
                return self._send(200, dict(created=False))
            tid = manager.resolve_request_target(rid, "factory")
            if tid and method == "GET" and what == "messages":
                # LabManager.send verifies the original sealed handoff on replay.
                # The worker-only UUID is transport metadata, outside that handoff.
                mailbox = manager._mailbox(tid, "factory")
                mailbox.timeout_s, mailbox.retries = 2, 1
                messages, invalid = mailbox.messages(rid)
                if manager.resolve_request_target(rid, "factory") != tid:
                    # Never return the internal failover cancellation as the job result.
                    return self._handle(method)
                for message in messages:
                    if message["sender"] == "factory" and message["type"] == "request":
                        message["body"].pop("dispatch_gpu_uuid", None)
                        message["body"].pop("dispatch_min_free_vram_bytes", None)
                return self._send(200, dict(messages=messages, invalid=invalid))
            if method == "POST" and what == "messages":
                payload = self._json_body()
                if not isinstance(payload, dict) or payload.get("sender", "factory") != "factory":
                    return self._error(403, "This token posts as factory")
                kind = payload.get("type")
                if kind == "request":
                    if meta["kind"] != "mailbox":
                        return self._error(409, "Use the delivery's original dispatch route")
                    dispatcher.submit(rid, payload.get("body"), payload.get("files") or [])
                    return self._send(201, dispatcher.inbox.latest(rid, "request"))
                if not tid:
                    if kind == "cancel" and not payload.get("files"):
                        return self._send(201, dispatcher.cancel(rid, payload.get("body")))
                    return self._error(409, "Wait for the worker to confirm publication")
                return self._proxy_stream(tid, "factory", method, path, preloaded_body=canonical(payload).encode())
            if not tid or what == "package" or (what == "blobs" and meta["kind"] == "v2"):
                return self._handle(method)
            return self._proxy_stream(tid, "factory", method, path)

        def _handle_m2_request(self, method: str, m: re.Match, path_and_query: str):
            role = manager.auth_role(self.headers.get("Authorization", ""))
            if not role:
                self._send_json(401, {"error": "A valid bearer token is required"})
                return
            request_id = m.group("id")
            what = m.group("what")
            dispatcher = getattr(manager, "dispatcher", None)
            if dispatcher and role == "factory" and (meta := dispatcher.metadata(request_id)):
                if m.group("sha") and what not in ("files", "blobs"):
                    return self._error(400, "Invalid request path")
                return self._staged_request(method, path_and_query, request_id, what, meta)
            if role == "rsi":
                if method == "POST" and what == "messages":
                    length = int(self.headers.get("Content-Length") or 0)
                    if length <= 0 or length > 65536:
                        self._send_json(400, {"error": "Invalid diagnosis_advisory payload size"})
                        return
                    raw = self.rfile.read(length)
                    try:
                        payload = json.loads(raw.decode("utf-8"))
                    except ValueError:
                        self._send_json(400, {"error": "Expected a JSON object"})
                        return
                    if (not isinstance(payload, dict)
                            or payload.get("sender", "rsi") != "rsi"
                            or payload.get("type") != "diagnosis_advisory"
                            or payload.get("files")):
                        self._send_json(403, {"error": "The RSI token may only read diagnosis requests or post diagnosis_advisory messages"})
                        return
                    tid = manager.resolve_request_target(request_id, "rsi")
                    if not tid:
                        self._send_json(404, {"error": f"Unknown request {request_id}"})
                        return
                    self._proxy_stream(tid, "rsi", method, path_and_query, preloaded_body=raw)
                    return
                if not (method == "GET" and what == "diagnoses"):
                    self._send_json(403, {"error": "The RSI token may only read report-linked diagnosis requests or post diagnosis_advisory messages"})
                    return

            if method == "PUT" and what == "package":
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length > 0 else b""
                pkg = json.loads(raw.decode("utf-8"))
                if "factory.kernel-profile" in ((pkg.get("lab_task") or {}).get("extensions") or {}):
                    raise ValueError("Use /v1/kernel-profiles with sealed parent evidence")
                pkg_sha = hashlib.sha256(canonical(pkg).encode("utf-8")).hexdigest()
                with manager._lock:
                    tid = manager.req_to_target.get(request_id)
                    existing_custody = manager.req_custody.get(request_id)
                    if existing_custody and existing_custody.get("package_sha256") != pkg_sha:
                        raise DeliveryConflictError(
                            f"Request {request_id} already exists with a different sealed package payload",
                            details={
                                "request_id": request_id,
                                "existing_package_sha256": existing_custody.get("package_sha256"),
                                "incoming_package_sha256": pkg_sha,
                            },
                        )
                    if tid and not manager.targets_cfg.get(tid, {}).get("enabled"):
                        self._send_json(503, {"error": "The request target is disabled", "code": "target_disabled", "target_id": tid})
                        return
                if not tid:
                    # Before picking a fresh target, reconcile against enabled targets so a gateway
                    # restart after remote open/publication never splits one request across targets (#145).
                    recovered_tid = manager.resolve_request_target(request_id, "factory")
                    if recovered_tid:
                        remote_pkg = manager._mailbox(recovered_tid, "factory").package(request_id)
                        remote_sha = hashlib.sha256(canonical(remote_pkg).encode("utf-8")).hexdigest()
                        if remote_sha != pkg_sha:
                            raise DeliveryConflictError(
                                f"Request {request_id} on target {recovered_tid} differs from incoming package payload",
                                details={
                                    "request_id": request_id,
                                    "target_id": recovered_tid,
                                    "existing_package_sha256": remote_sha,
                                    "incoming_package_sha256": pkg_sha,
                                },
                            )
                        tid = recovered_tid
                    else:
                        if dispatcher:
                            reqs = _extract_package_requirements(pkg)
                            if dispatcher.supports(reqs):
                                created = dispatcher.stage(request_id, pkg, reqs)
                                return self._send(201 if created else 200, dict(created=created))
                        tid = manager._select_target_for_package(pkg, check_readiness=True)
                manager._bind_request_custody(request_id, tid, pkg, published=False)
                # The package PUT has passed Factory authentication. Persist authority
                # before forwarding so a restart cannot lose notification intent.
                with manager._lock:
                    manager.req_custody[request_id]["_forwarded_notification_authorized"] = True
                    manager._save_state()
                self._proxy_stream(tid, "factory", method, path_and_query, preloaded_body=raw)
                return

            tid = manager.resolve_request_target(request_id, role)
            if not tid:
                self._send_json(404, {"error": f"Unknown request {request_id}"})
                return
            receipt_request_id = request_id if role == "factory" and method == "POST" and what == "messages" else None
            self._proxy_stream(tid, role, method, path_and_query, receipt_request_id=receipt_request_id)

        def _dispatch(self, method: str):
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            path_and_query = path + (("?" + parsed.query) if parsed.query else "")
            try:
                if path == "/v1/health" and method in ("GET", "HEAD"):
                    role = manager.auth_role(self.headers.get("Authorization", ""))
                    readiness_map, all_ready = manager.targets_readiness_summary()
                    if role:
                        self._send_json(200, {
                            "format": "factory.lab-mailbox/1",
                            "role": role,
                            "gateway": "multi-target",
                            "enabled_targets": manager.enabled_target_ids(),
                            "targets_readiness": readiness_map,
                            "all_targets_ready": all_ready,
                            "discord_notifications": manager.discord.status_summary(),
                        })
                    else:
                        self._send_json(200, {
                            "status": "ok",
                            "factory_home": str(manager.factory_home),
                            "measurement_index_db": str(manager.index_db_path),
                            "enabled_targets": manager.enabled_target_ids(),
                            "total_targets": len(manager.targets_cfg),
                            "targets_readiness": readiness_map,
                            "all_targets_ready": all_ready,
                            "discord_notifications": manager.discord.status_summary(),
                        })
                    return

                if path == "/v1/requests" and method == "GET":
                    role = manager.auth_role(self.headers.get("Authorization", ""))
                    if not role:
                        self._send_json(401, {"error": "A valid bearer token is required"})
                        return
                    self._send_json(200, manager.list_all_requests(role))
                    return

                admission = re.fullmatch(r"/v1/queue/(labreq-[a-f0-9]{16,64})", path)
                if admission and method == "GET" and manager.dispatcher:
                    if self._role() != "factory":
                        return self._error(403, "A Factory bearer token is required")
                    # Read the committed row, never the staging directory or a worker's
                    # view. A receipt still identifies the same job after reassignment.
                    job = manager.dispatcher.queue.get(admission[1])
                    if not job:
                        return self._error(404, "No device queue admission")
                    return self._send(200, dict(request_id=job["request_id"], sequence=job["sequence"],
                                                package_sha256=job["payload"]["package_sha256"]))

                resume = re.fullmatch(r"/v1/queue/(labreq-[a-f0-9]{16,64})/resume", path)
                if resume and method == "POST" and manager.dispatcher:
                    self._drain()
                    if self._role() != "factory":
                        return self._error(403, "A Factory bearer token is required")
                    job = manager.dispatcher.queue.resume(resume[1])
                    return self._send(200, dict(request_id=resume[1], state=job["state"]))

                if path == "/v1/queue" and method == "GET":
                    role = manager.auth_role(self.headers.get("Authorization", ""))
                    if role != "factory":
                        self._send_json(401 if role is None else 403, {"error": "A Factory bearer token is required"})
                        return
                    target_id = urllib.parse.parse_qs(parsed.query).get("target_id", [None])[-1]
                    self._send_json(200, manager.list_delivery_queue(target_id))
                    return

                if path.startswith("/v1/screenings/") and method == "GET":
                    role = manager.auth_role(self.headers.get("Authorization", ""))
                    if role != "factory":
                        self._send_json(401 if role is None else 403, {"error": "A Factory bearer token is required"})
                        return
                    record = manager.screenings.get(path.rsplit("/", 1)[-1])
                    self._send_json(200 if record else 404, record or {"error": "Screening not found"})
                    return

                cm = CUSTODY_ROUTE.fullmatch(path)
                if cm and method == "GET":
                    self._send_json(200, manager.inspect_request_custody(cm.group("id")))
                    return

                m = M2_REQ_ROUTE.fullmatch(path)
                if m:
                    self._handle_m2_request(method, m, path_and_query)
                    return

                if method == "GET":
                    if path == "/v1/targets":
                        self._send_json(200, manager.list_targets())
                        return
                    if path == "/v1/dictionary":
                        self._send_json(200, {"schema": "lab-loop.dictionary/1", "terms": SHARED_VOCABULARY})
                        return
                    if path == "/v1/measurements":
                        params = {k: v[-1] for k, v in urllib.parse.parse_qs(parsed.query).items() if v}
                        self._send_json(200, manager.index.query(params))
                        return
                    if path == "/v1/comparisons":
                        params = {k: v[-1] for k, v in urllib.parse.parse_qs(parsed.query).items() if v}
                        self._send_json(200, manager.compare_task_reports(params))
                        return
                    if path == "/v1/baselines":
                        self._send_json(200, manager.baselines.list_state())
                        return
                    if path == "/v1/deliveries":
                        qs = urllib.parse.parse_qs(parsed.query)
                        self._send_json(200, {
                            "deliveries": manager.deliveries.list_deliveries(
                                task_id=qs.get("task_id", [None])[-1],
                                run_id=qs.get("run_id", [None])[-1],
                            )
                        })
                        return
                    dm = DELIVERY_ROUTE.fullmatch(path)
                    if dm:
                        rec = manager.deliveries.get(dm.group("id"))
                        self._send_json(200 if rec else 404, rec or {"error": "Delivery not found"})
                        return
                    if path == "/v1/runs":
                        self._send_json(200, {"runs": manager.list_runs()})
                        return
                    if path == "/v1/experiments":
                        qs = urllib.parse.parse_qs(parsed.query)
                        inc = (qs.get("include_completed", ["false"])[-1] or "").lower() in ("1", "true", "yes")
                        role = manager.auth_role(self.headers.get("Authorization", ""))
                        self._send_json(200, manager.list_experiments(
                            include_completed=inc,
                            include_deliveries=(role == "factory"),
                        ))
                        return
                    if path == "/v1/diagnostics":
                        self._send_json(200, {
                            "schema": "lab-loop.diagnostics/1",
                            "optional_diagnostics": manager.list_optional_diagnostics(),
                        })
                        return
                    if path == "/v1/retries":
                        orig = urllib.parse.parse_qs(parsed.query).get("original_request_id", [None])[-1]
                        self._send_json(200, {"retries": manager.list_retries(original_request_id=orig)})
                        return
                    rm = RUN_ROUTE.fullmatch(path)
                    if rm:
                        run = manager.run(rm.group("id"))
                        self._send_json(200 if run else 404, run or {"error": "Run not found"})
                        return

                if method == "POST":
                    if path in (
                        "/v1/deliveries/source", "/v1/packages/v2", "/v1/experiments",
                        "/v1/screenings", "/v1/kernel-profiles",
                    ) or PACKAGE_V2_ACTION_ROUTE.fullmatch(path):
                        role = manager.auth_role(self.headers.get("Authorization", ""))
                        if role != "factory":
                            self._send_json(
                                401 if role is None else 403,
                                {"error": "A valid Factory bearer token is required"},
                            )
                            return
                    body = self._read_json()
                    if path == "/v1/kernel-profiles":
                        self._send_json(200, manager.profile_wave(body))
                        return
                    if path == "/v1/reconcile":
                        self._send_json(200, manager.reconcile_gateway_state())
                        return
                    if path == "/v1/baselines/register":
                        self._send_json(200, manager.baselines.register_receipt(body))
                        return
                    if path == "/v1/baselines/resolve":
                        self._send_json(200, manager.baselines.resolve_or_schedule(
                            body.get("expected_spec") or body,
                            candidate_id=str(body.get("candidate_id") or "candidate"),
                            reference_role=str(body.get("reference_role") or "stock"),
                            baseline_report_sha256=body.get("baseline_report_sha256") or body.get("stock_report_sha256"),
                            require_prefix_evidence=bool(body.get("require_prefix_evidence", True)),
                            require_raw_parity_and_ttft=bool(body.get("require_raw_parity_and_ttft", True)),
                        ))
                        return
                    if path == "/v1/deliveries/source":
                        self._send_json(200, manager.submit_source_delivery(body))
                        return
                    if path == "/v1/packages/v2":
                        self._send_json(200, manager.submit_v2_package(body))
                        return
                    if path == "/v1/screenings":
                        self._send_json(202, manager.screenings.register(body))
                        return
                    v2m = PACKAGE_V2_ACTION_ROUTE.fullmatch(path)
                    if v2m:
                        req_id, action = v2m.group("id"), v2m.group("action")
                        if action == "assemble":
                            self._send_json(200, manager.assemble_v2_delivery(req_id, body))
                            return
                        if action == "dispatch":
                            self._send_json(200, manager.dispatch_v2_delivery(req_id))
                            return
                        if action == "collect":
                            self._send_json(200, manager.collect_v2_delivery(req_id))
                            return
                    if path == "/v1/measurements/rebuild":
                        self._send_json(200, manager.index.rebuild_from_store())
                        return
                    if path == "/v1/experiments":
                        self._send_json(200, manager.submit_experiment(body))
                        return
                    if path == "/v1/retries":
                        role = manager.auth_role(self.headers.get("Authorization", ""))
                        if role != "factory":
                            self._send_json(401 if role is None else 403, {"error": "A Factory bearer token is required"})
                            return
                        self._send_json(200, manager.retry_request(
                            original_request_id=body["original_request_id"],
                            target_id=body.get("target_id"),
                            reason=body.get("reason", "re-evaluate archived package after target configuration restore"),
                            retry_key=body.get("retry_key"),
                        ))
                        return
                    if path == "/v1/investigations":
                        self._send_json(200, manager.request_diagnosis(
                            request_id=body["request_id"],
                            question=body["question"],
                            run_id=body.get("run_id"),
                            report_sha256=body.get("report_sha256"),
                            target_id=body.get("target_id"),
                        ))
                        return

                self._send_json(404, {"error": "Not found"})
            except DeliveryConflictError as exc:
                self._send_json(exc.http_status, exc.to_dict())
            except StageError as exc:
                self._send_json(422, {"error": str(exc), "stage": exc.stage, "code": exc.code, "details": exc.details})
            except TargetConfigError as exc:
                self._send_json(exc.http_status, exc.to_dict())
            except QueueFull as exc:
                self._send(429, {"error": str(exc), "code": "queue_full"}, {"Retry-After": "5"})
            except RemoteError as exc:
                self._send_json(exc.status or 503, {"error": str(exc)})
            except MailboxError as exc:
                self._send_json(409, {"error": str(exc)})
            except (ValueError, KeyError) as exc:
                self._send_json(400, {"error": str(exc)})
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})

        def do_GET(self):
            self._dispatch("GET")

        def do_HEAD(self):
            self._dispatch("HEAD")

        def do_POST(self):
            self._dispatch("POST")

        def do_PUT(self):
            self._dispatch("PUT")

    return Handler


def main() -> int:
    parser = argparse.ArgumentParser(description="N-Spark Lab Manager & M2 Mailbox Gateway")
    parser.add_argument("--config", type=Path, default=Path("~/.config/lab-loop/sparks.json").expanduser())
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=19220)
    args = parser.parse_args()

    mgr = NSparkLabManager(args.config)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(mgr))
    print(json.dumps({
        "url": f"http://{args.host}:{args.port}",
        "factory_home": str(mgr.factory_home),
        "targets": list(mgr.targets_cfg.keys()),
        "m2_mailbox_gateway": True,
    }), flush=True)
    mgr.start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        mgr.close()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""N-Spark Lab Manager & M2 HTTP Mailbox Gateway on Software Factory PC (tpcbluezone2).

Provides BOTH:
1) Native M2 HTTP Mailbox Gateway (100% compatible with unmodified RemoteMailbox / LabManager /
   Scheduler / Studio / RSI reproduce / RSI iterate / PR #72 RSI diagnosis inbox) routed
   transparently across N DGX Sparks defined in sparks.json:
     GET  /v1/health
     GET  /v1/requests
     GET  /v1/queue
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
from datetime import datetime, timezone
import hashlib
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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

from jiuwenswarm.factory.blobstore import _fsync_dir
from jiuwenswarm.factory.contract_v2 import file_sha256
from jiuwenswarm.factory.lab_agent import LabAgent, lab_profile
from jiuwenswarm.factory.lab_collect import record_terminal
from jiuwenswarm.factory.lab_control.targets import Target, TargetRegistry
from jiuwenswarm.factory.lab_http import DELIVERY_RECEIPT_HEADER, RemoteError, RemoteMailbox, read_token
from jiuwenswarm.factory.lab_mailbox import MailboxError, TERMINAL, canonical, request_id_for
from jiuwenswarm.factory.lab_manager import LabManager, package_run_id
from jiuwenswarm.factory.store import FactoryError, NotFound, Store


def _derive_request_id(task_id: str, package_id: str, idem_key: str, run_id: str | None = None) -> str:
    """Derive request_id compatible with both M2 and run-aware PR #83 request_id_for()."""
    if run_id is not None:
        try:
            params = inspect.signature(request_id_for).parameters
            if "run_id" in params:
                return request_id_for(task_id, package_id, idem_key, run_id=run_id)
        except (TypeError, ValueError):
            pass
    return request_id_for(task_id, package_id, idem_key)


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
        readable = bool(entry.get("readable", True))
        ready = bool(entry.get("ready", readable))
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


def _match_model_capability(models_map: dict[str, dict], requested: str) -> tuple[str | None, dict | None]:
    needle = requested.strip().lower()
    if not needle:
        return None, None
    for model_id, entry in models_map.items():
        if model_id.lower() == needle:
            return model_id, entry
        for alias in entry.get("aliases") or []:
            if str(alias).lower() == needle:
                return model_id, entry
        path_val = entry.get("path")
        if path_val and Path(str(path_val)).name.lower() == needle:
            return model_id, entry
    return None, None


def _extract_package_requirements(package: dict) -> dict:
    """Extract generic target profile, build recipes, and logical model requirements from a package."""
    contract_doc = (package.get("contract") or {}).get("document") or {}
    extensions = contract_doc.get("extensions") or {}
    ctrl_ext = extensions.get("factory.lab-control") if isinstance(extensions.get("factory.lab-control"), dict) else {}
    loop_ext = extensions.get("factory.lab-loop") if isinstance(extensions.get("factory.lab-loop"), dict) else {}

    if "lab_task" in package:
        req_profile = lab_profile(package)
        if isinstance(req_profile, dict):
            req_profile = req_profile.get("profile")
    else:
        target_field = contract_doc.get("target")
        req_profile = target_field.get("profile") if isinstance(target_field, dict) else (target_field or None)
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
    has_attached_pack = bool(release_doc.get("pack"))

    models: list[str] = []
    if not simulate_failure and not has_attached_pack:
        explicit_model = loop_ext.get("model_id") or loop_ext.get("model_ref")
        if isinstance(explicit_model, str) and explicit_model.strip():
            models.append(explicit_model.strip())
        elif source_subjects:
            arms = ((package.get("lab_task") or {}).get("arms")) or {}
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
        "target_affinity": affinity,
        "team_id": team_id,
        "recipes": recipes,
        "models": models,
        "simulate_failure": simulate_failure,
        "has_attached_pack": has_attached_pack,
    }

STREAM_BLOCK = 1 << 20
HTTP_TIMEOUT = float(os.environ.get("FACTORY_LAB_HTTP_TIMEOUT", "300"))
M2_REQ_ROUTE = re.compile(
    r"^/v1/requests/(?P<id>labreq-[a-f0-9]{16,64})(?:/(?P<what>package|messages|files|blobs|diagnoses)(?:/(?P<sha>[^/]+))?)?$"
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
    "ttft_cv_pct": {
        "unified_term": "ttft_cv_pct",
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
}

# Optional standalone diagnostic tests (off by default; RSI discovers via GET /v1/experiments and runs via POST /v1/experiments).
OPTIONAL_DIAGNOSTIC_TESTS: dict[str, dict] = {
    "repeat_variance": {
        "id": "repeat_variance",
        "title": "Repeat Variance Probe",
        "description": "Re-run the same prompt sequentially with cache_prompt=false to quantify decode, TTFT, and wall-clock variance (stdev / CV%).",
        "default_enabled": False,
        "default_params": {"repeats": 5, "n_predict": 32},
        "metrics": ["decode_rate_cv_pct", "client_ttft_cv_pct", "ttft_cv_pct", "total_request_duration_cv_pct"],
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
        "metrics": ["prefill_sweep_min_tps", "prefill_sweep_max_tps", "prefill_sweep_max_ttft_ms"],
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

    def _index_single_report(self, db: sqlite3.Connection, store: Store, task_id: str, request_id: str) -> int:
        report_aid = f"{request_id}:report.json"
        try:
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
        contract_doc = ((pkg.get("contract") or {}).get("document")) or {}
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
                    supporting_files_json, samples_json, recorded_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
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
                aggregation = row.get("statistic") or ("max" if orig_metric == "peak_memory" else ("single" if sample_count == 1 else "median"))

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
        self.delivery_views: dict[str, dict] = {}
        self.retries: dict[str, dict] = {}
        self._load_state()
        self.index = MeasurementIndex(self.index_db_path, self.factory_home)
        self.index.rebuild_from_store()

    def _load_state(self):
        if self.state_file.exists():
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            self.runs = data.get("runs", {})
            self.req_to_target = data.get("req_to_target", {})
            self.delivery_views = data.get("delivery_views", {})
            self.retries = data.get("retries", {})

    def _save_state(self):
        tmp = self.state_file.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as output:
            json.dump({"runs": self.runs, "req_to_target": self.req_to_target,
                       "delivery_views": self.delivery_views, "retries": self.retries}, output)
            output.flush()
            os.fsync(output.fileno())
        tmp.replace(self.state_file)
        _fsync_dir(self.state_file.parent)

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

        info = probe or self.probe_target(target_id)
        health = info.get("health") or {}
        if not health.get("reachable"):
            err = health.get("error") or health.get("reason") or "unreachable"
            return False, "target_unreachable", [f"Target {target_id!r} is unreachable: {err}"], 503, {"health": health}

        target_meta = info.get("target") or {}
        effective_profile = target_meta.get("profile") or info.get("profile")
        req_profile = reqs.get("profile")
        if req_profile and effective_profile and effective_profile != req_profile:
            return (
                False,
                "target_profile_mismatch",
                [f"No enabled Spark target supports Lab profile {req_profile!r} (target {target_id!r} has {effective_profile!r})"],
                412,
                {"target_profile": effective_profile, "required_profile": req_profile},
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
        if req_models and isinstance(avail_models, dict):
            ready_models = [mid for mid, entry in avail_models.items() if entry.get("ready") and entry.get("readable")]
            for req_model in req_models:
                matched_id, entry = _match_model_capability(avail_models, req_model)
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

        return True, None, [], 200, {"profile": effective_profile, "readiness": readiness}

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
        eff_reqs.setdefault("team_id", team_id)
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
            elif team_id:
                team_matches = [tid for tid in candidates if self.targets_cfg[tid].get("team_id") == team_id]
                if team_matches:
                    other_matches = [tid for tid in candidates if tid not in team_matches]
                    candidates = team_matches + (other_matches if self.registry.allow_spillover else [])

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

    def resolve_request_target(self, request_id: str, role: str) -> str | None:
        with self._lock:
            if request_id in self.req_to_target:
                tid = self.req_to_target[request_id]
                return tid if self.targets_cfg.get(tid, {}).get("enabled") else None
        for tid in self.enabled_target_ids():
            tok_path = self.targets_cfg[tid].get(f"{role}_token_file")
            if not tok_path:
                continue
            conn, base = self._upstream_connection(tid)
            try:
                tok = self._target_token(tid, role)
                probe_path = f"{base}/v1/requests/{request_id}/{'diagnoses' if role == 'rsi' else 'package'}"
                conn.request("GET", probe_path, headers={"Authorization": f"Bearer {tok}"})
                resp = conn.getresponse()
                resp.read()
                if resp.status == 200:
                    with self._lock:
                        self.req_to_target[request_id] = tid
                        self._save_state()
                    return tid
            except Exception:
                continue
            finally:
                conn.close()
        return None

    def list_all_requests(self, role: str) -> dict:
        merged = []
        seen = set()
        for tid in self.enabled_target_ids():
            if not self.targets_cfg[tid].get(f"{role}_token_file"):
                continue
            conn, base = self._upstream_connection(tid)
            try:
                tok = self._target_token(tid, role)
                conn.request("GET", f"{base}/v1/requests", headers={"Authorization": f"Bearer {tok}"})
                resp = conn.getresponse()
                raw = resp.read()
                if resp.status == 200:
                    data = json.loads(raw.decode("utf-8"))
                    for item in data.get("requests", []):
                        rid = item["request_id"] if isinstance(item, dict) else item
                        if rid not in seen:
                            seen.add(rid)
                            merged.append(item)
                        with self._lock:
                            if rid not in self.req_to_target:
                                self.req_to_target[rid] = tid
            except Exception:
                continue
            finally:
                conn.close()
        with self._lock:
            self._save_state()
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
        deliveries, unavailable = [], []
        for tid in targets:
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
        return dict(deliveries=deliveries, unavailable_targets=unavailable)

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
        for tid in self.enabled_target_ids():
            probed = self.probe_target(tid)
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
            "targets": [self.probe_target(tid) for tid in self.targets_cfg],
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
            if isinstance(extra_params.get(diag_id), dict):
                merged_params.update(extra_params[diag_id])
            merged_params.update(item_params)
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

    def _build_contract(self, contract_id: str, purpose: str, profile: str, lab_loop_ext: dict) -> tuple[Path, str]:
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
        cpath = self.contracts_dir / f"{contract_id}.json"
        cpath.write_text(json.dumps(contract_doc, indent=2) + "\n", encoding="utf-8")
        return cpath, file_sha256(cpath)

    def run(self, run_id):
        with self._lock:
            record = self.runs.get(run_id)
            return {k: v for k, v in record.items() if not k.startswith("_")} if record else None

    def list_runs(self):
        with self._lock:
            return [self.run(run_id) for run_id in self.runs]

    def _update_run(self, run_id, **values):
        with self._changed:
            self.runs[run_id].update(values)
            self._save_state()
            self._changed.notify_all()

    def submit_experiment(self, payload: dict) -> dict:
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
        # Probe target readiness outside the state lock so slow targets cannot stall concurrent API reads.
        target_id = self._select_target_for_package(selection_pkg)

        with self._changed:
            record = self.runs.get(run_id)
            if record:
                if record.get("_instructions") != instructions:
                    raise ValueError("The experiment key already names different inputs")
            else:
                if any(r["task_id"] == task_id or r["contract_id"] == contract_id for r in self.runs.values()):
                    raise ValueError("The experiment task or contract id is already in use")
                self.runs[run_id] = dict(run_id=run_id, task_id=task_id, contract_id=contract_id,
                    factory_run_id=factory_run_id(str(self.factory_home), task_id),
                    target_id=target_id, team_id=team_id, purpose=purpose, idem_key=idem_key,
                    proposal_id=payload.get("proposal_id") or run_id,
                    hypothesis_id=payload.get("hypothesis_id") or run_id,
                    diagnostic_tests=[d["id"] for d in diagnostic_tests],
                    state="queued", created_at=utc_now(), request_id=None,
                    release_digest=None, report_sha256=None, report_valid=None,
                    outcome=None, summary=None, diagnosis_request=None, _instructions=instructions)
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
        diagnostic_tests = self._normalize_diagnostic_tests(payload)
        if diagnostic_tests:
            lab_loop_ext["diagnostic_tests"] = diagnostic_tests
        profile = payload.get("target_profile") or self.targets_cfg[target_id].get("profile") or "lab-target"
        contract_path, contract_sha = self._build_contract(contract_id, purpose, profile, lab_loop_ext)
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
        composed = mgr.compose(task_id, draft["lab_task"], contract_id=contract_id, release=release_digest)
        package_id = composed["package_id"]
        composed_pkg = json.loads(store.artifact_bytes(task_id, "lab-package:" + package_id).decode("utf-8"))
        pkg_run_id = package_run_id(composed_pkg)

        request_id = _derive_request_id(task_id, package_id, record["idem_key"], pkg_run_id)
        with self._changed:
            self.req_to_target[request_id] = target_id
            self._update_run(record["run_id"], package_id=package_id, release_digest=release_digest,
                             contract_sha256=contract_sha, request_id=request_id)

    def _publish_experiment(self, record):
        run_id, task_id, target_id = (record[k] for k in ("run_id", "task_id", "target_id"))
        with Store(self.factory_home) as store:
            mgr = LabManager(store, self._mailbox(target_id, "factory"), route="mailbox")
            if not record.get("package_id"):
                self._prepare(record, store, mgr)
                record = self.run(run_id)
            sent = mgr.send(task_id, record["package_id"], record["idem_key"])
        published_request_id = (sent or {}).get("request_id") or record.get("request_id")
        with self._changed:
            prior_req_id = record.get("request_id")
            if published_request_id:
                if prior_req_id and prior_req_id != published_request_id and self.req_to_target.get(prior_req_id) == target_id:
                    self.req_to_target.pop(prior_req_id, None)
                self.req_to_target[published_request_id] = target_id
            # Even if Spark ran fast enough to report during publication, leave result
            # collection to the independent collector.
            self._update_run(run_id, request_id=published_request_id, state="requested", error=None)

    def _collect_experiment(self, record):
        run_id, task_id, target_id, request_id = (
            record[k] for k in ("run_id", "task_id", "target_id", "request_id"))
        with Store(self.factory_home) as store:
            mgr = LabManager(store, self._mailbox(target_id, "factory"), route="mailbox")
            collected = mgr.report(task_id, request_id)
            state = collected["state"]
            if state != "reported":
                if state != record["state"] and state != "staged":
                    if state in TERMINAL:
                        receipt = store.read(task_id, request_id + ":request")["values"]
                        record_terminal(mgr, task_id, receipt, collected)
                    self._update_run(run_id, state=state, problems=collected.get("problems", []),
                                     summary=collected.get("note"), error=None)
                return
            body = collected["report"]
            valid = collected["valid"]
            report_sha = store.read_artifact(task_id, collected["report_artifact_id"])["sha256"]
            accepted = valid and body["verdict"] == "pass"
            summary = body.get("summary") or "; ".join(collected["problems"])
            if store.get_task(task_id)["current_decision_rev"] == 0:
                store.advance_decision(task_id, 0, dict(action={"type": "accept" if accepted else "reject"},
                                                       evidence_ids=[collected["evidence_id"]],
                                                       reason_for_change=summary))
            indexed = self.index.index_request(task_id, request_id)
            instructions = record.get("_instructions", {})
            question = instructions.get("diagnosis_question")
            diagnosis = record.get("diagnosis_request")
            if valid and instructions.get("auto_request_diagnosis", True) and (not accepted or question) and not diagnosis:
                try:
                    diagnosis = self.request_diagnosis(request_id=request_id, run_id=record["factory_run_id"],
                        report_sha256=report_sha, question=(question or summary)[:590], target_id=target_id)
                except (ValueError, MailboxError, OSError) as exc:
                    print(f"{run_id}: diagnosis unavailable: {exc}", file=sys.stderr)
            self._update_run(run_id, state="reported", outcome=body.get("outcome"), summary=summary,
                             report_valid=valid, report_sha256=report_sha, problems=collected["problems"],
                             results=body.get("results", []), checks=body.get("checks", []),
                             files=body.get("files", []), indexed_measurements=indexed,
                             diagnosis_request=diagnosis, error=None)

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
                except (RemoteError, OSError, sqlite3.Error) as exc:
                    if record.get("error") != str(exc):
                        self._update_run(run_id, error=str(exc))
                except (ValueError, FactoryError, MailboxError) as exc:
                    self._update_run(run_id, state="failed", summary=str(exc))
            self._stop.wait(1)

    def start(self):
        for publish in (True, False):
            threading.Thread(target=self._work_experiments, args=(publish,), daemon=True).start()

    def close(self):
        self._stop.set()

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
        source_target = self.resolve_request_target(original_request_id, "factory")
        if not source_target:
            raise ValueError(f"Unknown original_request_id {original_request_id!r}")

        src_mailbox = self._mailbox(source_target, "factory")
        original_package = src_mailbox.package(original_request_id)
        if not isinstance(original_package, dict):
            raise ValueError(f"Original package missing for {original_request_id!r}")
        orig_thread = src_mailbox.thread(original_request_id)

        orig_report_sha = None
        orig_outcome = None
        for msg in reversed(orig_thread.get("messages") or []):
            if msg.get("sender") == "lab" and msg.get("type") == "report" and isinstance(msg.get("body"), dict):
                orig_report_sha = hashlib.sha256((canonical(msg["body"]) + "\n").encode("utf-8")).hexdigest()
                orig_outcome = msg["body"].get("outcome")
                break

        # Build a non-mutating routing hint (original_package stays byte-identical).
        routing_pkg = json.loads(json.dumps(original_package))
        if target_id:
            routing_pkg.setdefault("contract", {}).setdefault("document", {}).setdefault(
                "extensions", {}
            ).setdefault("factory.lab-control", {})["target_affinity"] = target_id
        dest_target = self._select_target_for_package(routing_pkg, check_readiness=True)

        package_id = str(original_package.get("package_id") or original_request_id)
        idem = str(retry_key or f"retry:{original_request_id}:{dest_target}")
        new_request_id = request_id_for(original_request_id, package_id, idem)

        with self._lock:
            existing = self.retries.get(new_request_id)
            if existing:
                return dict(existing)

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

        dest_mailbox = self._mailbox(dest_target, "factory")
        dest_mailbox.open_request(new_request_id, original_package)

        uploaded_files: list[dict] = []
        for sub_name, ref in attached_refs:
            sha = ref["sha256"]
            cached_path = src_mailbox.file_path(original_request_id, ref)
            actual_sha = file_sha256(cached_path)
            if actual_sha != sha:
                raise ValueError(
                    f"Archived subject {sub_name!r} digest mismatch for {original_request_id!r}: "
                    f"expected {sha}, got {actual_sha}"
                )
            uploaded = dest_mailbox.attach(
                new_request_id,
                cached_path,
                ref["name"],
                media_type=ref["media_type"],
                sha256=sha,
            )
            uploaded_files.append(uploaded)

        link_body = {
            "retry_of": original_request_id,
            "original_target_id": source_target,
            "original_package_id": package_id,
            "original_report_sha256": orig_report_sha,
            "original_outcome": orig_outcome,
            "source_digests": source_digests,
            "reason": reason,
        }
        dest_thread = dest_mailbox.thread(new_request_id)
        already_posted = any(
            m.get("sender") == "factory" and m.get("type") == "request"
            for m in (dest_thread.get("messages") or [])
        )
        if not already_posted:
            dest_mailbox.post(new_request_id, "factory", "request", link_body, files=uploaded_files)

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
        with self._lock:
            self.req_to_target[new_request_id] = dest_target
            self.retries[new_request_id] = record
            self._save_state()
        return dict(record)


LabLoopManager = NSparkLabManager


def make_handler(manager: NSparkLabManager):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = HTTP_TIMEOUT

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

        def _handle_m2_request(self, method: str, m: re.Match, path_and_query: str):
            role = manager.auth_role(self.headers.get("Authorization", ""))
            if not role:
                self._send_json(401, {"error": "A valid bearer token is required"})
                return
            request_id = m.group("id")
            what = m.group("what")
            if role == "rsi" and not (method == "GET" and what == "diagnoses"):
                self._send_json(403, {"error": "The RSI token may only read report-linked diagnosis requests"})
                return

            if method == "PUT" and what == "package":
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length > 0 else b""
                pkg = json.loads(raw.decode("utf-8"))
                with manager._lock:
                    tid = manager.req_to_target.get(request_id)
                    if tid and not manager.targets_cfg.get(tid, {}).get("enabled"):
                        self._send_json(503, {"error": "The request target is disabled", "code": "target_disabled", "target_id": tid})
                        return
                if not tid:
                    tid = manager._select_target_for_package(pkg, check_readiness=True)
                    with manager._lock:
                        manager.req_to_target[request_id] = tid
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
                        })
                    return

                if path == "/v1/requests" and method == "GET":
                    role = manager.auth_role(self.headers.get("Authorization", ""))
                    if not role:
                        self._send_json(401, {"error": "A valid bearer token is required"})
                        return
                    self._send_json(200, manager.list_all_requests(role))
                    return

                if path == "/v1/queue" and method == "GET":
                    role = manager.auth_role(self.headers.get("Authorization", ""))
                    if role != "factory":
                        self._send_json(401 if role is None else 403, {"error": "A Factory bearer token is required"})
                        return
                    target_id = urllib.parse.parse_qs(parsed.query).get("target_id", [None])[-1]
                    self._send_json(200, manager.list_delivery_queue(target_id))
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
                    body = self._read_json()
                    if path == "/v1/measurements/rebuild":
                        self._send_json(200, manager.index.rebuild_from_store())
                        return
                    if path == "/v1/experiments":
                        self._send_json(200, manager.submit_experiment(body))
                        return
                    if path == "/v1/retries":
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
            except TargetConfigError as exc:
                self._send_json(exc.http_status, exc.to_dict())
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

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
     POST /v1/experiments     (RSI -> Lab Manager: submit new inference engine experiment)
     POST /v1/investigations  (Lab Manager -> RSI: request report-linked diagnosis)
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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
from jiuwenswarm.factory.lab_mailbox import MailboxError, TERMINAL, request_id_for
from jiuwenswarm.factory.lab_manager import LabManager, package_run_id
from jiuwenswarm.factory.store import FactoryError, NotFound, Store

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
}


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
        hardware = f"{target_id}/{target_profile}" if target_id and target_profile else (target_id or target_profile)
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
            if fname == "spark-telemetry.json":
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
                samples_obj = None
                if pointer.startswith("/body/results/"):
                    try:
                        r_idx = int(pointer.rsplit("/", 1)[-1])
                        if 0 <= r_idx < len(body_results) and isinstance(body_results[r_idx], dict):
                            samples_obj = body_results[r_idx].get("samples")
                    except (ValueError, IndexError):
                        samples_obj = None
                    row_id = hashlib.sha256(f"{f_run_id}\0{request_id}\0{report_sha}\0{pointer}".encode()).hexdigest()[:32]
                else:
                    row_id = hashlib.sha256(
                        f"{f_run_id}\0{request_id}\0{report_sha}\0{pointer}\0{orig_metric}\0{arm}\0{workload or ''}".encode()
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
            raise ValueError("At least one Spark target must be enabled in sparks.json")

        self.registry = TargetRegistry(
            enabled_targets,
            allow_spillover=bool(self.config.get("allow_spillover", True)),
        )
        with Store(self.factory_home):
            pass

        self.runs: dict[str, dict] = {}
        self.req_to_target: dict[str, str] = {}
        self.delivery_views: dict[str, dict] = {}
        self._load_state()
        self.index = MeasurementIndex(self.index_db_path, self.factory_home)
        self.index.rebuild_from_store()

    def _load_state(self):
        if self.state_file.exists():
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            self.runs = data.get("runs", {})
            self.req_to_target = data.get("req_to_target", {})
            self.delivery_views = data.get("delivery_views", {})

    def _save_state(self):
        tmp = self.state_file.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as output:
            json.dump({"runs": self.runs, "req_to_target": self.req_to_target,
                       "delivery_views": self.delivery_views}, output)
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

    def _select_target_for_package(self, package: dict) -> str:
        contract_doc = package["contract"]["document"]
        ext = (contract_doc.get("extensions") or {}).get("factory.lab-control") or {}
        return self._select_target(profile=lab_profile(package), affinity=ext.get("target_affinity"),
                                   team_id=ext.get("team_id"))

    def _select_target(self, *, profile: str | None = None, affinity: str | None = None,
                       team_id: str | None = None) -> str:
        """Keep requested profiles mandatory and prefer affinity, team and readiness within them."""
        with self._lock:
            candidates = [
                tid for tid in self.enabled_target_ids()
                if profile is None or self.targets_cfg[tid].get("profile", "spark-gb10") == profile
            ]
            if not candidates:
                raise ValueError(f"No enabled Spark target supports Lab profile {profile!r}")
            if affinity in candidates:
                return affinity
            if team_id:
                team_matches = [tid for tid in candidates if self.targets_cfg[tid].get("team_id") == team_id]
                if team_matches:
                    candidates = team_matches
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
            "profile": cfg.get("profile", "spark-gb10"),
            "mailbox_url": cfg["mailbox_url"],
            "enabled": bool(cfg.get("enabled")),
            "registry_state": self.registry.snapshot(target_id) if cfg.get("enabled") else {"state": "disabled"},
        }
        if not cfg.get("enabled"):
            info["health"] = {"reachable": False, "reason": "disabled"}
            return info
        try:
            tok = read_token(path=cfg["factory_token_file"])
            req = urllib.request.Request(
                cfg["mailbox_url"].rstrip("/") + "/v1/health",
                headers={"Authorization": f"Bearer {tok}"},
            )
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                info["health"] = {"reachable": True, "status": resp.status, "body": json.loads(resp.read().decode())}
        except Exception as exc:
            info["health"] = {"reachable": False, "error": str(exc)}
        return info

    def list_targets(self) -> dict:
        return {
            "schema": "lab-loop.targets/1",
            "factory_home": str(self.factory_home),
            "measurement_index_db": str(self.index_db_path),
            "allow_spillover": self.registry.allow_spillover,
            "targets": [self.probe_target(tid) for tid in self.targets_cfg],
        }

    def _build_contract(self, contract_id: str, purpose: str, profile: str, lab_loop_ext: dict) -> tuple[Path, str]:
        contract_doc = {
            "schema": "factory.contract/2",
            "contract_id": contract_id,
            "version": 1,
            "title": f"DGX Spark live inference loop ({purpose})",
            "purpose": f"Run {purpose} live inference evaluation on DGX Spark and return verified evidence.",
            "scope": {
                "covers": ["Live GB10 GPU llama-server boot, decode/prefill/TTFT measurement, smoke check, and teardown."],
                "excludes": ["Formal multi-hour acceptance promotion."],
            },
            "target": {"profile": profile},
            "subject": {
                "engine": {
                    "name": lab_loop_ext.get("engine_id", "llama-server-gb10"),
                    "revision": lab_loop_ext.get("engine_revision", "spark-local-build"),
                },
            },
            "workload": {
                "tool": "spark_command_adapter.py",
                "argv": ["--live-gpu"],
                "requests": [
                    {"id": "short-32", "params": {"n_predict": int(lab_loop_ext.get("n_predict", 32))}},
                ],
            },
            "arms": [
                {"id": "candidate", "role": "candidate", "summary": "Inference engine under test on DGX Spark"},
            ],
            "measurement": {
                "primary": "decode_tokens_per_second",
                "metrics": {
                    "decode_tokens_per_second": {"unit": "tokens/s", "better": "higher", "how": "Median server decode rate after first token (unified: decode_rate)."},
                    "prefill_tokens_per_second": {"unit": "tokens/s", "better": "higher", "how": "Median server prompt eval rate (unified: prefill_rate)."},
                    "ttft_ms": {"unit": "ms", "better": "lower", "how": "Median prompt evaluation latency before first token (unified: ttft)."},
                    "peak_memory": {"unit": "bytes", "better": "lower", "how": "Peak container cgroup memory usage in bytes (memory pool unspecified)."},
                },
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
        purpose = payload.get("purpose", "fast_screening")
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
            record = self.runs.get(run_id)
            if record:
                if record.get("_instructions") != instructions:
                    raise ValueError("The experiment key already names different inputs")
            else:
                task_id = payload.get("task_id") or f"labloop-{run_id[7:]}"
                contract_id = payload.get("contract_id") or task_id
                if any(r["task_id"] == task_id or r["contract_id"] == contract_id for r in self.runs.values()):
                    raise ValueError("The experiment task or contract id is already in use")
                target_id = self._select_target(affinity=payload.get("target_affinity"), team_id=team_id)
                self.runs[run_id] = dict(run_id=run_id, task_id=task_id, contract_id=contract_id,
                    factory_run_id=factory_run_id(str(self.factory_home), task_id),
                    target_id=target_id, team_id=team_id, purpose=purpose, idem_key=idem_key,
                    proposal_id=payload.get("proposal_id") or run_id,
                    hypothesis_id=payload.get("hypothesis_id") or run_id,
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
            "simulate_failure", "failure_reason", "n_predict", "ngl", "prompts",
            "min_decode_tps", "model_path", "llama_server", "context", "engine_id", "engine_revision",
        ):
            if key in payload and key not in lab_loop_ext:
                lab_loop_ext[key] = payload[key]
        profile = self.targets_cfg[target_id].get("profile", "spark-gb10")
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
                        "name": lab_loop_ext.get("engine_id", "spark-llama-server-gb10"),
                        "revision": lab_loop_ext.get("engine_revision", "spark-local-build"),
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

        request_id = request_id_for(task_id, package_id, record["idem_key"], run_id=package_run_id(composed))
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
        published_id = (sent or {}).get("request_id") or record.get("request_id")
        if published_id:
            with self._changed:
                self.req_to_target[published_id] = target_id
        # Even if Spark ran fast enough to report during publication, leave result
        # collection to the independent collector.
        self._update_run(run_id, request_id=published_id, state="requested", error=None)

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
                        self._send_json(503, {"error": "The request target is disabled"})
                        return
                    if not tid:
                        tid = manager._select_target_for_package(pkg)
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
                    if role:
                        self._send_json(200, {
                            "format": "factory.lab-mailbox/1",
                            "role": role,
                            "gateway": "n-spark",
                            "enabled_targets": manager.enabled_target_ids(),
                        })
                    else:
                        self._send_json(200, {
                            "status": "ok",
                            "factory_home": str(manager.factory_home),
                            "measurement_index_db": str(manager.index_db_path),
                            "enabled_targets": manager.enabled_target_ids(),
                            "total_targets": len(manager.targets_cfg),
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

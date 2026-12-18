"""Three-loop BFF adapters for the unified Software Factory Cockpit.

Adapters strictly preserve process isolation and security boundaries:
- ``FactoryLoopAdapter`` aggregates Loop 1 (Intent / Planner / Scheduler / Factory runs & multi-deliveries).
- ``LabBridgeAdapter`` queries Loop 2 (:8790 Lab HTTP) with server-side Bearer auth, falling back to local
  ``FACTORY_LAB_MAILBOX`` directory and Factory SQLite observations; also wraps ``lab_report_custody`` export.
- ``RsiBridgeAdapter`` proxies Loop 3 (:19207 RSI Cockpit) with server-side ``X-RSI-Operator`` injection,
  falling back to read-only ``RSI_OPERATIONS_DIR/view/*.json`` or honest ``degraded_offline``.
- ``CockpitAggregator`` correlates all three loops into ``factory.cockpit-snapshot/1`` and cross-loop lineage.
"""
from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import asyncio
import copy
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tarfile
import threading
import time
from typing import Any, Callable
from urllib.parse import urlsplit
import uuid

from . import engineering_report, lab_http, lab_mailbox, lab_report_custody, lab_report_markdown, taskgraph
from . import gui_wave_attempts as attempts
from .benchmark_evidence import client_stream, observed, receipt_model, receipt_target, sample_records, target_name
from .bluezone_screen import _KV_CACHE_TYPES as _LLAMA_KV_CACHE_TYPES
from .cockpit_schema import (
    CapabilityStatus,
    build_cockpit_snapshot,
    build_delivery_record,
    build_lineage_chain,
    iso_utc,
    parse_timestamp,
)
from .cockpit_slots import SlotRegistry, default_slot_registry
from .lab_manager import LabManager, package_run_id
from .model_catalog import GGML_TYPE_MAP, GGUF_FILE_TYPE_MAP
from .redact import sanitize
from .store import FactoryError, NotFound, Store
from .telemetry import home_path

SAFE_REF_ID = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}$')
SAFE_EXPORT_ID = re.compile(r'^custody-[a-f0-9]{16,32}$')
RSI_RUN_ID = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$')
SAFE_WAVE_ID = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$')
SAFE_WAVE_ARTIFACT = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,160}\.(json|md|html|txt)$', re.IGNORECASE)
ALLOWED_ORCHESTRATION_ACTIONS = frozenset({'start', 'mode', 'reply'})

_NON_QUANT_GGML_TYPES = frozenset({'I8', 'I16', 'I32', 'I64', 'F64'})
SUPPORTED_WEIGHT_QUANTS: frozenset[str] = frozenset(
    {v.upper() for v in GGUF_FILE_TYPE_MAP.values()}
    | {v.upper() for v in GGML_TYPE_MAP.values() if v.upper() not in _NON_QUANT_GGML_TYPES}
)
_PREFERRED_QUANT_ORDER: tuple[str, ...] = (
    'Q4_K_M', 'Q4_K_S', 'Q5_K_M', 'Q5_K_S', 'Q6_K', 'Q8_0', 'Q3_K_M', 'Q3_K_S', 'Q3_K_L',
    'Q2_K', 'Q2_K_S', 'IQ4_XS', 'IQ4_NL', 'IQ3_M', 'IQ3_S', 'IQ3_XS', 'IQ3_XXS',
    'IQ2_M', 'IQ2_S', 'IQ2_XS', 'IQ2_XXS', 'IQ1_M', 'IQ1_S',
    'MXFP4', 'NVFP4', 'Q4_0', 'Q4_1', 'Q5_0', 'Q5_1', 'F16', 'BF16', 'F32', 'F8_E4M3',
)
ORDERED_WEIGHT_QUANTS: tuple[str, ...] = tuple(
    [q for q in _PREFERRED_QUANT_ORDER if q in SUPPORTED_WEIGHT_QUANTS]
    + sorted(SUPPORTED_WEIGHT_QUANTS - set(_PREFERRED_QUANT_ORDER))
)
SUPPORTED_KV_CACHES: frozenset[str] = frozenset(str(v).lower() for v in _LLAMA_KV_CACHE_TYPES)
_PREFERRED_KV_ORDER: tuple[str, ...] = ('f16', 'bf16', 'q8_0', 'q5_1', 'q5_0', 'q4_1', 'q4_0', 'iq4_nl', 'f32')
ORDERED_KV_CACHES: tuple[str, ...] = tuple(
    [kv for kv in _PREFERRED_KV_ORDER if kv in SUPPORTED_KV_CACHES]
    + sorted(SUPPORTED_KV_CACHES - set(_PREFERRED_KV_ORDER))
)

_RAW_UUID_RE = re.compile(
    r'\b(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|crun-[0-9a-f]{8,}|gui-wave-crun-[0-9a-f]{8,}(?:-iter\d+)?|intent-\d{8}T\d{6}Z-[0-9a-f]{6}|plan-\d{8}T\d{6}Z-[0-9a-f]{6}|labreq-[0-9a-f]{8,})\b',
    re.IGNORECASE,
)


def validate_weight_quant(raw: Any) -> str | None:
    """Validate weight_quant dynamically against the complete GGUF/GGML quant registry (plus 'auto')."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text or text.lower() == 'auto':
        return None
    upper = text.upper()
    if upper not in SUPPORTED_WEIGHT_QUANTS:
        raise ValueError(f'Unsupported weight_quant: {text}')
    return upper


def validate_kv_cache(raw: Any) -> str | None:
    """Validate kv_cache dynamically against the complete llama.cpp KV precision registry (plus 'auto')."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text or text.lower() == 'auto':
        return None
    lower = text.lower()
    if lower not in SUPPORTED_KV_CACHES:
        raise ValueError(f'Unsupported kv_cache: {text}')
    return lower


def _clean_ascii(text: str) -> str:
    trans = text.replace('\u2014', '-').replace('\u2013', '-').replace('\u00d7', 'x').replace('\u00b7', '-')
    ascii_only = trans.encode('ascii', 'ignore').decode('ascii')
    return ' '.join(ascii_only.split()).strip()


def _clean_model_label(raw: Any) -> str:
    text = _clean_ascii(str(raw or ''))
    if not text or text.lower() in {'unknown', 'none', 'null', 'auto', 'default'}:
        return ''
    if text.lower().startswith('model/'):
        text = text[6:]
    if '/' in text and not text.startswith('http'):
        text = text.rsplit('/', 1)[-1]
    if text.lower().endswith('.gguf'):
        text = text[:-5]
    return text.strip(' -_/')


def _clean_target_label(raw: Any) -> str:
    text = _clean_ascii(str(raw or ''))
    if not text or text.lower() in {'unknown', 'none', 'null', 'auto', 'default'}:
        return ''
    if text.lower().startswith('spec/'):
        text = text[5:]
    if text.lower().endswith('/target'):
        text = text[:-7]
    if '-on-' in text:
        text = text.split('-on-', 1)[1]
    return text.strip(' -_/')


def _short_goal_text(raw: Any, *, max_chars: int = 44) -> str:
    text = _clean_ascii(str(raw or ''))
    if not text:
        return ''
    text = _RAW_UUID_RE.sub('', text)
    text = re.sub(r'\s+', ' ', text).strip(' .,:;-')
    if not text:
        return ''
    # Take first concise clause
    first = re.split(r'[.?!;\n]', text, maxsplit=1)[0].strip(' ,;:-')
    if len(first) <= max_chars:
        return first
    clipped = first[:max_chars].rsplit(' ', 1)[0].strip(' ,;:-')
    return (clipped or first[:max_chars]).rstrip(' ,;:-') + '...'


def format_display_title(
    *,
    model: Any = None,
    target: Any = None,
    goal: Any = None,
    fallback_id: Any = None,
    kind: str = 'Wave',
    max_len: int = 96,
) -> str:
    """Build a concise, clean ASCII display_title ('<Model> on <Target> - <short goal>') without raw UUIDs."""
    m = _clean_model_label(model)
    t = _clean_target_label(target)
    g = _short_goal_text(goal)

    if m and t and g:
        title = f'{m} on {t} - {g}'
    elif m and t:
        title = f'{m} on {t}'
    elif m and g:
        title = f'{m} - {g}'
    elif t and g:
        title = f'{t} - {g}'
    elif g:
        title = g
    elif m:
        title = m
    elif t:
        title = f'{kind} on {t}'
    else:
        raw_fb = _clean_ascii(str(fallback_id or ''))
        gui_m = re.match(r'^gui-wave-crun-[0-9a-f]+-iter(\d+)', raw_fb, re.IGNORECASE)
        if gui_m:
            title = f'Optimization {kind} Iter {gui_m.group(1)}'
        else:
            cleaned_fb = _RAW_UUID_RE.sub('', raw_fb).replace('_', ' ').replace('-', ' ')
            cleaned_fb = ' '.join(cleaned_fb.split()).strip()
            title = cleaned_fb.title() if len(cleaned_fb) >= 3 else f'Optimization {kind}'

    title = _clean_ascii(title)
    if len(title) > max_len:
        title = title[:max_len - 3].rstrip(' ,;:-') + '...'
    return title or f'Optimization {kind}'

_HOST_PATH_PATTERNS = (
    re.compile(r'(?<![A-Za-z0-9])/(?:Users|home|private/var|var/(?:folders|tmp)|tmp)/[^\s"\'`,;)}\]]+'),
    re.compile(r'(?<![A-Za-z0-9])[A-Za-z]:\\(?:Users|Windows|Temp)\\[^\s"\'`,;)}\]]+'),
)


def _scrub_host_paths(value: Any, *, home_str: str | None = None) -> Any:
    """Scrub host filesystem paths from strings without touching URLs or API routes."""
    home_prefix = home_str or str(Path.home())

    def _clean_text(text: str) -> str:
        if home_prefix and len(home_prefix) > 1 and home_prefix in text:
            text = text.replace(home_prefix, '<host-home>')
        for pattern in _HOST_PATH_PATTERNS:
            if pattern.search(text):
                text = pattern.sub('<host-path>', text)
        return text

    def _walk(item: Any) -> Any:
        if isinstance(item, dict):
            return {_clean_text(str(k)): _walk(v) for k, v in item.items()}
        if isinstance(item, (list, tuple)):
            return [_walk(v) for v in item]
        if isinstance(item, str):
            return _clean_text(item)
        return item

    return _walk(value)


def public_cockpit_value(value: Any, *, extra_secrets: tuple[str, ...] = ()) -> Any:
    """Redact credentials, extra server-side tokens, and host absolute paths."""
    cleaned = sanitize(value, extra_secrets=tuple(s for s in extra_secrets if s))
    return _scrub_host_paths(cleaned)


def _read_json_file(path: Path) -> Any:
    try:
        if not path.is_file():
            return None
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


def _http_json(
    base_url: str,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
    timeout: float = 4.0,
) -> tuple[int, Any]:
    """Minimal stdlib HTTP(S) JSON client with strict timeout and zero shell calls."""
    parsed = urlsplit(base_url.rstrip('/'))
    if parsed.scheme not in {'http', 'https'} or not parsed.hostname:
        raise ValueError(f'Unsupported HTTP base URL: {base_url!r}')
    conn_cls = http.client.HTTPSConnection if parsed.scheme == 'https' else http.client.HTTPConnection
    port = parsed.port or (443 if parsed.scheme == 'https' else 80)
    base_path = parsed.path.rstrip('/')
    full_path = f'{base_path}{path}'
    req_headers = {'Accept': 'application/json', **(headers or {})}
    payload_bytes: bytes | None = None
    if body is not None:
        payload_bytes = json.dumps(body, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        req_headers['Content-Type'] = 'application/json'
        req_headers['Content-Length'] = str(len(payload_bytes))

    conn = conn_cls(parsed.hostname, port, timeout=timeout)
    try:
        conn.request(method, full_path, body=payload_bytes, headers=req_headers)
        resp = conn.getresponse()
        raw = resp.read()
        status = int(resp.status)
    finally:
        conn.close()

    if not raw:
        return status, {}
    try:
        return status, json.loads(raw.decode('utf-8', errors='replace'))
    except ValueError:
        return status, {'raw': raw.decode('utf-8', errors='replace')[:1000]}


def _source_candidate(package):
    subjects = package.get('subjects')
    if not isinstance(subjects, dict):
        return None
    trees = set()
    for subject in subjects.values():
        if isinstance(subject, dict) and subject.get('kind') == 'source':
            identity = subject.get('identity')
            if isinstance(identity, dict) and isinstance(identity.get('head_tree'), str) and identity['head_tree']:
                trees.add(identity['head_tree'])
    return trees.pop() if len(trees) == 1 else None


def _bound_terminal_state(request_id, receipt, terminal):
    if (not receipt or not terminal or receipt.get('kind') != 'lab_request'
            or terminal.get('kind') != 'lab_delivery_blocker'
            or receipt.get('obs_id') != request_id + ':request'
            or terminal.get('obs_id') != request_id + ':terminal'):
        return None
    sent, result = receipt['values'], terminal['values']
    if not isinstance(sent, dict) or not isinstance(result, dict):
        return None
    package_id = sent.get('package_id')
    state = result.get('request_state')
    if (sent.get('request_id') == result.get('request_id') == request_id
            and isinstance(package_id, str) and result.get('package_id') == package_id
            and result.get('delivery') == sent.get('delivery')
            and all(isinstance(refs, list) and 'lab-package:' + package_id in refs
                    for refs in (receipt.get('source_artifacts'), terminal.get('source_artifacts')))
            and result.get('report') is None and result.get('state') == state
            and state in ('failed', 'rejected', 'cancelled')):
        return state
    return None


def _bound_mailbox_thread(request_id, package, messages, invalid):
    """Fold only reports addressed to this request and its package."""
    publication = next((m for m in messages if m['sender'] == 'factory' and m['type'] == 'request'), None)
    published_package_id = (publication or {}).get('body', {}).get('package_id')
    matched, problems = [], list(invalid)
    for message in messages:
        if message['type'] == 'report':
            try:
                if not isinstance(package, dict) or not package.get('package_id'):
                    raise lab_mailbox.MailboxError('No Lab package available to bind this report')
                if published_package_id is not None and published_package_id != package['package_id']:
                    raise lab_mailbox.MailboxError('Lab package differs from the published delivery')
                if (message.get('request_id') != request_id or message.get('sender') != 'lab'
                        or not isinstance(message.get('body'), dict)):
                    raise lab_mailbox.MailboxError('Report envelope differs from the originating delivery')
                lab_mailbox.check_report_destination(request_id, package, message['body'])
            except lab_mailbox.MailboxError as exc:
                problems.append(dict(id=message.get('id'), reason=str(exc)))
                continue
        matched.append(message)
    return lab_mailbox.fold(request_id, matched, problems)


def _summarize_report_checks(report_body: dict[str, Any] | None) -> str | None:
    if not isinstance(report_body, dict):
        return None
    checks = report_body.get('checks')
    if isinstance(checks, dict) and checks:
        failed = [str(k) for k, v in checks.items() if v is False or str(v).strip().lower() in {'fail', 'failed'}]
        return f'checks[{failed[0]}]: fail' if failed else 'checks: all pass'
    if isinstance(checks, list) and checks:
        failed_ids: list[str] = []
        for item in checks:
            if not isinstance(item, dict):
                continue
            cid = str(item.get('id') or item.get('name') or item.get('check') or 'check')
            passed = item.get('passed')
            verdict = str(item.get('verdict') or item.get('outcome') or '').strip().lower()
            if passed is False or verdict in {'fail', 'failed', 'error', 'blocked'}:
                failed_ids.append(cid)
        return f'checks[{failed_ids[0]}]: fail' if failed_ids else 'checks: all pass'
    return None


def _benchmark_observation(row, receipt, pointer=None):
    keys = (
        'id', 'original_metric', 'metric', 'unit', 'value', 'boundary', 'timing_source',
        'measurement_status', 'arm', 'role', 'test_id', 'workload', 'request', 'statistic', 'aggregation',
        'report_sha256', 'report_pointer', 'recorded_at', 'candidate_id', 'request_id', 'factory_run_id',
        'target_profile', 'target_id', 'model', 'memory_pool', 'stream',
    )
    observation = {key: row[key] for key in keys if isinstance(row.get(key), (str, int, float))}
    samples = list(sample_records(row.get('samples')))
    has_status = observed(row, *samples)
    observation['measurement_status'] = 'measured' if has_status else 'unavailable'
    if any(not client_stream(sample) for sample in samples):
        observation['stream'] = False
    if samples and any(sample.get('unit') not in (None, row.get('unit')) for sample in samples):
        observation['measurement_status'] = 'unavailable'
    if model := receipt_model(row):
        observation['model'] = model
    if receipt == 'lab_report' and not row.get('metric'):
        observation['metric'] = row.get('name') or row.get('id')
    return {**observation, 'receipt': receipt, 'report_pointer': observation.get('report_pointer') or pointer}


def _extract_metrics_from_report(report_body: dict[str, Any] | None) -> dict[str, Any]:
    metrics: dict[str, Any] = {}
    if not isinstance(report_body, dict):
        return metrics
    setup = engineering_report._object(report_body.get('setup'))
    if not observed(report_body, setup):
        return {'measurement_status': 'unavailable'}

    raw_map = report_body.get('metrics')
    if isinstance(raw_map, dict):
        for k, v in raw_map.items():
            if v is not None:
                metrics[str(k)] = v

    for mem_key in ('cgroup_peak_memory_bytes', 'peak_memory_bytes', 'sampled_peak_memory_bytes', 'cgroup_peak_memory_gib'):
        if report_body.get(mem_key) is not None and mem_key not in metrics:
            metrics[mem_key] = report_body[mem_key]

    checks = report_body.get('checks')
    if isinstance(checks, dict):
        for k, v in checks.items():
            if v is not None and str(k) not in metrics:
                metrics[str(k)] = v
    elif isinstance(checks, list):
        for item in checks:
            if not isinstance(item, dict):
                continue
            cname = item.get('name') or item.get('check') or item.get('id')
            if cname and str(cname) not in metrics:
                if 'passed' in item and item['passed'] is not None:
                    metrics[str(cname)] = bool(item['passed'])
                elif isinstance(item.get('verdict'), str) and item['verdict'].strip():
                    metrics[str(cname)] = item['verdict'].strip()
                elif item.get('value') is not None:
                    metrics[str(cname)] = item['value']

    legacy_metrics = dict(metrics)
    candidate_arms = {'candidate', 'changed', 'patched', 'new', 'experiment', 'target'}
    safe_unified_terms = {
        'decode_rate', 'prefill_rate', 'ttft', 'peak_memory', 'server_prompt_eval_time',
        'p99_tail_latency', 'bit_exact_parity',
    }
    observations = []
    for index, row in enumerate(report_body.get('results') or []):
        if not isinstance(row, dict):
            continue
        observations.append(_benchmark_observation(row, 'lab_report', f'/body/results/{index}'))
        m_status = row.get('measurement_status')
        if m_status is not None and str(m_status).strip().lower() != 'measured':
            # Honesty boundary: simulated / missing / not_run rows must never emit 0 or fabricated values
            continue
        val = row.get('value')
        if val is None:
            continue
        name = row.get('metric') or row.get('name') or row.get('id')
        if not name:
            continue
        arm = row.get('arm')
        key = f'{arm}:{name}' if arm else str(name)
        metrics[key] = val
        arm_l = str(arm or '').strip().lower()
        if arm_l in candidate_arms or str(name) not in metrics:
            metrics[str(name)] = val
        unified = str(row.get('unified_metric') or '').strip()
        if unified in safe_unified_terms and (arm_l in candidate_arms or not arm_l or unified not in metrics):
            metrics[unified] = val
    if observations:
        metrics['benchmark_observations'] = observations
        metrics['benchmark_legacy_metrics'] = legacy_metrics
    for receipt in (setup, report_body):
        for key in ('measurement_status', 'stream', 'timing_source', 'boundary', 'unit', 'decode_unit', 'memory_unit'):
            if key in receipt:
                metrics[key] = receipt[key] if metrics.get(key, receipt[key]) == receipt[key] else 'conflicting metadata'
    if target := receipt_target(report_body):
        metrics['target_profile'] = target
    if model := receipt_model(report_body):
        metrics['model'] = model
    return metrics


def _admission_is_ok(admission: Any) -> bool | None:
    if admission is None:
        return None
    if isinstance(admission, bool):
        return admission
    if isinstance(admission, dict):
        if 'ok' in admission and admission.get('ok') is not None:
            return bool(admission.get('ok'))
        if 'admitted' in admission and admission.get('admitted') is not None:
            return bool(admission.get('admitted'))
        if 'valid' in admission and admission.get('valid') is not None:
            return bool(admission.get('valid'))
        status = str(admission.get('status') or '').strip().lower()
        if status:
            if status in {'ok', 'admitted', 'passed', 'verified', 'valid'}:
                return True
            if status in {'fail', 'failed', 'rejected', 'denied', 'blocked', 'error', 'invalid'}:
                return False
        if admission.get('errors') or admission.get('rejected'):
            return False
        return bool(admission)
    return None


@dataclass
class BridgeHttpError(RuntimeError):
    status_code: int
    message: str
    payload: dict[str, Any] | None = None

    def __str__(self) -> str:
        return self.message


# ---------------------------------------------------------------------------
# Loop 1: Software Factory Adapter
# ---------------------------------------------------------------------------

def _last_evidence_rejection(store: Store, task_id: str) -> dict[str, Any] | None:
    """Project a historical host check without exposing reviewer text or changing run state."""
    row = store._db.execute(
        """SELECT obs_id, created, "values" FROM observations
           WHERE task_id=? AND kind='node_check' AND obs_id GLOB 'node-check:*'
             AND json_valid("values") AND json_type("values", '$.evidence_rejection')='object'
             AND json_extract("values", '$.state')='finished' AND json_extract("values", '$.outcome')='fail'
             AND json_type("values", '$.passed')='false' AND json_extract("values", '$.decided_by')='host'
           ORDER BY rowid DESC LIMIT 1""", (task_id,),
    ).fetchone()
    if not row:
        return None
    values = json.loads(row['values'])
    rejection = values['evidence_rejection']
    node, output = values.get('node_id'), rejection.get('output')
    selector = values.get('output')
    unlinked, stale = rejection.get('unlinked_ids'), rejection.get('stale_ids')
    parents = rejection.get('parent_observations')
    observed_at = iso_utc(row['created'])

    def safe_id(value):
        return isinstance(value, str) and SAFE_REF_ID.fullmatch(value) and sanitize(value) == value

    if (not observed_at or not safe_id(node) or not safe_id(output) or not safe_id(selector)
            or not selector.startswith('cc:') or not row['obs_id'].startswith(f'node-check:{node}:{selector}:')
            or not isinstance(unlinked, list) or not isinstance(stale, list)
            or not (unlinked or stale) or not isinstance(parents, dict)):
        return None
    # Keep exact identifiers, never a clipped prefix that could refer to a different record.
    visible = [ref for ref in unlinked[:12] if safe_id(ref)]
    expired = [ref for ref in stale[:12] if safe_id(ref)]
    return dict(observed_at=observed_at, node_id=node, output=output, unlinked_ids=visible, stale_ids=expired,
                parent_observations={ref: parents[ref] for ref in visible if safe_id(parents.get(ref))},
                omitted_count=len(unlinked) + len(stale) - len(visible) - len(expired))


def _is_cc_factory_run(run_id: str, task_id: str) -> bool:
    return run_id.partition(':')[0] == '.cc-factory' or task_id.startswith('ccingest-')


_SCAN_SKIP_DIRS = frozenset({
    'node_modules', '.venv', 'artifacts', 'bundles', '__pycache__',
    'agent-workspace', 'worktrees', 'build', 'ccstore', 'llama.cpp',
})


class FactoryLoopAdapter:
    """Aggregates Stage 1 Intent, Stage 2 Planner, Stage 3 Scheduler, and Factory Store runs."""

    def __init__(
        self,
        *,
        intent_service: Any = None,
        planner_service: Any = None,
        scheduler_service: Any = None,
        factory_service: Any = None,
        extra_store_dirs: list[str | Path] | None = None,
        live_run_root: str | Path | None = None,
    ):
        self.intent_service = intent_service
        self.planner_service = planner_service
        self.scheduler_service = scheduler_service
        self.factory_service = factory_service
        self._explicit_extra_store_dirs = (
            [Path(p).expanduser() for p in extra_store_dirs if p]
            if extra_store_dirs is not None else None
        )
        self._explicit_live_run_root = Path(live_run_root).expanduser() if live_run_root else None
        self._wave_dir_index: dict[str, Path] = {}
        self._wave_all_candidates: dict[str, list[dict[str, Any]]] = {}
        self._wave_meta_index: dict[str, dict[str, Any]] = {}
        self._cache_lock = threading.RLock()
        self._wave_entry_cache: dict[Path, tuple[tuple[Any, ...], dict[str, Any]]] = {}
        self._cdr_scan_cache: tuple[
            tuple[Any, ...],
            dict[str, Any],
            dict[str, Path],
            dict[str, list[dict[str, Any]]],
            dict[str, dict[str, Any]],
        ] | None = None
        self._cdr_report_cache: dict[Path, tuple[tuple[Any, ...], dict[str, Any]]] = {}
        self._root_wave_dirs_cache: dict[str, tuple[tuple[Any, ...], list[Path]]] = {}
        self._root_store_dirs_cache: dict[str, tuple[tuple[Any, ...], list[Path]]] = {}
        self._ext_store_cache: dict[
            str,
            tuple[tuple[Any, ...], tuple[list[dict[str, Any]], int, list[dict[str, Any]], list[dict[str, Any]]]],
        ] = {}

    def invalidate_cache(self) -> None:
        """Clear in-memory mtime caches (primarily for deterministic testing)."""
        with self._cache_lock:
            self._wave_entry_cache.clear()
            self._cdr_scan_cache = None
            self._cdr_report_cache.clear()
            self._root_wave_dirs_cache.clear()
            self._root_store_dirs_cache.clear()
            self._ext_store_cache.clear()

    @staticmethod
    def _root_tree_signature(root: Path) -> tuple[Any, ...] | None:
        """Fast os.scandir mtime signature for depth 0..1 directories under root."""
        try:
            root_st = root.stat()
            entries: list[tuple[str, int]] = []
            with os.scandir(root) as it:
                for de in it:
                    name = de.name
                    if name.startswith('.') or name in _SCAN_SKIP_DIRS:
                        continue
                    try:
                        if de.is_dir(follow_symlinks=False):
                            entries.append((name, de.stat(follow_symlinks=False).st_mtime_ns))
                    except OSError:
                        continue
            entries.sort()
            return (root_st.st_mtime_ns, tuple(entries))
        except OSError:
            return None

    def _live_root(self) -> Path | None:
        raw = self._explicit_live_run_root
        if raw is None:
            env_val = (os.environ.get('FACTORY_CONTINUOUS_RUN_ROOT') or '').strip()
            if env_val:
                raw = Path(env_val).expanduser()
        if raw is None:
            return None
        try:
            return raw.resolve()
        except OSError:
            return raw

    def _is_historical_path(self, path: Path) -> bool:
        live = self._live_root()
        if live is None:
            return False
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path
        return resolved != live and live not in resolved.parents

    def _extra_store_roots(self) -> list[Path]:
        raw_roots: list[Path] = []
        live = self._live_root()
        if live is not None:
            raw_roots.append(live)
        if self._explicit_extra_store_dirs is not None:
            raw_roots.extend(self._explicit_extra_store_dirs)
        env_raw = (os.environ.get('FACTORY_EXTRA_SCHEDULER_HOMES') or '').strip()
        if env_raw:
            for seg in env_raw.split(os.pathsep):
                seg = seg.strip()
                if seg:
                    raw_roots.append(Path(seg).expanduser())
        deduped: list[Path] = []
        seen: set[str] = set()
        for item in raw_roots:
            try:
                key = str(item.resolve())
            except OSError:
                key = str(item)
            if key not in seen:
                seen.add(key)
                deduped.append(item)
        return deduped

    def _resolved_extra_store_dirs(self) -> list[Path]:
        raw_roots = self._extra_store_roots()
        discovered: list[Path] = []
        seen: set[Path] = set()
        for root in raw_roots:
            try:
                if not root.is_dir():
                    continue
                if (root / 'factory.sqlite').is_file():
                    resolved = root.resolve()
                    if resolved not in seen:
                        seen.add(resolved)
                        discovered.append(resolved)
                    continue
                root_key = str(root.resolve())
                sig = self._root_tree_signature(root)
                found_for_root: list[Path] | None = None
                if sig is not None:
                    with self._cache_lock:
                        cached = self._root_store_dirs_cache.get(root_key)
                        if cached is not None and cached[0] == sig:
                            found_for_root = list(cached[1])
                if found_for_root is None:
                    found_for_root = []
                    # Scan up to 2 levels deep via os.scandir for CLI factory.sqlite stores.
                    lvl1: list[Path] = []
                    with os.scandir(root) as it:
                        for de in it:
                            if de.name.startswith('.') or de.name in _SCAN_SKIP_DIRS:
                                continue
                            try:
                                if de.is_dir(follow_symlinks=False):
                                    lvl1.append(Path(de.path))
                            except OSError:
                                continue
                    lvl1.sort(key=lambda p: p.name)
                    for d1 in lvl1:
                        if (d1 / 'factory.sqlite').is_file():
                            found_for_root.append(d1.resolve())
                            continue
                        try:
                            lvl2: list[Path] = []
                            with os.scandir(d1) as it2:
                                for de2 in it2:
                                    if de2.name.startswith('.') or de2.name in _SCAN_SKIP_DIRS:
                                        continue
                                    try:
                                        if de2.is_dir(follow_symlinks=False):
                                            lvl2.append(Path(de2.path))
                                    except OSError:
                                        continue
                            lvl2.sort(key=lambda p: p.name)
                            for d2 in lvl2:
                                if (d2 / 'factory.sqlite').is_file():
                                    found_for_root.append(d2.resolve())
                        except OSError:
                            continue
                    if sig is not None:
                        with self._cache_lock:
                            if len(self._root_store_dirs_cache) >= 32:
                                self._root_store_dirs_cache.clear()
                            self._root_store_dirs_cache[root_key] = (sig, list(found_for_root))
                for parent in found_for_root:
                    if parent not in seen:
                        seen.add(parent)
                        discovered.append(parent)
            except OSError:
                continue
        return discovered

    def _scan_external_store(self, folder: Path) -> tuple[list[dict[str, Any]], int, list[dict[str, Any]], list[dict[str, Any]]]:
        """Read-only inspection of an external CLI Factory store (never writes or creates locks)."""
        db_file = folder / 'factory.sqlite'
        if not db_file.is_file():
            return [], 0, [], []
        runs: list[dict[str, Any]] = []
        active_count = 0
        deliveries: list[dict[str, Any]] = []
        stored_lab: list[dict[str, Any]] = []
        now = time.time()
        is_hist = self._is_historical_path(folder)
        store_cache_key: tuple[Any, ...] | None = None
        try:
            db_st = db_file.stat()
            mtime = db_st.st_mtime
            wal_file = folder / 'factory.sqlite-wal'
            wal_mtime_ns = 0
            wal_size = 0
            if wal_file.is_file():
                wal_st = wal_file.stat()
                mtime = max(mtime, wal_st.st_mtime)
                wal_mtime_ns = wal_st.st_mtime_ns
                wal_size = wal_st.st_size
            recently_active = (now - mtime) <= 180.0
            if not recently_active:
                store_cache_key = (db_st.st_mtime_ns, db_st.st_size, wal_mtime_ns, wal_size, is_hist)
        except OSError:
            recently_active = False

        folder_key = str(folder)
        if store_cache_key is not None:
            with self._cache_lock:
                cached_store = self._ext_store_cache.get(folder_key)
                if cached_store is not None and cached_store[0] == store_cache_key:
                    c_runs, c_active, c_dels, c_lab = cached_store[1]
                    return copy.deepcopy(c_runs), c_active, copy.deepcopy(c_dels), copy.deepcopy(c_lab)

        try:
            con = sqlite3.connect(f'file:{db_file}?mode=ro', uri=True, timeout=1.0)
            con.row_factory = sqlite3.Row
            try:
                rows = con.execute(
                    'SELECT task_id, objective, target, revision, evidence_cursor, created, contract_id '
                    'FROM tasks ORDER BY rowid DESC LIMIT 12'
                ).fetchall()
            finally:
                con.close()
        except sqlite3.Error:
            return [], 0, [], []

        for idx, row in enumerate(rows):
            tid = str(row['task_id'] or '').strip()
            if not tid:
                continue
            run_id = f'{folder.name}:{tid}'
            is_active = recently_active and idx == 0 and not _is_cc_factory_run(run_id, tid)
            if is_active:
                active_count += 1
            created_ts = parse_timestamp(row['created'])
            raw_target = row['target']
            parsed_target: Any = raw_target
            if isinstance(raw_target, str):
                stripped = raw_target.strip()
                if stripped:
                    try:
                        parsed_target = json.loads(stripped)
                    except json.JSONDecodeError:
                        parsed_target = stripped.strip('"')
                else:
                    parsed_target = None
            resolved_target = target_name(parsed_target)
            if resolved_target == '{}':
                resolved_target = None
            obj_str = str(row['objective'] or '')[:180]
            runs.append({
                'run_id': run_id,
                'task_id': tid,
                'display_title': format_display_title(target=resolved_target or '', goal=obj_str, fallback_id=tid, kind='Run'),
                'historical': is_hist,
                'root_scope': 'historical' if is_hist else 'live',
                'state': 'running' if is_active else 'completed',
                'created_at': created_ts,
                'created_at_iso': iso_utc(created_ts),
                'target': resolved_target,
                'objective': obj_str,
                'revision': row['revision'],
                'evidence_cursor': row['evidence_cursor'],
                'contract_id': row['contract_id'],
                'store_name': folder.name,
                'source': 'external_factory_store',
            })
            run_dels, run_lab = self._inspect_store_run(run_id, folder, tid, {}, scheduler_run=runs[-1])
            deliveries.extend(run_dels)
            stored_lab.extend(run_lab)
        if store_cache_key is not None:
            with self._cache_lock:
                if len(self._ext_store_cache) >= 128:
                    self._ext_store_cache.clear()
                self._ext_store_cache[folder_key] = (
                    store_cache_key,
                    (copy.deepcopy(runs), active_count, copy.deepcopy(deliveries), copy.deepcopy(stored_lab)),
                )
        return runs, active_count, deliveries, stored_lab

    def _iter_scheduler_homes(self) -> list[tuple[str, Path, str, dict[str, Any]]]:
        if self.scheduler_service is None or not hasattr(self.scheduler_service, '_homes'):
            return []
        try:
            return list(self.scheduler_service._homes())
        except Exception:  # noqa: BLE001
            return []

    def _inspect_store_run(
        self,
        run_id: str,
        folder: Path,
        task_id: str,
        meta: dict[str, Any],
        *,
        scheduler_run: dict[str, Any] | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Read deliveries and stored lab requests/reports directly from a run's SQLite store."""
        deliveries: list[dict[str, Any]] = []
        stored_lab: list[dict[str, Any]] = []
        if not (folder / 'factory.sqlite').is_file():
            return deliveries, stored_lab

        store = Store(folder)
        try:
            if scheduler_run is not None and (rejection := _last_evidence_rejection(store, task_id)):
                scheduler_run['last_evidence_rejection'] = rejection
            # 1. Read graph nodes via taskgraph.plan_get (supports single deliver and multi-delivery deliver_1..k)
            deliver_nodes: list[dict[str, Any]] = []
            try:
                graph_doc = taskgraph.plan_get(store, task_id)
                for node in (graph_doc or {}).get('nodes') or []:
                    if node.get('kind') == 'deliver' or str(node.get('node_id') or '').startswith('deliver'):
                        deliver_nodes.append(node)
                if scheduler_run is not None and isinstance(graph_doc, dict):
                    compact = self._compact_graph_nodes(graph_doc)
                    if compact:
                        scheduler_run['graph_nodes'] = compact
                        scheduler_run['graph_schema'] = str(graph_doc.get('schema') or 'factory.taskgraph/1')
                        scheduler_run['graph_node_count'] = len(graph_doc.get('nodes') or [])
            except Exception:  # noqa: BLE001
                pass

            # Read publication receipts and subsequent Lab outcomes.
            profile_obs: dict[str, dict[str, Any]] = {}
            req_obs: dict[str, dict[str, Any]] = {}
            rep_obs: dict[str, dict[str, Any]] = {}
            terminal_obs: dict[str, dict[str, Any]] = {}
            for row in store._db.execute(
                'SELECT obs_id, kind, "values", created, source_artifacts FROM observations '
                "WHERE task_id=? AND kind IN ('lab_request', 'lab_report', 'lab_delivery_blocker', 'kernel_profile') ORDER BY rowid ASC",
                (task_id,),
            ).fetchall():
                entry = dict(row)
                try:
                    vals = json.loads(entry['values'] or 'null')
                    entry['source_artifacts'] = json.loads(entry['source_artifacts'] or 'null')
                except (TypeError, ValueError):
                    continue
                entry['values'] = vals
                kind = entry['kind']
                if not isinstance(vals, dict):
                    continue
                rid = str(vals.get('request_id') or '')
                if not rid:
                    continue
                if kind == 'kernel_profile':
                    profile_obs[rid] = entry
                elif kind == 'lab_request':
                    req_obs[rid] = entry
                elif kind == 'lab_report':
                    rep_obs[rid] = entry
                elif entry['obs_id'] == rid + ':terminal':
                    terminal_obs[rid] = entry

            # 4. Build stored Lab request summaries (used as fallback when :8790 is offline)
            all_rids = sorted(set(req_obs) | set(rep_obs))
            for rid in all_rids:
                rq = (req_obs.get(rid) or {}).get('values') or {}
                rp_entry = rep_obs.get(rid) or {}
                rp = rp_entry.get('values') or {}
                if rq.get('package_id') and rp.get('package_id') and rq['package_id'] != rp['package_id']:
                    rp_entry, rp = {}, {}
                package_id = rq.get('package_id') or rp.get('package_id')
                node_id = (rq.get('delivery') or {}).get('node_id') or rp.get('node_id')
                rel_digest = rq.get('release_digest') or rp.get('release_digest')
                candidate_id = None
                delivery_run_id = run_id
                terminal_state = None
                terminal_entry = terminal_obs.get(rid)
                if package_id:
                    # The sealed package identifies the source patch even for a publication-only receipt.
                    try:
                        sealed = json.loads(store.artifact_bytes(task_id, 'lab-package:' + package_id))
                    except (FactoryError, OSError, ValueError):
                        sealed = {}
                    origin = sealed.get('origin') or {}
                    if sealed.get('package_id') == package_id and origin.get('task_id') == task_id:
                        if sealed_run_id := package_run_id(sealed):
                            if rq and rq.get('run_id') != sealed_run_id:
                                continue
                            delivery_run_id = sealed_run_id
                        node_id = node_id or origin.get('node_id')
                        rel_digest = rel_digest or (sealed.get('release') or {}).get('digest')
                        candidate_id = _source_candidate(sealed)
                        terminal_state = _bound_terminal_state(rid, req_obs.get(rid), terminal_entry)
                report_sha256 = rp.get('report_sha256')
                stored_body: dict[str, Any] = {}
                if rp:
                    try:
                        env_bytes = store.artifact_bytes(task_id, f'{rid}:report.json')
                        env = json.loads(env_bytes.decode('utf-8'))
                        body = env.get('body') if isinstance(env, dict) else None
                        if isinstance(body, dict):
                            stored_body = body
                            if not report_sha256:
                                report_sha256 = hashlib.sha256(lab_mailbox.canonical(body).encode('utf-8')).hexdigest()
                    except Exception:  # noqa: BLE001
                        if not report_sha256:
                            report_sha256 = None
                state = 'reported' if rp else terminal_state or str(rq.get('state') or 'requested')
                latest = rp_entry or (terminal_entry if terminal_state else None) or req_obs.get(rid) or {}
                ts = parse_timestamp(latest.get('created')) or parse_timestamp(meta.get('created_at'))
                merged_rp_doc = {**stored_body, **rp} if stored_body else rp
                rp_lab = merged_rp_doc.get('lab') if isinstance(merged_rp_doc.get('lab'), dict) else {}
                rp_hw = merged_rp_doc.get('hardware')
                rp_profile = rp_hw.get('profile') if isinstance(rp_hw, dict) else ((merged_rp_doc.get('setup') or {}).get('profile') if isinstance(merged_rp_doc.get('setup'), dict) else None)
                rp_target = merged_rp_doc.get('target_id') or rp_lab.get('name') or merged_rp_doc.get('accepted_by')
                rp_hw_label = (
                    rp_hw if isinstance(rp_hw, str) and rp_hw.strip()
                    else (f'{rp_target}/{rp_profile}' if rp_target and rp_profile else None)
                )
                diagnostic = None
                if rid in profile_obs and rp.get('valid') is True:
                    from . import kernel_profile as kp
                    obs = profile_obs[rid]
                    try:
                        raw_report = store.artifact_bytes(task_id, f'{rid}:report.json')
                        parent_sha = hashlib.sha256(raw_report).hexdigest()
                        ctx = obs['values']['context']
                        aid = obs['values']['diagnostic_request_id'] + ':' + kp.FILE
                        if (ctx['parent_sha256'] == parent_sha == report_sha256 and aid in obs['source_artifacts']
                                and ctx['candidate_id'] == (sealed.get('origin') or {}).get('candidate_id')):
                            diagnostic = kp.summary(kp.read(store.artifact_bytes(task_id, aid), ctx))
                    except (FactoryError, TypeError, KeyError, OSError, ValueError):
                        pass
                stored_lab.append({
                    **({'kernel_profile': diagnostic} if diagnostic else {}),
                    'request_id': rid,
                    'task_id': task_id,
                    'run_id': delivery_run_id,
                    'source_plan_id': meta.get('source_plan_id'),
                    'source_intent_id': meta.get('source_intent_id'),
                    'package_id': package_id,
                    'node_id': node_id,
                    'candidate_id': candidate_id,
                    'release_digest': rel_digest,
                    'state': state,
                    'outcome': stored_body.get('outcome') or rp.get('outcome'),
                    'verdict': rp.get('verdict') or stored_body.get('verdict'),
                    'valid': rp.get('valid'),
                    'report_valid': rp.get('valid') if rp.get('valid') is not None else stored_body.get('report_valid'),
                    'report_sha256': report_sha256,
                    'checks_summary': _summarize_report_checks(merged_rp_doc),
                    'metrics': _extract_metrics_from_report(merged_rp_doc),
                    'message_count': (1 if rq else 0) + (1 if rp else 0),
                    'open_questions': 0,
                    'invalid_count': 0,
                    'ignored_count': 0,
                    'accepted_by': str(rp_target) if rp_target else None,
                    'target_id': str(rp_target) if rp_target else None,
                    'hardware': rp_hw_label,
                    'accepted_profile': receipt_target(merged_rp_doc) or rp_profile,
                    'model': receipt_model(merged_rp_doc),
                    'admission_ok': _admission_is_ok(merged_rp_doc.get('admission')),
                    'manager_verified': True if (rp or package_id) else None,
                    'diagnosis_count': 0,
                    'diagnosis_ids': [],
                    'latest_diagnosis_question': None,
                    'updated_at': ts,
                    'updated_at_iso': iso_utc(ts),
                    'source': 'factory_sqlite',
                    'custody_available': bool(rp),
                })

            # 5. Build deliveries[] natively supporting multi-delivery fan-out
            if all_rids:
                for item in stored_lab:
                    node_id = item['node_id'] or 'deliver'
                    delivery_run_id = item['run_id']
                    deliveries.append(
                        build_delivery_record(
                            delivery_id=f'{delivery_run_id}:{node_id}:{item["request_id"]}',
                            node_id=node_id,
                            candidate_id=item['candidate_id'],
                            task_id=task_id,
                            run_id=delivery_run_id,
                            plan_id=meta.get('source_plan_id'),
                            intent_run_id=meta.get('source_intent_id'),
                            delivered_at=(req_obs.get(item['request_id']) or {}).get('created'),
                            release_digest=item.get('release_digest'),
                            lab_request_id=item.get('request_id'),
                            lab_state=item.get('state'),
                            report_sha256=item.get('report_sha256'),
                            verdict=item.get('verdict'),
                            valid=item.get('valid'),
                            metrics=item.get('metrics'),
                        )
                    )
            else:
                done_delivers = [n for n in deliver_nodes if n.get('state') == 'done']
                for node in done_delivers:
                    deliveries.append(
                        build_delivery_record(
                            delivery_id=f'{run_id}:{node["node_id"]}',
                            node_id=node['node_id'],
                            task_id=task_id,
                            run_id=run_id,
                            plan_id=meta.get('source_plan_id'),
                            intent_run_id=meta.get('source_intent_id'),
                            lab_state='delivered',
                        )
                    )
        except Exception:  # noqa: BLE001
            pass
        finally:
            store.close()
        return deliveries, stored_lab

    def find_store_for_request(self, request_id: str) -> tuple[Path, str] | None:
        """Locate the Factory home directory and task_id that owns a stored lab request/report."""
        owner = None
        for _rid, folder, task_id, _meta in self._iter_scheduler_homes():
            if not (folder / 'factory.sqlite').is_file():
                continue
            store = Store(folder)
            try:
                hit = store._db.execute(
                    "SELECT 1 FROM observations WHERE task_id=? AND kind IN ('lab_request', 'lab_report') "
                    """AND (json_extract("values", '$.request_id') = ? OR
                            (json_extract("values", '$.request_id') IS NULL AND obs_id IN (?, ?))) LIMIT 1""",
                    (task_id, request_id, f'{request_id}:report', f'{request_id}:request'),
                ).fetchone()
                if hit is not None:
                    if owner is not None and owner != (folder, task_id):
                        return None
                    owner = folder, task_id
            except Exception:  # noqa: BLE001
                continue
            finally:
                store.close()
        return owner

    @staticmethod
    def _compact_graph_nodes(graph_doc: Any, *, limit: int = 24) -> list[dict[str, Any]]:
        if not isinstance(graph_doc, dict):
            return []
        raw_nodes = graph_doc.get('nodes')
        if not isinstance(raw_nodes, list):
            return []
        nodes: list[dict[str, Any]] = []
        for raw in raw_nodes[:limit]:
            if not isinstance(raw, dict):
                continue
            node_id = str(raw.get('node_id') or raw.get('id') or '').strip()
            if not node_id:
                continue
            deps = [
                str(dep).strip()
                for dep in (raw.get('depends_on') or [])
                if str(dep).strip()
            ][:12]
            nodes.append({
                'node_id': node_id,
                'kind': str(raw.get('kind') or 'task').strip(),
                'title': str(raw.get('title') or raw.get('node_contract') or node_id).strip()[:140],
                'state': str(raw.get('state') or 'proposed').strip(),
                'depends_on': deps,
                'node_contract': str(raw.get('node_contract') or '').strip() or None,
            })
        return nodes

    @staticmethod
    def _classify_workspace_file_role(name: str) -> str:
        low = name.lower()
        if low.endswith(('contract.yaml', 'contract.json', 'task_input.yaml')):
            return 'intent.contract/2'
        if low.endswith('graph.json'):
            return 'factory.taskgraph/1'
        if low.endswith(('plan.json', 'selection.json', 'handoff.json')):
            return 'planner_handoff'
        if low.endswith('intent.json'):
            return 'intent_envelope'
        if low.endswith('leaderboard.json') or low.endswith('lab-report.json'):
            return 'lab_evidence'
        if low.endswith(('.html', '.md')):
            return 'engineering_report'
        if low.endswith('verification.json'):
            return 'tlc_verification'
        return 'workspace_artifact'

    @classmethod
    def _list_dir_files(cls, directory: Path, *, limit: int = 12, wave_id: str | None = None) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        try:
            for item in sorted(directory.iterdir(), key=lambda p: p.name):
                if item.name.startswith('.') or item.is_symlink() or not item.is_file():
                    continue
                try:
                    size_bytes = item.stat().st_size
                except OSError:
                    size_bytes = None
                entry: dict[str, Any] = {
                    'name': item.name,
                    'role': cls._classify_workspace_file_role(item.name),
                    'size_bytes': size_bytes,
                }
                if wave_id:
                    entry['wave_id'] = wave_id
                entries.append(entry)
                if len(entries) >= limit:
                    break
        except OSError:
            return []
        return entries

    @staticmethod
    def _read_bounded_text(path: Path, *, max_chars: int = 6000) -> str | None:
        try:
            if not path.is_file() or path.is_symlink():
                return None
            raw = path.read_text(encoding='utf-8', errors='replace')
        except OSError:
            return None
        if len(raw) > max_chars:
            return raw[:max_chars].rstrip() + '\n# ... (truncated for preview)'
        return raw

    def _scan_latest_planner_handoff(self, store_dirs: list[Path]) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Inspect newest real planner_handoff/<plan>/ directory, anchored on live root first."""
        candidates: list[tuple[int, float, Path]] = []
        for folder in store_dirs:
            handoff_root = folder / 'planner_handoff'
            if not handoff_root.is_dir() or handoff_root.is_symlink():
                continue
            is_hist = self._is_historical_path(handoff_root)
            try:
                for child in handoff_root.iterdir():
                    if child.is_symlink() or not child.is_dir():
                        continue
                    graph_file = child / 'graph.json'
                    if not graph_file.is_file() or graph_file.is_symlink():
                        continue
                    try:
                        mtime = graph_file.stat().st_mtime
                    except OSError:
                        mtime = 0.0
                    candidates.append((0 if is_hist else 1, mtime, child))
            except OSError:
                continue
        if not candidates:
            return None, None
        candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
        for live_rank, mtime, handoff_dir in candidates[:6]:
            is_hist = live_rank == 0
            graph_doc = _read_json_file(handoff_dir / 'graph.json')
            nodes = self._compact_graph_nodes(graph_doc)
            if not nodes:
                continue
            verif = graph_doc.get('verification') if isinstance(graph_doc, dict) else None
            tlc_verified = verif.get('passed') if isinstance(verif, dict) and isinstance(verif.get('passed'), bool) else None
            plan_id = str((graph_doc or {}).get('planner_run_id') or (graph_doc or {}).get('graph_id') or handoff_dir.name)
            task_id = str((graph_doc or {}).get('task_id') or handoff_dir.name)
            intent_run_id = str((graph_doc or {}).get('intent_run_id') or '').strip() or None
            display_title = format_display_title(
                model=(graph_doc or {}).get('model'),
                target=(graph_doc or {}).get('target_profile') or (graph_doc or {}).get('target'),
                goal=(graph_doc or {}).get('objective'),
                fallback_id=task_id,
                kind='Plan',
            )
            active_graph: dict[str, Any] = {
                'source': 'planner_handoff',
                'plan_id': plan_id,
                'task_id': task_id,
                'display_title': display_title,
                'historical': is_hist,
                'intent_run_id': intent_run_id,
                'schema': str((graph_doc or {}).get('schema') or 'factory.taskgraph/1'),
                'tlc_verified': tlc_verified,
                'node_count': len((graph_doc or {}).get('nodes') or []),
                'nodes': nodes,
                'updated_at': mtime or None,
                'updated_at_iso': iso_utc(mtime) if mtime else None,
            }
            active_contract: dict[str, Any] | None = None
            task_yaml = self._read_bounded_text(handoff_dir / 'task_input.yaml')
            if task_yaml:
                active_contract = {
                    'source': 'planner_handoff',
                    'intent_id': intent_run_id or task_id,
                    'task_id': task_id,
                    'display_title': display_title,
                    'historical': is_hist,
                    'wave_id': None,
                    'filename': 'task_input.yaml',
                    'schema': str((graph_doc or {}).get('contract_schema') or 'intent.contract/2'),
                    'content': task_yaml,
                    'files': self._list_dir_files(handoff_dir),
                }
            else:
                contract_json = _read_json_file(handoff_dir / 'contract.json')
                if isinstance(contract_json, dict):
                    formatted = json.dumps(contract_json, indent=2)
                    if len(formatted) > 6000:
                        formatted = formatted[:6000].rstrip() + '\n... (truncated for preview)'
                    active_contract = {
                        'source': 'planner_handoff',
                        'intent_id': intent_run_id or task_id,
                        'task_id': task_id,
                        'display_title': display_title,
                        'historical': is_hist,
                        'wave_id': None,
                        'filename': 'contract.json',
                        'schema': str(contract_json.get('schema') or 'intent.contract/2'),
                        'content': formatted,
                        'files': self._list_dir_files(handoff_dir),
                    }
            return active_graph, active_contract
        return None, None

    def _enrich_studio_runs(self, intents: list[dict[str, Any]], plans: list[dict[str, Any]]) -> None:
        intent_root = getattr(self.intent_service, 'root', None) if self.intent_service is not None else None
        if isinstance(intent_root, Path) and intent_root.is_dir():
            for row in intents[:5]:
                iid = str(row.get('id') or '').strip()
                if not iid or '/' in iid or '\\' in iid:
                    continue
                folder = intent_root / iid
                if not folder.is_dir() or folder.is_symlink():
                    continue
                yaml_text = self._read_bounded_text(folder / 'contract.yaml')
                if yaml_text:
                    row['contract_yaml'] = yaml_text
                files = self._list_dir_files(folder)
                if files:
                    row['workspace_files'] = files

        planner_root = getattr(self.planner_service, 'root', None) if self.planner_service is not None else None
        if isinstance(planner_root, Path) and planner_root.is_dir():
            for row in plans[:5]:
                pid = str(row.get('id') or '').strip()
                if not pid or '/' in pid or '\\' in pid:
                    continue
                folder = planner_root / pid
                if not folder.is_dir() or folder.is_symlink():
                    continue
                graph_doc = _read_json_file(folder / 'graph.json')
                nodes = self._compact_graph_nodes(graph_doc)
                if nodes:
                    row['graph_nodes'] = nodes
                    row['graph_schema'] = str((graph_doc or {}).get('schema') or 'factory.taskgraph/1')
                    row['graph_node_count'] = len((graph_doc or {}).get('nodes') or [])
                verif = _read_json_file(folder / 'verification.json')
                if isinstance(verif, dict) and isinstance(verif.get('passed'), bool):
                    row['tlc_verified'] = verif['passed']

    def _extract_wave_contract(self, cdr_waves: dict[str, Any]) -> dict[str, Any] | None:
        waves = cdr_waves.get('waves') if isinstance(cdr_waves, dict) else None
        if not isinstance(waves, list) or not waves:
            return None
        # Prefer live waves over historical extra-root waves.
        ordered_waves = [
            *reversed([w for w in waves if not w.get('historical')]),
            *reversed([w for w in waves if w.get('historical')]),
        ]
        for wave in ordered_waves:
            wid = str(wave.get('wave_id') or '').strip()
            wave_dir = self._wave_dir_index.get(wid)
            if not wid or wave_dir is None or not wave_dir.is_dir() or wave_dir.is_symlink():
                continue
            contract_content: str | None = None
            contract_filename: str | None = None
            contract_schema = 'intent.contract/2'
            try:
                intent_yamls = sorted(wave_dir.glob('intent-*/contract.yaml'), reverse=True)
            except OSError:
                intent_yamls = []
            for yaml_path in intent_yamls[:2]:
                text = self._read_bounded_text(yaml_path)
                if text:
                    contract_content = text
                    contract_filename = f'{yaml_path.parent.name}/contract.yaml'
                    break
            if not contract_content:
                intent_doc = _read_json_file(wave_dir / 'intent.json')
                if isinstance(intent_doc, dict):
                    formatted = json.dumps(intent_doc, indent=2)
                    if len(formatted) > 6000:
                        formatted = formatted[:6000].rstrip() + '\n... (truncated for preview)'
                    contract_content = formatted
                    contract_filename = 'intent.json'
                    contract_schema = str(intent_doc.get('schema') or 'factory.wave-intent/1')
            wave_files = [
                {
                    'name': str(fname),
                    'role': self._classify_workspace_file_role(str(fname)),
                    'wave_id': wid,
                }
                for fname in (wave.get('files') or [])[:12]
                if str(fname).strip()
            ]
            if contract_content or wave_files:
                return {
                    'source': 'cdr_wave',
                    'intent_id': wid,
                    'task_id': wid,
                    'display_title': wave.get('display_title') or wave.get('label'),
                    'historical': bool(wave.get('historical')),
                    'wave_id': wid,
                    'filename': contract_filename or 'intent.json',
                    'schema': contract_schema,
                    'content': contract_content,
                    'files': wave_files,
                }
        return None

    def collect(self) -> dict[str, Any]:
        intents: list[dict[str, Any]] = []
        plans: list[dict[str, Any]] = []
        scheduler_runs: list[dict[str, Any]] = []
        deliveries: list[dict[str, Any]] = []
        stored_lab_requests: list[dict[str, Any]] = []
        active_intents = 0
        active_plans = 0
        active_schedulers = 0
        has_any_service = any(
            svc is not None
            for svc in (self.intent_service, self.planner_service, self.scheduler_service, self.factory_service)
        )

        if self.intent_service is not None:
            try:
                res = self.intent_service.listing()
                intents = [dict(r) for r in (res.get('runs') or []) if isinstance(r, dict)]
                active_intents = len(res.get('busy') or [])
            except Exception:  # noqa: BLE001
                intents = []

        if self.planner_service is not None:
            try:
                res = self.planner_service.listing()
                plans = [dict(r) for r in (res.get('runs') or []) if isinstance(r, dict)]
                active_plans = len(res.get('busy') or [])
            except Exception:  # noqa: BLE001
                plans = []

        self._enrich_studio_runs(intents, plans)

        seen_folders: set[Path] = set()
        if self.scheduler_service is not None:
            try:
                res = self.scheduler_service.listing()
                scheduler_runs = [dict(run) for run in res.get('runs') or []]
                active_schedulers = len(res.get('active_controllers') or [])
            except Exception:  # noqa: BLE001
                scheduler_runs = []

            by_run = {(run.get('run_id'), run.get('task_id')): run for run in scheduler_runs}
            for run_id, folder, task_id, meta in self._iter_scheduler_homes():
                try:
                    seen_folders.add(folder.resolve())
                except OSError:
                    pass
                run_deliveries, run_lab = self._inspect_store_run(
                    run_id, folder, task_id, meta, scheduler_run=by_run.get((run_id, task_id)),
                )
                deliveries.extend(run_deliveries)
                stored_lab_requests.extend(run_lab)

        extra_store_dirs = self._resolved_extra_store_dirs()
        for ext_folder in extra_store_dirs:
            if ext_folder in seen_folders:
                continue
            seen_folders.add(ext_folder)
            ext_runs, ext_active, ext_dels, ext_lab = self._scan_external_store(ext_folder)
            if ext_runs:
                has_any_service = True
                scheduler_runs.extend(ext_runs)
                active_schedulers += ext_active
                deliveries.extend(ext_dels)
                stored_lab_requests.extend(ext_lab)

        cdr_waves = self._scan_cdr_waves()
        if cdr_waves.get('waves'):
            has_any_service = True

        handoff_graph, handoff_contract = self._scan_latest_planner_handoff(extra_store_dirs)

        def maintenance_run(run):
            return _is_cc_factory_run(str(run.get('run_id') or ''), str(run.get('task_id') or ''))

        for it_row in intents:
            if not it_row.get('display_title'):
                it_row['display_title'] = format_display_title(
                    model=it_row.get('model') or it_row.get('model_id'),
                    target=it_row.get('target') or it_row.get('target_profile'),
                    goal=it_row.get('objective') or it_row.get('summary') or it_row.get('title'),
                    fallback_id=it_row.get('contract_id') or it_row.get('id'),
                    kind='Intent',
                )
        for pl_row in plans:
            if not pl_row.get('display_title'):
                pl_row['display_title'] = format_display_title(
                    model=pl_row.get('model') or pl_row.get('model_id'),
                    target=pl_row.get('target') or pl_row.get('target_profile'),
                    goal=pl_row.get('objective') or pl_row.get('summary') or pl_row.get('title'),
                    fallback_id=pl_row.get('requirements_id') or pl_row.get('id'),
                    kind='Plan',
                )
        for sr_row in scheduler_runs:
            if maintenance_run(sr_row):
                sr_row['target'] = 'cc-factory'
            elif sr_row.get('target') in ({}, '{}', None, ''):
                profile = target_name(sr_row.get('target_profile'))
                sr_row['target'] = None if profile == '{}' else profile
            if not sr_row.get('display_title'):
                sr_row['display_title'] = format_display_title(
                    model=sr_row.get('model') or sr_row.get('model_id'),
                    target=sr_row.get('target') or sr_row.get('target_profile'),
                    goal=sr_row.get('objective'),
                    fallback_id=sr_row.get('task_id') or sr_row.get('run_id'),
                    kind='Run',
                )
            sr_row.setdefault('historical', False)

        def scheduler_run_order(run):
            active = run.get('controller_running') or run.get('state') == 'running'
            return (
                bool(active),
                not maintenance_run(run),
                0 if run.get('historical') else 1,
                parse_timestamp(run.get('created_at')) or 0.0,
            )

        scheduler_runs.sort(key=scheduler_run_order, reverse=True)

        active_graph: dict[str, Any] | None = handoff_graph
        if active_graph is None:
            plan_with_graph = next((p for p in plans if p.get('graph_nodes')), None)
            if plan_with_graph is not None:
                active_graph = {
                    'source': 'planner_service',
                    'plan_id': str(plan_with_graph.get('id') or ''),
                    'task_id': str(plan_with_graph.get('requirements_id') or plan_with_graph.get('id') or ''),
                    'intent_run_id': str(plan_with_graph.get('intent_run_id') or '').strip() or None,
                    'schema': str(plan_with_graph.get('graph_schema') or 'factory.taskgraph/1'),
                    'tlc_verified': plan_with_graph.get('tlc_verified'),
                    'node_count': int(plan_with_graph.get('graph_node_count') or len(plan_with_graph.get('graph_nodes') or [])),
                    'nodes': plan_with_graph['graph_nodes'],
                    'updated_at': parse_timestamp(plan_with_graph.get('finished') or plan_with_graph.get('updated')),
                    'updated_at_iso': iso_utc(parse_timestamp(plan_with_graph.get('finished') or plan_with_graph.get('updated'))),
                }
        if active_graph is None:
            non_cc_sched = next(
                (
                    sr for sr in scheduler_runs
                    if sr.get('graph_nodes') and not str(sr.get('task_id') or '').startswith('ccingest-')
                ),
                None,
            )
            sched_with_graph = non_cc_sched or next((sr for sr in scheduler_runs if sr.get('graph_nodes')), None)
            if sched_with_graph is not None:
                active_graph = {
                    'source': 'scheduler_store',
                    'plan_id': str(sched_with_graph.get('run_id') or ''),
                    'task_id': str(sched_with_graph.get('task_id') or ''),
                    'intent_run_id': str(sched_with_graph.get('contract_id') or '').strip() or None,
                    'schema': str(sched_with_graph.get('graph_schema') or 'factory.taskgraph/1'),
                    'tlc_verified': None,
                    'node_count': int(sched_with_graph.get('graph_node_count') or len(sched_with_graph.get('graph_nodes') or [])),
                    'nodes': sched_with_graph['graph_nodes'],
                    'updated_at': parse_timestamp(sched_with_graph.get('created_at')),
                    'updated_at_iso': sched_with_graph.get('created_at_iso'),
                }

        active_contract: dict[str, Any] | None = handoff_contract
        if active_contract is None:
            intent_with_yaml = next((it for it in intents if it.get('contract_yaml')), None)
            if intent_with_yaml is not None:
                active_contract = {
                    'source': 'intent_service',
                    'intent_id': str(intent_with_yaml.get('id') or ''),
                    'task_id': str(intent_with_yaml.get('contract_id') or intent_with_yaml.get('id') or ''),
                    'wave_id': None,
                    'filename': 'contract.yaml',
                    'schema': 'intent.contract/2',
                    'content': intent_with_yaml['contract_yaml'],
                    'files': list(intent_with_yaml.get('workspace_files') or []),
                }
            else:
                active_contract = self._extract_wave_contract(cdr_waves)

        finished_plans = [p for p in plans if p.get('state') in {'succeeded', 'failed', 'rejected', 'awaiting_cc'}]
        succeeded_plans = [p for p in finished_plans if p.get('state') == 'succeeded']
        tlc_pass_rate = round(len(succeeded_plans) / len(finished_plans), 4) if finished_plans else None

        status = CapabilityStatus.LIVE.value if has_any_service else CapabilityStatus.DEGRADED_OFFLINE.value
        return {
            'status': status,
            'source': 'studio_factory_services' if has_any_service else 'none',
            'degraded_reason': None if has_any_service else 'No Studio Factory services are attached.',
            'summary': {
                'active_intents': active_intents,
                'total_intents': len(intents),
                'active_plans': active_plans,
                'total_plans': len(plans),
                'active_schedulers': active_schedulers,
                'total_scheduler_runs': len(scheduler_runs),
                'delivery_count': len(deliveries),
                'sealed_release_count': sum(1 for d in deliveries if isinstance(d, dict) and d.get('release_digest')),
                'tlc_pass_rate': tlc_pass_rate,
            },
            'intents': intents[:30],
            'plans': plans[:30],
            'scheduler_runs': scheduler_runs[:30],
            'active_graph': active_graph,
            'active_contract': active_contract,
            'deliveries': deliveries,
            'stored_lab_requests': stored_lab_requests,
            'cdr_waves': cdr_waves,
        }

    @staticmethod
    def _normalize_kernel_profile(doc: Any, *, source: str | None = None, recorded_at: str | None = None) -> dict[str, Any] | None:
        if not isinstance(doc, dict):
            return None
        schema = doc.get('schema')
        # Format 1: Retained factory.kernel-profile/1 (tier3a_nsys / tier3a_cuda_events / tier3b_ncu)
        if schema == 'factory.kernel-profile/1' and isinstance(doc.get('profiler_tier'), str):
            out = dict(doc)
            if source and not out.get('source'):
                out['source'] = source
            elif source:
                out['source'] = source
            if recorded_at and not out.get('recorded_at'):
                out['recorded_at'] = recorded_at
            return out
        # Format 2: PR #282 canonical kernel-profile/1 document or summary()
        tier3a = doc.get('tier3a') if isinstance(doc.get('tier3a'), dict) else None
        tier3b = doc.get('tier3b') if isinstance(doc.get('tier3b'), dict) else None
        if schema == 'kernel-profile/1' or (isinstance(doc.get('status'), str) and isinstance(doc.get('top_kernels'), list)):
            top_raw = (tier3a.get('top_kernels') if tier3a else doc.get('top_kernels')) or []
            top_kernels = []
            for row in top_raw[:8]:
                if not isinstance(row, dict):
                    continue
                name = str(row.get('name') or 'unknown')
                pct = row.get('pct_of_decode')
                if pct is None and isinstance(row.get('share'), (int, float)):
                    pct = round(float(row['share']) * 100.0, 2)
                if pct is None and isinstance(row.get('pct'), (int, float)):
                    pct = float(row['pct'])
                top_kernels.append({
                    'name': name,
                    'op_type': str(row.get('op_type') or name.split('(')[0][:32]),
                    'calls_per_tok': row.get('calls_per_tok'),
                    'total_us': row.get('total_us'),
                    'pct_of_decode': float(pct or 0.0),
                    'est_dram_bytes': row.get('est_dram_bytes'),
                })
            achieved = (tier3b.get('achieved_bw_gb_s') if tier3b else doc.get('achieved_bw_gb_s'))
            counters_status = (tier3b.get('status') if tier3b else doc.get('counters'))
            tier_src = (tier3a.get('source') if tier3a else doc.get('source')) or 'tier3a_nsys'
            profiler_tier = 'tier3b_ncu' if counters_status == 'measured' else str(tier_src)
            ctx = doc.get('context') if isinstance(doc.get('context'), dict) else {}
            return {
                'schema': str(schema or 'kernel-profile/1'),
                'profiler_tier': profiler_tier,
                'achieved_gbps': float(achieved) if isinstance(achieved, (int, float)) else None,
                'bottleneck_class': str(doc.get('bottleneck_class') or ('memory_bw' if achieved is not None else 'decode_kernels')),
                'provenance': {
                    'target_profile': ctx.get('target_profile') or doc.get('target_profile'),
                    'dram_source': 'ncu_counters' if counters_status == 'measured' else 'estimated',
                },
                'launches_per_tok': (tier3a.get('launches_per_tok') if tier3a else doc.get('launches_per_tok')),
                'launch_overhead_ms': (tier3a.get('launch_overhead_ms') if tier3a else doc.get('launch_overhead_ms')),
                'dram_bytes_per_tok': (tier3b.get('dram_bytes_read_per_tok') if tier3b else doc.get('dram_bytes_read_per_tok')),
                'arithmetic_intensity': (tier3b.get('arithmetic_intensity_ratio') if tier3b else doc.get('measured_ai_ratio')),
                'cuda_graph_active': (tier3a.get('cuda_graph') if tier3a else doc.get('cuda_graph')),
                'recommended_cc_targets': doc.get('recommended_cc_targets') if isinstance(doc.get('recommended_cc_targets'), list) else [],
                'top_kernels': top_kernels,
                'source': source or (str(doc.get('source')) if doc.get('source') else None),
                'recorded_at': recorded_at,
            }
        return None

    def _retained_kernel_profile(self) -> tuple[float, dict[str, Any]] | None:
        candidates: dict[Path, float] = {}
        for root in self._extra_store_roots():
            for pattern in ('*kernel-profile.json', '*/*kernel-profile.json', '*/*/*kernel-profile.json'):
                for path in root.glob(pattern):
                    if any(part.is_symlink() for part in (path, *path.parents) if part != root and root in part.parents):
                        continue
                    try:
                        candidates[path] = path.stat().st_mtime
                    except OSError:
                        continue
        for path, modified in sorted(candidates.items(), key=lambda item: (item[1], item[0]), reverse=True):
            try:
                if path.stat().st_size > 262_144:
                    continue
                raw = json.loads(path.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                continue
            profile = self._normalize_kernel_profile(
                raw,
                source=f'{path.parent.name}/{path.name}',
                recorded_at=iso_utc(modified),
            )
            if profile:
                return modified, profile
        return None

    @staticmethod
    def _retained_campaign_phase(root: Path, campaign: dict[str, Any]) -> str | None:
        # A retained phase can come from a worker. Never echo its free-form diagnostics.
        phases = ('grounding', 'model', 'checking', 'verifying', 'verify', 'input_validation', 'doctor', 'running')
        label = campaign.get('phase')
        if isinstance(label, str):
            name, _, detail = label.lower().partition(' · ')
            if name in attempts.STAGES + ('scheduler',) and (not detail or detail.replace(' ', '_') in phases):
                return label
        campaign_id = campaign['campaign_id']
        iteration = campaign['current_iteration']
        wave = root / f'gui-wave-{campaign_id}-iter{iteration}'
        if wave.is_symlink():
            return None
        for stage in ('scheduler', 'planner', 'intent'):
            statuses = []
            for folder in wave.glob(f'{stage}-*'):
                path = folder / 'status.json'
                if folder.is_symlink() or path.is_symlink():
                    continue
                status = _read_json_file(path)
                if isinstance(status, dict) and status.get('state') == 'running':
                    statuses.append(status)
            if statuses:
                phase = statuses[-1].get('phase')
                return f'{stage.title()} · {phase.replace("_", " ").title()}' if phase in phases else stage.title()
        return None

    @staticmethod
    def _retained_campaign_batch_progress(root: Path, campaign: dict[str, Any]) -> dict[str, Any] | None:
        if isinstance(campaign.get('batch_progress'), dict) and campaign['batch_progress']:
            return campaign['batch_progress']
        campaign_id = campaign.get('campaign_id')
        iteration = campaign.get('current_iteration') or 1
        wave_name = campaign.get('wave_id') or (f'gui-wave-{campaign_id}-iter{iteration}' if campaign_id else None)
        if not wave_name:
            return None
        wave = root / str(wave_name)
        if wave.is_symlink() or not wave.is_dir():
            return None

        # Explicit wave-progress.json receipt if written by executor
        explicit = _read_json_file(wave / 'wave-progress.json')
        if isinstance(explicit, dict) and any(
            k in explicit for k in ('planning_batch_current', 'active_parallel_builders', 'tier1_completed')
        ):
            return explicit

        deliveries_target = int(campaign.get('deliveries_per_run') or 0)
        batch_files = sorted(p for p in wave.glob('batch-*.json') if not p.is_symlink() and p.is_file())
        intent_dirs = sorted(p for p in wave.glob('intent-*') if not p.is_symlink() and p.is_dir())
        planner_dirs = sorted(p for p in wave.glob('planner-*') if not p.is_symlink() and p.is_dir())
        sched_dirs = sorted(p for p in wave.glob('scheduler-*') if not p.is_symlink() and p.is_dir())

        planning_total = max(len(batch_files), len(planner_dirs), len(intent_dirs))
        planning_current = 0
        warm_cache_hits = 0
        active_builders = 0
        build_completed = 0
        build_total = 0

        for bf in batch_files:
            doc = _read_json_file(bf)
            if not isinstance(doc, dict):
                continue
            if doc.get('admitted') or doc.get('status') in {'completed', 'succeeded', 'admitted', 'running'}:
                planning_current += 1
            if doc.get('cache_hit') or doc.get('warm_build_cache_hit'):
                warm_cache_hits += 1
            for item in (doc.get('deliveries') or doc.get('builds') or []):
                if not isinstance(item, dict):
                    continue
                build_total += 1
                if item.get('cache_hit') or item.get('reused_binary') or item.get('warm_cache'):
                    warm_cache_hits += 1
                st = str(item.get('status') or item.get('state') or '').lower()
                if st in {'running', 'building'}:
                    active_builders += 1
                elif st in {'completed', 'succeeded', 'built', 'sealed'}:
                    build_completed += 1

        if planning_current == 0 and planner_dirs:
            for pd in planner_dirs:
                st = _read_json_file(pd / 'status.json')
                if isinstance(st, dict) and st.get('state') in {'running', 'succeeded', 'completed'}:
                    planning_current += 1

        for sd in sched_dirs:
            st = _read_json_file(sd / 'status.json')
            if isinstance(st, dict):
                state = str(st.get('state') or '').lower()
                if state == 'running':
                    active_builders += 1
                elif state in {'succeeded', 'completed'}:
                    build_completed += 1
                build_total = max(build_total, build_completed + active_builders)
                if isinstance(st.get('warm_build_cache_hits'), int):
                    warm_cache_hits = max(warm_cache_hits, st['warm_build_cache_hits'])

        lab_dir = wave / 'lab'
        tier1_done = 0
        tier2_done = 0
        if lab_dir.is_dir() and not lab_dir.is_symlink():
            tier1_done = sum(1 for p in lab_dir.glob('*-tier1.json') if not p.is_symlink() and p.is_file())
            tier2_done = sum(1 for p in lab_dir.glob('*-tier2.json') if not p.is_symlink() and p.is_file())

        if planning_total == 0 and active_builders == 0 and build_completed == 0 and tier1_done == 0 and tier2_done == 0:
            return None

        tier_total = max(deliveries_target, build_total, tier1_done, tier2_done)
        parts: list[str] = []
        if planning_total > 0:
            parts.append(f'Planning batch {max(1, planning_current)}/{planning_total}')
        if active_builders > 0 or build_completed > 0:
            parts.append(f'{active_builders} active builders ({build_completed}/{max(build_total, build_completed)} built)')
        if warm_cache_hits > 0:
            parts.append(f'{warm_cache_hits} warm cache hits')
        if tier1_done > 0 or tier2_done > 0:
            parts.append(f'Lab T1 {tier1_done}/{tier_total} · T2 {tier2_done}/{tier_total}')

        return {
            'planning_batch_current': max(1, planning_current) if planning_total > 0 else 0,
            'planning_batch_total': planning_total,
            'active_parallel_builders': active_builders,
            'build_completed': build_completed,
            'build_total': max(build_total, build_completed, deliveries_target),
            'warm_build_cache_hits': warm_cache_hits,
            'tier1_completed': tier1_done,
            'tier1_total': tier_total,
            'tier2_completed': tier2_done,
            'tier2_total': tier_total,
            'stage_label': ' · '.join(parts) if parts else 'Preparing wave batches',
        }

    @staticmethod
    def _detect_bridge_diagnostic(root: Path | None, campaign: dict[str, Any]) -> dict[str, Any] | None:
        if isinstance(campaign.get('bridge_diagnostic'), dict) and campaign['bridge_diagnostic']:
            return campaign['bridge_diagnostic']

        signals: list[str] = []
        if isinstance(campaign.get('error'), str) and campaign['error'].strip():
            signals.append(campaign['error'].strip())
        for it in (campaign.get('iterations') or []):
            if isinstance(it, dict) and isinstance(it.get('note'), str) and it['note'].strip():
                signals.append(it['note'].strip())
        for att in (campaign.get('wave_attempts') or []):
            if isinstance(att, dict):
                for key in ('reason', 'error', 'detail', 'message'):
                    val = att.get(key)
                    if isinstance(val, str) and val.strip():
                        signals.append(val.strip())

        if root is not None:
            campaign_id = campaign.get('campaign_id')
            iteration = campaign.get('current_iteration') or 1
            wave_name = campaign.get('wave_id') or (f'gui-wave-{campaign_id}-iter{iteration}' if campaign_id else None)
            if wave_name:
                wave = root / str(wave_name)
                if wave.is_dir() and not wave.is_symlink():
                    for stage in ('intent', 'planner', 'scheduler'):
                        for folder in wave.glob(f'{stage}-*'):
                            st = _read_json_file(folder / 'status.json') if not folder.is_symlink() else None
                            if isinstance(st, dict):
                                for key in ('error', 'detail', 'reason', 'message'):
                                    val = st.get(key)
                                    if isinstance(val, str) and val.strip():
                                        signals.append(val.strip())

        bridge_re = re.compile(
            r'provider_error\s*:\s*TURN_FAILED|TURN_FAILED|18768|workspace credit|credit[s]?\s+(deplet|exhaust)|insufficient[_\s]+quota|quota\s+(exceed|deplet|exhaust)',
            re.IGNORECASE,
        )
        matched = [s for s in signals if bridge_re.search(s)]
        if not matched:
            return None

        quota_re = re.compile(r'credit|quota|402|billing|deplet|exhaust', re.IGNORECASE)
        is_quota = any(quota_re.search(s) for s in matched)
        return {
            'code': 'model_bridge_quota_depleted' if is_quota else 'model_bridge_turn_failed',
            'severity': 'error',
            'endpoint': 'http://127.0.0.1:18768',
            'failure_count': len(matched),
            'summary': (
                'Local model bridge (:18768) reported workspace credit/quota depletion (provider_error:TURN_FAILED).'
                if is_quota
                else 'Local model bridge (:18768) returned repeated provider_error:TURN_FAILED responses.'
            ),
            'guidance': (
                'Replenish workspace credits or switch the active model route on :18768 (studio-route.env), '
                'then resume or restart the continuous run — retries will keep failing until quota is restored.'
                if is_quota
                else 'Inspect the local :18768 model bridge health/logs and upstream provider quota, '
                'then pause/resume the wave once provider turns succeed.'
            ),
            'raw_error': matched[-1][:180],
        }

    def _retained_campaigns(self, exclude=()) -> list[dict[str, Any]]:
        campaigns: dict[str, dict[str, Any]] = {}
        roots = {}
        for root in self._extra_store_roots():
            for pattern in ('.campaigns/crun-*.json', '*/.campaigns/crun-*.json'):
                for path in root.glob(pattern):
                    if path.is_symlink() or path.parent.is_symlink() or path.parent.parent.is_symlink():
                        continue
                    if path.stem in exclude or not re.fullmatch(r'crun-[a-f0-9]{12}', path.stem):
                        continue
                    campaign = _read_json_file(path)
                    if not isinstance(campaign, dict) or campaign.get('schema') != 'factory.continuous-run/1':
                        continue
                    iteration, size = campaign.get('current_iteration'), campaign.get('iterations_k')
                    updated = engineering_report._number(campaign.get('updated_at'))
                    if (campaign.get('campaign_id') != path.stem or updated is None
                            or type(iteration) is not int or type(size) is not int or not 0 <= iteration <= size
                            or not isinstance(campaign.get('status'), str)):
                        continue
                    previous = campaigns.get(path.stem)
                    if previous is not None and previous['updated_at'] >= updated:
                        continue
                    active = campaign['status'] in {'running', 'stopping_after_current'}
                    wave_root = path.parent.parent
                    is_hist = self._is_historical_path(wave_root)
                    phase = self._retained_campaign_phase(wave_root, campaign) if active else None
                    batch_progress = self._retained_campaign_batch_progress(wave_root, campaign)
                    bridge_diag = self._detect_bridge_diagnostic(wave_root, campaign)
                    display_title = campaign.get('display_title') or format_display_title(
                        model=campaign.get('model_id') or campaign.get('pack_id'),
                        target=campaign.get('target_profile'),
                        goal=campaign.get('prompt'),
                        fallback_id=campaign.get('campaign_id'),
                        kind='Campaign',
                    )
                    retained = dict(
                        campaign,
                        display_title=display_title,
                        historical=is_hist,
                        root_scope='historical' if is_hist else 'live',
                        phase=phase,
                        observed=True,
                        **({'batch_progress': batch_progress} if batch_progress else {}),
                        **({'bridge_diagnostic': bridge_diag} if bridge_diag else {}),
                        iterations=engineering_report._records(campaign.get('iterations')),
                    )
                    campaigns[path.stem] = retained
                    roots[path.stem] = wave_root
        # Keep active/live campaigns ahead of historical extra-root campaigns.
        ordered = sorted(
            campaigns.values(),
            key=lambda row: (0 if row.get('historical') else 1, row['updated_at']),
            reverse=True,
        )
        recent = ordered[:16]
        active = next((row for row in ordered if row['status'] in {'running', 'stopping_after_current'}), None)
        if active and active not in recent:
            recent[-1] = active
        return [attempts.with_history(roots[row['campaign_id']], row) for row in recent]

    @staticmethod
    def _result_wave_target(path: Path) -> str | None:
        board = engineering_report._result_board(path / 'results.json')
        if not board:
            return None
        target = board.get('target_profile') or board.get('target')
        if isinstance(target, str) and target:
            return target
        for receipt in sorted(path.glob('*kernel-profile.json')):
            if receipt.is_symlink():
                continue
            profile = _read_json_file(receipt)
            if isinstance(profile, dict) and profile.get('schema') == 'factory.kernel-profile/1':
                provenance = engineering_report._object(profile.get('provenance'))
                target = provenance.get('target_profile')
                if isinstance(target, str) and target:
                    return target
        return None

    @staticmethod
    def _wave_dir_fingerprint(folder: Path) -> tuple[Any, ...]:
        """Fast mtime+size+symlink fingerprint of a wave folder and its parent campaign reports."""
        entries: list[tuple[str, int, int, int, bool]] = []
        try:
            with os.scandir(folder) as it:
                for ent in it:
                    name = ent.name
                    if name.startswith('.'):
                        continue
                    low = name.lower()
                    if not low.endswith(('.json', '.md', '.html', '.yaml', '.yml')):
                        continue
                    try:
                        is_sym = ent.is_symlink()
                        st = ent.stat(follow_symlinks=False)
                        entries.append((name, st.st_mtime_ns, st.st_size, st.st_ino, is_sym))
                    except OSError:
                        continue
        except OSError:
            return ()
        entries.sort()
        parent_reports: list[tuple[str, int, int]] = []
        try:
            with os.scandir(folder.parent) as pit:
                for ent in pit:
                    low = ent.name.lower()
                    if 'report' in low and low.endswith(('.html', '.md')):
                        try:
                            if ent.is_file(follow_symlinks=False):
                                st = ent.stat(follow_symlinks=False)
                                parent_reports.append((ent.name, st.st_mtime_ns, st.st_size))
                        except OSError:
                            continue
        except OSError:
            pass
        parent_reports.sort()
        return (tuple(entries), tuple(parent_reports))

    def _build_wave_entry_cached(self, folder: Path, fingerprint: tuple[Any, ...]) -> dict[str, Any] | None:
        """Parse and cache per-wave data (including full up-to-4096 sorted candidates) keyed by mtime."""
        try:
            resolved_key = folder.resolve()
        except OSError:
            resolved_key = folder

        with self._cache_lock:
            hit = self._wave_entry_cache.get(resolved_key)
            if hit is not None and hit[0] == fingerprint:
                return hit[1]

        fresh = self._is_fresh_wave(folder)
        try:
            if any(path.is_symlink() for path in folder.iterdir() if path.suffix == '.json'
                   and (not fresh or path.name in engineering_report.ARTIFACTS
                        or path.name == f'{folder.name}-leaderboard.json')):
                return None
            wave = engineering_report._read_wave(folder, set(), supplemental_results=not fresh,
                                                 managed_board=f'{folder.name}-leaderboard.json' if fresh else None)
        except Exception:
            return None

        # Also inspect optional lab-report.json / intent.json / wave-handoff.json / IR files
        intent_doc: dict[str, Any] = {}
        handoff_doc: dict[str, Any] = {}
        lab_rep_doc: dict[str, Any] = {}
        dag_ir_doc: dict[str, Any] = {}
        signoff_doc: dict[str, Any] = {}
        ir_snaps_doc: dict[str, Any] = {}
        for name, target_dict in (
            ('intent.json', intent_doc),
            ('wave-handoff.json', handoff_doc),
            ('lab-report.json', lab_rep_doc),
            ('scheduler_dag_ir.json', dag_ir_doc),
            ('build_verify_signoff.json', signoff_doc),
            ('ir_snapshots.json', ir_snaps_doc),
        ):
            p = folder / name
            if p.is_file() and not p.is_symlink():
                try:
                    parsed = json.loads(p.read_text(encoding='utf-8'))
                    if isinstance(parsed, dict):
                        target_dict.update(parsed)
                except (OSError, ValueError):
                    pass

        lab_hardware = engineering_report._object(lab_rep_doc.get('hardware'))
        raw = engineering_report._object(engineering_report._read_optional_results(folder / 'results.json'))
        subject = engineering_report._object(intent_doc.get('subject'))
        targets = (
            target_name(wave.target), receipt_target(handoff_doc), receipt_target(raw), receipt_target(lab_rep_doc),
            target_name(lab_hardware.get('profile')),
        )
        target_profile = engineering_report._scoped_value(*targets) or 'unknown'
        if not any(targets):
            target_profile = target_name(self._result_wave_target(folder)) or 'unknown'
        declared_models = (
            receipt_model(handoff_doc), receipt_model(intent_doc), receipt_model(lab_rep_doc),
            receipt_model(raw), receipt_model(subject),
        )
        # Use the model loaded by the retained driver when its board has no model field.
        measured_model = engineering_report._legacy_wave_model(folder, raw)
        candidate_models = {receipt_model(c.data) for c in wave.candidates if c.evaluated} - {None, 'unknown'}
        model_claims = (*declared_models, measured_model)
        model_name = engineering_report._scoped_value(
            *(model_claims if any(model_claims) else candidate_models),
        ) or 'unknown'

        def candidate_scope(cand):
            target = 'unknown' if cand.data.get('_target_profile_conflict') else receipt_target(cand.data) or target_profile
            model = 'unknown' if cand.data.get('_model_conflict') else receipt_model(cand.data) or model_name
            return target, model

        def in_wave_scope(cand):
            return candidate_scope(cand) == (target_profile, model_name)

        eligible = engineering_report._gate_eligible([cand for cand in wave.candidates if in_wave_scope(cand)])
        vram_eligible = [c for c in eligible if c.vram is not None]
        frontier_keys = engineering_report._frontier(vram_eligible)

        controls = [c for c in wave.candidates if in_wave_scope(c) and c.control and c.decode is not None and c.decode > 0]
        stock_baseline = (
            min((c.decode for c in controls if c.quant == 'Q4_K_M'), default=None)
            or (controls[0].decode if controls else None)
        )
        stock_vram = (
            max((c.vram for c in controls if c.quant == 'Q4_K_M' and c.vram is not None), default=None)
            or next((c.vram for c in controls if c.vram is not None), None)
        )

        from .gui_kernel_profile import evidence
        references = {}
        outcome = folder / 'wave-result.json'
        certified_id = None
        status = None
        if folder.name.startswith('gui-wave-') and outcome.is_file() and not outcome.is_symlink():
            try:
                from .gui_wave_executor import _winner
            except ImportError:
                _winner = None  # Windows host without POSIX fcntl
            try:
                result = json.loads(outcome.read_text(encoding='utf-8'))
                status = result.get('status')
                board = _read_json_file(folder / f'{folder.name}-leaderboard.json')
                # Stock can beat every delivery but cannot be the source for the next wave.
                if (_winner is not None
                        and status == 'completed'
                        and result['wave_id'] == board['campaign_id'] == handoff_doc['campaign_id'] == folder.name
                        and result['winner']['id'] == _winner(handoff_doc, board)['id']):
                    certified_id = result['winner']['id']
                    if handoff_doc.get('profiling') and isinstance(result.get('kernel_profiles'), dict):
                        references = result['kernel_profiles']
            except (ValueError, AttributeError, OSError, KeyError, TypeError):
                pass
        partial = fresh and certified_id is None
        cand_rows: list[dict[str, Any]] = []
        scoped_rows = {(c.source, c.source_row) for c in wave.candidates if in_wave_scope(c)}
        for cand in wave.candidates:
            dec = cand.decode
            timing = cand.ttft_observation
            if timing is None and certified_id and dec is not None and cand.allows_client_timing and cand.source == f'{folder.name}-leaderboard.json':
                paired = engineering_report._records(engineering_report._object(cand.data.get('gpu_results')).get('tier2'))
                cards = handoff_doc.get('gpu_ids') or []
                if len(cards) == len(paired) == 2 and {str(row.get('gpu')) for row in paired} == set(map(str, cards)):
                    observations = [engineering_report._number(row.get('ttft_p95_ms')) for row in paired]
                    if all(value is not None and value > 0 and client_stream(row) for value, row in zip(observations, paired)):
                        timing = {
                            'value': max(observations), 'unit': 'ms',
                            'timing_source': 'client_stream_first_token',
                            'boundary': 'client_request_to_first_token',
                            'statistic': 'max across cards (p95)',
                        }
            provenance = {
                'kind': 'historical_measured' if dec is not None else 'unavailable',
                'receipt': cand.source,
                'row': cand.source_row,
                'recorded_at': (timing or {}).get('recorded_at'),
            }
            ttft = timing.get('value') if timing else None
            ttft_provenance = (
                {**provenance, **{key: value for key, value in timing.items() if key != 'value'},
                 'kind': 'historical_measured'} if timing else
                {'kind': 'unavailable', 'reason': 'No attributable client first-token timing'}
            )
            stock = cand.baseline if in_wave_scope(cand) and dec is not None and 'unknown' not in (target_profile, model_name) else None
            if stock is not None and (cand.source, stock['row']) not in scoped_rows:
                stock = None
            ratio = round(dec / stock['decode_tok_s'], 4) if stock else None
            comp_base = 'same-GPU stock' if stock else None
            partial_metrics = {}
            if partial and dec is None:
                tiers = engineering_report._object(cand.data.get('gpu_results'))
                pair = engineering_report._records(tiers.get('tier1'))
                rates = [engineering_report._number(sample.get('decode_tok_s')) for sample in pair]
                if len(rates) == 2 and len({sample.get('gpu') for sample in pair}) == 2 and all(rates):
                    partial_metrics['tier1_decode_tok_s'] = round(sum(rates) / 2, 2)
            ci95 = None
            for ratio_key, ci_key, _ in engineering_report.COMPARISONS:
                reported = engineering_report._number(cand.data.get(ratio_key))
                limits = engineering_report._interval(cand.data.get(ci_key))
                if ratio is not None and reported is not None and abs(ratio - reported) < 0.0005 and limits:
                    ci95 = [round(v, 4) for v in limits]
                    break
            cand_target, cand_model = candidate_scope(cand)
            c_stack, d_stack, r_stack = cand.stack()
            is_pareto = bool(
                cand.eligible
                and dec is not None
                and cand.vram is not None
                and (cand.vram, dec) in frontier_keys
            )
            diagnostic = evidence(folder, cand.id, references.get(cand.id))
            cand_rows.append({
                **partial_metrics,
                **({'kernel_profile': diagnostic} if diagnostic else {}),
                'id': cand.id,
                'gpu': cand.data.get('gpu', cand.data.get('gpu_id')),
                'quant': cand.quant,
                'control': cand.control,
                'evaluated': cand.evaluated,
                'decode_tok_s': round(dec, 2) if dec is not None else None,
                'ttft_ms': round(ttft, 2) if ttft is not None else None,
                'benchmark_provenance': provenance,
                'ttft_provenance': ttft_provenance,
                'stock_comparison': stock,
                'target_profile': cand_target,
                'model': cand_model,
                'vram_peak_mib': cand.vram,
                'speedup_x': ratio,
                'ci95': ci95,
                'comparison_baseline': comp_base,
                'comparison_text': f'{ratio:.3f}× vs {comp_base}' if stock else 'Comparison unavailable',
                'parity': cand.parity,
                'stage1': cand.stage1,
                **({'screen_status': cand.data.get('status'), 'screen_ok': cand.data.get('screen_ok')}
                   if 'screen_ok' in cand.data or cand.data.get('status') in engineering_report.SCREEN_OUTCOMES
                   or cand.data.get('status') == 'tier1_only'
                   else {}),
                'eligible': cand.eligible and not partial,
                'is_pareto': is_pareto and not partial,
                'stack': {'C': c_stack, 'D': d_stack, 'R': r_stack},
                'source': cand.source,
            })

        cand_rows.sort(
            key=lambda r: (
                0 if r['eligible'] and r['decode_tok_s'] is not None else 1,
                -(r['decode_tok_s'] or 0.0),
            )
        )
        best_row = next((r for r in cand_rows if r['eligible'] and r['decode_tok_s'] is not None
                         and r['target_profile'] == target_profile and r['model'] == model_name
                         and (certified_id is None or r['id'] == certified_id)), None)
        pruned_list = [
            {'kind': k, 'candidate_id': cid, 'reason': reason}
            for (k, cid, reason) in wave.decisions[:40]
        ]

        handoff_deliveries = handoff_doc.get('deliveries')
        planned_deliveries = (
            len(handoff_deliveries) if isinstance(handoff_deliveries, list) and handoff_deliveries
            else len(cand_rows)
        )
        evaluated_count = sum(1 for r in cand_rows if r['evaluated'])

        # Extract raw CC specs (cross-wave create/upgrade/replace classification happens in outer pass)
        raw_cc_specs: list[tuple[str, str, str, str, str]] = []
        for node in dag_ir_doc.get('nodes') or []:
            if not isinstance(node, dict):
                continue
            bound = str(node.get('bound_cc') or '').strip()
            if bound:
                raw_cc_specs.append((
                    bound,
                    str(node.get('cc_version') or ''),
                    str(node.get('role') or node.get('node_id') or 'DAG Node'),
                    str(node.get('cc_action') or ''),
                    str(node.get('acceptance_gate') or ''),
                ))
        for actor in intent_doc.get('actors') or []:
            if not isinstance(actor, dict):
                continue
            cc_raw = str(actor.get('cc') or '').strip()
            if cc_raw:
                cname, _, cver = cc_raw.partition('@')
                raw_cc_specs.append((
                    cname,
                    cver,
                    str(actor.get('slot') or 'Actor Slot'),
                    str(actor.get('action') or ''),
                    ', '.join(str(x) for x in (actor.get('allowed_files') or [])[:2]),
                ))
        if isinstance(ir_snaps_doc.get('snapshots'), list):
            for snap_item in ir_snaps_doc['snapshots']:
                if not isinstance(snap_item, dict):
                    continue
                for diff_item in snap_item.get('code_diffs') or []:
                    if isinstance(diff_item, dict):
                        cid = str(diff_item.get('candidate_id') or diff_item.get('cc') or diff_item.get('file') or '').strip()
                        if cid:
                            raw_cc_specs.append((
                                cid,
                                'diff',
                                'Compute Kernel',
                                str(diff_item.get('action') or 'create'),
                                str(diff_item.get('summary') or diff_item.get('title') or ''),
                            ))
        if not raw_cc_specs and best_row:
            c_part = best_row['stack']['C']
            r_part = best_row['stack']['R']
            if c_part and c_part not in {'stock', '—'}:
                raw_cc_specs.append((f'compute.{c_part}', best_row['quant'], 'C_compute', '', f"best={best_row['id']}"))
            if r_part and r_part not in {'stock', '—'}:
                raw_cc_specs.append((f'runtime.{r_part}', '1.0', 'R_runtime', '', f"best={best_row['id']}"))

        ir_artifacts: list[dict[str, str]] = []
        for fname, label in (
            ('scheduler_dag_ir.json', 'DAG IR'),
            ('ir_snapshots.json', 'IR Snapshots'),
            ('build_verify_signoff.json', 'Build Sign-off'),
            ('wave-handoff.json', 'Wave Handoff'),
            ('comparison-plan.json', 'Comparison Plan'),
            ('intent.json', 'Intent'),
        ):
            if (folder / fname).is_file() and (not fresh or self._fresh_artifact_name(folder.name, fname)):
                ir_artifacts.append({'name': fname, 'kind': 'ir', 'label': label})
        if fresh:
            from .fresh_bluezone_evidence import BATCH_FILE

            for fname, label in ((f'{folder.name}-leaderboard.json', 'Paired measurements'),
                                 ('op-profile-sm89.md', 'Stock and seed qualification')):
                if (folder / fname).is_file() and not (folder / fname).is_symlink():
                    ir_artifacts.append({'name': fname, 'kind': 'ir', 'label': label})
            for path in sorted(folder.glob('batch-*.json'), key=lambda path: (len(path.name), path.name)):
                if (match := BATCH_FILE.fullmatch(path.name)) and path.is_file() and not path.is_symlink():
                    ir_artifacts.append({'name': path.name, 'kind': 'ir', 'label': f'Batch {match[1]} custody'})

        report_artifacts: list[dict[str, str]] = []
        seen_reports: set[str] = set()
        report_dirs = ((folder, 'wave'),) if fresh else ((folder, 'wave'), (folder.parent, 'campaign'))
        for search_dir, scope in report_dirs:
            try:
                for fp in sorted(search_dir.iterdir(), key=lambda x: x.name):
                    if not fp.is_file() or (fresh and not self._fresh_artifact_name(folder.name, fp.name)):
                        continue
                    low = fp.name.lower()
                    if ('report' in low) and fp.suffix.lower() in {'.html', '.md'}:
                        if fp.name in seen_reports:
                            continue
                        seen_reports.add(fp.name)
                        report_artifacts.append({
                            'name': fp.name,
                            'kind': 'html' if fp.suffix.lower() == '.html' else 'md',
                            'label': f"{'Engineering Report (HTML)' if fp.suffix.lower() == '.html' else 'Report (MD)'}",
                            'scope': scope,
                        })
            except OSError:
                continue

        parent_winner_val = wave.parent or handoff_doc.get('parent_winner')
        if isinstance(parent_winner_val, dict):
            parent_winner_str = ' · '.join(f'{k}={v}' for k, v in parent_winner_val.items() if v)
        else:
            parent_winner_str = str(parent_winner_val) if parent_winner_val else None

        campaign_group = folder.parent.name if folder.parent.name not in {'studio-runs', 'factory-home', ''} else None

        # Keep /snapshot compact (top-K preview + referenced stock comparison rows),
        # while retaining ALL cand_rows in the mtime cache for /waves/{id}/candidates pagination!
        visible_rows = cand_rows[:64]
        comparison_rows = {
            (row['source'], row['stock_comparison']['row'])
            for row in visible_rows if row['stock_comparison'] is not None
        }
        visible_rows.extend(
            row for row in cand_rows[64:]
            if (row['source'], row['benchmark_provenance']['row']) in comparison_rows
        )

        display_title = format_display_title(
            model=model_name,
            target=target_profile,
            goal=wave.objective or handoff_doc.get('objective') or intent_doc.get('objective'),
            fallback_id=folder.name,
            kind='Wave',
        )

        entry = {
            'fresh': fresh,
            'status': status,
            'base_label': wave.label,
            'display_title': display_title,
            'campaign_group': campaign_group,
            'objective': wave.objective,
            'dimension_shape': wave.shape,
            'target_profile': target_profile,
            'model': model_name,
            'parent_winner': parent_winner_str,
            'disjoint': wave.disjoint,
            'tlc_passed': wave.tlc,
            'files': list(wave.files),
            'stock_baseline_decode': round(stock_baseline, 2) if stock_baseline else None,
            'stock_baseline_vram_mib': round(stock_vram, 1) if stock_vram else None,
            'best_row': best_row,
            'planned_deliveries': planned_deliveries,
            'evaluated_count': evaluated_count,
            'pruned_list': pruned_list,
            'raw_cc_specs': raw_cc_specs,
            'ir_artifacts': ir_artifacts,
            'report_artifacts': report_artifacts,
            'visible_rows': visible_rows,
            'all_candidates': cand_rows,
        }
        with self._cache_lock:
            self._wave_entry_cache[resolved_key] = (fingerprint, entry)
        return entry

    def _scan_cdr_waves(self) -> dict[str, Any]:
        """Mtime-cached read-only scan of C x D x R wave directories anchored on live root first."""
        candidate_dirs: list[Path] = []
        seen_paths: set[str] = set()

        def _is_wave_dir(path: Path) -> bool:
            if not path.is_dir():
                return False
            if path.name.startswith('gui-wave-'):
                if self._is_fresh_wave(path):
                    return True
                result = path / 'wave-result.json'
                status = _read_json_file(result) if not result.is_symlink() else None
                return (isinstance(status, dict) and status.get('status') == 'completed'
                        and status.get('wave_id') == path.name)
            if (path / 'wave-handoff.json').is_file() or (path / 'lab-report.json').is_file():
                return True
            if (path / 'leaderboard.json').is_file() or any(path.glob('*-leaderboard.json')):
                return True
            return (path / 'results.json').is_file() and bool(self._result_wave_target(path))

        def _collect_wave_dirs(
            root: Path,
            depth: int = 0,
            out_list: list[Path] | None = None,
            seen_set: set[str] | None = None,
        ) -> None:
            target_out = candidate_dirs if out_list is None else out_list
            active_seen = seen_paths if seen_set is None else seen_set
            if depth > 2 or (depth and root.is_symlink()) or not root.is_dir():
                return
            try:
                key = str(root.resolve())
            except OSError:
                key = str(root)
            if key in active_seen:
                return
            if _is_wave_dir(root):
                active_seen.add(key)
                target_out.append(root)
                return
            try:
                child_dirs: list[Path] = []
                with os.scandir(root) as it:
                    for de in it:
                        name = de.name
                        if name.startswith('.') or name in _SCAN_SKIP_DIRS:
                            continue
                        try:
                            if de.is_dir(follow_symlinks=False):
                                child_dirs.append(Path(de.path))
                        except OSError:
                            continue
                child_dirs.sort(key=lambda p: p.name)
            except OSError:
                return
            managed = [
                child for child in child_dirs[80:]
                if child.name.startswith(('gui-wave-', 'wave-', 'cdr-'))
                or any(
                    (child / marker).is_file()
                    for marker in ('cdr-filter-report.json', 'wave-handoff.json', 'predicted-heatmap.json', 'lab-report.json')
                )
            ]
            for child in [*child_dirs[:80], *managed]:
                _collect_wave_dirs(child, depth + 1, target_out, active_seen)

        scan_roots = (*self._extra_store_roots(), *self._resolved_extra_store_dirs())
        for ext_root in scan_roots:
            if not ext_root.is_dir():
                continue
            if self._is_historical_path(ext_root):
                try:
                    rk = str(ext_root.resolve())
                except OSError:
                    rk = str(ext_root)
                sig = self._root_tree_signature(ext_root)
                if sig is not None:
                    with self._cache_lock:
                        cached_waves = self._root_wave_dirs_cache.get(rk)
                    if cached_waves is not None and cached_waves[0] == sig:
                        wave_list = cached_waves[1]
                    else:
                        wave_list = []
                        _collect_wave_dirs(ext_root, 0, wave_list, set())
                        with self._cache_lock:
                            if len(self._root_wave_dirs_cache) >= 64:
                                self._root_wave_dirs_cache.clear()
                            self._root_wave_dirs_cache[rk] = (sig, list(wave_list))
                    for wd in wave_list:
                        try:
                            wk = str(wd.resolve())
                        except OSError:
                            wk = str(wd)
                        if wk not in seen_paths and wd.is_dir():
                            seen_paths.add(wk)
                            candidate_dirs.append(wd)
                    continue
            _collect_wave_dirs(ext_root)

        def _dir_mtime(path: Path) -> float:
            best = 0.0
            try:
                best = path.stat().st_mtime
                for name in ('wave-handoff.json', 'lab-report.json', 'intent.json', 'leaderboard.json', 'results.json'):
                    f = path / name
                    if f.is_file():
                        best = max(best, f.stat().st_mtime)
                for f in path.glob('*-leaderboard.json'):
                    best = max(best, f.stat().st_mtime)
            except OSError:
                pass
            return best

        # Partition live vs historical roots so stale historical smoke files NEVER crowd out live waves!
        live_dirs = [d for d in candidate_dirs if not self._is_historical_path(d)]
        hist_dirs = [d for d in candidate_dirs if self._is_historical_path(d)]
        live_dirs.sort(key=_dir_mtime)
        hist_dirs.sort(key=_dir_mtime)
        selected_items: list[tuple[Path, bool]] = [
            *((d, True) for d in hist_dirs[-24:]),
            *((d, False) for d in live_dirs[-32:]),
        ]

        fingerprints: list[tuple[Path, bool, tuple[Any, ...], float]] = []
        scan_key_parts: list[Any] = [str(self._live_root() or '')]
        for folder, is_hist in selected_items:
            fp = self._wave_dir_fingerprint(folder)
            mtime = _dir_mtime(folder)
            fingerprints.append((folder, is_hist, fp, mtime))
            scan_key_parts.append((str(folder), is_hist, fp))
        scan_cache_key = tuple(scan_key_parts)

        with self._cache_lock:
            if self._cdr_scan_cache is not None and self._cdr_scan_cache[0] == scan_cache_key:
                _, cached_result, cached_dirs, cached_cands, cached_meta = self._cdr_scan_cache
                self._wave_dir_index = dict(cached_dirs)
                self._wave_all_candidates = dict(cached_cands)
                self._wave_meta_index = dict(cached_meta)
                return {
                    'waves': list(cached_result['waves']),
                    'carryover_progression': list(cached_result['carryover_progression']),
                    'active_profile': dict(cached_result['active_profile']) if cached_result['active_profile'] else None,
                }

        seen_labels: set[str] = set()
        waves_out: list[dict[str, Any]] = []
        progression: list[dict[str, Any]] = []
        live_active_profile: dict[str, Any] | None = None
        fallback_active_profile: dict[str, Any] | None = None
        wave_index: dict[str, Path] = {}
        wave_all_candidates: dict[str, list[dict[str, Any]]] = {}
        wave_meta_index: dict[str, dict[str, Any]] = {}

        seen_cc_by_role: dict[str, tuple[str, str]] = {}
        seen_cc_names: dict[str, str] = {}
        cumulative_deliveries = 0
        previous_by_scope: dict[tuple[str, str], tuple[Any, Any, Any]] = {}

        for folder, is_hist, fp, mtime in fingerprints:
            if self._is_fresh_wave(folder):
                wave_index[folder.name] = folder
            entry = self._build_wave_entry_cached(folder, fp)
            if entry is None:
                continue
            wave_index[folder.name] = folder
            all_cands = entry['all_candidates']
            wave_all_candidates[folder.name] = all_cands

            label = entry['base_label']
            if label in seen_labels:
                suffix = 2
                while f'{label} ({suffix})' in seen_labels:
                    suffix += 1
                label = f'{label} ({suffix})'
            seen_labels.add(label)

            evaluated_count = entry['evaluated_count']
            planned_deliveries = entry['planned_deliveries']
            wave_delivery_step = evaluated_count if evaluated_count > 0 else planned_deliveries
            cumulative_deliveries += wave_delivery_step

            cc_actions: list[dict[str, str]] = []
            seen_in_wave: set[str] = set()
            for cc_name, version, role, explicit_action, detail in entry['raw_cc_specs']:
                cname = cc_name.strip()
                if not cname or cname in seen_in_wave:
                    continue
                seen_in_wave.add(cname)
                ver = version.strip() or '1.0.0'
                rl = role.strip() or 'Factory CC'
                act = explicit_action.strip().lower()
                if act not in {'create', 'replace', 'upgrade'}:
                    prev_role = seen_cc_by_role.get(rl)
                    if prev_role and prev_role[0] != cname:
                        act = 'replace'
                    elif cname in seen_cc_names:
                        act = 'upgrade'
                    else:
                        act = 'create'
                seen_cc_by_role[rl] = (cname, ver)
                seen_cc_names[cname] = ver
                cc_actions.append({
                    'cc': cname,
                    'version': ver,
                    'role': rl,
                    'action': act,
                    'detail': detail[:140],
                })

            best_row = entry['best_row']
            best_dec = best_row['decode_tok_s'] if best_row else None
            best_spd = best_row['speedup_x'] if best_row else None
            best_vram = best_row['vram_peak_mib'] if best_row else None
            target_profile = entry['target_profile']
            model_name = entry['model']
            scope = (target_profile, model_name)
            prev_best_decode, prev_best_speedup, prev_best_vram = previous_by_scope.get(scope, (None, None, None))
            delta_decode = (
                round(best_dec - prev_best_decode, 2)
                if best_dec is not None and prev_best_decode is not None else None
            )
            delta_speedup = (
                round(best_spd - prev_best_speedup, 4)
                if best_spd is not None and prev_best_speedup is not None else None
            )
            pareto_vram_gain_mib = (
                round(prev_best_vram - best_vram, 1)
                if best_vram is not None and prev_best_vram is not None else None
            )
            if 'unknown' not in scope and best_row:
                previous_by_scope[scope] = tuple(
                    current if current is not None else previous for current, previous in
                    zip((best_dec, best_spd, best_vram), (prev_best_decode, prev_best_speedup, prev_best_vram))
                )

            visible_rows = entry['visible_rows']
            pruned_list = entry['pruned_list']
            ir_artifacts = entry['ir_artifacts']
            report_artifacts = entry['report_artifacts']
            fresh = entry['fresh']
            status = entry['status']
            display_title = entry['display_title']

            wave_meta_index[folder.name] = {
                'wave_id': folder.name,
                'display_title': display_title,
                'historical': is_hist,
                'total_candidates': len(all_cands),
            }

            wave_obj = {
                'wave_id': folder.name,
                **({'status': status or 'running'} if fresh else {}),
                'label': label,
                'display_title': display_title,
                'historical': is_hist,
                'root_scope': 'historical' if is_hist else 'live',
                'campaign_group': entry['campaign_group'],
                'objective': entry['objective'],
                'dimension_shape': entry['dimension_shape'],
                'target_profile': target_profile,
                'model': model_name,
                'parent_winner': entry['parent_winner'],
                'disjoint': entry['disjoint'],
                'tlc_passed': entry['tlc_passed'],
                'updated_at': mtime,
                'updated_at_iso': iso_utc(mtime),
                'files': list(entry['files']),
                'stock_baseline_decode': entry['stock_baseline_decode'],
                'stock_baseline_vram_mib': entry['stock_baseline_vram_mib'],
                'best_candidate_id': best_row['id'] if best_row else None,
                'best_quant': best_row['quant'] if best_row else None,
                'best_decode_tok_s': best_dec,
                'best_speedup_x': best_spd,
                'best_vram_mib': best_vram,
                'delta_decode_tok_s': delta_decode,
                'delta_speedup_x': delta_speedup,
                'pareto_vram_gain_mib': pareto_vram_gain_mib,
                'planned_deliveries': planned_deliveries,
                'cumulative_deliveries': cumulative_deliveries,
                'evaluated_count': evaluated_count,
                'total_candidates': len(all_cands),
                'candidates_preview_count': len(visible_rows),
                'candidates_truncated': len(all_cands) > len(visible_rows),
                'pruned_count': len(pruned_list),
                'cc_actions': cc_actions[:12],
                'ir_artifacts': ir_artifacts,
                'report_artifacts': report_artifacts[:6],
                'candidates': visible_rows,
                'pruned_decisions': pruned_list,
            }
            waves_out.append(wave_obj)
            if best_row and best_row['decode_tok_s']:
                progression.append({
                    'wave_id': folder.name,
                    'label': label,
                    'display_title': display_title,
                    'historical': is_hist,
                    'campaign_group': entry['campaign_group'],
                    'dimension_shape': entry['dimension_shape'],
                    'parent_winner': entry['parent_winner'],
                    'target_profile': target_profile,
                    'model': model_name,
                    'best_candidate_id': best_row['id'],
                    'best_quant': best_row['quant'],
                    'best_decode_tok_s': best_row['decode_tok_s'],
                    'best_speedup_x': best_row['speedup_x'],
                    'stock_comparison': best_row['stock_comparison'],
                    'delta_decode_tok_s': delta_decode,
                    'delta_speedup_x': delta_speedup,
                    'pareto_vram_gain_mib': pareto_vram_gain_mib,
                    'stock_baseline_decode': wave_obj['stock_baseline_decode'],
                    'best_vram_mib': best_row['vram_peak_mib'],
                    'planned_deliveries': planned_deliveries,
                    'cumulative_deliveries': cumulative_deliveries,
                    'evaluated_count': evaluated_count,
                    'pruned_count': wave_obj['pruned_count'],
                    'cc_actions': cc_actions[:8],
                    'ir_artifacts': ir_artifacts,
                    'report_artifacts': report_artifacts[:4],
                    'updated_at_iso': wave_obj['updated_at_iso'],
                })
            if target_profile != 'unknown':
                prof_info = {
                    'target_profile': target_profile,
                    'model': model_name,
                    'source': f'wave:{folder.name}',
                }
                if not is_hist:
                    live_active_profile = prof_info
                else:
                    fallback_active_profile = prof_info

        active_profile = live_active_profile or fallback_active_profile
        result = {
            'waves': waves_out,
            'carryover_progression': progression,
            'active_profile': active_profile,
        }
        with self._cache_lock:
            self._wave_dir_index = dict(wave_index)
            self._wave_all_candidates = dict(wave_all_candidates)
            self._wave_meta_index = dict(wave_meta_index)
            self._cdr_scan_cache = (scan_cache_key, result, dict(wave_index), dict(wave_all_candidates), dict(wave_meta_index))
        return {
            'waves': list(waves_out),
            'carryover_progression': list(progression),
            'active_profile': dict(active_profile) if active_profile else None,
        }

    def wave_candidates_page(self, wave_id: str, *, offset: int = 0, limit: int = 100) -> dict[str, Any]:
        """Return a paginated slice of ALL candidates (up to 4096+) for a wave without silent [:64] drops."""
        if not SAFE_WAVE_ID.fullmatch(wave_id or ''):
            raise ValueError('Invalid wave_id')
        if type(offset) is not int or offset < 0:
            raise ValueError('offset must be a non-negative integer')
        if type(limit) is not int or limit < 1 or limit > 500:
            raise ValueError('limit must be an integer between 1 and 500')
        self._scan_cdr_waves()
        if wave_id not in self._wave_all_candidates:
            raise FileNotFoundError(f'Unknown wave: {wave_id}')
        all_rows = self._wave_all_candidates[wave_id]
        total = len(all_rows)
        page = all_rows[offset:offset + limit]
        has_more = (offset + len(page)) < total
        meta = self._wave_meta_index.get(wave_id) or {}
        return {
            'wave_id': wave_id,
            'display_title': meta.get('display_title') or format_display_title(fallback_id=wave_id, kind='Wave'),
            'historical': bool(meta.get('historical')),
            'offset': offset,
            'limit': limit,
            'total': total,
            'total_candidates': total,
            'has_more': has_more,
            'next_offset': (offset + len(page)) if has_more else None,
            'candidates': page,
        }

    def wave_matrix_page(self, wave_id: str, *, offset: int = 0, limit: int = 100) -> dict[str, Any]:
        """Return a paginated slice of ALL CDR matrix rows (up to 4096+) for a wave."""
        if not SAFE_WAVE_ID.fullmatch(wave_id or ''):
            raise ValueError('Invalid wave_id')
        if type(offset) is not int or offset < 0:
            raise ValueError('offset must be a non-negative integer')
        if type(limit) is not int or limit < 1 or limit > 500:
            raise ValueError('limit must be an integer between 1 and 500')
        report = self.wave_cdr_report(wave_id)
        matrix = list(report.get('matrix') or ())
        total = len(matrix)
        page = matrix[offset:offset + limit]
        has_more = (offset + len(page)) < total
        meta = self._wave_meta_index.get(wave_id) or {}
        return {
            'wave_id': wave_id,
            'display_title': report.get('display_title') or meta.get('display_title') or format_display_title(fallback_id=wave_id, kind='Wave'),
            'historical': bool(report.get('historical', meta.get('historical', False))),
            'source': report.get('source') or 'cdr_report',
            'offset': offset,
            'limit': limit,
            'total': total,
            'has_more': has_more,
            'next_offset': (offset + len(page)) if has_more else None,
            'matrix': page,
        }

    @staticmethod
    def _is_fresh_wave(directory: Path) -> bool:
        try:
            from .fresh_bluezone import MODE
            from .gui_wave_executor import WAVE_ID, wave_id
        except ImportError:
            return False

        request = directory / 'wave-request.json'
        if not WAVE_ID.fullmatch(directory.name) or request.is_symlink() or directory.is_symlink():
            return False
        row = _read_json_file(request)
        if not isinstance(row, dict) or not isinstance(row.get(MODE), dict):
            return False
        try:
            return row.get('wave_id') == directory.name == wave_id(row['campaign_id'], row['iteration'])
        except (KeyError, ValueError):
            return False

    @staticmethod
    def _fresh_artifact_name(wave_id: str, filename: str) -> bool:
        from .fresh_bluezone_evidence import BATCH_FILE

        candidate = re.escape(wave_id) + r'-[1-9][0-9]*'
        return (filename in {'wave-handoff.json', 'wave-result.json', 'lab-report.json', 'intent.json', 'op-profile-sm89.md',
                             'requested-cells.json', 'batch-failures.json', f'{wave_id}-leaderboard.json',
                             'cdr-filter-report.json', 'predicted-heatmap.json',
                             'lab/inputs.json', 'qualification/lab/inputs.json'}
                or BATCH_FILE.fullmatch(filename) is not None
                or re.fullmatch(r'intent-[0-9]{8}T[0-9]{6}Z-[a-f0-9]{6}/contract\.yaml', filename) is not None
                or re.fullmatch(r'plan-[0-9]{8}T[0-9]{6}Z-[a-f0-9]{6}/selection\.json', filename) is not None
                or re.fullmatch(rf'builds/{candidate}\.json', filename) is not None
                or re.fullmatch(rf'lab/(?:stock-q4-k-m|{candidate})-tier[12]\.json', filename) is not None
                or re.fullmatch(r'qualification/lab/(?:stock-q4-k-m|bluezone-seed-[a-f0-9]{12})-tier[12]\.json',
                                filename) is not None)

    def resolve_wave_artifact(self, wave_id: str, filename: str) -> Path:
        """Safely resolve a read-only IR or Engineering Report artifact for a scanned wave."""
        if not SAFE_WAVE_ID.fullmatch(wave_id or ''):
            raise ValueError('Invalid wave_id')
        if not filename or any(not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,160}', part)
                               for part in filename.split('/')):
            raise ValueError('Invalid artifact filename')
        if wave_id not in self._wave_dir_index:
            self._scan_cdr_waves()
        wave_dir = self._wave_dir_index.get(wave_id)
        if wave_dir is None or wave_dir.is_symlink() or not wave_dir.is_dir():
            raise FileNotFoundError(f'Unknown wave: {wave_id}')
        resolved_wave = wave_dir.resolve()
        if filename == 'lab-report.json':
            try:
                from .gui_wave_executor import WAVE_ID, campaign_report
            except ImportError:
                WAVE_ID = None  # type: ignore[assignment]
                campaign_report = None  # type: ignore[assignment]

            if WAVE_ID is not None and campaign_report is not None and WAVE_ID.fullmatch(wave_id):
                request = _read_json_file(resolved_wave / 'wave-request.json') or {}
                result = _read_json_file(resolved_wave / 'wave-result.json') or {}
                try:
                    if result.get('status') == 'completed' and result.get('wave_id') == wave_id:
                        return campaign_report(resolved_wave, request['campaign_id'], result['report_sha256'])
                except (ValueError, OSError, KeyError):
                    pass
                raise FileNotFoundError(f'No certified Lab report for wave {wave_id}')
        if self._is_fresh_wave(resolved_wave):
            path = resolved_wave / filename
            if self._fresh_artifact_name(wave_id, filename) and path.resolve() == path and path.is_file():
                return path
            raise FileNotFoundError(f'Artifact not found for wave {wave_id}: {filename}')
        if not SAFE_WAVE_ARTIFACT.fullmatch(filename):
            raise ValueError('Invalid artifact filename')
        candidate = (resolved_wave / filename).resolve()
        if candidate == resolved_wave / filename and candidate.is_file():
            return candidate
        # Allow campaign-level Engineering Report (*.html / *.md with "report" in name) in parent folder
        low = filename.lower()
        if 'report' in low and Path(filename).suffix.lower() in {'.html', '.md'}:
            parent_dir = resolved_wave.parent.resolve()
            parent_cand = (parent_dir / filename).resolve()
            if parent_cand == parent_dir / filename and parent_cand.is_file():
                return parent_cand
        raise FileNotFoundError(f'Artifact not found for wave {wave_id}: {filename}')

    def wave_cdr_report(self, wave_id: str) -> dict[str, Any]:
        """Return CDR matrix, 3-stage filter funnel, and predicted-vs-actual effectiveness for a wave.

        Prefers the native ``cdr-filter-report.json`` + ``predicted-heatmap.json`` artifacts
        written by ``jiuwenswarm.factory.cdr_pipeline``; falls back truthfully to a synthesized
        summary from the scanned wave receipt for pre-CDR historical waves.
        """
        if not SAFE_WAVE_ID.fullmatch(wave_id or ''):
            raise ValueError('Invalid wave_id')
        if wave_id not in self._wave_dir_index:
            self._scan_cdr_waves()
        wave_dir = self._wave_dir_index.get(wave_id)
        if wave_dir is None or wave_dir.is_symlink() or not wave_dir.is_dir():
            raise FileNotFoundError(f'Unknown wave: {wave_id}')
        resolved_wave = wave_dir.resolve()
        report_path = resolved_wave / 'cdr-filter-report.json'
        heatmap_path = resolved_wave / 'predicted-heatmap.json'
        lab_report_path = resolved_wave / 'lab-report.json'

        def _file_sig(p: Path) -> tuple[bool, int, int]:
            try:
                if p.is_file() and not p.is_symlink():
                    st = p.stat()
                    return (True, st.st_mtime_ns, st.st_size)
            except OSError:
                pass
            return (False, 0, 0)

        meta = self._wave_meta_index.get(wave_id) or {}
        wave_display_title = meta.get('display_title') or format_display_title(fallback_id=wave_id, kind='Wave')
        wave_is_hist = bool(meta.get('historical'))

        if report_path.is_file():
            cdr_sig = (_file_sig(report_path), _file_sig(heatmap_path), _file_sig(lab_report_path), wave_display_title, wave_is_hist)
            with self._cache_lock:
                hit = self._cdr_report_cache.get(resolved_wave)
                if hit is not None and hit[0] == cdr_sig:
                    return dict(hit[1])

            raw = _read_json_file(report_path)
            if isinstance(raw, dict):
                payload = dict(raw)
                payload.setdefault('wave_id', wave_id)
                payload['source'] = 'cdr_report'
                payload['display_title'] = wave_display_title
                payload['historical'] = wave_is_hist
                if heatmap_path.is_file():
                    hm = _read_json_file(heatmap_path)
                    if isinstance(hm, dict):
                        payload['heatmap'] = hm
                # Hydrate Lab measured results from lab-report.json when cdr-filter-report.json
                # has not yet merged measured actuals (Issue #430).
                eff_block = payload.get('effectiveness') if isinstance(payload.get('effectiveness'), dict) else {}
                if not eff_block.get('measured_count'):
                    if lab_report_path.is_file():
                        lab_doc = _read_json_file(lab_report_path)
                        lab_rows: list[dict[str, Any]] = []
                        if isinstance(lab_doc, dict):
                            raw_candidates = (
                                lab_doc.get('candidates')
                                or lab_doc.get('results')
                                or lab_doc.get('deliveries')
                                or []
                            )
                            if isinstance(raw_candidates, list):
                                for item in raw_candidates:
                                    if not isinstance(item, dict):
                                        continue
                                    cid = item.get('id') or item.get('combo_id') or item.get('candidate_id')
                                    tok = item.get('decode_tok_s')
                                    if tok is None and isinstance(item.get('metrics'), dict):
                                        tok = item['metrics'].get('decode_tok_s')
                                    if cid is None:
                                        continue
                                    lab_rows.append({
                                        'id': str(cid),
                                        'role': item.get('role'),
                                        'decode_tok_s': tok,
                                        'parity': item.get('parity', item.get('eligible')),
                                        'status': item.get('status'),
                                    })
                        if lab_rows:
                            from . import cdr_pipeline
                            hydrated = cdr_pipeline.attach_lab_effectiveness(payload, lab_rows)
                            if 'heatmap' in payload:
                                hydrated['heatmap'] = payload['heatmap']
                            hydrated['source'] = 'cdr_report'
                            hydrated['display_title'] = wave_display_title
                            hydrated['historical'] = wave_is_hist
                            payload = hydrated
                if 'funnel' in payload and isinstance(payload['funnel'], dict) and payload['funnel'].get('patch_count') is None:
                    slots_list = payload.get('slots') if isinstance(payload.get('slots'), list) else []
                    inferred_patches = 0
                    for sl in slots_list:
                        if not isinstance(sl, dict):
                            continue
                        opts = sl.get('options') if isinstance(sl.get('options'), list) else []
                        for opt in opts:
                            name = opt if isinstance(opt, str) else (opt.get('name') if isinstance(opt, dict) else '')
                            if str(name).strip().lower() not in {'', 'stock', 'base', 'default'}:
                                inferred_patches += 1
                    payload['funnel']['patch_count'] = inferred_patches or int(payload['funnel'].get('unique_source_builds') or 0)
                matrix_list = payload.get('matrix') if isinstance(payload.get('matrix'), list) else []
                payload['total_matrix'] = len(matrix_list)
                with self._cache_lock:
                    self._cdr_report_cache[resolved_wave] = (cdr_sig, payload)
                return dict(payload)

        # Fallback for historical waves recorded prior to cdr-filter-report.json
        scanned = self._scan_cdr_waves()
        wave_obj = next((w for w in (scanned.get('waves') or ()) if w.get('wave_id') == wave_id), None)
        if wave_obj is None:
            raise FileNotFoundError(f'No CDR report or scanned wave found for {wave_id}')
        # Use FULL cached candidate list (up to 4096+) instead of truncated snapshot preview!
        candidates = list(self._wave_all_candidates.get(wave_id) or wave_obj.get('candidates') or ())
        c_opts: list[str] = []
        d_opts: list[str] = []
        r_opts: list[str] = []
        matrix_rows: list[dict[str, Any]] = []
        measured_count = 0
        best_id: str | None = None
        best_tok: float | None = None
        for idx, cand in enumerate(candidates):
            cid = str(cand.get('candidate_id') or cand.get('id') or f'candidate-{idx + 1}')
            stack = cand.get('stack') if isinstance(cand.get('stack'), dict) else {}
            c_val = str(cand.get('compute_cc') or cand.get('compute') or stack.get('C') or 'base')
            d_val = str(cand.get('data_cc') or cand.get('quant') or stack.get('D') or 'default')
            r_val = str(cand.get('runtime_cc') or cand.get('runtime') or stack.get('R') or 'default')
            if c_val not in c_opts:
                c_opts.append(c_val)
            if d_val not in d_opts:
                d_opts.append(d_val)
            if r_val not in r_opts:
                r_opts.append(r_val)
            actual = cand.get('decode_tok_s')
            eligible = bool(cand.get('eligible', cand.get('parity') is True))
            if isinstance(actual, (int, float)):
                measured_count += 1
                if eligible and (best_tok is None or float(actual) > best_tok):
                    best_tok = float(actual)
                    best_id = cid
            matrix_rows.append({
                'combo_id': cid,
                'choices': {'compute': c_val, 'data': d_val, 'runtime': r_val},
                'source_key': None,
                'predicted_tok_s': None,
                'actual_tok_s': round(float(actual), 4) if isinstance(actual, (int, float)) else None,
                'speedup_x': cand.get('speedup_x'),
                'parity': cand.get('parity') if 'screen_status' in cand else eligible,
                'status': cand.get('screen_status') or (
                    'measured' if isinstance(actual, (int, float)) else 'unmeasured'),
            })
        raw_total = max(len(candidates), len(c_opts) * len(d_opts) * len(r_opts))
        return {
            'schema': 'cdr_filter_report.v1',
            'source': 'wave_fallback',
            'wave_id': wave_id,
            'display_title': wave_obj.get('display_title') or wave_display_title,
            'historical': bool(wave_obj.get('historical', wave_is_hist)),
            'target_profile': wave_obj.get('hardware') or wave_obj.get('target_profile') or 'unknown',
            'status': 'historical',
            'deliveries_budget': len(candidates),
            'total_matrix': len(matrix_rows),
            'dimension_shape': wave_obj.get('dimension_shape') or f'{len(c_opts)} × {len(d_opts)} × {len(r_opts)}',
            'disjoint_globs_verified': None,
            'slots': [
                {'dimension': 'compute', 'slot_id': 'C_compute', 'option_count': len(c_opts), 'options': c_opts},
                {'dimension': 'data', 'slot_id': 'D_data', 'option_count': len(d_opts), 'options': d_opts},
                {'dimension': 'runtime', 'slot_id': 'R_runtime', 'option_count': len(r_opts), 'options': r_opts},
            ],
            'funnel': {
                'patch_count': max(
                    len(c_opts),
                    sum(
                        sum(1 for opt in opts if str(opt).strip().lower() not in {'', 'stock', 'base', 'default'})
                        for opts in (c_opts, d_opts, r_opts)
                    ),
                ),
                'raw_total': raw_total,
                'rejected_traits': None,
                'after_traits': None,
                'rejected_ledger': None,
                'rejected_memory': None,
                'after_ledger': None,
                'rejected_scorer': None,
                'selected_top_k': len(candidates),
                'unique_source_builds': len(c_opts),
                'rejection_samples': [],
            },
            'matrix': matrix_rows,
            'effectiveness': {
                'measured_count': measured_count,
                'spearman_rho': None,
                'mae_tok_s': None,
                'top_3_hit': None,
                'unique_builds': len(c_opts),
                'delivered_combos': len(candidates),
                'compile_dedup_ratio': round(len(candidates) / len(c_opts), 2) if c_opts else 1.0,
                'filtered_out_combos': max(0, raw_total - len(candidates)),
                'winner_combo_id': best_id,
                'winner_actual_tok_s': round(best_tok, 4) if best_tok is not None else None,
            },
        }


# ---------------------------------------------------------------------------
# Loop 2: Lab Bridge Adapter (:8790 HTTP -> Local Mailbox -> Factory SQLite)
# ---------------------------------------------------------------------------

class LabBridgeAdapter:
    """Queries Loop 2 Lab HTTP (:8790) with graceful fallback to local Mailbox and Factory SQLite."""

    def __init__(
        self,
        *,
        manager_url: str | None = None,
        token: str | None = None,
        token_file: str | Path | None = None,
        rsi_token: str | None = None,
        rsi_token_file: str | Path | None = None,
        mailbox_dir: str | Path | None = None,
        custody_export_root: str | Path | None = None,
        timeout: float = 4.0,
    ):
        self._explicit_url = manager_url
        self._explicit_token = token
        self._explicit_token_file = Path(token_file).expanduser() if token_file else None
        self._explicit_rsi_token = rsi_token
        self._explicit_rsi_token_file = Path(rsi_token_file).expanduser() if rsi_token_file else None
        self._explicit_mailbox_dir = Path(mailbox_dir).expanduser() if mailbox_dir else None
        self._custody_root = Path(custody_export_root).expanduser().resolve() if custody_export_root else None
        self.timeout = float(timeout)

    def _resolved_url(self) -> str | None:
        if self._explicit_url is not None:
            url = self._explicit_url.strip().rstrip('/')
            return url or None
        env_url = (os.environ.get('FACTORY_LAB_MANAGER_URL') or '').strip().rstrip('/')
        if env_url.startswith(('http://', 'https://')):
            return env_url
        env_mb = (os.environ.get('FACTORY_LAB_MAILBOX') or '').strip().rstrip('/')
        if env_mb.startswith(('http://', 'https://')):
            return env_mb
        return None

    def _resolved_token(self) -> str | None:
        if self._explicit_token is not None:
            return self._explicit_token.strip() or None
        try:
            return lab_http.read_token(path=self._explicit_token_file, env='FACTORY_LAB_TOKEN')
        except OSError:
            return None

    def _resolved_rsi_token(self) -> str | None:
        if self._explicit_rsi_token is not None:
            return self._explicit_rsi_token.strip() or None
        tok_file = self._explicit_rsi_token_file
        if tok_file is None:
            env_file = (os.environ.get('FACTORY_LAB_RSI_TOKEN_FILE') or '').strip()
            if env_file:
                tok_file = Path(env_file).expanduser()
        try:
            return lab_http.read_token(path=tok_file, env='FACTORY_LAB_RSI_TOKEN')
        except OSError:
            return None

    def _resolved_mailbox_dir(self) -> Path | None:
        if self._explicit_mailbox_dir is not None:
            return self._explicit_mailbox_dir
        env_mb = (os.environ.get('FACTORY_LAB_MAILBOX') or '').strip()
        if env_mb and not env_mb.startswith(('http://', 'https://')):
            return Path(env_mb).expanduser()
        return None

    def _resolved_custody_root(self) -> Path:
        if self._custody_root is not None:
            return self._custody_root
        return (home_path() / 'cockpit-custody').resolve()

    def secrets(self) -> tuple[str, ...]:
        out = [tok for tok in (self._resolved_token(), self._resolved_rsi_token()) if tok]
        return tuple(out)

    def _remote_headers(self) -> dict[str, str]:
        tok = self._resolved_token()
        return {'Authorization': f'Bearer {tok}'} if tok else {}

    def _summarize_thread(
        self,
        req_id: str,
        package: dict[str, Any] | None,
        thread: dict[str, Any],
        diagnoses: list[dict[str, Any]],
        *,
        source: str,
        custody_available: bool = False,
    ) -> dict[str, Any]:
        messages = thread['messages']
        pkg = package if isinstance(package, dict) else {}
        origin = pkg.get('origin') if isinstance(pkg.get('origin'), dict) else {}
        release = pkg.get('release') if isinstance(pkg.get('release'), dict) else {}
        report_msg = lab_mailbox.diagnosis_report(thread)
        report_body = report_msg['body'] if report_msg else None
        report_sha256 = (
            hashlib.sha256(lab_mailbox.canonical(report_body).encode('utf-8')).hexdigest()
            if report_body is not None else None
        )
        verdict = None
        outcome = None
        raw_report_valid = None
        if report_body is not None:
            outcome = report_body.get('outcome')
            verdict = report_body.get('verdict') or outcome
            if isinstance(report_body.get('report_valid'), bool):
                raw_report_valid = report_body['report_valid']

        accepted_msg = next((m for m in messages if m.get('type') == 'accepted'), None)
        accepted_body = accepted_msg.get('body') if isinstance(accepted_msg, dict) and isinstance(accepted_msg.get('body'), dict) else {}
        accepted_lab = accepted_body.get('lab') if isinstance(accepted_body.get('lab'), dict) else {}
        report_lab = report_body.get('lab') if isinstance(report_body, dict) and isinstance(report_body.get('lab'), dict) else {}
        raw_hw = report_body.get('hardware') if isinstance(report_body, dict) else None
        report_hw = raw_hw if isinstance(raw_hw, dict) else {}
        target_id = (
            (report_body.get('target_id') if isinstance(report_body, dict) else None)
            or accepted_lab.get('name')
            or report_lab.get('name')
        )
        accepted_by = (
            target_id
            or accepted_body.get('agent')
            or accepted_body.get('worker')
            or report_hw.get('host')
            or (report_body.get('host') if isinstance(report_body, dict) else None)
        )
        accepted_profile = (
            receipt_target(report_body or {})
            or accepted_lab.get('profile')
            or report_hw.get('profile')
            or ((report_body.get('setup') or {}).get('profile') if isinstance(report_body, dict) and isinstance(report_body.get('setup'), dict) else None)
            or (((pkg.get('contract') or {}).get('document') or {}).get('target') or {}).get('profile')
            or ((pkg.get('lab_task') or {}).get('constraints') or {}).get('lab_profile')
        )
        hardware_label = (
            raw_hw.strip()
            if isinstance(raw_hw, str) and raw_hw.strip()
            else (f'{target_id}/{accepted_profile}' if target_id and accepted_profile else None)
        )
        admission_raw = (
            report_body.get('admission')
            if isinstance(report_body, dict) and report_body.get('admission') is not None
            else accepted_body.get('admission')
        )
        admission_ok = _admission_is_ok(admission_raw)
        invalid_count = len(thread.get('invalid') or [])
        ignored_count = len(thread.get('ignored') or [])
        if invalid_count > 0 or ignored_count > 0:
            manager_verified: bool | None = False
        elif report_body is not None or (pkg and pkg.get('package_id')):
            manager_verified = True
        else:
            manager_verified = None

        latest_ts = None
        for msg in reversed(messages):
            ts = parse_timestamp(msg.get('at') or msg.get('timestamp') or msg.get('created'))
            if ts is not None:
                latest_ts = ts
                break
        if latest_ts is None:
            latest_ts = parse_timestamp(pkg.get('created') or pkg.get('created_at'))

        diag_messages = diagnoses or [m for m in messages if m.get('type') == 'request_diagnosis']
        diagnosis_ids: list[str] = []
        latest_diag_question: str | None = None
        for item in diag_messages:
            if not isinstance(item, dict):
                continue
            did = item.get('message_id') or item.get('id')
            if did:
                diagnosis_ids.append(str(did))
            dbody = item.get('body') if isinstance(item.get('body'), dict) else item
            qtext = dbody.get('question')
            if isinstance(qtext, str) and qtext.strip():
                latest_diag_question = qtext.strip()

        advisory_messages = lab_mailbox.diagnosis_advisories(thread)
        advisories = [
            {
                'id': m.get('id'),
                'at': m.get('at'),
                **(m.get('body') if isinstance(m.get('body'), dict) else {}),
            }
            for m in advisory_messages
        ]

        return {
            'request_id': req_id,
            'task_id': origin.get('task_id'),
            'run_id': package_run_id(pkg) or origin.get('run_id'),
            'node_id': origin.get('node_id'),
            'candidate_id': _source_candidate(pkg),
            'package_id': pkg.get('package_id'),
            'release_digest': release.get('digest'),
            'state': thread['state'],
            'message_count': len(messages),
            'open_questions': len(thread.get('open_questions') or []),
            'invalid_count': invalid_count,
            'ignored_count': ignored_count,
            'accepted_by': str(accepted_by) if accepted_by else None,
            'target_id': str(target_id) if target_id else None,
            'hardware': str(hardware_label) if hardware_label else None,
            'accepted_profile': str(accepted_profile) if accepted_profile else None,
            'model': receipt_model(report_body or {}) or receipt_model(
                engineering_report._object(engineering_report._object(
                    engineering_report._object(pkg.get('contract')).get('document')
                ).get('subject'))
            ),
            'admission_ok': admission_ok,
            'manager_verified': manager_verified,
            'diagnosis_count': len(diag_messages),
            'diagnosis_ids': diagnosis_ids,
            'latest_diagnosis_question': latest_diag_question,
            'advisory_count': len(advisories),
            'advisories': advisories,
            'outcome': str(outcome) if outcome else None,
            'verdict': verdict,
            'valid': None,
            'report_valid': raw_report_valid,
            'checks_summary': _summarize_report_checks(report_body),
            'report_sha256': report_sha256,
            'reported_at_iso': iso_utc(parse_timestamp(report_msg.get('at'))) if report_msg else None,
            'metrics': _extract_metrics_from_report(report_body),
            'updated_at': latest_ts,
            'updated_at_iso': iso_utc(latest_ts),
            'source': source,
            'custody_available': custody_available,
        }

    def _normalize_gateway_targets(
        self,
        targets_body: dict[str, Any] | None,
        health: dict[str, Any] | None,
    ) -> list[dict[str, Any]]:
        normalized: list[dict[str, Any]] = []
        raw_targets = (targets_body or {}).get('targets')
        if isinstance(raw_targets, list):
            for entry in raw_targets:
                if not isinstance(entry, dict) or not entry.get('target_id'):
                    continue
                tid = str(entry['target_id'])
                t_meta = entry.get('target') if isinstance(entry.get('target'), dict) else {}
                h_meta = entry.get('health') if isinstance(entry.get('health'), dict) else {}
                rd = entry.get('readiness') if isinstance(entry.get('readiness'), dict) else {}
                profile = t_meta.get('profile') or entry.get('profile')
                host = t_meta.get('host') or t_meta.get('lab_id') or tid
                hw = f'{host}/{profile}' if host and profile and host != profile else (host or profile)
                normalized.append({
                    'target_id': tid,
                    'team_id': entry.get('team_id'),
                    'profile': profile,
                    'hardware': hw,
                    'enabled': bool(entry.get('enabled', True)),
                    'reachable': bool(h_meta.get('reachable')),
                    'ready': bool(rd.get('ready')),
                    'advertised': bool(rd.get('advertised')),
                    'issues': [str(x) for x in (rd.get('issues') or []) if x],
                })
            return normalized

        readiness_map = (health or {}).get('targets_readiness')
        if isinstance(readiness_map, dict):
            for tid, rd in readiness_map.items():
                if not isinstance(rd, dict):
                    continue
                profile = rd.get('profile')
                normalized.append({
                    'target_id': str(tid),
                    'team_id': None,
                    'profile': profile,
                    'hardware': f'{tid}/{profile}' if profile else str(tid),
                    'enabled': True,
                    'reachable': bool(rd.get('reachable')),
                    'ready': bool(rd.get('ready')),
                    'advertised': bool(rd.get('advertised')),
                    'issues': [str(x) for x in (rd.get('issues') or []) if x],
                })
        return normalized

    @staticmethod
    def _device_queue(body: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
        """Project the Manager's scheduler view separately from per-mailbox receipt history."""
        devices, pending = body.get('devices'), body.get('pending')
        if not isinstance(devices, list) or not isinstance(pending, list):
            return {}, {}  # Older Managers expose delivery receipts only.

        rows = []
        seen = set()
        for device in devices:
            if not isinstance(device, dict):
                return {}, {}
            target = device.get('target_id')
            depth = device.get('queue_depth')
            free = device.get('free_vram_bytes')
            unified = device.get('available_unified_bytes')
            state = device.get('state')
            if (not isinstance(target, str) or not target or target in seen
                    or state not in ('idle', 'busy', 'offline', 'stale', 'unavailable', 'disabled')
                    or type(depth) is not int or depth < 0
                    or any(n is not None and (type(n) is not int or n < 0) for n in (free, unified))):
                return {}, {}
            seen.add(target)
            row = {key: device.get(key) for key in ('profile', 'gpu_uuid', 'lease_owner')}
            if any(value is not None and not isinstance(value, str) for value in row.values()):
                return {}, {}
            rows.append(dict(row, target_id=target, state=state, queue_depth=depth, free_vram_bytes=free,
                             available_unified_bytes=unified,
                             observed_at=iso_utc(parse_timestamp(device.get('observed_at')))))

        # Reserved, publishing and active jobs already belong to a worker. Never
        # multiply an unassigned job by its number of eligible devices.
        shared = set()
        assignments = {}
        for job in pending:
            if not isinstance(job, dict) or not isinstance(job.get('request_id'), str):
                return {}, {}
            if (job.get('target_id') is None and job.get('state') in ('queued', 'blocked')
                    and job.get('target_affinity') not in seen):
                shared.add(job['request_id'])
            elif job.get('state') == 'active' and job.get('target_id') in seen:
                assignments[job['request_id']] = job['target_id']
        return {'devices': rows, 'shared_pending': len(shared)}, assignments

    def _fetch_remote_requests(self, url: str) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
        headers = self._remote_headers()

        def probe(path):
            try:
                return _http_json(url, 'GET', path, headers=headers, timeout=self.timeout)
            except Exception:  # noqa: BLE001
                return 502, {}

        # Each index probes workers. Overlap the reads so an unreachable worker
        # costs one timeout per refresh instead of one timeout per index.
        with ThreadPoolExecutor(max_workers=4) as pool:
            (h_status, health), (r_status, req_resp), (qs, qbody), (ts_code, tbody) = pool.map(
                probe, ('/v1/health', '/v1/requests', '/v1/queue', '/v1/targets'),
            )
        if h_status != 200:
            raise BridgeHttpError(h_status, f'Lab server health check failed ({h_status})')

        req_ids: list[str] = []
        seen_rids: set[str] = set()
        requests_ok = False
        requests_err_status: int | None = None
        try:
            if r_status == 200 and isinstance(req_resp, dict):
                requests_ok = True
                for entry in req_resp.get('requests') or []:
                    rid = entry if isinstance(entry, str) else (entry.get('request_id') if isinstance(entry, dict) else None)
                    if isinstance(rid, str) and rid and rid not in seen_rids:
                        seen_rids.add(rid)
                        req_ids.append(rid)
            else:
                requests_err_status = r_status
        except Exception:  # noqa: BLE001
            requests_err_status = 502

        # Non-invasive optional probes for existing N-Spark Lab Loop Manager (:19220) endpoints
        health_dict = health if isinstance(health, dict) else {}
        gw_caps = {
            'health': True,
            'requests': requests_ok,
            'queue': False,
            'targets': False,
            'measurements': False,
            'runs': False,
            'retries': False,
        }
        queue_info: dict[str, Any] = {'deliveries': [], 'unavailable_targets': []}
        targets_body: dict[str, Any] | None = None
        measured_rows: list[dict[str, Any]] = []
        runs_by_req: dict[str, dict[str, Any]] = {}

        assignments = {}
        try:
            if qs == 200 and isinstance(qbody, dict):
                gw_caps['queue'] = True
                raw_q = qbody.get('deliveries') if isinstance(qbody.get('deliveries'), list) else qbody.get('queue')
                queue_info = {
                    'deliveries': list(raw_q) if isinstance(raw_q, list) else [],
                    'unavailable_targets': list(qbody.get('unavailable_targets') or []),
                }
                device_queue, assignments = self._device_queue(qbody)
                queue_info.update(device_queue)
        except Exception:  # noqa: BLE001
            pass

        if ts_code == 200 and isinstance(tbody, dict) and isinstance(tbody.get('targets'), list):
            gw_caps['targets'] = True
            targets_body = tbody

        offline = {row['target_id'] for row in queue_info.get('devices', [])
                   if row['state'] == 'offline' and row['target_id'] in queue_info['unavailable_targets']}
        items: list[dict[str, Any]] = []
        for req_id in req_ids:
            pkg = None
            msgs: list[dict[str, Any]] = []
            inv: list[Any] = []
            diags: list[dict[str, Any]] = []
            root = f'/v1/requests/{req_id}'
            ps, pbody = probe(root + '/package')
            if ps == 200 and isinstance(pbody, dict):
                pkg = pbody
            # Staged packages remain on the Manager. Messages and diagnoses
            # require the worker, which can be unreachable while retaining a lease.
            assigned = assignments.get(req_id)
            if assigned not in offline:
                ms, mbody = probe(root + '/messages')
                if ms == 200 and isinstance(mbody, dict):
                    msgs = mbody.get('messages') if isinstance(mbody.get('messages'), list) else []
                    inv = mbody.get('invalid') if isinstance(mbody.get('invalid'), list) else []
                ds, dbody = probe(root + '/diagnoses?after=0')
                if ds == 200 and isinstance(dbody, dict):
                    values = dbody.get('requests') or dbody.get('messages') or dbody.get('diagnoses')
                    diags = values if isinstance(values, list) else []
            thread = _bound_mailbox_thread(req_id, pkg, msgs, inv)
            item = self._summarize_thread(req_id, pkg, thread, diags, source='lab_http')
            # Aliases of a GPU share its lease. Only the assignment identifies
            # the receiving mailbox, and it does not imply acceptance.
            if assigned and not item.get('target_id'):
                item['target_id'] = assigned
            items.append(item)

        try:
            ms_code, mbody = _http_json(
                url, 'GET', '/v1/measurements?measurement_status=measured&limit=200',
                headers=headers, timeout=self.timeout,
            )
            if ms_code == 200 and isinstance(mbody, dict) and isinstance(mbody.get('measurements'), list):
                gw_caps['measurements'] = True
                for row in mbody['measurements']:
                    if (isinstance(row, dict)
                            and str(row.get('measurement_status') or 'measured').lower() == 'measured'
                            and isinstance(row.get('value'), (int, float))):
                        measured_rows.append(row)
        except Exception:  # noqa: BLE001
            pass

        try:
            rs_code, rbody = _http_json(url, 'GET', '/v1/runs', headers=headers, timeout=self.timeout)
            if rs_code == 200 and isinstance(rbody, dict) and isinstance(rbody.get('runs'), list):
                gw_caps['runs'] = True
                for run_rec in rbody['runs']:
                    if isinstance(run_rec, dict) and run_rec.get('request_id'):
                        runs_by_req[str(run_rec['request_id'])] = run_rec
        except Exception:  # noqa: BLE001
            pass

        try:
            rts_code, rtbody = _http_json(url, 'GET', '/v1/retries', headers=headers, timeout=self.timeout)
            if rts_code == 200 and isinstance(rtbody, dict) and isinstance(rtbody.get('retries'), list):
                gw_caps['retries'] = True
        except Exception:  # noqa: BLE001
            pass

        # If /v1/requests failed AND no Lab Loop Manager read endpoints succeeded, surface the error.
        if not requests_ok and not (
            'devices' in queue_info or gw_caps['targets'] or gw_caps['measurements'] or gw_caps['runs']
        ):
            raise BridgeHttpError(
                requests_err_status or 502,
                f'Lab server /v1/requests failed ({requests_err_status or 502})',
            )

        # Enrich request summaries with :19220 manager run records & measurement-index rows when available
        meas_by_req: dict[str, list[dict[str, Any]]] = {}
        for row in measured_rows:
            rid = str(row.get('request_id') or '')
            if rid:
                meas_by_req.setdefault(rid, []).append(row)

        # Synthesize request summaries for :19220 runs/measurements absent from /v1/requests (e.g. read-only mode)
        items_by_rid = {str(it['request_id']): it for it in items if it.get('request_id')}
        extra_rids: list[str] = []
        for rid in (*runs_by_req.keys(), *meas_by_req.keys()):
            if rid and rid not in items_by_rid and rid not in extra_rids:
                extra_rids.append(rid)
        for rid in extra_rids:
            mrun = runs_by_req.get(rid) or {}
            mrows = meas_by_req.get(rid) or []
            first_row = mrows[0] if mrows else {}
            raw_state = str(mrun.get('state') or ('reported' if mrows else 'queued')).strip().lower()
            outcome = mrun.get('outcome') or first_row.get('outcome')
            report_valid = mrun.get('report_valid') if isinstance(mrun.get('report_valid'), bool) else (True if mrows else None)
            ts = parse_timestamp(first_row.get('recorded_at') or mrun.get('updated_at') or mrun.get('created_at'))
            diag_req = mrun.get('diagnosis_request')
            diag_count = 1 if diag_req else 0
            outcome_l = str(outcome or '').strip().lower()
            verdict_val = (
                'pass' if outcome_l in {'completed', 'succeeded', 'passed', 'pass'}
                else 'fail' if outcome_l in {'failed', 'fail', 'blocked', 'error'} or raw_state == 'failed'
                else outcome
            )
            valid_val = (
                True if (report_valid is True and verdict_val == 'pass')
                else False if (report_valid is False or verdict_val == 'fail')
                else None
            )
            synth = {
                'request_id': rid,
                'task_id': mrun.get('task_id') or first_row.get('task_id'),
                'run_id': mrun.get('factory_run_id') or first_row.get('factory_run_id') or mrun.get('run_id'),
                'node_id': 'deliver',
                'candidate_id': mrun.get('proposal_id') or mrun.get('hypothesis_id'),
                'package_id': mrun.get('package_id'),
                'release_digest': first_row.get('release_digest') or first_row.get('admitted_release_digest'),
                'state': raw_state,
                'message_count': len(mrows),
                'open_questions': 0,
                'invalid_count': 0,
                'ignored_count': 0,
                'accepted_by': str(mrun.get('target_id') or first_row.get('target_id')) if (mrun.get('target_id') or first_row.get('target_id')) else None,
                'target_id': str(mrun.get('target_id') or first_row.get('target_id')) if (mrun.get('target_id') or first_row.get('target_id')) else None,
                'hardware': str(first_row.get('hardware')) if first_row.get('hardware') else None,
                'accepted_profile': receipt_target(mrun),
                'model': receipt_model(mrun),
                'measurement_status': mrun.get('measurement_status', 'measured'),
                'admission_ok': True if (mrows or raw_state == 'reported') else None,
                'manager_verified': True if report_valid is True else None,
                'diagnosis_count': diag_count,
                'diagnosis_ids': [str(diag_req)] if isinstance(diag_req, str) and diag_req else [],
                'latest_diagnosis_question': None,
                'advisory_count': 0,
                'advisories': [],
                'outcome': str(outcome) if outcome else None,
                'verdict': verdict_val,
                'valid': valid_val,
                'report_valid': report_valid,
                'checks_summary': mrun.get('summary') if isinstance(mrun.get('summary'), str) else None,
                'report_sha256': mrun.get('report_sha256') or first_row.get('report_sha256'),
                'metrics': {},
                'updated_at': ts,
                'updated_at_iso': iso_utc(ts),
                'source': 'lab_loop_manager',
                'custody_available': False,
            }
            items.append(synth)
            items_by_rid[rid] = synth

        candidate_arms = {'candidate', 'changed', 'patched', 'new', 'experiment', 'target', ''}
        safe_unified_terms = {
            'decode_rate', 'prefill_rate', 'ttft', 'peak_memory', 'server_prompt_eval_time',
            'p99_tail_latency', 'bit_exact_parity',
        }
        for item in items:
            rid = item['request_id']
            if mrun := runs_by_req.get(rid):
                if not item.get('target_id') and mrun.get('target_id'):
                    item['target_id'] = str(mrun['target_id'])
                    item['accepted_by'] = item.get('accepted_by') or str(mrun['target_id'])
                if not item.get('accepted_profile'):
                    item['accepted_profile'] = receipt_target(mrun)
                if not item.get('model'):
                    item['model'] = receipt_model(mrun)
                if not observed(mrun):
                    item['measurement_status'] = 'unavailable'
                if not item.get('outcome') and mrun.get('outcome'):
                    item['outcome'] = str(mrun['outcome'])
                if item.get('report_valid') is None and isinstance(mrun.get('report_valid'), bool):
                    item['report_valid'] = mrun['report_valid']
                if not item.get('report_sha256') and mrun.get('report_sha256'):
                    item['report_sha256'] = str(mrun['report_sha256'])
            for row in meas_by_req.get(rid, []):
                m_dict = item.setdefault('metrics', {})
                m_dict.setdefault('benchmark_observations', []).append(
                    _benchmark_observation(row, 'lab_measurement_index')
                )
                if not item.get('target_id') and row.get('target_id'):
                    item['target_id'] = str(row['target_id'])
                    item['accepted_by'] = item.get('accepted_by') or str(row['target_id'])
                if not item.get('hardware') and row.get('hardware'):
                    item['hardware'] = str(row['hardware'])
                if not item.get('outcome') and row.get('outcome'):
                    item['outcome'] = str(row['outcome'])
                if not item.get('release_digest') and (row.get('release_digest') or row.get('admitted_release_digest')):
                    item['release_digest'] = str(row.get('release_digest') or row.get('admitted_release_digest'))
                if not item.get('report_sha256') and row.get('report_sha256'):
                    item['report_sha256'] = str(row['report_sha256'])
                orig_m = str(row.get('original_metric') or '')
                unif_m = str(row.get('unified_metric') or '')
                arm = str(row.get('arm') or '').strip()
                arm_l = arm.lower()
                val = float(row['value'])
                if orig_m:
                    if arm:
                        m_dict.setdefault(f'{arm}:{orig_m}', val)
                    if arm_l in candidate_arms:
                        m_dict.setdefault(orig_m, val)
                if unif_m in safe_unified_terms and arm_l in candidate_arms:
                    m_dict.setdefault(unif_m, val)

        targets = self._normalize_gateway_targets(targets_body, health_dict)
        if targets and not gw_caps['targets']:
            gw_caps['targets'] = True

        gateway_meta = {
            'gateway_capabilities': gw_caps,
            'targets': targets,
            'queue': queue_info,
            'measurement_index': {
                'available': gw_caps['measurements'],
                'measured_row_count': len(measured_rows),
            },
        }
        return health_dict, items, gateway_meta

    def _scan_local_mailbox(self, mailbox_dir: Path) -> list[dict[str, Any]]:
        mb = lab_mailbox.Mailbox(mailbox_dir)
        items: list[dict[str, Any]] = []
        for req_id in mb.requests():
            try:
                pkg = mb.package(req_id)
            except Exception:  # noqa: BLE001
                pkg = None
            try:
                msgs, inv = mb.messages(req_id)
            except Exception:  # noqa: BLE001
                msgs, inv = [], []
            thread = _bound_mailbox_thread(req_id, pkg, msgs, inv)
            inbox = lab_mailbox.diagnosis_inbox(thread, 0) or {}
            diags = list(inbox.get('requests') or inbox.get('messages') or [])
            items.append(self._summarize_thread(req_id, pkg, thread, diags, source='local_mailbox'))
        return items

    def collect(self, *, stored_lab_requests: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        url = self._resolved_url()
        health: dict[str, Any] = {}
        requests_list: list[dict[str, Any]] = []
        gateway_meta: dict[str, Any] = {
            'gateway_capabilities': {
                'health': False,
                'requests': False,
                'queue': False,
                'targets': False,
                'measurements': False,
                'runs': False,
                'retries': False,
            },
            'targets': [],
            'queue': {'deliveries': [], 'unavailable_targets': []},
            'measurement_index': {'available': False, 'measured_row_count': 0},
        }
        status = CapabilityStatus.DEGRADED_OFFLINE.value
        source = 'none'
        degraded_reason: str | None = None

        if url:
            try:
                health, requests_list, gateway_meta = self._fetch_remote_requests(url)
                status = CapabilityStatus.LIVE.value
                source = 'lab_loop_gateway' if (
                    'devices' in gateway_meta['queue']
                    or gateway_meta['gateway_capabilities'].get('targets')
                    or gateway_meta['gateway_capabilities'].get('measurements')
                ) else 'lab_http'
            except Exception as exc:  # noqa: BLE001
                degraded_reason = f'Lab HTTP unavailable: {type(exc).__name__}'

        if status != CapabilityStatus.LIVE.value:
            mb_dir = self._resolved_mailbox_dir()
            if mb_dir is not None and mb_dir.is_dir():
                try:
                    requests_list = self._scan_local_mailbox(mb_dir)
                    status = CapabilityStatus.DEGRADED_FILE_FALLBACK.value
                    source = 'local_mailbox'
                    degraded_reason = degraded_reason or 'Lab HTTP not configured; reading local mailbox directory.'
                except Exception as exc:  # noqa: BLE001
                    degraded_reason = f'Local mailbox read failed: {type(exc).__name__}'

        # Merge Factory SQLite lab_request/lab_report records that aren't already present
        seen = {item['request_id'] for item in requests_list}
        merged_from_sqlite = False
        for item in stored_lab_requests or []:
            rid = item.get('request_id')
            if not rid:
                continue
            if rid not in seen:
                requests_list.append(dict(item))
                seen.add(rid)
                merged_from_sqlite = True
            else:
                existing = next(r for r in requests_list if r['request_id'] == rid)
                if any(existing.get(key) and item.get(key) and item[key] != existing[key]
                       for key in ('package_id', 'task_id', 'run_id')):
                    existing.clear()
                    existing.update(item)
                    continue
                for key in ('task_id', 'run_id', 'node_id', 'candidate_id', 'package_id', 'release_digest'):
                    if item.get(key) is not None:
                        existing[key] = item[key]
                if item.get('custody_available') or item.get('state') in ('failed', 'rejected', 'cancelled'):
                    merged_metrics = {**(existing.get('metrics') or {}), **(item.get('metrics') or {})}
                    if existing.get('report_sha256') == item.get('report_sha256'):
                        merged_metrics['benchmark_observations'] = [
                            *((existing.get('metrics') or {}).get('benchmark_observations') or []),
                            *((item.get('metrics') or {}).get('benchmark_observations') or []),
                        ]
                    elif 'benchmark_observations' not in (item.get('metrics') or {}):
                        merged_metrics.pop('benchmark_observations', None)
                    for key in ('state', 'verdict', 'valid', 'report_sha256', 'custody_available'):
                        existing[key] = item.get(key)
                    existing['metrics'] = merged_metrics
                    for opt_key in ('outcome', 'report_valid', 'checks_summary', 'target_id', 'hardware', 'accepted_by', 'accepted_profile'):
                        if item.get(opt_key) is not None:
                            existing[opt_key] = item[opt_key]
                    if existing.get('report_valid') is None and item.get('valid') is not None:
                        existing['report_valid'] = item['valid']

        if status == CapabilityStatus.DEGRADED_OFFLINE.value and merged_from_sqlite:
            status = CapabilityStatus.DEGRADED_FILE_FALLBACK.value
            source = 'factory_sqlite'
            degraded_reason = degraded_reason or 'Lab HTTP offline; showing ingested Factory SQLite lab records.'
        elif status == CapabilityStatus.DEGRADED_OFFLINE.value and not degraded_reason:
            degraded_reason = 'FACTORY_LAB_MANAGER_URL and FACTORY_LAB_MAILBOX are not configured.'

        requests_list.sort(key=lambda r: (parse_timestamp(r.get('updated_at')) or 0.0, str(r.get('request_id') or '')), reverse=True)

        queue_depth = sum(1 for r in requests_list if r.get('state') in {'requested', 'accepted', 'cancel_requested'})
        running_count = sum(1 for r in requests_list if r.get('state') == 'running')
        reported_valid = sum(1 for r in requests_list if r.get('state') == 'reported' and r.get('valid') is True)
        failed_count = sum(1 for r in requests_list if r.get('state') in {'failed', 'rejected', 'cancelled'})
        diag_count = sum(int(r.get('diagnosis_count') or 0) for r in requests_list)

        targets_list = gateway_meta.get('targets') or []
        reachable_targets = sum(1 for t in targets_list if t.get('reachable') or t.get('ready'))
        online_devices = (
            reachable_targets
            if targets_list
            else (1 if status == CapabilityStatus.LIVE.value else 0)
        )
        queue = gateway_meta['queue']
        if 'devices' in queue:
            devices = queue['devices']
            queue_depth = queue['shared_pending'] + sum(row['queue_depth'] for row in devices)
            running_count = len({row['lease_owner'] for row in devices if row['lease_owner']})
            online_devices = len({
                row['gpu_uuid'] or row['target_id'] for row in devices if row['state'] in ('idle', 'busy')
            })

        return {
            'status': status,
            'source': source,
            'degraded_reason': degraded_reason,
            'health': health,
            'gateway_capabilities': gateway_meta['gateway_capabilities'],
            'targets': targets_list,
            'queue': queue,
            'measurement_index': gateway_meta['measurement_index'],
            'summary': {
                'total_requests': len(requests_list),
                'queue_depth': queue_depth,
                'running_count': running_count,
                'reported_valid_count': reported_valid,
                'failed_count': failed_count,
                'diagnosis_requests': diag_count,
                'online_devices': online_devices,
            },
            'requests': requests_list,
        }

    def get_request_detail(
        self,
        req_id: str,
        *,
        factory_adapter: FactoryLoopAdapter | None = None,
    ) -> dict[str, Any] | None:
        if not SAFE_REF_ID.fullmatch(req_id or '') or '..' in req_id or '/' in req_id or '\\' in req_id:
            raise ValueError('Invalid Lab request ID')

        package: dict[str, Any] | None = None
        messages: list[dict[str, Any]] = []
        invalid: list[Any] = []
        diagnoses: list[dict[str, Any]] = []
        source = 'none'
        status = CapabilityStatus.DEGRADED_OFFLINE.value

        url = self._resolved_url()
        if url:
            try:
                headers = self._remote_headers()
                ps, pbody = _http_json(url, 'GET', f'/v1/requests/{req_id}/package', headers=headers, timeout=self.timeout)
                if ps == 200 and isinstance(pbody, dict):
                    package = pbody
                    source = 'lab_http'
                    status = CapabilityStatus.LIVE.value
                    ms, mbody = _http_json(url, 'GET', f'/v1/requests/{req_id}/messages', headers=headers, timeout=self.timeout)
                    if ms == 200 and isinstance(mbody, dict):
                        messages = list(mbody.get('messages') or [])
                        invalid = list(mbody.get('invalid') or [])
                    ds, dbody = _http_json(url, 'GET', f'/v1/requests/{req_id}/diagnoses?after=0', headers=headers, timeout=self.timeout)
                    if ds == 200 and isinstance(dbody, dict):
                        diagnoses = list(dbody.get('requests') or dbody.get('messages') or dbody.get('diagnoses') or [])
            except Exception:  # noqa: BLE001
                package = None

        if package is None:
            mb_dir = self._resolved_mailbox_dir()
            if mb_dir is not None and mb_dir.is_dir():
                mb = lab_mailbox.Mailbox(mb_dir)
                if req_id in mb.requests():
                    package = mb.package(req_id)
                    messages, invalid = mb.messages(req_id)
                    thread = lab_mailbox.fold(req_id, messages, invalid)
                    inbox = lab_mailbox.diagnosis_inbox(thread, 0) or {}
                    diagnoses = list(inbox.get('requests') or inbox.get('messages') or [])
                    source = 'local_mailbox'
                    status = CapabilityStatus.DEGRADED_FILE_FALLBACK.value

        receipt = None
        terminal_state = None
        terminal_at = None
        stored_report: dict[str, Any] | None = None
        stored_files: dict[str, bytes] = {}
        if factory_adapter is not None:
            owner = factory_adapter.find_store_for_request(req_id)
            if owner is not None:
                folder, task_id = owner
                with Store(folder) as store:
                    try:
                        observation = store.read(task_id, req_id + ':report')
                        received, env = lab_report_custody.read_received_report(store, task_id, req_id, observation)
                        package_id = received['report']['package_id']
                        try:
                            sent = store.read(task_id, req_id + ':request')['values']
                        except NotFound:
                            sent = {}  # Historical stores can contain just the verified report.
                        sealed = json.loads(store.artifact_bytes(task_id, 'lab-package:' + package_id))
                        if (sealed['package_id'] == package_id and sealed['origin']['task_id'] == task_id
                                and sent.get('request_id', req_id) == req_id
                                and sent.get('package_id', package_id) == package_id
                                and (not sent or sent.get('run_id') == package_run_id(sealed))
                                and env['body'].get('request_id', req_id) == req_id
                                and env['body'].get('package_id', package_id) == package_id):
                            receipt = received
                            stored_report = env['body']
                            if not messages or (package and package.get('package_id') != package_id):
                                messages = [env]
                                invalid, diagnoses = [], []
                            package = sealed
                            if source == 'none':
                                source = 'factory_sqlite'
                                status = CapabilityStatus.DEGRADED_FILE_FALLBACK.value
                    except (FactoryError, KeyError, OSError, TypeError, ValueError):
                        pass
                    if receipt is None:
                        try:
                            sent = store.read(task_id, req_id + ':request')
                            blocker = store.read(task_id, req_id + ':terminal')
                            if terminal := _bound_terminal_state(req_id, sent, blocker):
                                package_id = sent['values']['package_id']
                                sealed = json.loads(store.artifact_bytes(task_id, 'lab-package:' + package_id))
                                if (sealed['package_id'] == package_id and sealed['origin']['task_id'] == task_id
                                        and sent['values'].get('run_id') == package_run_id(sealed)):
                                    terminal_state = terminal
                                    terminal_at = parse_timestamp(blocker['created'])
                                    if package and package.get('package_id') != package_id:
                                        messages, invalid, diagnoses = [], [], []
                                    package = sealed
                                    if source == 'none':
                                        source = 'factory_sqlite'
                                        status = CapabilityStatus.DEGRADED_FILE_FALLBACK.value
                        except (FactoryError, KeyError, OSError, TypeError, ValueError):
                            pass

        if package is None and not messages and stored_report is None:
            # Fallback to :19220 Lab Loop Manager read-only /v1/runs + /v1/measurements when mailbox token is absent
            if url:
                try:
                    headers = self._remote_headers()
                    _, rbody = _http_json(url, 'GET', '/v1/runs', headers=headers, timeout=self.timeout)
                    _, mbody = _http_json(
                        url, 'GET', '/v1/measurements?measurement_status=measured&limit=200',
                        headers=headers, timeout=self.timeout,
                    )
                    mrun = next(
                        (r for r in ((rbody or {}).get('runs') or []) if isinstance(r, dict) and r.get('request_id') == req_id),
                        None,
                    )
                    mrows = [
                        row for row in ((mbody or {}).get('measurements') or [])
                        if isinstance(row, dict) and row.get('request_id') == req_id
                    ]
                    if mrun is not None or mrows:
                        first_row = mrows[0] if mrows else {}
                        mrun_d = mrun or {}
                        outcome = mrun_d.get('outcome') or first_row.get('outcome')
                        raw_state = str(mrun_d.get('state') or ('reported' if mrows else 'queued')).strip().lower()
                        report_valid = (
                            mrun_d.get('report_valid')
                            if isinstance(mrun_d.get('report_valid'), bool)
                            else (True if mrows else None)
                        )
                        outcome_l = str(outcome or '').strip().lower()
                        verdict_val = (
                            'pass' if outcome_l in {'completed', 'succeeded', 'passed', 'pass'}
                            else 'fail' if outcome_l in {'failed', 'fail', 'blocked', 'error'} or raw_state == 'failed'
                            else outcome
                        )
                        metrics_map: dict[str, Any] = {}
                        results_list: list[dict[str, Any]] = []
                        for row in mrows:
                            val = row.get('value')
                            orig_m = str(row.get('original_metric') or '')
                            unif_m = str(row.get('unified_metric') or '')
                            if isinstance(val, (int, float)):
                                if orig_m:
                                    metrics_map.setdefault(orig_m, float(val))
                                if unif_m:
                                    metrics_map.setdefault(unif_m, float(val))
                            results_list.append({
                                'metric': orig_m or unif_m,
                                'unified_metric': unif_m,
                                'value': val,
                                'unit': row.get('unit'),
                                'arm': row.get('arm'),
                                'timing_source': row.get('timing_source'),
                                'boundary': row.get('boundary'),
                                'measurement_status': row.get('measurement_status'),
                            })
                        ts = parse_timestamp(first_row.get('recorded_at') or mrun_d.get('updated_at') or mrun_d.get('created_at'))
                        return {
                            'request_id': req_id,
                            'task_id': mrun_d.get('task_id') or first_row.get('task_id'),
                            'run_id': mrun_d.get('factory_run_id') or first_row.get('factory_run_id') or mrun_d.get('run_id'),
                            'node_id': 'deliver',
                            'candidate_id': mrun_d.get('proposal_id') or mrun_d.get('hypothesis_id'),
                            'package_id': mrun_d.get('package_id'),
                            'release_digest': first_row.get('release_digest') or first_row.get('admitted_release_digest'),
                            'state': raw_state,
                            'message_count': len(mrows),
                            'open_questions': 0,
                            'invalid_count': 0,
                            'ignored_count': 0,
                            'accepted_by': mrun_d.get('target_id') or first_row.get('target_id'),
                            'target_id': mrun_d.get('target_id') or first_row.get('target_id'),
                            'hardware': first_row.get('hardware'),
                            'accepted_profile': first_row.get('target_profile'),
                            'admission_ok': True if (mrows or raw_state == 'reported') else None,
                            'manager_verified': True if report_valid is True else None,
                            'diagnosis_count': 1 if mrun_d.get('diagnosis_request') else 0,
                            'diagnosis_ids': [str(mrun_d['diagnosis_request'])] if isinstance(mrun_d.get('diagnosis_request'), str) else [],
                            'latest_diagnosis_question': None,
                            'advisory_count': 0,
                            'advisories': [],
                            'outcome': str(outcome) if outcome else None,
                            'verdict': verdict_val,
                            'valid': True if (report_valid is True and verdict_val == 'pass') else (False if verdict_val == 'fail' else None),
                            'report_valid': report_valid,
                            'checks_summary': mrun_d.get('summary') if isinstance(mrun_d.get('summary'), str) else None,
                            'report_sha256': mrun_d.get('report_sha256') or first_row.get('report_sha256'),
                            'metrics': metrics_map,
                            'updated_at': ts,
                            'updated_at_iso': iso_utc(ts),
                            'source': 'lab_loop_manager',
                            'custody_available': False,
                            'status': CapabilityStatus.LIVE.value,
                            'admission': None,
                            'package': {
                                'package_id': mrun_d.get('package_id'),
                                'origin': {'task_id': mrun_d.get('task_id') or first_row.get('task_id')},
                                'release_digest': first_row.get('release_digest') or first_row.get('admitted_release_digest'),
                                'contract': {'id': mrun_d.get('contract_id'), 'sha256': mrun_d.get('contract_sha256')},
                                'lab_task': {'purpose': mrun_d.get('purpose'), 'workload': first_row.get('workload')},
                            },
                            'messages': [],
                            'invalid_messages': [],
                            'diagnoses': [],
                            'report': {
                                'schema': 'factory.lab-report/1',
                                'request_id': req_id,
                                'outcome': outcome,
                                'report_valid': report_valid,
                                'target_id': mrun_d.get('target_id') or first_row.get('target_id'),
                                'hardware': first_row.get('hardware'),
                                'results': results_list,
                                'files': first_row.get('supporting_files') or [],
                            },
                            'report_markdown': None,
                        }
                except Exception:  # noqa: BLE001
                    pass
            return None

        thread = _bound_mailbox_thread(req_id, package, messages, invalid)
        summary = self._summarize_thread(
            req_id, package, thread, diagnoses,
            source=source, custody_available=receipt is not None,
        )
        report_body = stored_report
        if receipt is not None:
            summary.update(state='reported', valid=receipt['valid'], verdict=receipt['report']['verdict'],
                           report_sha256=receipt['report_sha256'], metrics=_extract_metrics_from_report(receipt['report']))
        elif terminal_state is not None:
            summary.update(state=terminal_state, valid=None, verdict=None, report_sha256=None, metrics={},
                           updated_at=terminal_at, updated_at_iso=iso_utc(terminal_at))
        elif summary['state'] == 'reported':
            report_body = lab_mailbox.diagnosis_report(thread)['body']
        admission = report_body.get('admission') if isinstance(report_body, dict) else None

        report_markdown = None
        if isinstance(report_body, dict) and isinstance(package, dict):
            try:
                report_markdown = lab_report_markdown.render(report_body, package, stored_files, receipt=receipt)
            except Exception:  # noqa: BLE001
                report_markdown = None

        pkg_obj = package if isinstance(package, dict) else {}
        return {
            **summary,
            'status': status,
            'admission': admission,
            'package': {
                'package_id': pkg_obj.get('package_id'),
                'origin': pkg_obj.get('origin'),
                'release_digest': (pkg_obj.get('release') or {}).get('digest') if isinstance(pkg_obj.get('release'), dict) else None,
                'contract': {
                    'id': (pkg_obj.get('contract') or {}).get('id'),
                    'sha256': (pkg_obj.get('contract') or {}).get('sha256'),
                } if isinstance(pkg_obj.get('contract'), dict) else None,
                'lab_task': pkg_obj.get('lab_task'),
            } if pkg_obj else None,
            'messages': thread['messages'],
            'invalid_messages': thread['invalid'],
            'diagnoses': diagnoses,
            'report': report_body,
            'report_markdown': report_markdown,
        }

    def submit_gateway_experiment(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Dispatch an autonomous Lab experiment via N-Spark Lab Loop Manager ``POST /v1/experiments``."""
        url = self._resolved_url()
        if not url:
            raise BridgeHttpError(503, 'Lab Loop Manager URL (:19220) is not configured')
        if not isinstance(payload, dict):
            raise ValueError('Experiment payload must be a JSON object')
        status, resp = _http_json(
            url, 'POST', '/v1/experiments',
            headers=self._remote_headers(), body=payload, timeout=self.timeout,
        )
        if status >= 400:
            msg = resp.get('error') if isinstance(resp, dict) else f'Lab gateway /v1/experiments failed ({status})'
            raise BridgeHttpError(status, str(msg), payload=resp if isinstance(resp, dict) else None)
        return resp if isinstance(resp, dict) else {'response': resp}

    def retry_gateway_request(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Trigger a Lab Loop Manager retry via ``POST /v1/retries``."""
        url = self._resolved_url()
        if not url:
            raise BridgeHttpError(503, 'Lab Loop Manager URL (:19220) is not configured')
        if not isinstance(payload, dict):
            raise ValueError('Retry payload must be a JSON object')
        status, resp = _http_json(
            url, 'POST', '/v1/retries',
            headers=self._remote_headers(), body=payload, timeout=self.timeout,
        )
        if status >= 400:
            msg = resp.get('error') if isinstance(resp, dict) else f'Lab gateway /v1/retries failed ({status})'
            raise BridgeHttpError(status, str(msg), payload=resp if isinstance(resp, dict) else None)
        return resp if isinstance(resp, dict) else {'response': resp}

    def post_diagnosis_advisory(
        self,
        req_id: str,
        *,
        diagnosis_key: str,
        report_sha256: str,
        advisory: str,
        proposed_fix: str | None = None,
        confidence: Any = None,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        """Post a scoped, non-state-mutating RSI ``diagnosis_advisory`` onto a reported Lab thread."""
        if not SAFE_REF_ID.fullmatch(req_id or '') or '..' in req_id or '/' in req_id or '\\' in req_id:
            raise ValueError('Invalid Lab request ID')
        advisory_body: dict[str, Any] = {
            'diagnosis_key': diagnosis_key,
            'report_sha256': report_sha256,
            'advisory': advisory,
        }
        if proposed_fix is not None:
            advisory_body['proposed_fix'] = proposed_fix
        if confidence is not None:
            advisory_body['confidence'] = confidence
        if run_id is not None:
            advisory_body['run_id'] = run_id

        url = self._resolved_url()
        if url:
            rsi_tok = self._resolved_rsi_token()
            if not rsi_tok:
                raise BridgeHttpError(
                    503,
                    'FACTORY_LAB_RSI_TOKEN is required to post a scoped diagnosis_advisory over Lab HTTP',
                )
            status, resp = _http_json(
                url,
                'POST',
                f'/v1/requests/{req_id}/messages',
                headers={'Authorization': f'Bearer {rsi_tok}'},
                body={'sender': 'rsi', 'type': 'diagnosis_advisory', 'body': advisory_body, 'files': []},
                timeout=self.timeout,
            )
            if status >= 400:
                msg = resp.get('error') if isinstance(resp, dict) else f'Lab diagnosis_advisory failed ({status})'
                raise BridgeHttpError(status, str(msg), payload=resp if isinstance(resp, dict) else None)
            return {'source': 'lab_http', 'message': resp}

        mb_dir = self._resolved_mailbox_dir()
        if mb_dir is not None and mb_dir.is_dir():
            msg = lab_mailbox.Mailbox(mb_dir).post(req_id, 'rsi', 'diagnosis_advisory', advisory_body, [])
            return {'source': 'local_mailbox', 'message': msg}

        raise BridgeHttpError(503, 'No Lab HTTP endpoint or local mailbox directory is configured')

    def export_custody(
        self,
        req_id: str,
        *,
        factory_adapter: FactoryLoopAdapter,
    ) -> dict[str, Any]:
        """Export a verified offline custody bundle via ``lab_report_custody.export_received_report``."""
        if not SAFE_REF_ID.fullmatch(req_id or '') or '..' in req_id or '/' in req_id or '\\' in req_id:
            raise ValueError('Invalid Lab request ID')
        owner = factory_adapter.find_store_for_request(req_id)
        if owner is None:
            raise FileNotFoundError(f'No local Factory store holds report evidence for {req_id}')
        folder, task_id = owner

        custody_root = self._resolved_custody_root()
        custody_root.mkdir(parents=True, exist_ok=True)
        export_id = 'custody-' + uuid.uuid4().hex[:20]
        export_dir = (custody_root / export_id).resolve()
        if export_dir.parent != custody_root:
            raise ValueError('Invalid custody export destination')

        store = Store(folder)
        try:
            mb_spec = self._resolved_url() or self._resolved_mailbox_dir()
            manager = LabManager(store, route='mailbox', mailbox=mb_spec) if mb_spec else LabManager(store, route='mailbox')
            receipt = lab_report_custody.export_received_report(manager, task_id, req_id, export_dir)
        finally:
            store.close()

        archive_path = (custody_root / f'{export_id}.tar.gz').resolve()
        exported_files = sorted(
            p.relative_to(export_dir).as_posix()
            for p in export_dir.rglob('*')
            if p.is_file()
        )
        with tarfile.open(archive_path, 'w:gz') as tar:
            for rel in exported_files:
                tar.add(export_dir / rel, arcname=f'{req_id}/{rel}')

        archive_sha256 = hashlib.sha256(archive_path.read_bytes()).hexdigest()
        return {
            'export_id': export_id,
            'request_id': req_id,
            'task_id': task_id,
            'valid': receipt.get('valid'),
            'state': receipt.get('state'),
            'report_sha256': receipt.get('report_sha256'),
            'archive_sha256': archive_sha256,
            'archive_bytes': archive_path.stat().st_size,
            'files': exported_files,
            'download_url': f'/api/factory/cockpit/lab/custody/{export_id}/download',
        }

    def resolve_custody_archive(self, export_id: str) -> Path:
        if not SAFE_EXPORT_ID.fullmatch(export_id or ''):
            raise ValueError('Invalid custody export ID')
        custody_root = self._resolved_custody_root()
        archive_path = (custody_root / f'{export_id}.tar.gz').resolve()
        if archive_path.parent != custody_root or not archive_path.is_file():
            raise FileNotFoundError(f'Unknown custody export: {export_id}')
        return archive_path


# ---------------------------------------------------------------------------
# Loop 3: Software Factory RSI Bridge Adapter (:19207 HTTP -> view/*.json)
# ---------------------------------------------------------------------------

class RsiBridgeAdapter:
    """Server-side proxy for Loop 3 RSI Cockpit (:19207) with file fallback & token isolation."""

    def __init__(
        self,
        *,
        cockpit_url: str | None = None,
        operator_token: str | None = None,
        operator_token_file: str | Path | None = None,
        operations_dir: str | Path | None = None,
        timeout: float = 4.0,
        control_timeout: float = 18.0,
    ):
        self._explicit_url = cockpit_url
        self._explicit_token = operator_token
        self._explicit_token_file = Path(operator_token_file).expanduser() if operator_token_file else None
        self._explicit_ops_dir = Path(operations_dir).expanduser() if operations_dir else None
        self.timeout = float(timeout)
        self.control_timeout = float(control_timeout)

    def _resolved_url(self) -> str:
        if self._explicit_url is not None:
            return self._explicit_url.strip().rstrip('/')
        return (os.environ.get('RSI_COCKPIT_URL') or 'http://127.0.0.1:19207').strip().rstrip('/')

    def _resolved_token(self) -> str | None:
        if self._explicit_token is not None:
            return self._explicit_token.strip() or None
        tok_file = self._explicit_token_file or (
            Path(os.environ['RSI_OPERATOR_TOKEN_FILE']).expanduser()
            if os.environ.get('RSI_OPERATOR_TOKEN_FILE') else None
        )
        if tok_file is not None:
            try:
                text = tok_file.read_text(encoding='utf-8').strip()
                # Support either raw 64-hex token file or env file containing RSI_OPERATOR_TOKEN=...
                for line in text.splitlines():
                    stripped = line.strip()
                    if stripped.startswith('RSI_OPERATOR_TOKEN='):
                        return stripped.split('=', 1)[1].strip().strip('"\'') or None
                return text or None
            except OSError:
                return None
        return (os.environ.get('RSI_OPERATOR_TOKEN') or '').strip() or None

    def _resolved_ops_dir(self) -> Path | None:
        if self._explicit_ops_dir is not None:
            return self._explicit_ops_dir
        raw = (os.environ.get('RSI_OPERATIONS_DIR') or '').strip()
        return Path(raw).expanduser() if raw else None

    def secrets(self) -> tuple[str, ...]:
        tok = self._resolved_token()
        return (tok,) if tok else ()

    def _summarize_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        orch = payload.get('orchestration') if isinstance(payload.get('orchestration'), dict) else {}
        if not orch and isinstance(payload.get('worker'), dict):
            orch = payload['worker']
        usage = payload.get('usage') if isinstance(payload.get('usage'), dict) else {}
        controller = payload.get('controller') if isinstance(payload.get('controller'), dict) else {}
        allowance = (
            usage.get('allowance')
            if isinstance(usage.get('allowance'), dict) else
            orch.get('allowance')
            if isinstance(orch.get('allowance'), dict) else
            controller.get('allowance')
            if isinstance(controller.get('allowance'), dict) else
            {}
        )
        budget = orch.get('budget') if isinstance(orch.get('budget'), dict) else {}

        op_handoff = payload.get('operatorReportHandoff') if isinstance(payload.get('operatorReportHandoff'), dict) else {}
        pub_handoff = payload.get('reportHandoff') if isinstance(payload.get('reportHandoff'), dict) else {}
        handoffs = (
            payload.get('report_handoffs')
            or orch.get('report_handoffs')
            or op_handoff.get('items')
            or (orch.get('reportHandoff') or {}).get('items')
            or []
        )
        if isinstance(handoffs, dict):
            handoffs = list(handoffs.values())

        diagnoses = payload.get('diagnoses') or orch.get('diagnoses') or payload.get('lab_diagnoses') or []
        if isinstance(diagnoses, dict):
            diagnoses = list(diagnoses.values())
        lab_diag = payload.get('labDiagnosis') if isinstance(payload.get('labDiagnosis'), dict) else {}

        approvals = payload.get('pending_approvals') or orch.get('pending_approvals') or []
        if not approvals and isinstance(payload.get('proposals'), list):
            approvals = [p for p in payload['proposals'] if str(p.get('status') or '').lower() in {'pending', 'awaiting_approval'}]
        pending_obj = orch.get('pending') if isinstance(orch.get('pending'), dict) else None
        if not approvals and pending_obj is not None:
            approvals = [pending_obj]

        devices = payload.get('devices') or payload.get('studio_devices') or []
        if isinstance(devices, dict):
            devices = list(devices.get('devices') or [])

        autonomy = (
            payload.get('autonomy_level')
            or usage.get('level')
            or controller.get('level')
            or orch.get('autonomy_level')
            or orch.get('level')
            or ('A1' if orch.get('started') or orch.get('start') else 'A0')
        )
        mode = payload.get('mode') or orch.get('mode') or 'Manual'

        tokens_total = allowance.get('tokens')
        tokens_used = allowance.get('used') if 'used' in allowance else usage.get('tokens')
        if 'remaining_tokens' in allowance:
            tokens_rem = allowance.get('remaining_tokens')
        elif 'remaining_tokens' in budget:
            tokens_rem = budget.get('remaining_tokens')
        elif isinstance(tokens_total, (int, float)) and isinstance(tokens_used, (int, float)):
            tokens_rem = max(0, int(tokens_total - tokens_used))
        else:
            tokens_rem = tokens_total

        handoff_total = (
            len(handoffs)
            if isinstance(handoffs, list) and handoffs else
            int(pub_handoff.get('total') or 0)
            if isinstance(pub_handoff.get('total'), (int, float)) else
            (len(handoffs) if isinstance(handoffs, list) else int(handoffs or 0))
        )
        diag_total = max(
            len(diagnoses) if isinstance(diagnoses, list) else int(diagnoses or 0),
            int(lab_diag.get('requested') or 0) if isinstance(lab_diag.get('requested'), (int, float)) else 0,
        )
        workers_list = usage.get('workers') if isinstance(usage.get('workers'), list) else []
        active_workers = sum(int(w.get('count') or 0) for w in workers_list if isinstance(w, dict))
        sources = payload.get('sources') if isinstance(payload.get('sources'), dict) else {}
        map_info = payload.get('map') if isinstance(payload.get('map'), dict) else {}
        if not map_info and isinstance(payload.get('factory_map'), dict):
            fm = payload['factory_map']
            map_info = {'files': len(fm.get('files') or []) if isinstance(fm.get('files'), list) else fm.get('files')}

        return {
            'autonomy_level': str(autonomy),
            'mode': str(mode),
            'mode_version': orch.get('modeVersion') or orch.get('mode_version'),
            'orchestration_state': orch.get('state'),
            'started': bool(orch.get('started') or orch.get('start') or payload.get('started')),
            'pending_approvals': len(approvals) if isinstance(approvals, list) else int(approvals or 0),
            'codex_tokens_remaining': tokens_rem,
            'codex_tokens_total': tokens_total,
            'codex_tokens_used': tokens_used,
            'model_calls': usage.get('modelCalls'),
            'active_workers': active_workers,
            'handoff_count': handoff_total,
            'diagnosis_count': diag_total,
            'online_devices': len(devices) if isinstance(devices, list) else 0,
            'polling_observers': int(sources.get('polling') or 0),
            'total_observers': int(sources.get('observers') or 0),
            'monitored_runs': int(sources.get('monitoredRuns') or 0),
            'map_files': map_info.get('files'),
            'report_handoffs': handoffs if isinstance(handoffs, list) else [],
            'diagnoses': diagnoses if isinstance(diagnoses, list) else [],
        }

    def _read_ops_fallback(self, ops_dir: Path) -> dict[str, Any] | None:
        if not ops_dir.is_dir():
            return None
        view_status = _read_json_file(ops_dir / 'view' / 'status.json')
        view_map = _read_json_file(ops_dir / 'view' / 'map.json')
        view_devices = _read_json_file(ops_dir / 'view' / 'studio-devices.json')
        view_sources = _read_json_file(ops_dir / 'view' / 'report-sources.json')
        worker = _read_json_file(ops_dir / 'orchestrator' / 'status.json')
        triage = _read_json_file(ops_dir / 'triage' / 'context.json')
        if all(x is None for x in (view_status, view_map, view_devices, view_sources, worker, triage)):
            return None
        merged: dict[str, Any] = {}
        if isinstance(view_status, dict):
            merged.update(view_status)
        if isinstance(worker, dict):
            merged['orchestration'] = worker
        if isinstance(view_map, dict):
            merged['factory_map'] = view_map
        if view_devices is not None:
            merged['studio_devices'] = view_devices
        if isinstance(view_sources, dict):
            merged['report_sources'] = view_sources
        if isinstance(triage, dict):
            merged['triage'] = triage
        return merged

    def _read_handoff_items(self, ops_dir: Path | None) -> list[dict[str, Any]]:
        """Read verified report handoff items read-only from orchestrator/report-handoff.sqlite."""
        if ops_dir is None:
            return []
        db_file = ops_dir / 'orchestrator' / 'report-handoff.sqlite'
        if not db_file.is_file():
            return []
        items: list[dict[str, Any]] = []
        try:
            con = sqlite3.connect(f'file:{db_file}?mode=ro', uri=True, timeout=1.0)
            try:
                rows = con.execute(
                    'SELECT id, state, changed, details FROM items ORDER BY changed DESC LIMIT 100'
                ).fetchall()
            finally:
                con.close()
        except sqlite3.Error:
            return []

        for row in rows:
            item_id, state_val, changed_val, raw_details = row
            details: dict[str, Any] = {}
            if isinstance(raw_details, str) and raw_details.strip():
                try:
                    parsed = json.loads(raw_details)
                    if isinstance(parsed, dict):
                        details = parsed
                except ValueError:
                    pass
            changed_ts: float | None = None
            if isinstance(changed_val, (int, float)):
                changed_ts = float(changed_val) / 1000.0 if float(changed_val) > 1e11 else float(changed_val)
            else:
                changed_ts = parse_timestamp(changed_val)
            items.append({
                'id': str(item_id),
                'receipt_sha256': str(item_id).split('/', 1)[-1] if '/' in str(item_id) else str(item_id),
                'state': str(state_val or 'observed'),
                'decision': str(state_val or 'observed'),
                'reason': details.get('reason'),
                'updated_at': changed_ts,
                'updated_at_iso': iso_utc(changed_ts),
                'request_id': details.get('request_id'),
                'run_id': details.get('run_id'),
                'task_id': details.get('task_id'),
                'package_id': details.get('package_id'),
                'release_digest': details.get('release_digest'),
                'report_sha256': details.get('report_sha256'),
            })
        return items

    def _read_journal_events(self, ops_dir: Path | None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Read diagnosis requests/results & planner admissions read-only from controller/journal.sqlite."""
        if ops_dir is None:
            return [], []
        db_file = ops_dir / 'controller' / 'journal.sqlite'
        if not db_file.is_file():
            return [], []
        try:
            con = sqlite3.connect(f'file:{db_file}?mode=ro', uri=True, timeout=1.0)
            try:
                rows = con.execute(
                    "SELECT seq, type, payload FROM events "
                    "WHERE type IN ('lab_diagnosis_requested', 'lab_diagnosis_handled', 'orchestration_result', 'planner_factory_activation') "
                    "ORDER BY seq ASC"
                ).fetchall()
            finally:
                con.close()
        except sqlite3.Error:
            return [], []

        by_key: dict[str, dict[str, Any]] = {}
        admissions: list[dict[str, Any]] = []
        for _seq, ev_type, raw_payload in rows:
            try:
                payload = json.loads(raw_payload) if isinstance(raw_payload, str) else {}
            except ValueError:
                continue
            if not isinstance(payload, dict):
                continue

            if ev_type == 'lab_diagnosis_requested':
                key = str(payload.get('key') or payload.get('request_id') or f'seq-{_seq}')
                by_key[key] = {
                    'diagnosis_key': key,
                    'status': 'requested',
                    'request_id': payload.get('request_id'),
                    'run_id': payload.get('run_id'),
                    'report_sha256': payload.get('report_sha256'),
                    'task_id': payload.get('task_id'),
                    'summary': str(payload.get('question') or 'Lab diagnosis requested')[:280],
                    'at': payload.get('at'),
                    'updated_at': parse_timestamp(payload.get('at')),
                }
            elif ev_type in {'lab_diagnosis_handled', 'orchestration_result'}:
                key = str(payload.get('key') or '')
                msg = str(payload.get('message') or payload.get('finding') or '')
                if key and key in by_key:
                    by_key[key]['status'] = 'completed'
                    if msg:
                        by_key[key]['summary'] = msg[:280]
                    if payload.get('at'):
                        by_key[key]['at'] = payload.get('at')
                        by_key[key]['updated_at'] = parse_timestamp(payload.get('at'))
                elif key:
                    by_key[key] = {
                        'diagnosis_key': key,
                        'status': 'completed',
                        'request_id': payload.get('request_id'),
                        'run_id': payload.get('run_id'),
                        'report_sha256': payload.get('report_sha256'),
                        'task_id': payload.get('task_id'),
                        'summary': (msg or 'RSI diagnosis completed')[:280],
                        'at': payload.get('at'),
                        'updated_at': parse_timestamp(payload.get('at')),
                    }
            elif ev_type == 'planner_factory_activation' and payload.get('action') == 'admit':
                ev = payload.get('evidence') if isinstance(payload.get('evidence'), dict) else {}
                admissions.append({
                    'action': 'admit',
                    'version': str(ev.get('candidate_sha256') or payload.get('version') or ''),
                    'attempt_id': ev.get('attempt_id'),
                    'workload': ev.get('workload') or payload.get('workload'),
                })

        diagnoses = list(reversed(list(by_key.values())))
        return diagnoses, admissions

    @staticmethod
    def _extract_diagnoses_from_status(payload: dict[str, Any]) -> list[dict[str, Any]]:
        """Extract public diagnosis & planner-admission timeline events from :19207 status.json."""
        entries: list[dict[str, Any]] = []
        for adm in payload.get('plannerAdmissions') or []:
            if not isinstance(adm, dict):
                continue
            entries.append({
                'diagnosis_key': f"planner-admission/{str(adm.get('version') or '')[:12]}",
                'status': 'admitted',
                'task_id': adm.get('workload'),
                'summary': f"Admitted RSI planner gen {adm.get('generation', 1)} ({str(adm.get('version') or '')[:12]})",
                'receipt_sha256': adm.get('receipt'),
            })
        orch = payload.get('orchestration') if isinstance(payload.get('orchestration'), dict) else {}
        for idx, entry in enumerate(orch.get('logs') or []):
            if not isinstance(entry, dict):
                continue
            msg = str(entry.get('message') or '')
            if 'diagnos' not in msg.lower() and str(entry.get('stage') or '').lower() not in {'promote', 'change', 'critic'}:
                continue
            entries.append({
                'diagnosis_key': str(entry.get('id') or f'rsi-log-{idx}'),
                'status': str(entry.get('level') or entry.get('stage') or 'recorded').lower(),
                'summary': msg,
                'at': entry.get('at'),
                'updated_at': parse_timestamp(entry.get('at')),
            })
        return entries

    def get_status(self) -> dict[str, Any]:
        url = self._resolved_url()
        token = self._resolved_token()
        ops_dir = self._resolved_ops_dir()
        degraded_reason: str | None = None

        if url:
            headers = {'X-RSI-Operator': token} if token else {}
            try:
                code, body = _http_json(url, 'GET', '/status.json', headers=headers, timeout=self.timeout)
                if code == 200 and isinstance(body, dict):
                    summary = self._summarize_payload(body)
                    handoffs = summary['report_handoffs'] or self._read_handoff_items(ops_dir)
                    journal_diags, journal_admissions = self._read_journal_events(ops_dir)
                    status_diags = summary['diagnoses'] or self._extract_diagnoses_from_status(body)
                    seen_dkeys: set[str] = set()
                    diagnoses: list[dict[str, Any]] = []
                    for dg in (*journal_diags, *status_diags):
                        dkey = str(dg.get('diagnosis_key') or dg.get('key') or '')
                        if dkey and dkey in seen_dkeys:
                            continue
                        if dkey:
                            seen_dkeys.add(dkey)
                        diagnoses.append(dg)
                    summary_meta = {k: v for k, v in summary.items() if k not in {'report_handoffs', 'diagnoses'}}
                    if handoffs and not summary_meta.get('handoff_count'):
                        summary_meta['handoff_count'] = len(handoffs)
                    return public_cockpit_value(
                        {
                            'status': CapabilityStatus.LIVE.value,
                            'source': 'rsi_cockpit_http',
                            'degraded_reason': None,
                            'operator_configured': bool(token),
                            'summary': summary_meta,
                            'report_handoffs': handoffs,
                            'diagnoses': diagnoses,
                            'admissions': journal_admissions,
                            'raw_status': body,
                        },
                        extra_secrets=self.secrets(),
                    )
                degraded_reason = f'RSI cockpit returned HTTP {code}'
            except Exception as exc:  # noqa: BLE001
                degraded_reason = f'RSI cockpit unreachable: {type(exc).__name__}'

        if ops_dir is not None:
            fallback_data = self._read_ops_fallback(ops_dir)
            if fallback_data is not None:
                summary = self._summarize_payload(fallback_data)
                handoffs = summary['report_handoffs'] or self._read_handoff_items(ops_dir)
                journal_diags, journal_admissions = self._read_journal_events(ops_dir)
                status_diags = summary['diagnoses'] or self._extract_diagnoses_from_status(fallback_data)
                seen_dkeys2: set[str] = set()
                diagnoses = []
                for dg in (*journal_diags, *status_diags):
                    dkey = str(dg.get('diagnosis_key') or dg.get('key') or '')
                    if dkey and dkey in seen_dkeys2:
                        continue
                    if dkey:
                        seen_dkeys2.add(dkey)
                    diagnoses.append(dg)
                return public_cockpit_value(
                    {
                        'status': CapabilityStatus.DEGRADED_FILE_FALLBACK.value,
                        'source': 'rsi_operations_dir',
                        'degraded_reason': degraded_reason or 'RSI HTTP offline; reading local view/*.json snapshots.',
                        'operator_configured': bool(token),
                        'summary': {k: v for k, v in summary.items() if k not in {'report_handoffs', 'diagnoses'}},
                        'report_handoffs': handoffs,
                        'diagnoses': diagnoses,
                        'admissions': journal_admissions,
                        'raw_status': fallback_data,
                    },
                    extra_secrets=self.secrets(),
                )

        return public_cockpit_value(
            {
                'status': CapabilityStatus.DEGRADED_OFFLINE.value,
                'source': 'none',
                'degraded_reason': degraded_reason or 'RSI cockpit service is offline and RSI_OPERATIONS_DIR is not available.',
                'operator_configured': bool(token),
                'summary': {
                    'autonomy_level': 'A0',
                    'mode': 'Manual',
                    'started': False,
                    'pending_approvals': 0,
                    'codex_tokens_remaining': None,
                    'handoff_count': 0,
                    'diagnosis_count': 0,
                    'online_devices': 0,
                },
                'report_handoffs': [],
                'diagnoses': [],
                'raw_status': None,
            },
            extra_secrets=self.secrets(),
        )

    def get_run_evidence(self, run_id: str) -> dict[str, Any]:
        if not RSI_RUN_ID.fullmatch(run_id or '') or '..' in run_id or '/' in run_id or '\\' in run_id:
            raise BridgeHttpError(400, 'Invalid RSI run_id')

        url = self._resolved_url()
        token = self._resolved_token()
        if url:
            headers = {'X-RSI-Operator': token} if token else {}
            try:
                code, body = _http_json(
                    url, 'GET', f'/operator/run-evidence/{run_id}',
                    headers=headers, timeout=self.timeout,
                )
                if code == 200:
                    return public_cockpit_value(
                        {
                            'status': CapabilityStatus.LIVE.value,
                            'source': 'rsi_cockpit_http',
                            'run_id': run_id,
                            'evidence': body,
                        },
                        extra_secrets=self.secrets(),
                    )
                if code in {403, 404, 503}:
                    err_msg = body.get('error') if isinstance(body, dict) else f'RSI returned HTTP {code}'
                    raise BridgeHttpError(code, str(err_msg or f'RSI returned HTTP {code}'))
            except BridgeHttpError:
                raise
            except Exception:  # noqa: BLE001
                pass

        ops_dir = self._resolved_ops_dir()
        if ops_dir is not None:
            sessions_dir = (ops_dir / 'sessions').resolve()
            if sessions_dir.is_dir():
                candidate = (sessions_dir / f'{run_id}.jsonl').resolve()
                if candidate.parent == sessions_dir and candidate.is_file():
                    entries = []
                    for line in candidate.read_text(encoding='utf-8', errors='replace').splitlines():
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            entries.append(json.loads(line))
                        except ValueError:
                            entries.append({'raw': line})
                    return public_cockpit_value(
                        {
                            'status': CapabilityStatus.DEGRADED_FILE_FALLBACK.value,
                            'source': 'rsi_sessions_jsonl',
                            'run_id': run_id,
                            'evidence': {'entries': entries},
                        },
                        extra_secrets=self.secrets(),
                    )

        raise BridgeHttpError(404, f'No RSI run evidence found for {run_id}')

    def post_orchestration(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise BridgeHttpError(400, 'Expected a JSON object for RSI orchestration')
        action = payload.get('action')
        if action not in ALLOWED_ORCHESTRATION_ACTIONS:
            raise BridgeHttpError(400, f'Unsupported RSI orchestration action: {action!r}')

        token = self._resolved_token()
        if not token:
            raise BridgeHttpError(403, 'RSI operator token is not configured on the Studio server.')

        url = self._resolved_url()
        if not url:
            raise BridgeHttpError(503, 'RSI_COCKPIT_URL is not configured.')

        parsed = urlsplit(url)
        origin = f'{parsed.scheme}://{parsed.netloc}'
        headers = {
            'X-RSI-Operator': token,
            'Origin': origin,
        }
        try:
            code, body = _http_json(
                url, 'POST', '/operator/orchestration',
                headers=headers, body=payload, timeout=self.control_timeout,
            )
        except Exception as exc:  # noqa: BLE001
            raise BridgeHttpError(503, f'RSI cockpit unreachable: {type(exc).__name__}') from None

        clean_body = public_cockpit_value(body, extra_secrets=self.secrets())
        if code != 200:
            err_msg = clean_body.get('error') if isinstance(clean_body, dict) else f'RSI orchestration failed ({code})'
            raise BridgeHttpError(code, str(err_msg or f'RSI orchestration failed ({code})'), payload=clean_body if isinstance(clean_body, dict) else None)
        return public_cockpit_value(
            {'ok': True, 'action': action, 'upstream': clean_body},
            extra_secrets=self.secrets(),
        )


# ---------------------------------------------------------------------------
# Continuous Run (N-Iteration Sequential Hill-Climb) Controller (Issue #258)
# ---------------------------------------------------------------------------

class ContinuousRunController:
    """Manages sequential K-iteration optimization campaigns with parent_winner='latest' carryover
    and graceful Stop-After-Current-Run halting (never corrupts the active iteration).
    """

    def __init__(
        self,
        *,
        factory_adapter: FactoryLoopAdapter | None = None,
        iteration_runner: Callable[[dict[str, Any], int, dict[str, Any]], dict[str, Any]] | None = None,
        wave_executor: Any = None,
    ):
        if factory_adapter is None and wave_executor is not None:
            factory_adapter = FactoryLoopAdapter(extra_store_dirs=[wave_executor.root])
        self._factory = factory_adapter
        self._iteration_runner = iteration_runner
        self._wave_executor = wave_executor
        self.release_campaigns = None
        self._lock = threading.RLock()
        self._campaigns: dict[str, dict[str, Any]] = {}
        self._order: list[str] = []
        self._active_id: str | None = None
        self._threads: dict[str, threading.Thread] = {}
        self._history: dict[str, attempts.CampaignHistory] = {}

    def _save_campaign(self, campaign, *, stopping=False):
        history = self._history.get(campaign['campaign_id'])
        if history is None:
            return True
        try:
            history.save(campaign)
            return True
        except (OSError, ValueError):
            # Do not dispatch or advance if we can no longer record custody of this run.
            failure = attempts.diagnostic('history_unavailable', 'setup')
            if stopping:
                # The worker still owns the current attempt. Its final save will retry the write.
                return False
            campaign.update(status='failed', error=failure['reason'])
            current = campaign['iterations'][max(1, campaign['current_iteration']) - 1]
            if current['status'] == 'running':
                current.update(status='failed', finished_at=time.time(), note=failure['reason'])
                campaign['wave_attempts'][-1].update(failure, status='incomplete', terminal=False,
                                                     finished_at=current['finished_at'])
            return False

    def _default_run_iteration(self, campaign: dict[str, Any], iter_idx: int, spec: dict[str, Any]) -> dict[str, Any]:
        """Default iteration executor when no live WaveExecutor command is active.

        Never fakes ``status='completed'`` when ``wave_executor`` is ``None``:
        - Explicit mock tests (``FACTORY_CONTINUOUS_RUN_MOCK=1`` or ``FACTORY_CONTINUOUS_RUN_EXECUTOR=mock``
          with a ``wave_executor``) record an explicit mock completion.
        - Intent-only mode with a wired ``intent_service`` invokes real ``intent_svc.start_async``.
        - Otherwise fails explicitly with actionable ``wave_executor_not_configured`` diagnostic.
        """
        mock_opted_in = (
            self._wave_executor is not None
            and (
                os.environ.get('FACTORY_CONTINUOUS_RUN_MOCK', '').strip().lower() in {'1', 'true', 'yes'}
                or os.environ.get('FACTORY_CONTINUOUS_RUN_EXECUTOR', '').strip().lower() in {'off', 'mock', '0'}
            )
        )
        if mock_opted_in:
            return {
                'status': 'completed',
                'mock': True,
                'intent_id': f"{campaign['campaign_id']}-mock-iter-{iter_idx}",
                'note': (
                    f"Mock iteration {iter_idx}/{campaign['iterations_k']} completed "
                    f"(FACTORY_CONTINUOUS_RUN_MOCK; deliveries={spec['deliveries_per_run']})"
                ),
            }

        intent_svc = getattr(self._factory, 'intent_service', None) if self._factory is not None else None
        intent_only = bool(
            campaign.get('intent_only')
            or spec.get('intent_only')
            or os.environ.get('FACTORY_CONTINUOUS_RUN_MODE', '').strip().lower() == 'intent_only'
        )
        if intent_only and intent_svc is not None and callable(getattr(intent_svc, 'start_async', None)):
            intent_payload: dict[str, Any] = {
                'text': spec['prompt'],
                'max_deliveries': spec['deliveries_per_run'],
                'dimension_shape': spec['dimension_shape'],
            }
            target_val = str(spec.get('target_profile') or '').strip()
            if target_val:
                intent_payload['target'] = target_val

            async def _dispatch_intent() -> tuple[dict[str, Any], dict[str, Any] | None]:
                started = await intent_svc.start_async(intent_payload)
                started_dict = started if isinstance(started, dict) else {}
                iid = str(started_dict.get('id') or started_dict.get('intent_id') or '').strip() or None
                active_map = getattr(intent_svc, 'active', None)
                task = active_map.get(iid) if (iid and isinstance(active_map, dict)) else None
                if task is not None and hasattr(task, '__await__'):
                    await task
                detail_doc = None
                if iid and callable(getattr(intent_svc, 'detail', None)):
                    try:
                        detail_doc = intent_svc.detail(iid)
                    except Exception:  # noqa: BLE001
                        detail_doc = None
                return started_dict, detail_doc

            try:
                started_doc, detail_doc = asyncio.run(_dispatch_intent())
            except Exception as exc:  # noqa: BLE001
                return {
                    'status': 'failed',
                    'error_id': 'intent_dispatch_failed',
                    'error': f'intent_dispatch_failed: Studio intent_service.start_async failed ({type(exc).__name__}: {exc})',
                    'note': f'Intent-only dispatch failed ({type(exc).__name__}).',
                }

            dispatched_intent_id = str(started_doc.get('id') or started_doc.get('intent_id') or '').strip() or None
            if not dispatched_intent_id:
                return {
                    'status': 'failed',
                    'error_id': 'intent_dispatch_failed',
                    'error': 'intent_dispatch_failed: Studio intent_service.start_async returned no intent run ID.',
                    'note': 'Intent-only dispatch returned no intent run ID.',
                }
            if isinstance(detail_doc, dict):
                st_block = detail_doc.get('status') if isinstance(detail_doc.get('status'), dict) else detail_doc
                state = str(st_block.get('state') or '').strip().lower()
                if state in {'failed', 'rejected', 'clarification_required', 'cancelled'}:
                    err_msg = str(st_block.get('error') or f'Intent run ended in state {state}')
                    return {
                        'status': 'failed',
                        'error_id': 'intent_clarification_required' if state == 'clarification_required' else 'intent_failed',
                        'intent_id': dispatched_intent_id,
                        'error': err_msg,
                        'note': err_msg[:240],
                    }
            return {
                'status': 'completed',
                'intent_id': dispatched_intent_id,
                'note': f'Dispatched intent-only compilation via intent_service.start_async ({dispatched_intent_id}).',
            }

        return {
            'status': 'failed',
            'error_id': 'wave_executor_not_configured',
            'error': (
                'wave_executor_not_configured: No managed WaveExecutor is configured for this Cockpit instance. '
                'Start Cockpit with --allow-writes and configure FACTORY_CONTINUOUS_RUN_ROOT / '
                'FACTORY_CONTINUOUS_RUN_EXECUTOR, or pass intent_only=true when Studio intent_service is wired.'
            ),
            'note': (
                'wave_executor_not_configured: Configure a managed WaveExecutor (--allow-writes) '
                'or run with intent_only=true on a wired Studio intent_service.'
            ),
        }

    def start_campaign(self, payload: dict[str, Any], *, release_gate=None, fresh=False) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError('Continuous run payload must be a JSON object')
        if fresh:
            from . import fresh_bluezone

            if release_gate or self._wave_executor is None or self._iteration_runner is not None:
                raise ValueError('The managed Fresh Bluezone executor is unavailable')
            payload = fresh_bluezone.request(payload)
        if resume_id := payload.get('resume_campaign_id'):
            return self._resume_campaign(resume_id)
        prompt = str(payload.get('prompt') or payload.get('requirement') or '').strip()
        if not prompt:
            raise ValueError('A plain-English optimization prompt is required')
        try:
            iterations_k = int(payload.get('iterations_k', 8))
        except (TypeError, ValueError):
            raise ValueError('iterations_k must be an integer between 1 and 20') from None
        if iterations_k < 1 or iterations_k > 20:
            raise ValueError('iterations_k must be between 1 and 20')

        raw_deliveries = payload.get('deliveries_per_run', 32)
        if isinstance(raw_deliveries, bool) or isinstance(raw_deliveries, float):
            raise ValueError('deliveries_per_run must be an integer between 1 and 4096')
        try:
            deliveries_per_run = int(raw_deliveries)
        except (TypeError, ValueError):
            raise ValueError('deliveries_per_run must be an integer between 1 and 4096') from None
        if deliveries_per_run < 1 or deliveries_per_run > 4096:
            raise ValueError('deliveries_per_run must be between 1 and 4096')

        target_profile = str(payload.get('target_profile') or 'bluezone-sm89').strip() or 'bluezone-sm89'
        raw_shape = payload.get('dimension_shape')
        if raw_shape is None or (isinstance(raw_shape, str) and not raw_shape.strip()):
            dimension_shape: Any = 'auto'
        elif isinstance(raw_shape, str):
            cleaned_shape = raw_shape.strip()
            dimension_shape = 'auto' if cleaned_shape.lower() == 'auto' else cleaned_shape
        else:
            dimension_shape = raw_shape
        from .variant_matrix import parse_dimension_spec
        parse_dimension_spec(dimension_shape)
        from .kernel_profile import policy
        profile_options = {key: payload[key] for key in ('kernel_profile', 'profile_tier', 'finalists', 'strict')
                           if key in payload}
        profiling = policy(profile_options)
        if profiling and target_profile != 'bluezone-sm89':
            raise ValueError('GPU diagnostics require bluezone-sm89')
        carry_over_best = bool(payload.get('carry_over_best', True))
        raw_init_parent = payload.get('initial_parent_winner') or payload.get('parent_winner')
        initial_parent = str(raw_init_parent).strip() if raw_init_parent else None

        weight_quant = validate_weight_quant(payload.get('weight_quant'))
        kv_cache = validate_kv_cache(payload.get('kv_cache'))
        intent_only = bool(payload.get('intent_only', False))

        raw_model_id = str(payload.get('model_id') or '').strip()
        model_id: str | None = raw_model_id or None
        raw_pack_id = str(payload.get('pack_id') or '').strip()
        pack_id: str | None = raw_pack_id or None
        raw_model_path = str(payload.get('model_path') or '').strip()
        model_path: str | None = raw_model_path or None
        if model_id and len(model_id) > 160:
            raise ValueError('model_id is too long')
        if pack_id and len(pack_id) > 160:
            raise ValueError('pack_id is too long')
        if model_path and len(model_path) > 512:
            raise ValueError('model_path is too long')

        now = time.time()
        campaign_id = f"crun-{uuid.uuid4().hex[:12]}"
        if release_gate:
            from .release_gate.contract import SHAPE, GateError, campaign_id as release_id, validate_submission
            validate_submission(payload)
            dimension_shape = dict(SHAPE)
            if self.release_campaigns is None:
                raise GateError('pending', 'release_cockpit_unconfigured')
            campaign_id = release_id(release_gate['m2_sha'])
        iterations: list[dict[str, Any]] = []
        for idx in range(1, iterations_k + 1):
            pw = initial_parent if idx == 1 else ('latest' if carry_over_best else initial_parent)
            iterations.append({
                'iteration': idx,
                'status': 'pending',
                'parent_winner': pw,
                'resolved_parent_winner': initial_parent if idx == 1 else None,
                'deliveries_budget': deliveries_per_run,
                'intent_id': None,
                'best_candidate_id': None,
                'best_decode_tok_s': None,
                'wave_id': None,
                'started_at': None,
                'finished_at': None,
                'note': '',
            })

        display_title = format_display_title(
            model=model_id or pack_id,
            target=target_profile,
            goal=prompt,
            fallback_id=campaign_id,
            kind='Campaign',
        )
        campaign: dict[str, Any] = {
            'schema': 'factory.continuous-run/1',
            'campaign_id': campaign_id,
            'display_title': display_title,
            'historical': False,
            'root_scope': 'live',
            'prompt': prompt,
            'target_profile': target_profile,
            'dimension_shape': dimension_shape,
            'iterations_k': iterations_k,
            'deliveries_per_run': deliveries_per_run,
            'total_deliveries_budget': iterations_k * deliveries_per_run,
            **({'weight_quant': weight_quant} if weight_quant else {}),
            **({'kv_cache': kv_cache} if kv_cache else {}),
            **({'model_id': model_id} if model_id else {}),
            **({'pack_id': pack_id} if pack_id else {}),
            **({'model_path': model_path} if model_path else {}),
            **({'intent_only': True} if intent_only else {}),
            **({'profiling': profiling or {'profile_tier': 'off'}} if profile_options else {}),
            'carry_over_best': carry_over_best,
            'initial_parent_winner': initial_parent,
            'status': 'running',
            'current_iteration': 1,
            'wave_id': None,
            'best_tok_s': None,
            'report_sha256': None,
            'error': None,
            'completed_iterations': 0,
            'stop_after_current': False,
            'created_at': now,
            'created_at_iso': iso_utc(now),
            'updated_at': now,
            'updated_at_iso': iso_utc(now),
            'iterations': iterations,
        }

        command = (self._wave_executor.command_for(target_profile)
                   if self._wave_executor is not None and self._iteration_runner is None else None)
        if fresh:
            if command != [sys.executable, '-m', 'jiuwenswarm.factory.gui_wave_executor']:
                raise ValueError('Fresh Bluezone needs the built-in managed executor')
            campaign.update(weight_quant=payload['weight_quant'], kv_cache=payload['kv_cache'])
        if release_gate:
            if command != [sys.executable, '-m', 'jiuwenswarm.factory.gui_wave_executor']:
                raise GateError('pending', 'managed_executor_unavailable')
            campaign['release_gate'] = release_gate
            if previous := self.release_campaigns.read(release_gate['m2_sha']):
                return previous
        campaign['execution_mode'] = 'live' if command else 'declarative'
        with self._lock:
            if self._active_id and self._active_id in self._campaigns:
                active = self._campaigns[self._active_id]
                if active.get('status') in {'running', 'stopping_after_current'}:
                    raise ValueError(f"Continuous run {self._active_id} is already running; stop it before starting another.")
            if fresh:
                campaign[fresh_bluezone.MODE] = fresh_bluezone.preflight(self._wave_executor.root).identity
            claim = self.release_campaigns.claim() if release_gate else None
            if claim is not None:
                claim.__enter__()
                try:
                    path = self.release_campaigns.path(release_gate['m2_sha'])
                    if path.is_file():
                        from .release_gate.contract import read_object
                        previous = read_object(path)
                        claim.__exit__(None, None, None)
                        return previous
                    from .release_gate.campaigns import lease
                    with lease(self.release_campaigns.wave_root / '.gui-wave.lock'):
                        if (self.release_campaigns.wave_root / f'gui-wave-{campaign_id}-iter1').exists():
                            raise GateError('failed', 'campaign_identity_collision')
                    self.release_campaigns.save(campaign)
                except BaseException:
                    claim.__exit__(*sys.exc_info())
                    raise
            elif command:
                self._history[campaign_id] = attempts.CampaignHistory(self._wave_executor.root, campaign_id)
            self._campaigns[campaign_id] = campaign
            self._order.append(campaign_id)
            if len(self._order) > 16:
                evict = self._order.pop(0)
                if evict != campaign_id:
                    self._campaigns.pop(evict, None)
                    self._threads.pop(evict, None)
                    self._history.pop(evict, None)
            self._active_id = campaign_id
            thread = threading.Thread(
                target=self._run_claimed_campaign,
                args=(campaign_id, command, claim),
                name=f'cockpit-{campaign_id}',
                daemon=True,
            )
            self._threads[campaign_id] = thread
            try:
                thread.start()
            except BaseException:
                if claim is not None:
                    claim.__exit__(*sys.exc_info())
                raise
            return self._snapshot_campaign(campaign)

    def _resume_campaign(self, campaign_id):
        with self._lock:
            campaign = self._campaigns.get(campaign_id)
            if not campaign or campaign.get('status') != 'awaiting_lifecycle':
                raise ValueError('Only a campaign awaiting lifecycle eligibility can be resumed')
            active = self._campaigns.get(self._active_id) or {}
            if active.get('status') in {'running', 'stopping_after_current'}:
                raise ValueError('Another continuous run is already active')
            command = self._wave_executor.command_for(campaign['target_profile'])
            if not command:
                raise ValueError('A managed wave executor is required to resume the campaign')
            index = campaign['current_iteration']
            latest = next((item['best_candidate_id'] for item in reversed(campaign['iterations'][:index - 1])
                           if item.get('best_candidate_id')), None)
            campaign['status'] = 'running'
            self._active_id = campaign_id
            thread = threading.Thread(target=self._run_claimed_campaign, args=(campaign_id, command, None, index, latest),
                                      name=f'cockpit-{campaign_id}', daemon=True)
            self._threads[campaign_id] = thread
            thread.start()
            return self._snapshot_campaign(campaign)

    def _run_claimed_campaign(self, campaign_id, command, claim, start=1, latest_winner=None):
        try:
            self._execute_campaign(campaign_id, command, start, latest_winner)
        except Exception as exc:  # noqa: BLE001
            # Setup and receipt processing can fail outside the worker call.
            with self._lock:
                campaign = self._campaigns[campaign_id]
                now = time.time()
                iteration = campaign['iterations'][max(1, campaign['current_iteration']) - 1]
                error = (attempts.record_exception(campaign, exc, now) if command
                         else sanitize(str(exc))[:240] or type(exc).__name__)
                iteration.update(status='failed', note=error, finished_at=now)
                campaign.update(status='failed', error=error, updated_at=now, updated_at_iso=iso_utc(now))
                self._save_campaign(campaign)
        finally:
            if claim is not None:
                try:
                    with self._lock:
                        self.release_campaigns.save(self._campaigns[campaign_id])
                finally:
                    claim.__exit__(None, None, None)

    def _execute_campaign(self, campaign_id: str, command: list[str] | None = None,
                          start: int = 1, latest_winner: str | None = None) -> None:
        runner = self._iteration_runner or self._default_run_iteration
        for idx in range(start, 21):
            with self._lock:
                camp = self._campaigns.get(campaign_id)
                if camp is None or idx > camp['iterations_k']:
                    break
                if idx > 1 and camp['stop_after_current']:
                    for rem in camp['iterations'][idx - 1:]:
                        if rem['status'] == 'pending':
                            rem['status'] = 'skipped'
                            rem['note'] = 'Halted cleanly via Stop After Current Run'
                    camp['status'] = 'stopped_gracefully'
                    camp['updated_at'] = time.time()
                    camp['updated_at_iso'] = iso_utc(camp['updated_at'])
                    self._save_campaign(camp)
                    return

                it = camp['iterations'][idx - 1]
                resuming = it['status'] == 'awaiting_lifecycle'
                parent_token = camp['initial_parent_winner'] if idx == 1 else ('latest' if camp['carry_over_best'] else camp['initial_parent_winner'])
                resolved_parent = camp['initial_parent_winner'] if idx == 1 else (latest_winner or 'latest' if camp['carry_over_best'] else camp['initial_parent_winner'])
                it['status'] = 'running'
                it['parent_winner'] = parent_token
                it['resolved_parent_winner'] = resolved_parent
                now = time.time()
                if not resuming:
                    it['started_at'] = now
                else:
                    it['note'] = ''
                    it.pop('lifecycle_blockers', None)
                    it.pop('plan_id', None)
                camp['current_iteration'] = idx
                if command:
                    from .gui_wave_executor import wave_id
                    camp['wave_id'] = it['wave_id'] = wave_id(campaign_id, idx)
                camp['updated_at'] = now
                camp['updated_at_iso'] = iso_utc(camp['updated_at'])
                spec = {
                    'iteration': idx,
                    'iterations_k': camp['iterations_k'],
                    'prompt': camp['prompt'],
                    'target_profile': camp['target_profile'],
                    'dimension_shape': camp['dimension_shape'],
                    'deliveries_per_run': camp['deliveries_per_run'],
                    **({'weight_quant': camp['weight_quant']} if camp.get('weight_quant') else {}),
                    **({'kv_cache': camp['kv_cache']} if camp.get('kv_cache') else {}),
                    **({'model_id': camp['model_id']} if camp.get('model_id') else {}),
                    **({'pack_id': camp['pack_id']} if camp.get('pack_id') else {}),
                    **({'model_path': camp['model_path']} if camp.get('model_path') else {}),
                    **({'intent_only': True} if camp.get('intent_only') else {}),
                    **({'profiling': camp['profiling']} if camp.get('profiling') else {}),
                    'parent_winner': parent_token,
                    'resolved_parent_winner': resolved_parent,
                }
                if command:
                    if resuming:
                        # The retained plan pins the entire request, including the original attempt ID.
                        attempt = camp['wave_attempts'][-1]
                        attempt['status'] = 'running'
                    else:
                        attempt = attempts.begin(camp, it)
                    spec['attempt_id'] = attempt['attempt_id']
                    if not self._save_campaign(camp):
                        return
                if camp.get('release_gate'):
                    spec['release_gate'] = camp['release_gate']
                    self.release_campaigns.save(camp)
                from .fresh_bluezone import MODE
                if MODE in camp:
                    spec.update({MODE: camp[MODE], 'weight_quant': camp['weight_quant'], 'kv_cache': camp['kv_cache']})
                camp_copy = self._snapshot_campaign(camp)

            failed_error_id: str | None = None
            try:
                outcome = (self._wave_executor.run(camp_copy, idx, spec, command)
                           if command else runner(camp_copy, idx, spec)) or {}
                if outcome.get('status') == 'failed':
                    failed_error_id = str(outcome.get('error_id') or '').strip() or None
                    raise RuntimeError(outcome.get('error') or outcome.get('note') or 'Wave failed')
                if camp_copy.get('release_gate'):
                    from .release_gate.contract import GateError
                    from .release_gate.evidence import release_receipt

                    identity = camp_copy['release_gate']
                    evidence = outcome.get('release_evidence') or {}
                    if (outcome.get('status') != 'completed' or outcome.get('wave_id') != camp_copy['wave_id']
                            or evidence.get('identity') != identity):
                        raise GateError('failed', 'live_campaign_completion_missing')
                    release_receipt(evidence, identity['m2_sha'])
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    camp = self._campaigns.get(campaign_id)
                    if camp is not None:
                        it = camp['iterations'][idx - 1]
                        it['status'] = 'failed'
                        it['finished_at'] = time.time()
                        if command:
                            it['note'] = attempts.record_exception(camp, exc, it['finished_at'])
                        else:
                            it['note'] = sanitize(str(exc))[:240]
                        camp['error'] = it['note']
                        if failed_error_id:
                            camp['error_id'] = failed_error_id
                        if camp.get('release_gate'):
                            from .release_gate.contract import GateError
                            camp['release_error'] = exc.reason if isinstance(exc, GateError) else 'wave_failed'
                        camp['status'] = 'failed'
                        camp['updated_at'] = it['finished_at']
                        camp['updated_at_iso'] = iso_utc(camp['updated_at'])
                        self._save_campaign(camp)
                return

            with self._lock:
                camp = self._campaigns.get(campaign_id)
                if camp is None:
                    return
                it = camp['iterations'][idx - 1]
                it['status'] = str(outcome.get('status') or 'completed')
                if it['status'] == 'awaiting_lifecycle':
                    it['note'] = 'Waiting for an eligible release' if command else str(outcome['note'])[:240]
                    it['lifecycle_blockers'] = outcome['lifecycle_blockers']
                    it['plan_id'] = outcome['plan_id']
                    camp['status'] = 'awaiting_lifecycle'
                    camp['updated_at'] = time.time()
                    camp['updated_at_iso'] = iso_utc(camp['updated_at'])
                    if command:
                        attempt.update(status='awaiting_lifecycle', stage='planner')
                        self._save_campaign(camp)
                    return
                it['intent_id'] = outcome.get('intent_id') or it['intent_id']
                it['best_candidate_id'] = outcome.get('best_candidate_id') or it['best_candidate_id']
                if outcome.get('wave_id'):
                    camp['wave_id'] = it['wave_id'] = outcome['wave_id']
                if outcome.get('report_sha256'):
                    camp['report_sha256'] = it['report_sha256'] = outcome['report_sha256']
                if outcome.get('best_decode_tok_s') is not None:
                    speed = it['best_decode_tok_s'] = outcome['best_decode_tok_s']
                    if camp['best_tok_s'] is None or speed > camp['best_tok_s']:
                        camp['best_tok_s'] = speed
                if not command:
                    it['note'] = str(outcome.get('note') or it['note'])[:240]
                it['finished_at'] = time.time()
                if command:
                    attempt.update(status='completed', terminal=True, stage='lab', finished_at=it['finished_at'])
                if it['best_candidate_id']:
                    latest_winner = str(it['best_candidate_id'])
                camp['completed_iterations'] = idx
                if camp.get('release_gate'):
                    camp['release_evidence'] = outcome.get('release_evidence')
                camp['updated_at'] = it['finished_at']
                camp['updated_at_iso'] = iso_utc(camp['updated_at'])

                # Check graceful halt right after iteration i finishes cleanly
                if camp['stop_after_current'] and idx < camp['iterations_k']:
                    for rem in camp['iterations'][idx:]:
                        if rem['status'] == 'pending':
                            rem['status'] = 'skipped'
                            rem['note'] = 'Halted cleanly via Stop After Current Run'
                    camp['status'] = 'stopped_gracefully'
                elif idx == camp['iterations_k']:
                    camp['status'] = ('stopped_gracefully' if camp.get('release_gate') and camp['stop_after_current']
                                      else 'completed')
                if not self._save_campaign(camp) or camp['status'] in {'completed', 'stopped_gracefully'}:
                    return

    def stop_after_current(self, campaign_id: str) -> dict[str, Any]:
        with self._lock:
            camp = self._campaigns.get(campaign_id)
            if camp is None:
                raise KeyError(f'Unknown continuous run campaign: {campaign_id}')
            camp['stop_after_current'] = True
            if camp['status'] == 'running':
                camp['status'] = 'stopping_after_current'
            camp['updated_at'] = time.time()
            camp['updated_at_iso'] = iso_utc(camp['updated_at'])
            if camp.get('release_gate'):
                self.release_campaigns.save(camp)
            elif camp.get('wave_attempts'):
                self._save_campaign(camp, stopping=True)
            return self._snapshot_campaign(camp)

    def wait_for_campaign(self, campaign_id: str, timeout: float = 5.0) -> dict[str, Any] | None:
        thread = self._threads.get(campaign_id)
        if thread is not None:
            thread.join(timeout=timeout)
        with self._lock:
            camp = self._campaigns.get(campaign_id)
            return self._snapshot_campaign(camp) if camp is not None else None

    @staticmethod
    def _snapshot_campaign(camp: dict[str, Any]) -> dict[str, Any]:
        return json.loads(json.dumps(camp))

    def status(self) -> dict[str, Any]:
        with self._lock:
            campaigns = [self._snapshot_campaign(self._campaigns[cid]) for cid in reversed(self._order) if cid in self._campaigns]
            active_id = self._active_id
            managed_ids = set(self._campaigns)
        if self._wave_executor is not None:
            campaigns = [attempts.with_history(self._wave_executor.root, row, managed=True)
                         if row.get('wave_attempts') else row for row in campaigns]
        wave_root_for_managed = self._wave_executor.root if self._wave_executor is not None else None
        for row in campaigns:
            if wave_root_for_managed is not None and not row.get('batch_progress'):
                bp = FactoryLoopAdapter._retained_campaign_batch_progress(wave_root_for_managed, row)
                if bp:
                    row['batch_progress'] = bp
            if not row.get('bridge_diagnostic'):
                bd = FactoryLoopAdapter._detect_bridge_diagnostic(wave_root_for_managed, row)
                if bd:
                    row['bridge_diagnostic'] = bd
        if self.release_campaigns is not None:
            for row in self.release_campaigns.recent():
                if row['campaign_id'] not in managed_ids:
                    campaigns.append(attempts.with_history(self.release_campaigns.wave_root, row))
                    managed_ids.add(row['campaign_id'])
        retained = self._factory._retained_campaigns(managed_ids) if self._factory is not None else []
        if active_id is None:
            active_id = next((row['campaign_id'] for row in retained
                              if row['status'] in {'running', 'stopping_after_current'}), None)
        campaigns.extend(retained)
        campaigns.sort(key=lambda row: (row['campaign_id'] == active_id, row.get('updated_at') or 0), reverse=True)
        blocker = self._wave_executor.reviewer_blocker() if self._wave_executor is not None else None
        return {'active_campaign_id': active_id, 'campaigns': campaigns[:16], **({'blocker': blocker} if blocker else {})}


# ---------------------------------------------------------------------------
# Cross-Loop Aggregator & Lineage Resolver
# ---------------------------------------------------------------------------

class CockpitAggregator:
    """Unifies Loop 1 (Factory), Loop 2 (Lab), Loop 3 (RSI), and Extension Slots."""

    def __init__(
        self,
        *,
        factory_adapter: FactoryLoopAdapter,
        lab_adapter: LabBridgeAdapter,
        rsi_adapter: RsiBridgeAdapter,
        slot_registry: SlotRegistry | None = None,
        continuous_controller: ContinuousRunController | None = None,
    ):
        self.factory = factory_adapter
        self.lab = lab_adapter
        self.rsi = rsi_adapter
        self.slots = slot_registry or default_slot_registry()
        self.continuous = continuous_controller or ContinuousRunController(factory_adapter=factory_adapter)

    def _all_secrets(self) -> tuple[str, ...]:
        return (*self.lab.secrets(), *self.rsi.secrets())

    def _build_lineages(
        self,
        factory_data: dict[str, Any],
        lab_data: dict[str, Any],
        rsi_data: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        intents_by_id = {str(i['id']): i for i in factory_data.get('intents') or [] if i.get('id')}
        plans_by_id = {str(p['id']): p for p in factory_data.get('plans') or [] if p.get('id')}
        sched_by_run = {str(s['run_id']): s for s in factory_data.get('scheduler_runs') or [] if s.get('run_id')}
        task_run_counts = Counter(s.get('task_id') for s in sched_by_run.values())
        lab_requests = list(lab_data.get('requests') or [])
        lab_by_id = {str(r['request_id']): r for r in lab_requests if r.get('request_id')}
        rsi_handoffs = list(rsi_data.get('report_handoffs') or [])
        rsi_diagnoses = list(rsi_data.get('diagnoses') or [])

        # Enrich Factory deliveries with fresher Lab data when Lab HTTP is live
        deliveries: list[dict[str, Any]] = []
        seen_lab_ids: set[str] = set()
        for raw_d in factory_data.get('deliveries') or []:
            d = dict(raw_d)
            lrid = d.get('lab_request_id')
            lr = lab_by_id.get(lrid)
            if lr and not any(lr.get(key) and d.get(key) and lr[key] != d[key]
                              for key in ('task_id', 'run_id', 'release_digest')):
                seen_lab_ids.add(lrid)
                d['lab_state'] = lr.get('state') or d.get('lab_state')
                d['release_digest'] = lr.get('release_digest') or d.get('release_digest')
                d['report_sha256'] = lr.get('report_sha256') or d.get('report_sha256')
                if lr.get('verdict') is not None:
                    d['verdict'] = lr['verdict']
                if lr.get('valid') is not None:
                    d['valid'] = lr['valid']
                if lr.get('metrics'):
                    d['metrics'] = {**(d.get('metrics') or {}), **lr['metrics']}
            deliveries.append(d)

        # Also promote standalone Lab requests (from :8790 or local mailbox) into deliveries[]
        for lrid, lr in lab_by_id.items():
            if lrid in seen_lab_ids:
                continue
            deliveries.append(
                build_delivery_record(
                    delivery_id=f'lab:{lrid}',
                    node_id=lr.get('node_id') or 'deliver',
                    candidate_id=lr.get('candidate_id'),
                    task_id=lr.get('task_id'),
                    run_id=lr.get('run_id'),
                    plan_id=lr.get('source_plan_id'),
                    intent_run_id=lr.get('source_intent_id'),
                    delivered_at=lr.get('updated_at'),
                    release_digest=lr.get('release_digest'),
                    lab_request_id=lrid,
                    lab_state=lr.get('state'),
                    report_sha256=lr.get('report_sha256'),
                    verdict=lr.get('verdict'),
                    valid=lr.get('valid'),
                    metrics=lr.get('metrics'),
                )
            )

        # Cluster into cross-loop lineages anchored by scheduler run -> plan -> intent -> standalone lab
        lineages: list[dict[str, Any]] = []
        used_intents: set[str] = set()
        used_plans: set[str] = set()
        used_labs: set[str] = set()

        def _attach_rsi_and_build(
            lineage_id: str,
            intent_obj: dict[str, Any] | None,
            plan_obj: dict[str, Any] | None,
            sched_obj: dict[str, Any] | None,
            chain_deliveries: list[dict[str, Any]],
            chain_labs: list[dict[str, Any]],
        ) -> dict[str, Any]:
            match_keys = {
                k for k in (
                    lineage_id,
                    (intent_obj or {}).get('id'),
                    (plan_obj or {}).get('id'),
                    (sched_obj or {}).get('run_id'),
                    (sched_obj or {}).get('task_id'),
                    *(d.get('lab_request_id') for d in chain_deliveries),
                    *(d.get('release_digest') for d in chain_deliveries),
                    *(d.get('report_sha256') for d in chain_deliveries),
                    *(lr.get('request_id') for lr in chain_labs),
                    *(lr.get('report_sha256') for lr in chain_labs),
                    *(lr.get('release_digest') for lr in chain_labs),
                )
                if isinstance(k, str) and k
            }
            matched_handoffs = [
                h for h in rsi_handoffs
                if isinstance(h, dict) and (
                    {str(h.get(f) or '') for f in ('request_id', 'report_sha256', 'run_id', 'task_id', 'release_digest')} & match_keys
                )
            ]
            matched_diags = [
                dg for dg in rsi_diagnoses
                if isinstance(dg, dict) and (
                    {str(dg.get(f) or '') for f in ('request_id', 'report_sha256', 'run_id', 'task_id')} & match_keys
                )
            ]

            timeline: list[dict[str, Any]] = []
            if intent_obj:
                timeline.append({
                    'loop': 'factory',
                    'stage': 'intent',
                    'event': f"Intent {intent_obj.get('state') or 'recorded'}",
                    'ref_id': intent_obj.get('id'),
                    'timestamp': parse_timestamp(intent_obj.get('finished') or intent_obj.get('started') or intent_obj.get('created')),
                })
            if plan_obj:
                timeline.append({
                    'loop': 'factory',
                    'stage': 'planner',
                    'event': f"Plan {plan_obj.get('state') or 'recorded'}",
                    'ref_id': plan_obj.get('id'),
                    'timestamp': parse_timestamp(plan_obj.get('finished') or plan_obj.get('started') or plan_obj.get('created')),
                })
            if sched_obj:
                timeline.append({
                    'loop': 'factory',
                    'stage': 'scheduler',
                    'event': 'Scheduler run initialized',
                    'ref_id': sched_obj.get('run_id'),
                    'timestamp': parse_timestamp(sched_obj.get('created_at')),
                })
            for lr in chain_labs:
                timeline.append({
                    'loop': 'lab',
                    'stage': 'mailbox',
                    'event': f"Lab request {lr.get('state') or 'queued'}",
                    'ref_id': lr.get('request_id'),
                    'timestamp': parse_timestamp(lr.get('updated_at')),
                })
            for h in matched_handoffs:
                timeline.append({
                    'loop': 'rsi',
                    'stage': 'handoff',
                    'event': f"RSI handoff {h.get('state') or h.get('decision') or 'observed'}",
                    'ref_id': h.get('receipt_sha256') or h.get('report_sha256'),
                    'timestamp': parse_timestamp(h.get('updated_at') or h.get('at') or h.get('timestamp')),
                })
            for dg in matched_diags:
                timeline.append({
                    'loop': 'rsi',
                    'stage': 'diagnosis',
                    'event': f"RSI diagnosis {dg.get('status') or 'requested'}",
                    'ref_id': dg.get('diagnosis_key') or dg.get('key') or dg.get('request_id'),
                    'timestamp': parse_timestamp(dg.get('updated_at') or dg.get('at') or dg.get('timestamp')),
                })

            return build_lineage_chain(
                lineage_id=lineage_id,
                intent=intent_obj,
                plan=plan_obj,
                scheduler_run=sched_obj,
                deliveries=chain_deliveries,
                lab_requests=chain_labs,
                rsi_handoffs=matched_handoffs,
                diagnoses=matched_diags,
                timeline=timeline,
            )

        # Pass 1: Scheduler runs (anchor full chains)
        for run_id, srun in sched_by_run.items():
            pid = srun.get('source_plan_id')
            plan_obj = plans_by_id.get(str(pid)) if pid else None
            iid = srun.get('source_intent_id') or (plan_obj or {}).get('intent_run_id')
            intent_obj = intents_by_id.get(str(iid)) if iid else None
            if iid:
                used_intents.add(str(iid))
            if pid:
                used_plans.add(str(pid))
            task_id = srun.get('task_id')

            def belongs_to_run(record):
                if record.get('run_id'):
                    return record['run_id'] == run_id
                return bool(task_id and task_run_counts[task_id] == 1 and record.get('task_id') == task_id)

            chain_dels = [d for d in deliveries if belongs_to_run(d)]
            chain_lab_ids = {d['lab_request_id'] for d in chain_dels if d.get('lab_request_id')}
            chain_labs = [
                lr for lr in lab_requests
                if (lr.get('request_id') in chain_lab_ids and not lr.get('run_id')
                    and (not lr.get('task_id') or lr['task_id'] == task_id))
                or belongs_to_run(lr)
            ]
            for lr in chain_labs:
                if lr.get('request_id'):
                    used_labs.add(str(lr['request_id']))
            lineages.append(_attach_rsi_and_build(run_id, intent_obj, plan_obj, srun, chain_dels, chain_labs))

        # Pass 2: Plans not yet linked to a scheduler run
        for pid, plan_obj in plans_by_id.items():
            if pid in used_plans:
                continue
            iid = plan_obj.get('intent_run_id')
            intent_obj = intents_by_id.get(str(iid)) if iid else None
            if iid:
                used_intents.add(str(iid))
            lineages.append(_attach_rsi_and_build(pid, intent_obj, plan_obj, None, [], []))

        # Pass 3: Standalone Intents
        for iid, intent_obj in intents_by_id.items():
            if iid in used_intents:
                continue
            lineages.append(_attach_rsi_and_build(iid, intent_obj, None, None, [], []))

        # Pass 4: Standalone Lab requests (e.g., direct :8790 requests without local Studio scheduler run)
        for lr in lab_requests:
            lrid = str(lr.get('request_id') or '')
            if not lrid or lrid in used_labs:
                continue
            chain_dels = [d for d in deliveries if d.get('lab_request_id') == lrid
                          and (not lr.get('run_id') or d.get('run_id') == lr['run_id'])]
            lineages.append(_attach_rsi_and_build(lrid, None, None, None, chain_dels, [lr]))

        return deliveries, lineages

    def snapshot(self, *, now_ts: float | None = None) -> dict[str, Any]:
        factory_data = self.factory.collect()
        lab_data = self.lab.collect(stored_lab_requests=factory_data.get('stored_lab_requests'))
        rsi_data = self.rsi.get_status()
        deliveries, lineages = self._build_lineages(factory_data, lab_data, rsi_data)
        slots = self.slots.list_slots()

        # Trim internal helper keys from factory_loop before returning
        cdr_waves = factory_data.get('cdr_waves') if isinstance(factory_data.get('cdr_waves'), dict) else None
        factory_public = {k: v for k, v in factory_data.items() if k not in {'stored_lab_requests', 'deliveries', 'cdr_waves'}}
        snap = build_cockpit_snapshot(
            factory_loop=factory_public,
            lab_loop=lab_data,
            rsi_loop=rsi_data,
            deliveries=deliveries,
            lineages=lineages[:40],
            slots=slots,
            cdr_waves=cdr_waves,
            continuous_runs=self.continuous.status(),
            now_ts=now_ts,
        )
        stored_labs = factory_data.get('stored_lab_requests') or []
        retained = self.factory._retained_kernel_profile()
        profiled = [row for row in stored_labs if row.get('kernel_profile')]
        latest = max(profiled, key=lambda row: (row.get('updated_at') or 0, row['request_id']), default=None)
        if latest and (retained is None or (latest.get('updated_at') or 0) >= retained[0]):
            normalized = self.factory._normalize_kernel_profile(
                latest['kernel_profile'],
                recorded_at=latest.get('updated_at_iso'),
            )
            if normalized:
                snap['kernel_profile'] = dict(normalized, request_id=latest['request_id'], task_id=latest['task_id'])
        elif retained:
            snap['kernel_profile'] = retained[1]
        return public_cockpit_value(snap, extra_secrets=self._all_secrets())

    def lineage(self, ref_id: str) -> dict[str, Any] | None:
        if not SAFE_REF_ID.fullmatch(ref_id or ''):
            raise ValueError('Invalid lineage reference ID')
        factory_data = self.factory.collect()
        lab_data = self.lab.collect(stored_lab_requests=factory_data.get('stored_lab_requests'))
        rsi_data = self.rsi.get_status()
        _deliveries, lineages = self._build_lineages(factory_data, lab_data, rsi_data)

        needle = ref_id.strip()
        needle_l = needle.lower()
        for chain in lineages:
            anchors = [str(a) for a in (chain.get('anchors') or []) if a]
            if needle in anchors or any(a.lower() == needle_l for a in anchors):
                return public_cockpit_value(chain, extra_secrets=self._all_secrets())
            if len(needle) >= 6 and any(a.lower().startswith(needle_l) or needle_l in a.lower() for a in anchors):
                return public_cockpit_value(chain, extra_secrets=self._all_secrets())
        return None

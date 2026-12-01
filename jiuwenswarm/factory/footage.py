"""Append-only, file-locked causal Decision Footage (`factory.footage/1`) for RSI & Lab.

Records the full semantic decision trajectory of Stage 1 Intent Compilation and Stage 2
Formal TaskGraph Planning into `footage.jsonl` inside each run directory:
- What alternatives/candidates were considered and why others were rejected;
- Capability gaps (`cc_request`), newly landed capsules, and resume resolutions;
- Every LLM proposal round, static M1/M2 check findings, 2-pass TLC verification results
  with counterexample traces, and structured round-to-round Plan IR repair diffs;
- Final verified deliverables, derivations, and SHA-256 digests, linked causally from
  `intent_run_id` -> `planner_run_id` -> `task_id`.
"""
from __future__ import annotations

try:
    import fcntl
except ImportError:  # pragma: no cover - POSIX lock when available
    fcntl = None  # type: ignore[assignment]

import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any

from .redact import sanitize

SCHEMA = 'factory.footage/1'
BUNDLE_SCHEMA = 'factory.footage-bundle/1'
FILENAME = 'footage.jsonl'
_SAFE_RUN_ID = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,199}$')


def sha256_bytes(data: bytes | str) -> str:
    raw = data if isinstance(data, bytes) else data.encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


def sha256_file(path: str | Path) -> str | None:
    p = Path(path)
    if not p.is_file():
        return None
    try:
        return hashlib.sha256(p.read_bytes()).hexdigest()
    except OSError:
        return None


def _last_seq(handle) -> int:
    """Read the sequence number of the final JSONL record in O(1) from the file tail."""
    end = handle.seek(0, os.SEEK_END)
    position, tail = end, b''
    while position > 0:
        step = min(65536, position)
        position -= step
        handle.seek(position)
        tail = handle.read(step) + tail
        body = tail.rstrip(b'\n')
        cut = body.rfind(b'\n')
        if cut >= 0 or position == 0:
            try:
                return int(json.loads(body[cut + 1:])['seq'])
            except (ValueError, KeyError, TypeError):
                break
    handle.seek(0)
    seq = 0
    for line in handle:
        line = line.strip()
        if not line:
            continue
        try:
            seq = max(seq, int(json.loads(line).get('seq', 0)))
        except (ValueError, TypeError):
            continue
    return seq


def append_event(
    run_dir: str | Path,
    stage: str,
    event: str,
    *,
    intent_run_id: str | None = None,
    planner_run_id: str | None = None,
    task_id: str | None = None,
    round_num: int | None = None,
    **payload: Any,
) -> dict[str, Any] | None:
    """Atomically append one sanitized `factory.footage/1` event to `<run_dir>/footage.jsonl`."""
    try:
        directory = Path(run_dir).expanduser().resolve()
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / FILENAME
        with path.open('a+b') as out:
            if fcntl is not None:
                fcntl.flock(out, fcntl.LOCK_EX)
            seq = _last_seq(out) + 1
            record = sanitize({
                'schema': SCHEMA,
                'seq': seq,
                'ts': time.time(),
                'stage': stage,
                'event': event,
                'intent_run_id': intent_run_id,
                'planner_run_id': planner_run_id,
                'task_id': task_id,
                'round': round_num,
                'payload': payload,
            })
            encoded = (json.dumps(record, ensure_ascii=False, allow_nan=False) + '\n').encode('utf-8')
            out.seek(0, os.SEEK_END)
            out.write(encoded)
            out.flush()
            os.fsync(out.fileno())
            return record
    except Exception:  # noqa: BLE001 - footage logging must never crash synthesis
        return None


def diff_plan_ir(previous_ir: dict[str, Any] | None, current_ir: dict[str, Any] | None) -> dict[str, Any] | None:
    """Compute a structured semantic repair diff between two consecutive `Plan IR` proposals."""
    if not isinstance(previous_ir, dict) or not isinstance(current_ir, dict):
        return None

    prev_steps = {
        str(s['id']): s
        for s in (previous_ir.get('steps') or [])
        if isinstance(s, dict) and s.get('id')
    }
    curr_steps = {
        str(s['id']): s
        for s in (current_ir.get('steps') or [])
        if isinstance(s, dict) and s.get('id')
    }

    steps_added = [sid for sid in curr_steps if sid not in prev_steps]
    steps_removed = [sid for sid in prev_steps if sid not in curr_steps]
    steps_modified: dict[str, dict[str, dict[str, Any]]] = {}
    step_fields = ('kind', 'depends_on', 'parts', 'capsules', 'limits', 'criteria', 'outputs', 'workspace', 'objective')

    for sid in curr_steps:
        if sid not in prev_steps:
            continue
        before_s, after_s = prev_steps[sid], curr_steps[sid]
        changes: dict[str, dict[str, Any]] = {}
        for field in step_fields:
            if before_s.get(field) != after_s.get(field):
                changes[field] = {'before': before_s.get(field), 'after': after_s.get(field)}
        if changes:
            steps_modified[sid] = changes

    top_changes: dict[str, dict[str, Any]] = {}
    for key in ('preflight', 'merge', 'priority', 'limits', 'criteria', 'selected_capsules', 'missing_capabilities', 'unrealizable'):
        if previous_ir.get(key) != current_ir.get(key):
            top_changes[key] = {'before': previous_ir.get(key), 'after': current_ir.get(key)}

    return {
        'steps_added': steps_added,
        'steps_removed': steps_removed,
        'steps_modified': steps_modified,
        'top_level_changes': top_changes,
        'changed': bool(steps_added or steps_removed or steps_modified or top_changes),
    }


def read_footage(run_dir: str | Path) -> list[dict[str, Any]]:
    """Read all `factory.footage/1` events from `<run_dir>/footage.jsonl`, ordered by `seq`."""
    path = Path(run_dir).expanduser().resolve() / FILENAME
    if not path.is_file():
        return []
    events: list[dict[str, Any]] = []
    with path.open('r', encoding='utf-8') as src:
        if fcntl is not None:
            fcntl.flock(src, fcntl.LOCK_SH)
        for line in src:
            text = line.strip()
            if not text:
                continue
            try:
                rec = json.loads(text)
            except ValueError:
                continue
            if isinstance(rec, dict):
                events.append(sanitize(rec))
    events.sort(key=lambda r: (int(r.get('seq', 0)), float(r.get('ts', 0.0))))
    return events


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        val = json.loads(path.read_text(encoding='utf-8'))
        return val if isinstance(val, dict) else {}
    except (OSError, ValueError):
        return {}


def load_run_footage(
    run_dir: str | Path,
    *,
    intent_root: str | Path | None = None,
    include_upstream: bool = True,
) -> dict[str, Any]:
    """Load a run's `footage.jsonl` and optionally stitch upstream Stage 1 Intent footage."""
    directory = Path(run_dir).expanduser().resolve()
    events = read_footage(directory)
    status = _read_json(directory / 'status.json')
    plan_rec = _read_json(directory / 'plan-record.json')
    intent_rec = _read_json(directory / 'intent-record.json')

    is_intent_dir = bool(intent_rec) or directory.name.startswith('intent-') or any(
        e.get('stage') == 'intent' for e in events
    )
    intent_run_id: str | None = (
        directory.name
        if is_intent_dir
        else (
            status.get('intent_run_id')
            or plan_rec.get('intent_run_id')
            or next((e.get('intent_run_id') for e in events if e.get('intent_run_id')), None)
        )
    )
    planner_run_id: str | None = None if is_intent_dir else directory.name
    task_id: str | None = (
        status.get('contract_id')
        or status.get('requirements_id')
        or (plan_rec.get('task_input') or {}).get('id')
        or intent_rec.get('request_id')
        or next((e.get('task_id') for e in reversed(events) if e.get('task_id')), None)
    )

    upstream_events: list[dict[str, Any]] = []
    upstream_sha256: str | None = None
    if include_upstream and not is_intent_dir and intent_run_id and _SAFE_RUN_ID.fullmatch(str(intent_run_id)):
        from . import intent_compiler
        base_intent_root = Path(intent_root).expanduser().resolve() if intent_root else intent_compiler.default_root()
        cand_dir = (base_intent_root / str(intent_run_id)).resolve()
        if cand_dir.parent == base_intent_root and cand_dir.is_dir():
            upstream_events = read_footage(cand_dir)
            upstream_sha256 = sha256_file(cand_dir / FILENAME)

    timeline: list[dict[str, Any]] = []
    for ev in upstream_events:
        timeline.append({**ev, 'stream': 'intent'})
    for ev in events:
        timeline.append({**ev, 'stream': 'intent' if is_intent_dir else ev.get('stage', 'planner')})

    return sanitize({
        'schema': BUNDLE_SCHEMA,
        'run_id': directory.name,
        'stage': 'intent' if is_intent_dir else 'planner',
        'intent_run_id': intent_run_id,
        'planner_run_id': planner_run_id,
        'task_id': task_id,
        'footage_sha256': sha256_file(directory / FILENAME),
        'upstream_footage_sha256': upstream_sha256,
        'counts': {
            'intent_events': len(events) if is_intent_dir else len(upstream_events),
            'planner_events': 0 if is_intent_dir else len(events),
            'total_events': len(timeline),
        },
        'upstream_events': upstream_events,
        'events': events,
        'timeline': timeline,
    })


def render_footage_jsonl(bundle: dict[str, Any]) -> str:
    """Serialize the causal `timeline` of a footage bundle as newline-delimited JSON."""
    lines = [
        json.dumps(item, ensure_ascii=False, allow_nan=False)
        for item in (bundle.get('timeline') or [])
    ]
    return ('\n'.join(lines) + '\n') if lines else ''


def format_footage_text(bundle: dict[str, Any]) -> str:
    """Render a concise operator-readable summary of a Decision Footage bundle."""
    header = [
        f"Decision Footage ({bundle.get('schema')}) · run={bundle.get('run_id')}",
        f"  lineage: intent={bundle.get('intent_run_id') or '-'} -> planner={bundle.get('planner_run_id') or '-'} -> task={bundle.get('task_id') or '-'}",
        f"  events:  total={bundle['counts']['total_events']} (intent={bundle['counts']['intent_events']}, planner={bundle['counts']['planner_events']})",
        f"  sha256:  {bundle.get('footage_sha256') or '-'}",
    ]
    rows: list[str] = []
    for item in bundle.get('timeline') or []:
        stage = item.get('stage', '?')
        seq = item.get('seq', '?')
        ev = item.get('event', '?')
        rnd = f" [round {item['round']}]" if item.get('round') is not None else ''
        payload = item.get('payload') or {}
        detail_parts: list[str] = []
        if 'layer' in payload:
            detail_parts.append(f"layer={payload['layer']}")
        if 'passed' in payload:
            detail_parts.append(f"passed={payload['passed']}")
        if 'outcome' in payload:
            detail_parts.append(f"outcome={payload['outcome']}")
        if payload.get('problems'):
            detail_parts.append(f"problems={len(payload['problems'])}")
        if isinstance(payload.get('repair_diff'), dict) and payload['repair_diff'].get('changed'):
            detail_parts.append('repaired_ir=true')
        if isinstance(payload.get('cc_request'), dict):
            detail_parts.append(f"gaps={payload['cc_request'].get('missing_capabilities')}")
        suffix = f" ({', '.join(detail_parts)})" if detail_parts else ''
        rows.append(f"  [{stage} #{seq}]{rnd} {ev}{suffix}")
    return '\n'.join([*header, *rows])

"""Cross-run reuse engine: operation-scoped compatibility keys and lookup before dispatch."""
from __future__ import annotations

import hashlib
import json
from typing import Any

VALID_STATES = frozenset({'succeeded', 'running', 'queued', 'stable_failure'})
SUCCESS_STATES = frozenset({'succeeded', 'passed'})
INFLIGHT_STATES = frozenset({'running', 'queued'})

INSPECT_KINDS = frozenset({'inspect', 'diff'})
PACK_KINDS = frozenset({'pack', 'quantize'})
INFERENCE_KINDS = frozenset({'native_result', 'measure', 'lab_result'})


def _canonical_sha(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False, default=str)
    return hashlib.sha256(encoded.encode('utf-8')).hexdigest()


def _normalize_mapping(value: Any) -> Any:
    if value is None:
        return {}
    if isinstance(value, dict):
        return {str(k): _normalize_mapping(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple)):
        return [_normalize_mapping(item) for item in value]
    return value


def _host(store: Any) -> Any:
    return getattr(store, '_store', store)


def operation_compat_key(
    kind: str,
    *,
    source_digest: str | None = None,
    input_digests: dict[str, Any] | list[Any] | None = None,
    cc_releases: dict[str, str] | None = None,
    recipe_digest: str | None = None,
    fixture_digest: str | None = None,
    target_profile: str | dict[str, Any] | None = None,
    contract_sha256: str | None = None,
    source_weights_digest: str | None = None,
    candidate_digest: str | None = None,
) -> str:
    """Compute an operation-scoped compatibility key independent of task_id/node_id/generation.

    Rules by operation family:
    - ``inspect`` / ``diff``: keyed on ``(kind, source_digest, input_digests, cc_releases)``.
      Independent of benchmark fixture, target profile, or contract pin.
    - ``pack`` / ``quantize``: keyed on ``(kind, source_weights_digest/input_digests, recipe_digest, cc_releases)``.
      Changing a benchmark fixture does NOT invalidate a verified pack.
    - ``native_result`` / ``measure`` / ``lab_result``: keyed on
      ``(kind, candidate_digest/input_digests, fixture_digest, target_profile, contract_sha256)``.
      Changing a fixture DOES require fresh inference while leaving the pack reusable.
    """
    if not isinstance(kind, str) or not kind.strip():
        raise ValueError('kind must be a nonempty string')
    kind_norm = kind.strip().lower()
    norm_inputs = _normalize_mapping(input_digests)
    norm_ccs = _normalize_mapping(cc_releases)

    if kind_norm in INSPECT_KINDS:
        payload = {
            'kind': kind_norm,
            'source_digest': source_digest,
            'input_digests': norm_inputs,
            'cc_releases': norm_ccs,
        }
    elif kind_norm in PACK_KINDS:
        weights = source_weights_digest if source_weights_digest is not None else source_digest
        payload = {
            'kind': kind_norm,
            'source_weights_digest': weights,
            'input_digests': norm_inputs,
            'recipe_digest': recipe_digest,
            'cc_releases': norm_ccs,
        }
    elif kind_norm in INFERENCE_KINDS:
        candidate = candidate_digest if candidate_digest is not None else source_digest
        payload = {
            'kind': kind_norm,
            'candidate_digest': candidate,
            'input_digests': norm_inputs,
            'fixture_digest': fixture_digest,
            'target_profile': _normalize_mapping(target_profile) if isinstance(target_profile, (dict, list)) else target_profile,
            'contract_sha256': contract_sha256,
        }
    else:
        payload = {
            'kind': kind_norm,
            'source_digest': source_digest,
            'input_digests': norm_inputs,
            'cc_releases': norm_ccs,
            'recipe_digest': recipe_digest,
            'fixture_digest': fixture_digest,
            'target_profile': _normalize_mapping(target_profile) if isinstance(target_profile, (dict, list)) else target_profile,
            'contract_sha256': contract_sha256,
        }
    return _canonical_sha(payload)


def record_reusable_outcome(
    store: Any,
    compat_key: str,
    kind: str,
    task_id: str,
    node_id: str | None,
    record_id: str,
    state: str,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Persist a reusable outcome or in-flight/failure marker to ``reuse_index``."""
    if state not in VALID_STATES:
        raise ValueError(f'Invalid reuse state {state!r}; expected one of {sorted(VALID_STATES)}')
    host = _host(store)
    return host.record_reuse(
        compat_key=compat_key,
        kind=kind,
        task_id=task_id,
        node_id='' if node_id is None else str(node_id),
        record_id=record_id,
        state=state,
        metadata=metadata if metadata is not None else {},
    )


def _live_attempt_state(host: Any, task_id: str, record_id: str) -> dict[str, Any] | None:
    row = host._db.execute(
        'SELECT * FROM attempts WHERE task_id=? AND attempt_id=?',
        (task_id, record_id),
    ).fetchone()
    return host._decode('attempts', row) if row is not None else None


def _is_excused(host: Any, task_id: str, record_id: str, metadata: dict[str, Any]) -> bool:
    if metadata.get('excused') is True:
        return True
    candidates = {record_id}
    if metadata.get('attempt_id'):
        candidates.add(str(metadata['attempt_id']))
    rows = host._db.execute(
        'SELECT "values" FROM observations WHERE task_id=? AND kind=?',
        (task_id, 'attempt_excused'),
    ).fetchall()
    for (raw,) in rows:
        try:
            val = json.loads(raw)
        except ValueError:
            continue
        if str(val.get('attempt_id', '')) in candidates:
            return True
    return False


def _receipt_record(entry: dict[str, Any], compat_key: str, *, attempt: dict[str, Any] | None = None) -> dict[str, Any]:
    metadata = dict(entry.get('metadata') or {})
    record = {
        'task_id': entry['task_id'],
        'node_id': entry.get('node_id', ''),
        'record_id': entry['record_id'],
        'state': 'succeeded',
        'metadata': metadata,
        'created': entry.get('created'),
        'lineage': {
            'source_task_id': entry['task_id'],
            'source_node_id': entry.get('node_id', ''),
            'source_record_id': entry['record_id'],
            'compat_key': compat_key,
        },
    }
    if attempt is not None:
        record['attempt_id'] = attempt['attempt_id']
        record['result_refs'] = list(attempt.get('result_refs') or [])
    elif metadata.get('attempt_id'):
        record['attempt_id'] = metadata['attempt_id']
    if metadata.get('result_refs') and 'result_refs' not in record:
        record['result_refs'] = list(metadata['result_refs'])
    if metadata.get('artifact_id'):
        record['artifact_id'] = metadata['artifact_id']
    if metadata.get('obs_id'):
        record['obs_id'] = metadata['obs_id']
    return record


def _inflight_record(entry: dict[str, Any], state: str, *, attempt: dict[str, Any] | None = None) -> dict[str, Any]:
    metadata = dict(entry.get('metadata') or {})
    attempt_id = attempt['attempt_id'] if attempt is not None else metadata.get('attempt_id', entry['record_id'])
    return {
        'task_id': entry['task_id'],
        'node_id': entry.get('node_id', ''),
        'record_id': entry['record_id'],
        'attempt_id': attempt_id,
        'state': state,
        'metadata': metadata,
        'created': entry.get('created'),
    }


def _failure_record(entry: dict[str, Any]) -> dict[str, Any]:
    metadata = dict(entry.get('metadata') or {})
    return {
        'task_id': entry['task_id'],
        'node_id': entry.get('node_id', ''),
        'record_id': entry['record_id'],
        'state': 'stable_failure',
        'cause': metadata.get('cause') or metadata.get('reason') or metadata.get('error'),
        'owner': metadata.get('owner'),
        'metadata': metadata,
        'created': entry.get('created'),
    }


def lookup_reusable(
    store: Any,
    compat_key: str,
    kind: str,
    *,
    exclude_task_id: str | None = None,
    readable_task_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Look up compatible prior work for ``(compat_key, kind)`` across tasks.

    Returns a structured decision dict:
    - ``{"action": "reuse_receipt", "compat_key": ..., "kind": ..., "record": ...}``
    - ``{"action": "link_inflight", "compat_key": ..., "kind": ..., "record": ...}``
    - ``{"action": "skip_stable_failure", "compat_key": ..., "kind": ..., "record": ...}``
    - ``{"action": "dispatch", "compat_key": ..., "kind": ..., "record": None}``
    """
    host = _host(store)
    entries = host.find_reuse(compat_key, kind=kind, exclude_task_id=exclude_task_id)

    receipt_candidate: dict[str, Any] | None = None
    inflight_candidate: dict[str, Any] | None = None
    failure_candidate: dict[str, Any] | None = None

    for entry in entries:
        if readable_task_ids is not None and entry['task_id'] not in readable_task_ids:
            continue
        state = entry['state']
        metadata = entry.get('metadata') or {}
        if state in SUCCESS_STATES:
            attempt = _live_attempt_state(host, entry['task_id'], entry['record_id'])
            if receipt_candidate is None:
                receipt_candidate = _receipt_record(entry, compat_key, attempt=attempt)
                break
        elif state in INFLIGHT_STATES:
            attempt = _live_attempt_state(host, entry['task_id'], entry['record_id'])
            if attempt is not None:
                live = attempt['state']
                if live == 'succeeded':
                    receipt_candidate = _receipt_record(entry, compat_key, attempt=attempt)
                    break
                if live in INFLIGHT_STATES and inflight_candidate is None:
                    inflight_candidate = _inflight_record(entry, live, attempt=attempt)
            elif inflight_candidate is None:
                inflight_candidate = _inflight_record(entry, state)
        elif state == 'stable_failure':
            if failure_candidate is None and not _is_excused(host, entry['task_id'], entry['record_id'], metadata):
                failure_candidate = _failure_record(entry)

    if receipt_candidate is not None:
        return {'action': 'reuse_receipt', 'compat_key': compat_key, 'kind': kind, 'record': receipt_candidate}

    # Also check direct cross-task attempts indexed by fingerprint when no reuse_index receipt matched.
    attempts = host.find_attempts_by_fingerprint(kind, compat_key, states=('succeeded', 'running', 'queued'))
    if exclude_task_id is not None:
        attempts = [a for a in attempts if a['task_id'] != exclude_task_id]
    for attempt in attempts:
        if readable_task_ids is not None and attempt['task_id'] not in readable_task_ids:
            continue
        req = attempt.get('request') or {}
        synthetic = {
            'task_id': attempt['task_id'],
            'node_id': req.get('node_id', ''),
            'record_id': attempt['attempt_id'],
            'state': attempt['state'],
            'metadata': {'attempt_id': attempt['attempt_id'], 'result_refs': attempt.get('result_refs') or []},
            'created': attempt.get('ended') or attempt.get('started'),
        }
        if attempt['state'] == 'succeeded':
            return {
                'action': 'reuse_receipt',
                'compat_key': compat_key,
                'kind': kind,
                'record': _receipt_record(synthetic, compat_key, attempt=attempt),
            }
        if attempt['state'] in INFLIGHT_STATES and inflight_candidate is None:
            inflight_candidate = _inflight_record(synthetic, attempt['state'], attempt=attempt)

    if inflight_candidate is not None:
        return {'action': 'link_inflight', 'compat_key': compat_key, 'kind': kind, 'record': inflight_candidate}

    if failure_candidate is not None:
        return {'action': 'skip_stable_failure', 'compat_key': compat_key, 'kind': kind, 'record': failure_candidate}

    return {'action': 'dispatch', 'compat_key': compat_key, 'kind': kind, 'record': None}

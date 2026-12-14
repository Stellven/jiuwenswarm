"""Derive release evidence from retained worker artifacts and the RSI journal."""
from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3

from ..contract import atomic_json
from ..gui_wave_isolation import GPU_UUID
from .contract import CAP, DIGEST, MODEL, SHA, TARGET, GateError, campaign_id, matches, read_object, workload

LINEAGE = {
    'intent_id': re.compile(r'intent-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{6}'),
    'plan_id': re.compile(r'plan-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{6}'),
    'run_id': re.compile(r'[0-9a-f]{24}'),
    'task_id': re.compile(r'[A-Za-z0-9_-]{1,120}'),
    'contract_sha256': DIGEST,
    'graph_sha256': DIGEST,
}
ARTIFACTS = ('wave_request', 'wave_handoff', 'leaderboard', 'lab_inputs')


def _require(condition, reason='invalid_release_evidence'):
    if not condition:
        raise GateError('failed', reason)


def _number(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def _bound(counts):
    keys = ('planned', 'admitted', 'distinct')
    _require(all(type(counts.get(key)) is int for key in keys), 'candidate_count_missing')
    _require(0 < counts['distinct'] <= counts['admitted'] <= counts['planned'] <= CAP, 'candidate_cap_invalid')
    return {key: counts[key] for key in keys}


def _lineage(pipeline):
    _require(isinstance(pipeline, list) and 0 < len(pipeline) <= CAP)
    _require(all(isinstance(item, dict) and all(matches(pattern, item.get(key)) for key, pattern in LINEAGE.items())
                 for item in pipeline), 'task_provenance_invalid')
    for key in ('intent_id', 'plan_id', 'run_id', 'task_id'):
        _require(len({item[key] for item in pipeline}) == len(pipeline), 'task_provenance_invalid')
    return [{key: item[key] for key in LINEAGE} for item in pipeline]


def _read(path):
    raw = path.read_bytes()
    return json.loads(raw), hashlib.sha256(raw).hexdigest()


def wave_evidence(directory, release, cid):
    from ..gui_wave_executor import _ranked

    wave = f'gui-wave-{cid}-iter1'
    request, request_sha = _read(directory / 'wave-request.json')
    handoff, handoff_sha = _read(directory / 'wave-handoff.json')
    board, board_sha = _read(directory / f'{wave}-leaderboard.json')
    inputs, inputs_sha = _read(directory / 'lab/inputs.json')
    _require(request['release_gate'] == handoff['release_gate'] == release
             and request['campaign_id'] == handoff['continuous_campaign_id'] == cid
             and handoff['campaign_id'] == board['campaign_id'] == inputs['campaign_id'] == wave
             and handoff['target_profile'] == board['target'] == TARGET)
    pins = inputs['sha256']
    _require(pins['model'] == MODEL['sha256'] and inputs['model_size'] == MODEL['size']
             and inputs['quant'] == MODEL['quant'] and inputs['kv'] == MODEL['kv']
             and matches(DIGEST, pins.get('stock')), 'measured_model_pin_invalid')
    baseline, = [row for row in board['results'] if row.get('role') == 'baseline']
    results = [row['id'] for row in board['results'] if row is not baseline]
    _require(results, 'candidate_measurement_missing')
    counts = _bound(handoff['counts'])
    ids = {row['combo_id'] for row in handoff['deliveries']}
    _require(len(ids) == len(handoff['deliveries']) == counts['distinct'])
    _require(all(row['quant'] == MODEL['quant'] for row in handoff['deliveries']))
    _require(set(results) == ids and len(results) == len(ids))
    gpus = handoff['gpu_ids']
    _require(gpus == inputs['gpu_ids'] and len(set(gpus)) == 2 and all(matches(GPU_UUID, gpu) for gpu in gpus))
    _require(baseline['quant'] == MODEL['quant'] and baseline['parity'] is True and baseline['stage1_ok'] is True)
    for tier in ('tier1', 'tier2'):
        samples = baseline['gpu_results'][tier]
        _require(len(samples) == 2 and {sample['gpu'] for sample in samples} == set(gpus)
                 and all(sample['parity'] is True and _number(sample['decode_tok_s'])
                         for sample in samples), 'baseline_measurement_invalid')
    base_pair = {sample['gpu']: sample['decode_tok_s'] for sample in baseline['gpu_results']['tier2']}
    base_rate = sum(base_pair.values()) / 2
    _require(math.isclose(base_rate, baseline['decode_tok_s'], rel_tol=1e-6))
    ranked = _ranked(handoff, board, allow_empty=True)
    _require(ranked, 'candidate_measurement_missing')
    # Require agreement across the two measured devices.
    improved = [row for row in ranked if all(
        sample['decode_tok_s'] > base_pair[sample['gpu']] for sample in row['gpu_results']['tier2']
    )]
    best = (improved or ranked)[0]
    verdict = 'improved' if improved else 'flat'
    evidence = {
        'mode': 'live', 'campaign_id': cid, 'wave_id': wave, 'identity': release, 'counts': counts,
        'pipeline': _lineage(handoff['pipeline']), 'verdict': verdict,
        'baseline_decode_tok_s': base_rate, 'candidate_id': best['id'],
        'candidate_decode_tok_s': best['decode_tok_s'],
        'stock_sha256': pins['stock'], 'engine_revision': handoff['engine_revision'],
        'artifacts': dict(zip(ARTIFACTS, (request_sha, handoff_sha, board_sha, inputs_sha), strict=True)),
        'accounting': handoff.get('accounting', {}),
    }
    if verdict == 'flat':
        # Publish an immutable input for RSI. A handoff alone grants no release.
        path = directory / 'release-rsi-handoff.json'
        handoff = {'schema': 'factory.bluezone-rsi-handoff/1', 'evidence': evidence}
        if not path.exists():
            atomic_json(path, handoff)
        _require(read_object(path) == handoff)
        evidence = dict(evidence, rsi_handoff_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    return evidence


def rsi_decision(journal, evidence):
    """Read the existing RSI journal. Both immutable events must match the wave."""
    if journal is None or not journal.is_file():
        return None
    expected = {key: evidence[key] for key in ('campaign_id', 'wave_id', 'rsi_handoff_sha256')}
    expected['m2_sha'] = evidence['identity']['m2_sha']
    expected['leaderboard_sha256'] = evidence['artifacts']['leaderboard']
    handoff_id = 'bluezone-release-handoff/' + expected['rsi_handoff_sha256']
    decision_id = 'bluezone-release-decision/' + expected['rsi_handoff_sha256']
    try:
        with sqlite3.connect(journal.resolve().as_uri() + '?mode=ro', uri=True, timeout=1) as db:
            rows = db.execute(
                'SELECT id,type,payload,previous_hash,event_hash FROM events WHERE id IN (?,?) ORDER BY seq',
                (handoff_id, decision_id),
            ).fetchall()
    except sqlite3.Error:
        return None
    if len(rows) != 2:
        return None
    for eid, kind, data, previous, digest in rows:
        envelope = {'id': eid, 'type': kind, 'payload': json.loads(data), 'previous': previous}
        wire = json.dumps(envelope, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()
        _require(hashlib.sha256(wire).hexdigest() == digest, 'rsi_journal_invalid')
    receipt, decision = rows
    payload = json.loads(decision[2])
    disposition = payload.pop('disposition', None)
    _require(receipt[0:2] == (handoff_id, 'bluezone_release_handoff_verified')
             and decision[0:2] == (decision_id, 'bluezone_release_decided')
             and json.loads(receipt[2]) == expected
             and payload == {**expected, 'verified_handoff': receipt[4]}
             and disposition in {'accept_flat', 'reject'}, 'rsi_decision_invalid')
    return {'receipt_sha256': receipt[4], 'decision_sha256': decision[4], 'disposition': disposition}


def release_receipt(evidence, sha, *, rsi=None):
    """Validate the browser-visible receipt and copy only typed provenance."""
    identity = evidence['identity']
    _require(identity.get('executor_sha') == identity.get('m2_sha') == sha, 'deployment_sha_mismatch')
    expected = workload()
    _require(all(identity.get(key) == val for key, val in expected.items()), 'workload_pin_mismatch')
    _require(matches(SHA, identity.get('source_tree')) and matches(DIGEST, identity.get('frontend_sha256')))
    cid = campaign_id(sha)
    wave = f'gui-wave-{cid}-iter1'
    _require(evidence.get('mode') == 'live' and evidence.get('campaign_id') == cid
             and evidence.get('wave_id') == wave, 'live_campaign_identity_missing')
    artifacts = evidence['artifacts']
    _require(all(matches(DIGEST, artifacts.get(key)) for key in ARTIFACTS), 'artifact_provenance_invalid')
    _require(matches(DIGEST, evidence.get('stock_sha256')) and matches(SHA, evidence.get('engine_revision')))
    verdict = evidence['verdict']
    baseline = evidence['baseline_decode_tok_s']
    rate = evidence.get('candidate_decode_tok_s')
    candidate = evidence.get('candidate_id')
    _require(verdict in {'improved', 'flat'} and _number(baseline))
    _require(matches(re.compile(re.escape(wave) + r'-[1-9][0-9]?'), candidate) and _number(rate),
             'candidate_measurement_missing')
    if verdict == 'improved':
        _require(rate > baseline)
    accounting = evidence.get('accounting') or {}
    tokens = accounting.get('scheduler_observed_tokens')
    _require(tokens is None or (type(tokens) is int and tokens >= 0))
    cost = accounting.get('cost_usd')
    _require(cost is None or (type(cost) in (int, float) and math.isfinite(cost) and cost >= 0))
    result = {
        'm2_sha': sha, 'campaign_id': cid, 'wave_id': wave, 'state': 'passed', 'reason': verdict,
        'identity': {**expected, **{key: identity[key] for key in ('m2_sha', 'executor_sha', 'source_tree', 'frontend_sha256')}},
        'counts': _bound(evidence['counts']), 'pipeline': _lineage(evidence['pipeline']),
        'artifacts': {key: artifacts[key] for key in ARTIFACTS}, 'stock_sha256': evidence['stock_sha256'],
        'engine_revision': evidence['engine_revision'], 'baseline_decode_tok_s': baseline,
        'candidate_decode_tok_s': rate, 'candidate_id': candidate,
        'accounting': {'scheduler_observed_tokens': tokens, 'cost_usd': cost},
    }
    if verdict == 'flat':
        handoff_sha = evidence.get('rsi_handoff_sha256')
        _require(matches(DIGEST, handoff_sha), 'rsi_handoff_invalid')
        result['rsi_handoff_sha256'] = handoff_sha
        keys = ('receipt_sha256', 'decision_sha256')
        if not rsi:
            result.update(state='pending', reason='rsi_decision_missing')
        else:
            _require(all(matches(DIGEST, rsi.get(key)) for key in keys), 'rsi_decision_invalid')
            _require(rsi.get('disposition') in {'accept_flat', 'reject'}, 'rsi_decision_invalid')
            result['rsi'] = {**{key: rsi[key] for key in keys}, 'disposition': rsi['disposition']}
            if rsi['disposition'] == 'reject':
                result.update(state='failed', reason='rsi_rejected')
    return result

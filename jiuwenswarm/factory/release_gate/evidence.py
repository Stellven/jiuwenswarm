"""Derive release evidence from retained worker artifacts and the RSI journal."""
from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3

from ..contract import atomic_json
from ..gui_wave_isolation import GPU_UUID
from .contract import (
    CAP, DIGEST, IDENTIFIER, MODEL, SHA, SHAPE, TARGET, GateError, campaign_id, matches, read_object, validate_wave_request,
    wave_scope, workload,
)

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


def _coverage(counts, coverage):
    _require(coverage.keys() == {'planned', 'admitted', 'distinct', 'paired'})
    previous = set(range(1, CAP + 1))
    for key in ('planned', 'admitted', 'distinct', 'paired'):
        cells = coverage[key]
        _require(isinstance(cells, list) and all(type(cell) is int for cell in cells))
        current = set(cells)
        _require(len(cells) == len(current) and current <= previous, 'candidate_cap_invalid')
        previous = current
    _require(coverage['paired'], 'candidate_measurement_missing')
    expected = {key: len(coverage[key]) for key in ('planned', 'admitted', 'distinct')}
    _require(all(type(counts.get(key)) is int and counts[key] == size for key, size in expected.items()),
             'candidate_cap_invalid')
    return expected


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


def delivery_scope(scope, batch, row):
    source = row['source']
    return {
        **{key: scope[key] for key in ('campaign_id', 'wave_id', 'iteration')},
        **{key: scope['identity'][key] for key in ('m2_sha', 'prompt_sha256', 'matrix_sha256')},
        'id': row.get('combo_id', row.get('id')),
        'cell': batch['cells'][row['node_id']], 'node_id': row['node_id'],
        'package_id': row['package_id'], 'bundle_sha256': row['bundle_sha256'],
        'base_commit': source['base_commit'], 'head_tree': source['head_tree'],
        **{key: batch[key] for key in LINEAGE},
    }


def _batches(directory, pipeline, wave):
    from .ontology import verify_plan

    planned, admitted, batches = set(), set(), {}
    for batch in pipeline:
        batch_id = batch['batch_id']
        _require(matches(re.compile(re.escape(wave) + r'-batch[1-9][0-9]*'), batch_id)
                 and batch_id not in batches, 'task_provenance_invalid')
        cells = batch['cells']
        graph, graph_sha = _read(directory / batch['plan_id'] / 'graph.json')
        contract_sha = hashlib.sha256((directory / batch['intent_id'] / 'contract.yaml').read_bytes()).hexdigest()
        _require((graph_sha, contract_sha) == (batch['graph_sha256'], batch['contract_sha256'])
                 and verify_plan(graph, len(cells)) == cells.keys(), 'task_provenance_invalid')
        used = list(cells.values())
        nodes = batch['admitted']
        _require(len(used) == len(set(used)) and not planned.intersection(used)
                 and len(nodes) == len(set(nodes)) and set(nodes) <= cells.keys(), 'candidate_cap_invalid')
        planned.update(used)
        admitted.update(cells[node] for node in nodes)
        batches[batch_id] = batch
    return planned, admitted, batches


def _lab_tiers(directory, row, scope, pins, binary_sha, delivery):
    digests = {}
    for tier, results in row.get('gpu_results', {}).items():
        _require(tier in {'tier1', 'tier2'})
        number = int(tier[-1])
        native, digest = _read(directory / 'lab' / f"{row['id']}-{tier}.json")
        _require(native.get('scope') == scope and native.get('delivery') == delivery
                 and native.get('id') == row['id'] and native.get('tier') == number
                 and native.get('executable_sha256') == binary_sha and native.get('input_sha256') == pins
                 and native.get('results') == results, 'invalid_release_evidence')
        digests[tier] = digest
    return digests


def wave_evidence(directory, release, cid):
    from ..gui_wave_executor import _ranked

    scope = wave_scope(release, cid)
    wave = scope['wave_id']
    request, request_sha = _read(directory / 'wave-request.json')
    handoff, handoff_sha = _read(directory / 'wave-handoff.json')
    board, board_sha = _read(directory / f'{wave}-leaderboard.json')
    inputs, inputs_sha = _read(directory / 'lab/inputs.json')
    validate_wave_request(request, scope)
    _require(directory.name == wave and handoff['scope'] == board['scope'] == inputs['scope'] == scope
             and inputs.get('execution_mode') == 'live'
             and handoff['release_gate'] == release
             and handoff['continuous_campaign_id'] == cid
             and handoff['campaign_id'] == board['campaign_id'] == inputs['campaign_id'] == wave
             and handoff['target_profile'] == board['target'] == TARGET
             and handoff['dimension_shape'] == dict(SHAPE))
    pins = inputs['sha256']
    _require(pins['model'] == MODEL['sha256'] and inputs['model_size'] == MODEL['size']
             and inputs['quant'] == MODEL['quant'] and inputs['kv'] == MODEL['kv']
             and matches(DIGEST, pins.get('stock')), 'measured_model_pin_invalid')
    baselines = [row for row in board['results'] if row.get('role') == 'baseline']
    _require(len(baselines) == 1 and baselines[0]['id'] == 'stock-q4-k-m')
    baseline = baselines[0]
    results = {row['id']: row for row in board['results'] if row is not baseline}
    _require(results, 'candidate_measurement_missing')
    lineage = _lineage(handoff['pipeline'])
    planned, admitted, batches = _batches(directory, handoff['pipeline'], wave)
    deliveries = handoff['deliveries']
    _require(set(results) == {row['combo_id'] for row in deliveries}
             and len(results) == len(deliveries) == len(board['results']) - 1)
    revision = handoff['engine_revision']
    distinct, trees, proofs = set(), set(), {}
    for position, row in enumerate(deliveries, 1):
        candidate = row['combo_id']
        batch = batches[row['batch_id']]
        binding = delivery_scope(scope, batch, row)
        cell, tree = binding['cell'], binding['head_tree']
        _require(candidate == f'{wave}-{position}' and cell not in distinct and tree not in trees
                 and row['node_id'] in batch['admitted'] and binding == row['release_scope']
                 and binding['base_commit'] == revision and matches(SHA, tree)
                 and matches(DIGEST, binding['bundle_sha256']) and row['quant'] == MODEL['quant'])
        distinct.add(cell)
        trees.add(tree)
        result = results[candidate]
        build, build_sha = _read(directory / 'builds' / f'{candidate}.json')
        _require(build.get('release_scope') == binding)
        binary_sha = row['executable_sha256']
        if binary_sha is None:
            _require(build.get('status') == result.get('status') == 'build_failed'
                     and not result.get('gpu_results') and result.get('parity') is False)
            continue
        _require(matches(DIGEST, binary_sha) and build.get('executable_sha256') == binary_sha
                 and build.get('status') == 'succeeded' and build.get('image_built') is False
                 and all(build.get(key) == binding[key] for key in ('base_commit', 'head_tree'))
                 and result.get('quant') == MODEL['quant'] and result.get('gpu_results', {}).get('tier1'))
        proofs[candidate] = {'delivery': binding, 'build': build_sha, 'executable_sha256': binary_sha,
                             **_lab_tiers(directory, result, scope, pins, binary_sha, binding)}
    gpus = handoff['gpu_ids']
    _require(gpus == inputs['gpu_ids'] and len(set(gpus)) == 2 and all(matches(GPU_UUID, gpu) for gpu in gpus))
    vram_limit = handoff['vram_limit_mib']
    _require(_number(vram_limit))
    _require(baseline['quant'] == MODEL['quant'] and baseline['parity'] is True and baseline['stage1_ok'] is True)
    stock_proof = _lab_tiers(directory, baseline, scope, pins, pins['stock'], None)
    for tier in ('tier1', 'tier2'):
        samples = baseline['gpu_results'][tier]
        _require(len(samples) == 2 and {sample['gpu'] for sample in samples} == set(gpus)
                 and all(sample['parity'] is True and _number(sample['decode_tok_s'])
                         and _number(sample['vram_peak_mib']) and sample['vram_peak_mib'] <= vram_limit
                         and _number(sample['ttft_p95_ms']) and _number(sample['itl_p95_ms'])
                         for sample in samples), 'baseline_measurement_invalid')
    base_pair = {sample['gpu']: sample['decode_tok_s'] for sample in baseline['gpu_results']['tier2']}
    base_rate = sum(base_pair.values()) / 2
    _require(math.isclose(base_rate, baseline['decode_tok_s'], rel_tol=1e-6))
    ranked = _ranked(handoff, board, allow_empty=True)
    _require(all(row['id'] in proofs for row in ranked), 'candidate_measurement_missing')
    coverage = {'planned': sorted(planned), 'admitted': sorted(admitted), 'distinct': sorted(distinct),
                'paired': sorted(proofs[row['id']]['delivery']['cell'] for row in ranked)}
    counts = _coverage(handoff['counts'], coverage)
    # Require agreement across the two measured devices.
    improved = [row for row in ranked if all(
        sample['decode_tok_s'] > base_pair[sample['gpu']] for sample in row['gpu_results']['tier2']
    )]
    best = (improved or ranked)[0]
    verdict = 'improved' if improved else 'flat'
    evidence = {
        **scope, 'mode': inputs['execution_mode'], 'counts': counts, 'coverage': coverage,
        'pipeline': lineage, 'verdict': verdict, 'paired_evidence': {'stock': stock_proof, 'candidate': proofs[best['id']]},
        'baseline_decode_tok_s': base_rate, 'candidate_id': best['id'],
        'candidate_decode_tok_s': best['decode_tok_s'],
        'stock_sha256': pins['stock'], 'engine_revision': handoff['engine_revision'],
        'artifacts': dict(zip(ARTIFACTS, (request_sha, handoff_sha, board_sha, inputs_sha), strict=True)),
        'accounting': handoff.get('accounting', {}),
    }
    if verdict == 'flat' and counts['admitted'] == CAP:
        # Publish an immutable input for RSI. A handoff alone grants no release.
        path = directory / 'release-rsi-handoff.json'
        handoff = {'schema': 'factory.bluezone-rsi-handoff/2', 'evidence': evidence}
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
    _require(matches(SHA, identity.get('source_tree')) and matches(DIGEST, identity.get('frontend_sha256')))
    cid = campaign_id(sha)
    scope = wave_scope(identity, cid)
    wave = scope['wave_id']
    _require(evidence.get('mode') == 'live' and evidence.get('campaign_id') == cid
             and evidence.get('wave_id') == wave and type(evidence.get('iteration')) is int
             and evidence['iteration'] == scope['iteration'], 'live_campaign_identity_missing')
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
    coverage = evidence['coverage']
    counts = _coverage(evidence['counts'], coverage)
    lineage = _lineage(evidence['pipeline'])
    paired = evidence['paired_evidence']
    proof = paired['candidate']
    delivery = proof['delivery']
    scope_fields = ('campaign_id', 'wave_id', 'iteration')
    identity_fields = ('m2_sha', 'prompt_sha256', 'matrix_sha256')
    delivery_ids = ('node_id', 'package_id')
    _require(delivery['id'] == candidate and int(candidate.rsplit('-', 1)[1]) <= counts['distinct']
             and type(delivery['iteration']) is int and type(delivery['cell']) is int
             and all(delivery[key] == scope[key] for key in scope_fields)
             and all(delivery[key] == identity[key] for key in identity_fields)
             and all(matches(IDENTIFIER, delivery.get(key)) for key in delivery_ids)
             and delivery['cell'] in coverage['paired'] and delivery['base_commit'] == evidence['engine_revision']
             and matches(SHA, delivery['head_tree']) and matches(DIGEST, delivery['bundle_sha256'])
             and {key: delivery[key] for key in LINEAGE} in lineage, 'task_provenance_invalid')
    tiers = ('tier1', 'tier2')
    build_fields = ('build', 'executable_sha256', *tiers)
    _require(all(matches(DIGEST, proof.get(key)) for key in build_fields)
             and all(matches(DIGEST, paired['stock'].get(key)) for key in tiers),
             'artifact_provenance_invalid')
    if verdict == 'improved':
        _require(rate > baseline)
    accounting = evidence.get('accounting') or {}
    tokens = accounting.get('scheduler_observed_tokens')
    _require(tokens is None or (type(tokens) is int and tokens >= 0))
    cost = accounting.get('cost_usd')
    _require(cost is None or (type(cost) in (int, float) and math.isfinite(cost) and cost >= 0))
    result = {
        'm2_sha': sha, 'campaign_id': cid, 'wave_id': wave, 'iteration': scope['iteration'],
        'state': 'passed', 'reason': verdict,
        'identity': {**expected, **{key: identity[key] for key in ('m2_sha', 'executor_sha', 'source_tree', 'frontend_sha256')}},
        'counts': counts, 'coverage': coverage, 'pipeline': lineage,
        'paired_evidence': {
            'stock': {key: paired['stock'][key] for key in tiers},
            'candidate': {
                **{key: proof[key] for key in build_fields},
                'delivery': {key: delivery[key] for key in (
                    *scope_fields, *identity_fields, *delivery_ids, *LINEAGE,
                    'id', 'cell', 'base_commit', 'head_tree', 'bundle_sha256',
                )},
            },
        },
        'artifacts': {key: artifacts[key] for key in ARTIFACTS}, 'stock_sha256': evidence['stock_sha256'],
        'engine_revision': evidence['engine_revision'], 'baseline_decode_tok_s': baseline,
        'candidate_decode_tok_s': rate, 'candidate_id': candidate,
        'accounting': {'scheduler_observed_tokens': tokens, 'cost_usd': cost},
    }
    if counts['admitted'] != CAP:
        result.update(state='failed', reason='candidate_admission_incomplete')
    elif verdict == 'flat':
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

import json
from copy import deepcopy

import pytest

from jiuwenswarm.factory.lab_quality import (
    build_quality_receipt,
    normalize_quality_plan,
    requires_quality,
    verify_quality_receipt,
)
from jiuwenswarm.factory.release import digest_of


def quality_inputs(size=400):
    reference = dict(candidate_id='stock-q8', engine_sha256='1' * 64, model_sha256='2' * 64, launch_sha256='3' * 64)
    candidate = dict(candidate_id='candidate-q2', engine_sha256='4' * 64, model_sha256='5' * 64,
                     launch_sha256='6' * 64)
    evidence_digests = dict(dataset_sha256='7' * 64, scorer_sha256='8' * 64, corpus_sha256='9' * 64)
    case_ids = [f'case-{index}' for index in range(size)]
    plan = dict(reference=reference, candidate=candidate, **evidence_digests, case_ids=case_ids,
                corpus_token_count=2048, perplexity_max_ratio=1.05)
    evidence = {arm: dict(identity=dict(identity), **evidence_digests,
                          cases=[dict(id=case, correct=index % 2 == 0) for index, case in enumerate(case_ids)],
                          perplexity=dict(value=10.0, token_count=2048))
                for arm, identity in (('reference', reference), ('candidate', candidate))}
    return plan, evidence


@pytest.mark.parametrize(('traits', 'policy', 'expected'), [
    (None, None, False), (['C:C1.fuse', 'D:D2.layout', 'R:R5.capture'], 'bit_exact', False),
    (['D:D1.quant'], 'bit_exact', True), (['D:D5.kv', 'R:R8'], None, True), ('D8', None, True),
    (['D:D10.future', 'D:D50.future'], None, False), ([], 'quality_non_inferiority', True),
])
def test_gate_policy_uses_exact_trait_family(traits, policy, expected):
    assert requires_quality(traits, policy) is expected


def test_quality_receipt_recomputes_paired_results_and_binds_candidate():
    plan, evidence = quality_inputs()
    evidence['candidate']['cases'].reverse()
    evidence['candidate']['perplexity']['value'] = 10.2
    receipt = build_quality_receipt(plan, **evidence)
    assert receipt['result']['verdict'] == 'pass'
    assert receipt['result']['accuracy']['margin_pp'] == 1
    assert receipt['result']['accuracy']['loss_pp'] == 0
    assert receipt['result']['accuracy']['ci_high_pp'] <= 1
    assert receipt['result']['accuracy']['n_pairs'] == len(plan['case_ids'])
    assert receipt['result']['perplexity']['ratio'] == pytest.approx(1.02)
    assert verify_quality_receipt(json.loads(json.dumps(receipt)), candidate=plan['candidate']) == receipt
    assert build_quality_receipt(plan, **evidence)['sha256'] == receipt['sha256']
    with pytest.raises(ValueError, match='expected candidate identity'):
        verify_quality_receipt(receipt, candidate=dict(plan['candidate'], launch_sha256='f' * 64))


def test_tiny_perfect_agreement_does_not_establish_one_point_non_inferiority():
    plan, evidence = quality_inputs(size=2)
    result = build_quality_receipt(plan, **evidence)['result']
    assert result['accuracy']['loss_pp'] == 0
    assert result['accuracy']['ci_high_pp'] > result['accuracy']['margin_pp']
    assert result['verdict'] == 'inconclusive'


@pytest.mark.parametrize(('change', 'reason', 'verdict'), [
    ('missing', 'candidate_evidence_missing', 'inconclusive'),
    ('wrong_identity', 'candidate_identity_mismatch', 'inconclusive'),
    ('wrong_dataset', 'candidate_dataset_mismatch', 'inconclusive'),
    ('wrong_scorer', 'candidate_scorer_mismatch', 'inconclusive'),
    ('wrong_corpus', 'candidate_corpus_mismatch', 'inconclusive'),
    ('duplicate_case', 'candidate_cases_incomplete_or_invalid', 'inconclusive'),
    ('incomplete_case_set', 'candidate_cases_incomplete_or_invalid', 'inconclusive'),
    ('non_boolean_score', 'candidate_cases_incomplete_or_invalid', 'inconclusive'),
    ('non_finite_perplexity', 'candidate_perplexity_missing_or_invalid', 'inconclusive'),
    ('wrong_token_count', 'candidate_perplexity_missing_or_invalid', 'inconclusive'),
    ('missing_threshold', 'perplexity_threshold_missing', 'inconclusive'),
    ('perplexity_failure', 'perplexity_ratio_exceeded', 'fail'),
    ('accuracy_failure', 'accuracy_margin_exceeded', 'fail'),
    ('accuracy_uncertain', 'accuracy_uncertain', 'inconclusive'),
])
def test_quality_receipt_fails_closed_or_stays_inconclusive(change, reason, verdict):
    plan, evidence = quality_inputs(20 if change == 'accuracy_uncertain' else 400)
    candidate = evidence['candidate']
    if change == 'missing':
        evidence['candidate'] = None
    elif change == 'wrong_identity':
        candidate['identity']['engine_sha256'] = 'f' * 64
    elif change in ('wrong_dataset', 'wrong_scorer', 'wrong_corpus'):
        candidate[change.removeprefix('wrong_') + '_sha256'] = 'f' * 64
    elif change == 'duplicate_case':
        candidate['cases'][-1] = dict(candidate['cases'][0])
    elif change == 'incomplete_case_set':
        candidate['cases'].pop()
    elif change == 'non_boolean_score':
        candidate['cases'][0]['correct'] = 1
    elif change == 'non_finite_perplexity':
        candidate['perplexity']['value'] = float('nan')
    elif change == 'wrong_token_count':
        candidate['perplexity']['token_count'] = 2047
    elif change == 'missing_threshold':
        plan.pop('perplexity_max_ratio')
    elif change == 'perplexity_failure':
        candidate['perplexity']['value'] = 11
    elif change == 'accuracy_failure':
        for row in candidate['cases']:
            row['correct'] = False
    elif change == 'accuracy_uncertain':
        for row in candidate['cases']:
            row['correct'] = not row['correct']

    receipt = build_quality_receipt(plan, **evidence)
    assert receipt['result']['verdict'] == verdict
    assert reason in receipt['result']['reasons']
    assert verify_quality_receipt(receipt) == receipt


def test_verifier_rejects_resealed_forged_pass_and_mutated_evidence():
    plan, evidence = quality_inputs()
    receipt = build_quality_receipt(plan, reference=evidence['reference'])
    receipt['result']['verdict'] = 'pass'
    receipt['sha256'] = digest_of({key: value for key, value in receipt.items() if key != 'sha256'})
    with pytest.raises(ValueError, match='result differs'):
        verify_quality_receipt(receipt)

    receipt = build_quality_receipt(plan, **evidence)
    original = deepcopy(receipt)
    evidence['candidate']['cases'].clear()
    assert receipt == original
    receipt['evidence']['candidate']['cases'][0]['correct'] = False
    with pytest.raises(ValueError, match='result differs'):
        verify_quality_receipt(receipt)


def test_plan_rejects_weakened_margin_and_a_relabelled_self_comparison():
    plan, evidence = quality_inputs()
    with pytest.raises(ValueError, match='one percentage point'):
        build_quality_receipt(dict(plan, accuracy_margin_pp=1.1), **evidence)
    comparison = dict(plan, reference=dict(plan['candidate'], candidate_id='different-label'))
    with pytest.raises(ValueError, match='must differ in engine, model, or launch'):
        build_quality_receipt(comparison, **evidence)


def test_normalize_quality_plan_pins_defaults_without_mutating_input():
    plan, _ = quality_inputs()
    plan.pop('perplexity_max_ratio')
    normalized = normalize_quality_plan(plan)
    assert normalized['accuracy_margin_pp'] == 1.0
    assert normalized['perplexity_max_ratio'] is None
    assert normalized == normalize_quality_plan(normalized)
    assert 'accuracy_margin_pp' not in plan
    normalized['candidate']['candidate_id'] = 'other'
    assert plan['candidate']['candidate_id'] == 'candidate-q2'

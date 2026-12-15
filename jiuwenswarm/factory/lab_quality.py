"""Seal and verify paired held-out quality evidence for Factory Lab promotion."""

import math
import re
from collections.abc import Iterable, Mapping
from copy import deepcopy
from statistics import NormalDist

from .ccs.paired_accuracy.paired import newcombe_paired
from .lab_screening import POLICIES, QUALITY
from .release import digest_of


QUALITY_RECEIPT_SCHEMA = 'factory.lab-quality-receipt/1'
IDENTITY_FIELDS = frozenset({'candidate_id', 'engine_sha256', 'model_sha256', 'launch_sha256'})
_EVIDENCE_DIGESTS = ('dataset_sha256', 'scorer_sha256', 'corpus_sha256')
_PLAN_REQUIRED = {'candidate', 'reference', 'case_ids', 'corpus_token_count', *_EVIDENCE_DIGESTS}
_PLAN_OPTIONAL = {'accuracy_margin_pp', 'perplexity_max_ratio', 'protocol'}
_QUALITY_TRAIT = re.compile(r'(?:D:)?D(?:1|5|8)(?:[.:_-].*)?')
_SHA256 = re.compile(r'[0-9a-f]{64}')
_ACCURACY_CONFIDENCE = 0.95
_ACCURACY_Z = NormalDist().inv_cdf((1 + _ACCURACY_CONFIDENCE) / 2)


def requires_quality(traits, gate_policy=None):
    """Return whether the sealed active traits or declared policy require quality evidence."""
    if gate_policy is not None and (not isinstance(gate_policy, str) or gate_policy not in POLICIES):
        raise ValueError('Unknown quality gate policy')
    if traits is None or isinstance(traits, str):
        traits = () if traits is None else (traits,)
    if not isinstance(traits, Iterable) or isinstance(traits, (bytes, Mapping)):
        raise ValueError('Active quality traits must be strings')
    traits = tuple(traits)
    if not all(isinstance(trait, str) and trait for trait in traits):
        raise ValueError('Active quality traits must be strings')
    return gate_policy == QUALITY or any(_QUALITY_TRAIT.fullmatch(trait) for trait in traits)


def _sha256(value):
    return isinstance(value, str) and _SHA256.fullmatch(value) is not None


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _finite(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _identity(value):
    return (isinstance(value, dict) and set(value) == IDENTITY_FIELDS and _text(value['candidate_id'])
            and all(_sha256(value[key]) for key in IDENTITY_FIELDS - {'candidate_id'}))


NATIVE_PROTOCOL = 'gsm8k-ppl/2'
ARCHIVE_PROTOCOL = 'ifbench-ppl/2'


def _validate_protocol(protocol, tokens):
    if not isinstance(protocol, dict) or protocol.get('version') not in (NATIVE_PROTOCOL, ARCHIVE_PROTOCOL):
        raise ValueError('Unknown held-out scoring protocol')
    context, chunks = protocol.get('context'), protocol.get('chunks')
    if (type(context) is not int or context < 4 or context % 2 or type(chunks) is not int or chunks < 2
            or protocol.get('batch') != context or tokens != chunks * (context // 2 - 1)):
        raise ValueError('Invalid pinned perplexity context, batch, chunks or token count')
    for role in ('candidate', 'reference'):
        pin = protocol.get(role)
        if not isinstance(pin, dict) or not _sha256(pin.get('perplexity_sha256')):
            raise ValueError(f'{role}: missing pinned perplexity executable')
        if protocol['version'] == NATIVE_PROTOCOL:
            libs = pin.get('libraries')
            if (not _text(protocol.get('gpu_uuid')) or not isinstance(libs, dict)
                    or any(not _text(name) or name == '@executable' or not _sha256(sha)
                           for name, sha in libs.items())):
                raise ValueError(f'{role}: missing admitted native runtime')


def verify_runtime(plan, role, evidence):
    """Use the same checks when sealing, reporting and replaying retained evidence."""
    from .bluezone_runtime import verify_trace

    spec = plan['protocol']
    if evidence.get('protocol_sha256') != digest_of(spec):
        raise ValueError('Scoring protocol mismatch')
    pin = spec[role]
    if spec['version'] == ARCHIVE_PROTOCOL:
        if not _sha256(evidence.get('requests_sha256')):
            raise ValueError('Missing managed request audit')
        return
    if evidence.get('gpu_uuid') != spec['gpu_uuid']:
        raise ValueError('Wrong quality GPU')
    libs = pin['libraries']
    for kind, sha in [('server', plan[role]['engine_sha256']), ('perplexity', pin['perplexity_sha256'])]:
        trace = evidence.get('runtime', {}).get(kind)
        verify_trace(trace, libs, sha)
        # Shared builds must show their inference code in both processes. Ignore SONAME aliases.
        app = {value for key, value in libs.items() if not key.startswith('cuda/')}
        mapped = {value for key, value in trace.items() if key != '@executable' and not key.startswith('cuda/')}
        required = {value for key, value in libs.items()
                    if key.split('/')[-1].split('.so')[0] in ('libllama', 'libggml', 'libggml-cuda')}
        if (app and not mapped) or not required <= mapped:
            raise ValueError(f'{kind}: missing runtime mapping evidence')


def normalize_quality_plan(plan):
    """Validate and copy the plan, explicitly pinning its default limits."""
    if not isinstance(plan, dict) or not _PLAN_REQUIRED <= set(plan) <= _PLAN_REQUIRED | _PLAN_OPTIONAL:
        raise ValueError('Quality plan requires candidate, reference, and pinned held-out workloads')
    if not all(_identity(plan[arm]) for arm in ('reference', 'candidate')):
        raise ValueError('Quality plan must pin each arm ID, engine, model, and launch SHA-256')
    if all(plan['reference'][key] == plan['candidate'][key] for key in IDENTITY_FIELDS - {'candidate_id'}):
        raise ValueError('Reference and candidate must differ in engine, model, or launch identity')
    if not all(_sha256(plan[key]) for key in _EVIDENCE_DIGESTS):
        raise ValueError('Quality plan must pin dataset, scorer, and perplexity corpus SHA-256')
    cases = plan['case_ids']
    if not isinstance(cases, list) or not cases or not all(_text(case) for case in cases) or len(set(cases)) != len(cases):
        raise ValueError('Quality plan requires distinct held-out case IDs')
    tokens = plan['corpus_token_count']
    if type(tokens) is not int or tokens <= 0:
        raise ValueError('Quality plan requires a positive corpus token count')
    if 'protocol' in plan:
        _validate_protocol(plan['protocol'], tokens)
    margin = plan.get('accuracy_margin_pp', 1.0)
    if not _finite(margin) or not 0 <= margin <= 1:
        raise ValueError('Accuracy margin must be between zero and one percentage point')
    ratio = plan.get('perplexity_max_ratio')
    if ratio is not None and (not _finite(ratio) or ratio <= 0):
        raise ValueError('Perplexity maximum ratio must be positive and finite')
    return deepcopy(dict(plan, accuracy_margin_pp=float(margin),
                         perplexity_max_ratio=None if ratio is None else float(ratio)))


def _copy_evidence(evidence):
    if evidence is not None and not isinstance(evidence, dict):
        raise ValueError('Arm evidence must be an object or null')
    copied = deepcopy(evidence)
    perplexity = (copied or {}).get('perplexity')
    if isinstance(perplexity, dict):
        value = perplexity.get('value')
        if type(value) in (int, float) and not _finite(value):
            perplexity['value'] = None
    return copied


def _arm_findings(plan, evidence, arm):
    if evidence is None:
        return None, None, [f'{arm}_evidence_missing']
    if not _identity(evidence.get('identity')) or evidence['identity'] != plan[arm]:
        return None, None, [f'{arm}_identity_mismatch']
    if evidence.get('scorer_sha256') != plan['scorer_sha256']:
        return None, None, [f'{arm}_scorer_mismatch']

    if 'protocol' in plan:
        try:
            verify_runtime(plan, arm, evidence)
        except (KeyError, TypeError, ValueError, AttributeError):
            return None, None, [f'{arm}_runtime_mismatch']
    cases = evidence.get('cases')
    pairs = None
    perplexity = None
    reasons = []
    if evidence.get('dataset_sha256') != plan['dataset_sha256']:
        reasons.append(f'{arm}_dataset_mismatch')
    else:
        if isinstance(cases, list) and all(
            isinstance(row, dict) and _text(row.get('id')) and type(row.get('correct')) is bool for row in cases
        ):
            matched = {row['id']: row['correct'] for row in cases}
            if len(matched) == len(cases) and matched.keys() == set(plan['case_ids']):
                pairs = matched
        if pairs is None:
            reasons.append(f'{arm}_cases_incomplete_or_invalid')

    measured = evidence.get('perplexity')
    if evidence.get('corpus_sha256') != plan['corpus_sha256']:
        reasons.append(f'{arm}_corpus_mismatch')
    elif (isinstance(measured, dict) and type(measured.get('token_count')) is int
          and measured['token_count'] == plan['corpus_token_count']
          and _finite(measured.get('value')) and measured['value'] >= 1):
        perplexity = float(measured['value'])
    else:
        reasons.append(f'{arm}_perplexity_missing_or_invalid')
    return pairs, perplexity, reasons


def _accuracy(reference, candidate, plan):
    # Newcombe method 10 at one fixed, predeclared look. The paired accuracy
    # capsule's group-sequential critical value applies to its own checkpoints.
    counts = {(True, True): 0, (True, False): 0, (False, True): 0, (False, False): 0}
    for key in plan['case_ids']:
        counts[reference[key], candidate[key]] += 1
    both, reference_only, candidate_only, neither = counts.values()
    loss, low, high = newcombe_paired(both, reference_only, candidate_only, neither, _ACCURACY_Z)
    count = len(plan['case_ids'])
    if not (reference_only or candidate_only):
        # Perfect sample agreement can make plug-in correlation collapse the
        # interval. Bound each unobserved discordance probability by inverting
        # its zero-count binomial likelihood at the corresponding tail level.
        tail = (1 - _ACCURACY_CONFIDENCE) / 2
        bound = -math.expm1(math.log(tail) / count)
        low, high = min(low, -bound), max(high, bound)
    margin = plan['accuracy_margin_pp']
    low_pp, high_pp = 100 * low, 100 * high
    verdict = 'pass' if high_pp <= margin else 'fail' if low_pp > margin else 'inconclusive'
    return dict(verdict=verdict, confidence=_ACCURACY_CONFIDENCE, n_pairs=count, both_correct=both,
                reference_only_correct=reference_only, candidate_only_correct=candidate_only, neither_correct=neither,
                reference_accuracy=(both + reference_only) / count, candidate_accuracy=(both + candidate_only) / count,
                loss_pp=100 * loss, ci_low_pp=low_pp, ci_high_pp=high_pp, margin_pp=margin)


def _result(plan, evidence):
    ref_cases, ref_ppl, reasons = _arm_findings(plan, evidence['reference'], 'reference')
    cand_cases, cand_ppl, candidate_reasons = _arm_findings(plan, evidence['candidate'], 'candidate')
    reasons.extend(candidate_reasons)
    accuracy = _accuracy(ref_cases, cand_cases, plan) if ref_cases is not None and cand_cases is not None else None
    if accuracy is not None and accuracy['verdict'] != 'pass':
        reasons.append('accuracy_margin_exceeded' if accuracy['verdict'] == 'fail' else 'accuracy_uncertain')

    perplexity = None
    limit = plan['perplexity_max_ratio']
    if ref_ppl is not None and cand_ppl is not None:
        ratio = cand_ppl / ref_ppl
        ppl_verdict = 'inconclusive' if limit is None else 'pass' if ratio <= limit else 'fail'
        perplexity = dict(verdict=ppl_verdict, reference=ref_ppl, candidate=cand_ppl, ratio=ratio,
                          max_ratio=limit, token_count=plan['corpus_token_count'])
        if ppl_verdict == 'fail':
            reasons.append('perplexity_ratio_exceeded')
    if limit is None:
        reasons.append('perplexity_threshold_missing')

    verdict = 'inconclusive'
    if accuracy is not None and perplexity is not None and limit is not None:
        measured = {accuracy['verdict'], perplexity['verdict']}
        verdict = 'fail' if 'fail' in measured else 'pass' if measured == {'pass'} else 'inconclusive'
    return dict(verdict=verdict, reasons=reasons, accuracy=accuracy, perplexity=perplexity)


def build_quality_receipt(plan, *, reference=None, candidate=None):
    """Seal a pinned quality plan, normalized arm evidence, and recomputed verdict.

    Arm evidence binds identity and the plan's dataset, scorer, and corpus
    digests to per-case correctness and corpus perplexity. Callers obtain it
    from verified Lab custody before building a receipt. The digest provides
    integrity and is not a signature or an authorization to promote.
    """
    plan = normalize_quality_plan(plan)
    evidence = dict(reference=_copy_evidence(reference), candidate=_copy_evidence(candidate))
    receipt = dict(schema=QUALITY_RECEIPT_SCHEMA, plan=plan, evidence=evidence, result=_result(plan, evidence))
    try:
        return dict(receipt, sha256=digest_of(receipt))
    except (TypeError, ValueError) as exc:
        raise ValueError('Quality receipt evidence must be canonical JSON') from exc


def verify_quality_receipt(receipt, *, candidate=None):
    """Verify a receipt seal and independently recompute its evidence and verdict."""
    if (not isinstance(receipt, dict) or set(receipt) != {'schema', 'plan', 'evidence', 'result', 'sha256'}
            or receipt['schema'] != QUALITY_RECEIPT_SCHEMA or not _sha256(receipt['sha256'])
            or not isinstance(receipt['evidence'], dict) or set(receipt['evidence']) != {'reference', 'candidate'}):
        raise ValueError('Invalid Lab quality receipt')
    rebuilt = build_quality_receipt(receipt['plan'], **receipt['evidence'])
    unsigned = {key: value for key, value in receipt.items() if key != 'sha256'}
    try:
        valid = rebuilt['sha256'] == receipt['sha256'] == digest_of(unsigned)
    except (TypeError, ValueError) as exc:
        raise ValueError('Invalid Lab quality receipt seal') from exc
    if not valid:
        raise ValueError('Lab quality receipt digest or derived result differs from its evidence')
    if candidate is not None and (not _identity(candidate) or candidate != rebuilt['plan']['candidate']):
        raise ValueError('Lab quality receipt does not bind the expected candidate identity')
    return rebuilt

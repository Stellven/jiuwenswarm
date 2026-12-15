"""Certify held-out quality from two Manager-collected Lab reports."""

import argparse
import json
import re
from pathlib import Path

from . import release
from .contract import atomic_json
from .lab_manager import PAIRED_VERIFICATION_EXTENSION, return_problems, verdict_of
from .lab_quality import NATIVE_PROTOCOL, build_quality_receipt, normalize_quality_plan, requires_quality, verify_quality_receipt
from .lab_packaging import WAVE_COMPARISON_EXTENSION
from .lab_screening import QUALITY, gate_policy
from .store import FactoryError, Store


EXTENSION = 'factory.held-out-quality'
ATTACHMENT = 'held-out-quality-arm.json'
OBSERVATION = 'lab_quality'
MAX_REPORT_BYTES = 8 * 1024 * 1024
REQUEST_ID = re.compile(r'labreq-[a-f0-9]{16,64}')


def _artifact(store, task_id, artifact_id, expected=None):
    meta = store.read_artifact(task_id, artifact_id)
    if meta['size'] > MAX_REPORT_BYTES or (expected is not None and (
            meta['sha256'] != expected['sha256'] or meta['size'] != expected['size'])):
        raise ValueError(f'Unexpected retained artifact identity: {artifact_id}')
    return json.loads(store.artifact_bytes(task_id, artifact_id)), meta['sha256']


def _retained_report(store, task_id, request_id):
    if not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
        raise ValueError('Expected a Lab Agent request ID for the held-out report')
    report_id = f'{request_id}:report.json'
    observed = store.read(task_id, f'{request_id}:report')
    values = observed['values']
    if (observed.get('kind') != 'lab_report' or values.get('valid') is not True
            or values.get('request_id') != request_id or report_id not in observed['source_artifacts']):
        raise ValueError('No validated Manager report for this request')
    envelope, report_sha = _artifact(store, task_id, report_id)
    body, attachments = envelope['body'], envelope['files']
    package, _ = _artifact(store, task_id, f"lab-package:{values['package_id']}")
    if (envelope.get('request_id') != request_id or package['origin'].get('task_id') != task_id
            or return_problems(body, package, request_id, attachments)):
        raise ValueError('The retained report does not match its admitted execution')
    return package, body, attachments, observed, report_sha


def _identity(package, arm_id, candidate_id, *, single_arm=False):
    wrapper = package['release']
    document = wrapper['document']
    members = document['pack']['members']
    launch = document['launch']['arms']
    if (release.digest_of(document) != wrapper['digest'] or len(members) != 1 or arm_id not in launch
            or (single_arm and (set(launch) != {arm_id} or set(package['lab_task']['arms']) != {arm_id}))):
        raise ValueError('Quality certification requires an exact admitted single-GGUF release and launch arm')
    return dict(candidate_id=candidate_id, engine_sha256=document['engine']['executable']['sha256'],
                model_sha256=members[0]['sha256'], launch_sha256=release.digest_of(launch[arm_id]))


def retained_candidate(store, task_id, request_id):
    """Read the candidate's immutable identity and available traits from a Manager report."""
    package, body, _, observed, _ = _retained_report(store, task_id, request_id)
    _require_pass(body, observed, 'candidate')
    return _candidate_metadata(package)


def _candidate_metadata(package):
    contract = package['contract']['document']
    extensions = contract.get('extensions', {})
    fixture = extensions.get(PAIRED_VERIFICATION_EXTENSION) or {}
    quality = extensions.get(EXTENSION) or {}
    comparison = package['lab_task'].get('extensions', {}).get(WAVE_COMPARISON_EXTENSION) or {}
    arm = next((row['id'] for row in contract.get('arms', []) if row['role'] == 'candidate'), None)
    candidate_id = package['origin'].get('candidate_id') or quality.get('candidate_id')
    choices = fixture.get('handoff_choices') or quality.get('choices') or {}
    traits = set(quality.get('cdr_traits') or []) | set(comparison.get('cdr_traits') or [])
    if manifest := fixture.get('handoff_manifest'):
        sealed = manifest.get('screening_plan') or {}
        for part in ('tier1_main_effects', 'tier2_combinations'):
            for row in sealed.get(part, []):
                if row.get('choices') == choices:
                    traits.update(row.get('cdr_traits') or [])
    policies = [gate_policy(fixture) if fixture else None, comparison.get('gate_policy'), quality.get('gate_policy')]
    policy = QUALITY if QUALITY in policies else next((value for value in policies if value), None)
    return dict(identity=_identity(package, arm, candidate_id), choices=choices,
                cdr_traits=sorted(traits), gate_policy=policy)


def retained_requirements(store):
    """Read restrictive policies even when no tactic links back to the original Lab request."""
    host = getattr(store, '_store', store)
    if not hasattr(host, '_db'):
        return
    observations = host._db.execute('SELECT task_id, "values" FROM observations WHERE kind = ?', ('lab_report',))
    for task_id, raw in observations:
        try:
            values = json.loads(raw)
            package, _ = _artifact(host, task_id, 'lab-package:' + values['package_id'])
            contract = package['contract']['document']
            extensions = contract.get('extensions') or {}
            config = extensions.get(EXTENSION) or {}
            fixture = extensions.get(PAIRED_VERIFICATION_EXTENSION) or {}
            choices = config.get('choices') or fixture.get('handoff_choices')
            if not isinstance(choices, dict) or not choices:
                continue
            row = _candidate_metadata(package)
            if requires_quality(row['cdr_traits'], row['gate_policy']):
                yield (task_id, (contract.get('target') or {}).get('profile'),
                       config.get('model_id') or (contract.get('subject') or {}).get('model_id'), choices)
        except (FactoryError, KeyError, TypeError, ValueError, OSError):
            # A broken referenced report is handled by the tactic-specific check.
            continue


def _require_pass(body, observed, role):
    if body.get('outcome') != 'completed':
        raise ValueError(f'{role}: a completed Lab report is required')
    if (verdict_of(body) != 'pass' or observed['values'].get('verdict') != 'pass'
            or observed['values'].get('outcome') != 'completed'):
        raise ValueError(f'{role}: required Lab checks must pass before quality certification')


def _quality_arm(store, task_id, request_id, plan, role):
    package, body, attachments, observed, report_sha = _retained_report(store, task_id, request_id)
    _require_pass(body, observed, role)
    contract = package['contract']['document']
    config = (contract.get('extensions') or {}).get(EXTENSION) or {}
    if config.get('plan_sha256') != release.digest_of(plan) or config.get('role') != role:
        raise ValueError(f'{role}: the admitted contract must pin this quality plan and arm role')
    candidate_id = package['origin'].get('candidate_id') or config.get('candidate_id')
    identity = _identity(package, config.get('arm_id'), candidate_id, single_arm=True)
    if identity != plan[role]:
        raise ValueError(f'{role}: the admitted executable, model or launch differs from the quality plan')
    refs = [item for item in attachments if item['name'] == ATTACHMENT]
    if len(refs) != 1:
        raise ValueError(f'{role}: the Lab report needs a single {ATTACHMENT} attachment')
    ref, = refs
    evidence_id = f"{request_id}:file:{ref['sha256'][:16]}:{ATTACHMENT}"
    if evidence_id not in observed['source_artifacts']:
        raise ValueError(f'{role}: the quality evidence was not collected with this report')
    evidence, evidence_sha = _artifact(store, task_id, evidence_id, ref)
    if evidence.get('identity') != identity:
        raise ValueError(f'{role}: the raw quality evidence names another execution')
    perplexity = [row['value'] for row in body['results']
                  if row['arm'] == config['arm_id'] and row['metric'] == 'perplexity']
    if perplexity != [(evidence.get('perplexity') or {}).get('value')]:
        raise ValueError(f'{role}: the reported perplexity differs from the held-out evidence')
    if plan.get('protocol', {}).get('version') == NATIVE_PROTOCOL and config.get('native_protocol') != NATIVE_PROTOCOL:
        raise ValueError(f'{role}: missing admitted native protocol')
    if config.get('native_protocol') in ('gsm8k-ppl/1', NATIVE_PROTOCOL):
        from benchmarks.ifbench.quality_native import verify_logs

        logs = {}
        files = evidence.get('files', {})
        if set(files) != {'samples.jsonl', 'perplexity.log', 'server.log'}:
            raise ValueError(f'{role}: native quality logs are incomplete')
        for name, sha in files.items():
            matching = [item for item in attachments if item['name'] == name]
            blob_id = f'{request_id}:file:{sha[:16]}:{name}'
            if len(matching) != 1 or matching[0]['sha256'] != sha or blob_id not in observed['source_artifacts']:
                raise ValueError(f'{role}: missing retained native quality file {name}')
            # Verify the entire blob, even for diagnostic logs larger than the Store preview.
            meta = store.read_artifact(task_id, blob_id)
            if meta['sha256'] != sha or meta['size'] != matching[0]['size']:
                raise ValueError(f'{role}: inconsistent native quality file {name}')
            logs[name] = store.artifact_bytes(task_id, blob_id)
        document = package['release']['document']
        launch = document['launch']['arms'][config['arm_id']]
        try:
            verify_logs(plan, evidence, launch, document['pack']['first'], logs)
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise ValueError(f'{role}: invalid raw native quality evidence: {exc}') from exc
        accuracy = [row['value'] for row in body['results']
                    if row['arm'] == config['arm_id'] and row['metric'] == 'accuracy']
        cases = evidence['cases']
        if not cases or accuracy != [sum(row['correct'] for row in cases) / len(cases)]:
            raise ValueError(f'{role}: reported accuracy differs from the case scores')
        if evidence['gpu_uuid'] != config['gpu_uuid']:
            raise ValueError(f'{role}: unexpected quality GPU')
    choices = config.get('choices', {})
    if not isinstance(choices, dict) or not all(isinstance(key, str) and isinstance(value, str)
                                                for key, value in choices.items()):
        raise ValueError(f'{role}: invalid sealed matrix choices')
    return evidence, dict(task_id=task_id, request_id=request_id, report_sha256=report_sha,
                          evidence_sha256=evidence_sha), choices


def _evaluation(store, plan, reference, candidate):
    if reference == candidate:
        raise ValueError('Quality certification requires independently admitted reference and candidate reports')
    reference_doc, reference_source, _ = _quality_arm(store, *reference, plan, 'reference')
    candidate_doc, candidate_source, choices = _quality_arm(store, *candidate, plan, 'candidate')
    receipt = build_quality_receipt(plan, reference=reference_doc, candidate=candidate_doc)
    if candidate_doc.get('gpu_uuid') != reference_doc.get('gpu_uuid'):
        raise ValueError('The paired quality runs used different GPUs')
    if 'files' in candidate_doc and 'gpu_uuid' in candidate_doc:
        _, body, attachments, observed, _ = _retained_report(store, *candidate)
        refs = [item for item in attachments if item['name'] == 'quality-receipt.json']
        if len(refs) != 1 or body.get('sections', {}).get('held_out_quality') != release.canonical(receipt['result']):
            raise ValueError('Missing or inconsistent verdict in the sealed Lab report')
        artifact_id = f"{candidate[1]}:file:{refs[0]['sha256'][:16]}:quality-receipt.json"
        if artifact_id not in observed['source_artifacts'] or _artifact(store, candidate[0], artifact_id, refs[0])[0] != receipt:
            raise ValueError('The Lab receipt differs from the recomputed verdict')
    sources = dict(reference=reference_source, candidate=candidate_source)
    return receipt, sources, choices


def evaluate_retained_quality(store, plan, *, reference, candidate):
    """Record sealed quality evidence under the candidate's Factory task."""
    plan = normalize_quality_plan(plan)
    if 'protocol' not in plan:
        raise ValueError('Legacy measurements are available for analysis only. Pin the scoring protocol first.')
    receipt, sources, choices = _evaluation(store, plan, reference, candidate)
    task_id, request_id = candidate
    receipt_sha = receipt['sha256']
    artifact_id = f'{request_id}:quality:{receipt_sha}.json'
    receipt_bytes = (release.canonical(receipt) + '\n').encode()
    store.put_artifact(task_id, artifact_id, receipt_bytes, 'application/json', None)
    values = dict(receipt_sha256=receipt_sha, candidate=plan['candidate'], choices=choices,
                  verdict=receipt['result']['verdict'], artifact_id=artifact_id, sources=sources,
                  plan_sha256=release.digest_of(plan))
    evidence_id = f'{request_id}:quality:{receipt_sha}'
    record = dict(obs_id=evidence_id, kind=OBSERVATION, values=values, source_artifacts=[artifact_id])
    try:
        stored = store.append_observation(task_id, record)
    except ValueError:
        stored = store.read(task_id, evidence_id)
    if any(stored.get(key) != value for key, value in record.items()):
        raise ValueError('Retained quality certification differs from its recomputed receipt')
    return dict(evidence_id=evidence_id, values=values, receipt=receipt)


def retained_quality_passes(store, task_id, evidence_id, *, candidate_id, choices, candidate_identity=None):
    """Fail closed if the claimed winner lacks an independently retained receipt."""
    if not isinstance(evidence_id, str) or not candidate_id or not choices:
        return False
    try:
        observation = store.read(task_id, evidence_id)
        values = observation['values']
        if (observation.get('kind') != OBSERVATION or values['verdict'] != 'pass'
                or values['choices'] != choices or values['candidate']['candidate_id'] != candidate_id
                or (candidate_identity is not None and values['candidate'] != candidate_identity)):
            return False
        task_ref = values['sources']['candidate']
        expected = f"{task_ref['request_id']}:quality:{values['receipt_sha256']}"
        if (task_ref['task_id'] != task_id or evidence_id != expected
                or observation['source_artifacts'] != [f'{expected}.json']
                or values['artifact_id'] != f'{expected}.json'):
            return False
        receipt, _ = _artifact(store, task_id, values['artifact_id'])
        verified = verify_quality_receipt(receipt, candidate=values['candidate'])
        if ('protocol' not in verified['plan'] or verified['sha256'] != values['receipt_sha256'] or verified['result']['verdict'] != 'pass'
                or release.digest_of(verified['plan']) != values['plan_sha256']):
            return False
        reference = values['sources']['reference']
        recomputed, sources, sealed_choices = _evaluation(
            store, verified['plan'], (reference['task_id'], reference['request_id']),
            (task_id, task_ref['request_id']))
        return recomputed == verified and sources == values['sources'] and sealed_choices == choices
    except (FactoryError, KeyError, TypeError, ValueError, OSError):
        return False


def main():
    parser = argparse.ArgumentParser(description='Certify held-out quality from collected Factory Lab reports.')
    parser.add_argument('plan', type=Path, help='quality plan pinned in both admitted contracts')
    parser.add_argument('--store', type=Path, required=True, help='Factory Lab Manager Store directory')
    parser.add_argument('--reference', nargs=2, required=True, metavar=('TASK_ID', 'AGENT_REQUEST_ID'))
    parser.add_argument('--candidate', nargs=2, required=True, metavar=('TASK_ID', 'AGENT_REQUEST_ID'))
    parser.add_argument('--out', type=Path, help='export the supplemental quality receipt for reporting')
    args = parser.parse_args()
    try:
        plan = json.loads(args.plan.read_bytes())
        with Store(args.store) as store:
            result = evaluate_retained_quality(store, plan, reference=tuple(args.reference), candidate=tuple(args.candidate))
        if args.out:
            atomic_json(args.out, result['receipt'])
        print(release.canonical({'evidence_id': result['evidence_id'], **result['values']}))
    except (FactoryError, KeyError, TypeError, ValueError, OSError) as exc:
        parser.exit(2, str(exc) + '\n')


if __name__ == '__main__':
    main()

"""Derive isolated diagnostic requests from a complete, admitted comparison wave."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import math

from . import kernel_profile as kp, release
from .lab_mailbox import TERMINAL, MailboxError, canonical, request_id_for, request_published
from .lab_manager import delivery_report_message, read_report_file, return_problems, task_problems, verdict_of
from .lab_packaging import WAVE_COMPARISON_EXTENSION, compiled_workload_requests

METRIC = 'profiled_decode_steps'
PIN = 'factory.lab-package-v2'
TEST = 'kernel-profile'


def _sha(value):
    return hashlib.sha256((canonical(value) + '\n').encode()).hexdigest()


def _unsigned(record, key):
    return {k: v for k, v in record.items() if k != key}


def verify_wave(wave):
    plan = wave['comparison_plan']
    options = kp.policy(plan['profiling'])
    if (not options or wave['schema'] != 'factory.wave-handoff/1' or wave['target_profile'] != 'bluezone-sm89'
            or wave['sha256'] != kp.digest(_unsigned(wave, 'sha256'))
            or _sha(plan) != wave['comparison_plan_sha256']):
        raise ValueError('invalid profile plan or wave seal')
    ids = [r['combo_id'] for r in wave['deliveries']]
    if (not ids or ids[0] != 'stock' or len(set(ids)) != len(ids)
            or any(r['sha256'] != kp.digest(_unsigned(r, 'sha256')) for r in wave['deliveries'])
            or [r['id'] for r in plan['arms']] != ids
            or [t['compare']['candidate'] for t in plan['tests']] != ids[1:]
            or any(t['requests'] != ['decode'] or t['measure'] != ['decode_tokens_per_second']
                   or t['compare']['base'] != 'stock' for t in plan['tests'])):
        raise ValueError('comparison candidates or workload differ from the sealed deliveries')
    return options


def _evidence(mb, rid, message, name, limit):
    refs = [f for f in message['files'] if f['name'] == name]
    if len(refs) != 1:
        raise ValueError(f'missing diagnostic evidence {name}')
    return read_report_file(mb.file_path(rid, refs[0]), refs[0], limit)


def _workload(contract, pin):
    requests = compiled_workload_requests(contract, pin['workload']['ref'])
    if len(requests) != 1 or requests[0]['id'] != 'decode' or pin['profiled'] is not False:
        raise ValueError('expected one unprofiled, pinned decode workload')
    params = dict(requests[0]['params'])
    length = params.pop('max_tokens', params.get('n_predict'))
    if type(length) is not int or length < 2 or params.get('temperature') != 0:
        raise ValueError('expected a deterministic decode workload')
    return kp.digest(dict(params, n_predict=length, prompt=pin['workload']['sha256']))


def _candidate(manager, row, rid, rec):
    receipt = rec.get('runtime_receipt') or {}
    if receipt.get('valid') is not True or receipt.get('verdict') != 'pass' or receipt.get('outcome') != 'completed':
        return None
    agent_id = rec['agent_request_id']
    mb = manager._mailbox(rec['target_id'], 'factory')
    parent = mb.package(agent_id)
    manager._v2_execution_blobs(rec, parent)
    origin, task = parent['origin'], parent['lab_task']
    ext = task['extensions']
    pins = ext[PIN]
    candidate = row['combo_id']
    retained = row.get('compiled_receipt') or {}
    if (any(retained.get(key, rec.get(key)) != rec.get(key)
            for key in ('task_id', 'candidate_id', 'request_id', 'package_id', 'engine_id'))
            or origin.get('v2_request_id') != rid or origin.get('v2_package_id') != rec['package_id']
            or candidate != origin.get('candidate_id') or candidate != rec.get('candidate_id')
            or rec.get('target_profile') != 'bluezone-sm89' or rec.get('role') == 'baseline'
            or kp.EXTENSION in ext or pins['engine_id'] != rec['engine_id']
            or origin['task_id'] != rec['task_id'] or receipt.get('agent_request_id', agent_id) != agent_id):
        raise ValueError('unbound profile parent')
    message = delivery_report_message(agent_id, parent, mb.thread(agent_id))
    body = message['body']
    if (_sha(message) != receipt['report_sha256'] or verdict_of(body) != 'pass'
            or return_problems(body, parent, agent_id, message.get('files', []))):
        raise ValueError('unverified parent score')
    comparison = ext.get(WAVE_COMPARISON_EXTENSION) or {}
    if comparison.get('gate_policy') == 'quality_non_inferiority' and not any(
            c['check'] == 'quality_non_inferiority' and c['verdict'] == 'pass' for c in body['checks']):
        return None
    tests = [t for t in task['tests'] if t.get('requests') == ['decode']
             and 'decode_tokens_per_second' in t.get('measure', [])]
    if len(tests) != 1:
        return None
    test = tests[0]
    tid = test['id']
    arm = test.get('compare', {}).get('candidate') or test['arms'][0]
    if task['arms'][arm].get('role') == 'baseline':
        return None
    scores = [r['value'] for r in body['results'] if r['test_id'] == tid and r['arm'] == arm
              and r['metric'] == 'decode_tokens_per_second' and r.get('request', 'decode') == 'decode']
    if len(scores) != 1 or type(scores[0]) not in (int, float) or not 0 < scores[0] < math.inf:
        return None
    pin, = [t for t in pins['tests'] if t['id'] == tid]
    summary = json.loads(_evidence(mb, agent_id, message, 'summary.json', 16 * 1024 * 1024))
    execution = summary['execution']['compiled_tests'][tid]['arms'][arm]
    live = summary['live']['compiled_tests'][tid]
    tokens = live.get('arms', {}).get(arm, live)['requests']['decode']['completions'][0].get('token_ids')
    if test.get('compare') and comparison.get('gate_policy', 'bit_exact') == 'bit_exact' and not tokens:
        return None
    doc = parent['release']['document']
    if (execution['executable_sha256'] != doc['engine']['executable']['sha256']
            or execution.get('execution_mode') != 'native_bluezone_cuda'):
        raise ValueError('unverified native engine')
    context = dict(candidate_id=candidate, target_profile=rec['target_profile'], parent_sha256=_sha(message),
                   gpu_uuid=execution['cuda_visible_devices'], launch_sha256=kp.digest(doc['launch']['arms'][arm]),
                   executable_sha256=execution['executable_sha256'], model_sha256=doc['pack']['manifest']['sha256'],
                   workload_sha256=_workload(parent['contract']['document'], pin))
    kp.validate_context(context)
    return dict(parent=parent, score=scores[0], target=rec['target_id'], arm=arm, pin=pin, context=context,
                expected=tokens[:33] if tokens else None, parent_request_id=agent_id)


def child_package(item, wave, tier, strict):
    """Create a new Agent package. The v2 package, release and score stay immutable."""
    child = deepcopy(item['parent'])
    task, contract, bundle = child['lab_task'], child['contract'], child['release']
    arm = item['arm']
    spec = {k: item[k] for k in ('arm', 'context', 'expected', 'parent_request_id')}
    spec.update(tier=tier, strict=strict, wave_sha256=wave['sha256'], schema=kp.SCHEMA,
                parent_package_id=child.pop('package_id'))
    name = 'profile-' + kp.digest(spec)[:32]
    doc = contract['document']
    doc.update(contract_id=name, purpose='Measure GPU decode diagnostics outside scoring.',
               measurement=dict(primary=METRIC, protocol=dict(repeats=1, order='sequential'),
                                metrics={METRIC: dict(unit='steps', better='none', how='Observed decode steps')}))
    doc['extensions'] = {kp.EXTENSION: spec}
    contract.update(id=name, sha256=kp.digest(doc))
    bundle['document']['contract'] = dict(id=name, sha256=contract['sha256'])
    bundle['digest'] = release.digest_of(bundle['document'])
    subject = task['arms'][arm]['subject']
    task.update(lab_task_id=name, purpose='diagnostic', contract=dict(id=name, sha256=contract['sha256']),
                arms={arm: task['arms'][arm]}, subjects={subject: task['subjects'][subject]},
                tests=[dict(id=TEST, arms=[arm], requests=['decode'], measure=[METRIC])],
                deliverables=dict(files=[dict(name=kp.FILE, media_type='application/json')]),
                extensions={kp.EXTENSION: spec, PIN: dict(task['extensions'][PIN], tests=[item['pin']])})
    # The v2 converter carries a role and reference transfer, neither is a v1 task field.
    task['arms'][arm].pop('role', None)
    task['subjects'][subject]['transfer'] = 'none'
    task['subjects'][subject]['identity'].pop('entrypoint', None)
    child['subjects'] = task['subjects']
    if problems := task_problems(task, doc, contract['sha256']):
        raise ValueError(f'invalid diagnostic task: {problems}')
    child['package_id'] = 'labpkg-' + kp.digest(child)[:32]
    return child


def validate_child(package):
    task, contract, bundle = package['lab_task'], package['contract'], package['release']
    spec = task['extensions'][kp.EXTENSION]
    ctx, arm = spec['context'], spec['arm']
    kp.validate_context(ctx)
    doc = bundle['document']
    pin, = task['extensions'][PIN]['tests']
    if (spec['schema'] != kp.SCHEMA or spec['tier'] not in ('auto', 'tier3a', 'tier3b')
            or not kp.HEX.fullmatch(spec['wave_sha256']) or type(spec['strict']) is not bool
            or contract['document']['extensions'] != {kp.EXTENSION: spec}
            or task['tests'] != [dict(id=TEST, arms=[arm], requests=['decode'], measure=[METRIC])]
            or list(task['arms']) != [arm] or task['purpose'] != 'diagnostic'
            or package['origin']['candidate_id'] != ctx['candidate_id']
            or not all(package['origin'][k] == task['extensions'][PIN][k] for k in ('v2_package_id', 'v2_request_id'))
            or kp.digest(contract['document']) != contract['sha256']
            or doc['contract'] != task['contract'] or bundle['digest'] != release.digest_of(doc)
            or doc['engine']['executable']['sha256'] != ctx['executable_sha256']
            or doc['pack']['manifest']['sha256'] != ctx['model_sha256']
            or kp.digest(doc['launch']['arms'][arm]) != ctx['launch_sha256']
            or _workload(contract['document'], pin) != ctx['workload_sha256']
            or package['package_id'] != 'labpkg-' + kp.digest(_unsigned(package, 'package_id'))[:32]):
        raise ValueError('invalid diagnostic binding')
    return spec, pin


def report_fields(spec, doc):
    steps = doc['tier3a'].get('decode_steps')
    result = dict(test_id=TEST, arm=spec['arm'], request='decode', metric=METRIC, value=steps, unit='steps')
    status = 'completed' if doc['status'] == 'completed' else 'failed' if spec['strict'] else 'partial'
    return dict(outcome=status, results=[result] if steps else [], checks=[],
                not_run=[] if steps else [dict(test_id=TEST, reason=doc['tier3a'].get('reason', 'unavailable'))])


def validate_attachment(package, body, read_file):
    spec, _ = validate_child(package)
    doc = kp.read(read_file(kp.FILE, kp.MAX_BYTES), spec['context'])
    a = doc['tier3a']
    expected = spec.get('expected')
    if expected and a['status'] == 'completed' and (
            len(expected) != a['decode_steps'] + 1 or kp.digest(expected) != a.get('token_sha256')):
        raise ValueError('diagnostic differs from scored token prefix')
    if doc['requested_tier'] != spec['tier'] or any(body[k] != v for k, v in report_fields(spec, doc).items()):
        raise ValueError('diagnostic report differs from attached evidence')
    return doc


def _submit(manager, item, wave, tier, strict):
    pkg = child_package(item, wave, tier, strict)
    target = item['target']
    mb = manager._mailbox(target, 'factory')
    rid = request_id_for(pkg['origin']['task_id'], pkg['package_id'], 'profile-' + wave['sha256'])
    manager._bind_request_custody(rid, target, pkg)
    mb.open_request(rid, pkg)
    thread = mb.thread(rid)
    if not request_published(thread):
        if mb.blobs_missing(rid, release.blobs(pkg['release']['document'])):
            raise ValueError('missing parent release blobs')
        request = dict(package_id=pkg['package_id'], release_digest=pkg['release']['digest'],
                       lab_profile='bluezone-sm89')
        try:
            mb.post(rid, 'factory', 'request', request)
        except MailboxError:
            if (mb.latest(rid, 'request') or {}).get('body') != request:
                raise
        thread = mb.thread(rid)
    manager._bind_request_custody(rid, target, pkg, published=True)
    manager.track_profile(rid, thread['state'])
    return collect(manager, mb, rid, pkg, thread)


def collect(manager, mb, rid, pkg, thread):
    spec, _ = validate_child(pkg)
    result = dict(request_id=rid, state=thread['state'], context=spec['context'], tier=spec['tier'])
    if thread['state'] == 'reported':
        report = delivery_report_message(rid, pkg, thread)
        body = report['body']
        if return_problems(body, pkg, rid, report.get('files', [])):
            raise ValueError('invalid diagnostic report')
        data = _evidence(mb, rid, report, kp.FILE, kp.MAX_BYTES)
        doc = validate_attachment(pkg, body, lambda *_: data)
        manager.archive_profile(rid, pkg, report, data, kp.summary(doc))
        result.update(summary=kp.summary(doc), outcome=body['outcome'],
                      file=next(f for f in report['files'] if f['name'] == kp.FILE))
    return result


def dispatch(manager, wave, requests):
    options = verify_wave(wave)
    rows = wave['deliveries'][1:]
    if (not isinstance(requests, dict) or set(requests) != {r['combo_id'] for r in rows}
            or len(set(requests.values())) != len(rows)):
        raise ValueError('expected exactly one delivery ID for every scored candidate')
    ranked = []
    for row in rows:
        rid = requests[row['combo_id']]
        rec = manager.deliveries.get(rid)
        if not rec or rec.get('candidate_id') != row['combo_id']:
            raise ValueError('invalid wave delivery ID')
        if not rec.get('runtime_receipt'):
            if not any(stage['status'] == 'failed' for stage in rec['stages'].values()):
                return dict(state='waiting', diagnostics=[])
            continue
        if item := _candidate(manager, row, rid, rec):
            ranked.append(item)
    # Peer workers can score the same workload. Each child still uses its parent's mailbox and GPU.
    if len({(i['context']['workload_sha256'], i['context']['target_profile']) for i in ranked}) > 1:
        raise ValueError('incomparable diagnostic candidates')
    ranked.sort(key=lambda item: -item['score'])
    diagnostics = [_submit(manager, item, wave, 'tier3a' if rank else options['profile_tier'], options['strict'])
                   for rank, item in enumerate(ranked[:options['finalists']])]
    return dict(state='finished' if all(d['state'] in TERMINAL for d in diagnostics) else 'dispatched',
                diagnostics=diagnostics)

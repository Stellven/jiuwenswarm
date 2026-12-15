"""Host-owned quality work following a compiled Stage 2B performance pass.

Only the operator profile contains filesystem paths or executable settings.
The screening API can select a previously pinned build but cannot submit code.
"""
import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time

from . import contract_v2, release
from .contract import atomic_json
from .lab_agent import LabAgent
from .lab_mailbox import Mailbox
from .lab_manager import LabManager
from .lab_quality import NATIVE_PROTOCOL, build_quality_receipt, normalize_quality_plan, verify_runtime
from .lab_quality_report import ATTACHMENT, EXTENSION, _quality_arm, evaluate_retained_quality
from .release import digest_of
from .store import NotFound, Store


def identity(arm):
    return dict(candidate_id=arm['candidate_id'], engine_sha256=arm['engine_sha256'],
                model_sha256=arm['model_sha256'], launch_sha256=digest_of(arm['launch']))


def quality_plan(profile, *, excluded_prompts=()):
    from benchmarks.ifbench.quality_native import panel

    pins, samples = panel(profile)
    if excluded_prompts:
        from jiuwenswarm.lab_agent.gsm8k import payload
        for _, row in samples:
            if any(prompt.strip() in excluded_prompts for prompt in (
                    row['question'], payload(row['question'], profile['max_tokens'])['prompt'])):
                raise ValueError('The held-out quality panel overlaps the screening campaign')
        corpus = Path(profile['corpus']).read_text(encoding='utf-8')
        if any(prompt in corpus for prompt in excluded_prompts):
            raise ValueError('The held-out perplexity corpus overlaps the screening campaign')
    return normalize_quality_plan(dict(
        **pins, candidate=identity(profile['candidate']), reference=identity(profile['reference']),
        accuracy_margin_pp=profile.get('accuracy_margin_pp', 1.0),
        perplexity_max_ratio=profile.get('perplexity_max_ratio'),
    ))


def screening_profile(manager, candidate_id):
    """Only the operator configuration, never a submitted delivery, may select paths."""
    profiles = getattr(manager, 'config', {}).get('held_out_quality', {})
    path = profiles.get(candidate_id)
    if path is None:
        return None
    if not Path(path).is_absolute():
        raise ValueError('Quality profile locations must be absolute')
    return json.loads(Path(path).read_bytes())


def pin_screening(manager, candidate, record, excluded_prompts):
    """Freeze both releases and the scoring protocol before performance observations."""
    profile = screening_profile(manager, candidate['candidate_id'])
    if profile is None:
        return
    required = {'libraries', 'perplexity', 'perplexity_sha256'}
    if not profile.get('cuda_root') or any(not required <= profile[role].keys() for role in ('candidate', 'reference')):
        candidate.update(quality_gate='inconclusive', quality_reason='missing_runtime_profile')
        return
    plan = quality_plan(profile, excluded_prompts=excluded_prompts)
    wrapper = record['release']
    doc = wrapper['document']
    members = doc['pack']['members']
    arm = record['arm']
    launch = doc['launch']['arms'][arm['id']]
    if (digest_of(doc) != wrapper['digest'] or len(members) != 1
            or launch['argv'] != (arm.get('args') or []) or launch['env'] != (arm.get('env') or {})
            or doc['engine']['executable']['sha256'] != candidate['build']['executable_sha256']):
        raise ValueError('Quality screening requires a sealed, single-GGUF candidate launch')
    expected = dict(candidate_id=candidate['candidate_id'], model_sha256=members[0]['sha256'],
                    engine_sha256=candidate['build']['executable_sha256'], launch_sha256=digest_of(launch))
    if profile['choices'] != candidate['choices'] or plan['candidate'] != expected:
        raise ValueError('Operator quality profile differs from the Stage 2B candidate')
    candidate.update(quality_identity=expected, quality_plan_sha256=digest_of(plan),
                     quality_profile_sha256=digest_of(profile))


def run_screening(manager, screening_id, candidate, *, stop=None):
    """Bind the child tasks to this finalist and its Manager-collected performance report."""
    profile = screening_profile(manager, candidate['candidate_id'])
    stage = candidate['stages']['stage2b']
    if (profile is None or digest_of(profile) != candidate['quality_profile_sha256']
            or profile['gpu_uuid'] != stage['gpu_uuid'] or stage['status'] != 'passed'):
        raise ValueError('Quality profile changed or does not match the measured GPU')
    origin = dict(screening_id=screening_id, stage2b_request_id=stage['request_id'],
                  report_sha256=stage['report_sha256'], plan_sha256=candidate['quality_plan_sha256'],
                  profile_sha256=candidate['quality_profile_sha256'])
    libs = {name: sha for name, sha in profile['candidate']['libraries'].items() if not name.startswith('cuda/')}
    if stage.get('libraries_sha256') != digest_of(libs):
        raise ValueError('Missing or mismatched Stage 2B candidate runtime libraries')
    result = run_pair(manager.factory_home, profile, origin, stop=stop)
    receipt, values = result['receipt'], result['values']
    source = values['sources']['candidate']
    if (values['candidate'] != candidate['quality_identity'] or values['choices'] != candidate['choices']
            or values['plan_sha256'] != candidate['quality_plan_sha256']):
        raise ValueError('Quality report does not identify the registered finalist')
    return dict(quality_receipt=receipt, quality_gate=receipt['result']['verdict'],
                quality_evidence_id=result['evidence_id'], quality_task_id=source['task_id'],
                candidate_request_id=source['request_id'], quality_sources=values['sources'])


def _prepare(manager, profile, plan, role, origin):
    arm = profile[role]
    bound = plan[role]
    task = 'quality-' + digest_of([NATIVE_PROTOCOL, plan, origin, role, profile['choices'], profile['gpu_uuid']])[:40]
    home = manager.store.home / 'quality-runs' / task
    home.mkdir(parents=True, exist_ok=True)
    path = home / 'contract.json'
    settings = dict(plan_sha256=digest_of(plan), role=role, candidate_id=bound['candidate_id'],
                    native_protocol=NATIVE_PROTOCOL, gpu_uuid=profile['gpu_uuid'],
                    arm_id=role, origin=origin, choices=profile['choices'] if role == 'candidate' else {},
                    gate_policy='quality_non_inferiority' if role == 'candidate' else 'bit_exact')
    if profile.get('model_id'):
        settings['model_id'] = profile['model_id']
    contract = contract_v2.validate(dict(
        schema='factory.contract/2', contract_id=task, version=1, title='Paired held-out quality',
        purpose='Measure task accuracy and corpus perplexity on independently admitted releases.',
        scope=dict(covers=['GSM8K test cases and perplexity'], excludes=['Performance screening']),
        target=dict(profile='bluezone-sm89'), execution=dict(by='lab_agent'),
        subject=dict(engine=dict(name='llama-server', revision=bound['engine_sha256'])),
        arms=[dict(id=role, role=role, summary=role)], correctness=dict(equivalence='not_required', checks=[]),
        workload=dict(tool='llama-server', argv=[], requests=[dict(id='held-out', params={})]),
        measurement=dict(primary='perplexity', protocol=dict(repeats=1, order='sequential'),
                         metrics={'perplexity': dict(unit='ratio', better='lower', how='Fixed held-out corpus'),
                                  'accuracy': dict(unit='fraction', better='higher', how='GSM8K exact match')}),
        extensions={EXTENSION: settings},
    ))
    if not path.exists():
        atomic_json(path, contract)
    if json.loads(path.read_bytes()) != contract:
        raise ValueError('Retained quality contract changed')
    pin = dict(id=task, sha256=contract_v2.file_sha256(path))
    try:
        manager.store.get_task(task)
    except NotFound:
        manager.store.create_task(dict(task_id=task, objective='Measure held-out model quality',
                                       contract_id=str(path.resolve()), constraints={'contract_sha256': pin['sha256']}))
    model = Path(arm['model']).resolve(strict=True)
    pack, _ = release.pack_section(files=[model])
    if pack['members'][0]['sha256'] != bound['model_sha256']:
        raise ValueError(f'{role}: model does not match the pinned release')
    engine = dict(config=dict(digest='sha256:' + digest_of(bound)),
                  platform=dict(os='linux', architecture='amd64'),
                  requires=dict(profile='bluezone-sm89', execution_mode='native_x86_64', sm='89'),
                  executable=dict(path='/bin/llama-server', sha256=bound['engine_sha256']))
    document, sha = release.make(contract=pin, pack=pack, launch=release.launch_section({role: arm['launch']}),
                                 engine=engine)
    subject = dict(kind='stock' if role == 'reference' else 'native_build',
                   identity=dict(executable_sha256=bound['engine_sha256']))
    lab_task = dict(schema='factory.lab-task/1', lab_task_id=task, contract=pin, purpose='Paired quality evidence',
                    subjects={'engine': subject}, arms={role: dict(subject='engine')},
                    tests=[dict(id='quality', arms=[role], measure=['perplexity', 'accuracy'])],
                    deliverables=dict(files=[dict(name=ATTACHMENT, media_type='application/json')]))
    package = dict(schema='factory.lab-package/1', origin=dict(task_id=task), lab_task=lab_task,
                   contract=dict(pin, format=2, document=contract),
                   subjects={'engine': dict(subject, verification=manager._verify_subject(task, 'engine', subject))},
                   release=dict(digest=sha, document=document))
    package['package_id'] = 'labpkg-' + digest_of(package)[:32]
    problems = contract_v2.schema_errors(package, 'lab-package-1.schema.json')
    if problems:
        raise ValueError(problems)
    sources = {bound['model_sha256']: dict(path=str(model), root=str(model.parent))}
    for key, obj in [('release-sources:' + sha, sources), ('lab-package:' + package['package_id'], package)]:
        manager.store.put_artifact(task, key, release.canonical(obj).encode(), 'application/json', None)
    return task, package, home


def _publish_arm(manager, profile, plan, role, deadline, reference, package, rid, agent, directory):
    from benchmarks.ifbench.quality_native import measure

    sealed = package['release']
    admission = release.admit(sealed['document'], sealed['digest'], manager.mailbox.blobs,
                              profile=agent.profile, request_id=rid, package_id=package['package_id'],
                              contract_sha256=package['contract']['sha256'], lab=agent.identity,
                              native_binary=profile[role]['server'], verify=True)
    if admission['decision'] != 'admitted':
        raise ValueError(f"Quality admission refused: {admission['problems']}")
    model = Path(admission['pack']['view']) / sealed['document']['pack']['first']
    evidence = measure(profile, profile[role], model, plan[role], directory, deadline)
    if any(evidence[k] != plan[k] for k in ('dataset_sha256', 'scorer_sha256', 'corpus_sha256')):
        raise ValueError('Held-out inputs changed after the quality plan was sealed')
    verify_runtime(plan, role, evidence)
    cases = evidence['cases']
    report = dict(outcome='completed', admission=admission, summary='Held-out GSM8K and perplexity',
                  results=[dict(test_id='quality', arm=role, metric='perplexity', unit='ratio',
                                value=evidence['perplexity']['value']),
                           dict(test_id='quality', arm=role, metric='accuracy', unit='fraction',
                                value=sum(row['correct'] for row in cases) / len(cases))])
    files = {name: directory / name for name in evidence['files']}
    atomic_json(directory / ATTACHMENT, evidence)
    files[ATTACHMENT] = directory / ATTACHMENT
    if reference is not None:
        receipt = build_quality_receipt(plan, reference=reference, candidate=evidence)
        report['sections'] = {'held_out_quality': release.canonical(receipt['result'])}
        atomic_json(directory / 'quality-receipt.json', receipt)
        files['quality-receipt.json'] = directory / 'quality-receipt.json'
    agent.report(rid, report, files)


def _measure_arm(manager, profile, plan, role, origin, deadline, reference=None):
    task, package, home = _prepare(manager, profile, plan, role, origin)
    attempt = 1
    while True:
        status = manager.send(task, package['package_id'], f'held-out-quality-{attempt}')
        if status['state'] != 'failed':
            break
        attempt += 1
    rid = status['request_id']
    if status['state'] != 'reported':
        agent = LabAgent(manager.mailbox, name='bluezone-quality', kind='command', profile='bluezone-sm89')
        if status['state'] == 'requested':
            agent.accept(rid)
        elif status['state'] not in ('accepted', 'running') or status['lab'] != agent.identity:
            raise ValueError('Quality request is not available to this worker')
        with TemporaryDirectory(dir=home) as scratch:
            directory = Path(scratch)
            try:
                _publish_arm(manager, profile, plan, role, deadline, reference, package, rid, agent, directory)
            except Exception as exc:
                if manager.mailbox.thread(rid)['state'] in ('accepted', 'running'):
                    try:
                        # Keep this attempt's partial logs private under the task, outside the report.
                        directory.rename(home / f'failed-{rid}')
                    finally:
                        agent.fail(rid, f'Quality attempt {attempt} failed: {type(exc).__name__}')
                raise
    observed = manager.report(task, rid)
    if not observed.get('valid'):
        raise ValueError(f"Invalid Lab quality report: {observed.get('problems')}")
    return task, rid


def run_pair(store_root, profile, origin, *, stop=None):
    """Run deterministic child requests. A retry collects any already published report."""
    from .gui_wave_isolation import gpu_locks

    plan = quality_plan(profile)
    if 'plan_sha256' in origin and digest_of(plan) != origin['plan_sha256']:
        raise ValueError('The quality plan changed after screening registration')
    if not profile.get('choices') or not any(v != 'stock' for v in profile['choices'].values()):
        raise ValueError('Quality certification requires a non-stock choice')
    deadline = time.monotonic() + 3600
    root = Path(store_root).resolve()
    with gpu_locks([profile['gpu_uuid']]) as leases, Store(root) as store:
        profile = dict(profile, _leases=leases, _stop=stop)
        manager = LabManager(store, mailbox=Mailbox(root / 'quality-mailbox'), route='mailbox')
        ref = _measure_arm(manager, profile, plan, 'reference', origin, deadline)
        reference, _, _ = _quality_arm(store, *ref, plan, 'reference')
        cand = _measure_arm(manager, profile, plan, 'candidate', origin, deadline, reference)
        return evaluate_retained_quality(store, plan, reference=ref, candidate=cand)


def main():
    parser = argparse.ArgumentParser(description='Run an operator-pinned pair on a native Bluezone worker.')
    parser.add_argument('profile', type=Path)
    parser.add_argument('--store', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    profile = json.loads(args.profile.read_bytes())
    result = run_pair(args.store, profile, {'profile_sha256': digest_of(profile)})
    atomic_json(args.out, result)
    print(json.dumps(result['receipt']['result'], sort_keys=True))


if __name__ == '__main__':
    main()

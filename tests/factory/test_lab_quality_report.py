import hashlib

import pytest

from jiuwenswarm.factory import contract_v2, release
from jiuwenswarm.factory.lab_manager import return_problems, verdict_of
from jiuwenswarm.factory.lab_quality import normalize_quality_plan
from jiuwenswarm.factory.lab_quality_report import (
    ATTACHMENT,
    EXTENSION,
    evaluate_retained_quality,
    retained_candidate,
    retained_quality_passes,
)
from jiuwenswarm.factory.rsi_predictor_bridge import resolve_previous_best
from jiuwenswarm.factory.store import Store
from jiuwenswarm.factory.tactics_ledger import record_tactic
from jiuwenswarm.factory.variant_matrix import SlotOption, SlotSpec


ARMS = {'reference': ('reference-task', 'labreq-' + 'a' * 16),
        'candidate': ('candidate-task', 'labreq-' + 'b' * 16)}
CHOICES = {'D_pack': 'q2'}


def quality_campaign():
    launches = {arm: dict(argv=['--ctx-size', '4096'], env={'OPTIMIZE': '1' if arm == 'candidate' else '0'})
                for arm in ARMS}
    plan = dict(dataset_sha256='d' * 64, scorer_sha256='e' * 64, corpus_sha256='f' * 64,
                case_ids=[f'case-{i:03}' for i in range(400)], corpus_token_count=1024, perplexity_max_ratio=1.05,
                reference=dict(candidate_id='stock-q8', engine_sha256='1' * 64, model_sha256='2' * 64,
                               launch_sha256=release.digest_of(launches['reference'])),
                candidate=dict(candidate_id='granite-q2', engine_sha256='3' * 64, model_sha256='4' * 64,
                               launch_sha256=release.digest_of(launches['candidate'])))
    plan['protocol'] = dict(version='ifbench-ppl/2', context=514, batch=514, chunks=4,
                            reference=dict(perplexity_sha256='1' * 64), candidate=dict(perplexity_sha256='2' * 64))
    return normalize_quality_plan(plan), launches


def retained_arm(store, plan, launches, role, *, tamper=None, perplexity=None):
    task_id, request_id = ARMS[role]
    identity = plan[role]
    arm = f'{role}-arm'
    choices = CHOICES if role == 'candidate' else {}
    config = dict(arm_id=arm, candidate_id=identity['candidate_id'], plan_sha256=release.digest_of(plan),
                  role=role, choices=choices, cdr_traits=['D:D1.quant'] if choices else [],
                  gate_policy='quality_non_inferiority' if choices else 'bit_exact')
    failed = tamper == 'required_check'
    correctness = dict(equivalence='not_required', checks=[])
    if failed:
        correctness = dict(equivalence='approximate', checks=[dict(
            id='no_truncation', does='No response truncated', applies_to=[arm], required=True)])
    contract = contract_v2.validate(dict(
        schema='factory.contract/2', contract_id=f'{role}-quality', version=1, title='Held-out quality evaluation',
        purpose='Observe scored held-out accuracy and corpus perplexity.',
        scope=dict(covers=['Held-out quality'], excludes=[]), target=dict(profile='bluezone-sm89'),
        subject=dict(engine=dict(name='llama-server', revision='fixture')), execution=dict(by='lab_agent'),
        arms=[dict(id=arm, role='candidate' if choices else 'reference', summary=role)],
        correctness=correctness,
        workload=dict(tool='llama-server', argv=[], requests=[dict(id='held-out', params={})]),
        measurement=dict(primary='perplexity', protocol=dict(repeats=1, order='sequential'),
                         metrics={'perplexity': dict(unit='ratio', better='lower', how='Matched held-out corpus')}),
        extensions={EXTENSION: config},
    ))
    contract_pin = dict(id=contract['contract_id'], sha256=release.digest_of(contract))
    launches_for_release = {arm: launches[role]}
    member = dict(name=f"{identity['candidate_id']}.gguf", sha256=identity['model_sha256'], size=100)
    pack = dict(first=member['name'], members=[member], bytes=member['size'], format='files')
    document = dict(schema='factory.release/1', contract=contract_pin, pack=pack,
                    launch=dict(arms=launches_for_release, digest=release.digest_of(launches_for_release)),
                    engine=dict(config={'digest': 'sha256:' + '5' * 64}, executable=dict(
                        path='/opt/llama-server', sha256=identity['engine_sha256'])))
    assert release.problems_of(document) == []
    subject = dict(kind='stock' if role == 'reference' else 'native_build',
                   identity={'executable_sha256': identity['engine_sha256']})
    lab_task = dict(schema='factory.lab-task/1', lab_task_id=f'{role}-quality', contract=contract_pin,
                    purpose='Held-out quality evidence', subjects={'engine': subject}, arms={arm: {'subject': 'engine'}},
                    tests=[dict(id='perplexity', arms=[arm], measure=['perplexity'])],
                    deliverables={'files': [{'name': ATTACHMENT, 'media_type': 'application/json'}]})
    if failed:
        lab_task['tests'].append(dict(id='check_truncation', arms=[arm], check='no_truncation'))
    assert contract_v2.schema_errors(lab_task, 'lab-task-1.schema.json') == []
    package = dict(schema='factory.lab-package/1', origin={'task_id': task_id}, lab_task=lab_task,
                   contract=dict(contract_pin, format=2, document=contract),
                   subjects={'engine': dict(subject, verification={'verified': True, 'against': 'engine:receipt'})},
                   release=dict(digest=release.digest_of(document), document=document))
    package['package_id'] = 'labpkg-' + release.digest_of(package)[:32]
    assert contract_v2.schema_errors(package, 'lab-package-1.schema.json') == []

    ppl = perplexity if perplexity is not None else 10.2 if role == 'candidate' else 10.0
    evidence = dict(protocol_sha256=release.digest_of(plan['protocol']), requests_sha256='c' * 64,
                    identity=dict(identity), **{key: plan[key] for key in ('dataset_sha256', 'scorer_sha256', 'corpus_sha256')},
                    cases=[dict(id=case, correct=i % 2 == 0) for i, case in enumerate(plan['case_ids'])],
                    perplexity=dict(value=ppl, token_count=plan['corpus_token_count']))
    if tamper == 'raw_identity':
        evidence['identity']['launch_sha256'] = '0' * 64
    evidence_bytes = (release.canonical(evidence) + '\n').encode()
    evidence_ref = dict(name=ATTACHMENT, sha256=hashlib.sha256(evidence_bytes).hexdigest(),
                        size=len(evidence_bytes), media_type='application/json')
    report = dict(schema='factory.lab-report/1', request_id=request_id, package_id=package['package_id'],
                  lab_task_id=lab_task['lab_task_id'], contract=contract_pin, lab=dict(name='bluezone', kind='command'),
                  outcome='completed', summary='Held-out measurements collected.', checks=[], not_run=[],
                  files=[evidence_ref], limits=[], results=[dict(test_id='perplexity', arm=arm, metric='perplexity',
                                                               value=ppl, unit='ratio')],
                  admission=dict(schema='factory.admission/1', decision='admitted', release_digest=package['release']['digest'],
                                 request_id=request_id, package_id=package['package_id'], contract_sha256=contract_pin['sha256'],
                                 executable_sha256=identity['engine_sha256'], image={'config_digest': 'sha256:' + '5' * 64},
                                 pack=release.pack_identity(pack), launch_digest=document['launch']['digest']))
    if failed:
        report['checks'] = [dict(test_id='check_truncation', arm=arm, check='no_truncation', verdict='fail')]
        assert verdict_of(report) == 'fail'
    if tamper == 'report_admission':
        report['admission']['executable_sha256'] = '0' * 64
    if tamper == 'report_perplexity':
        report['results'][0]['value'] = ppl + 1
    assert contract_v2.schema_errors(report, 'lab-report-1.schema.json') == []
    semantic_problems = return_problems(report, package, request_id, [evidence_ref])
    if tamper == 'report_admission':
        assert semantic_problems == ['admission/executable_sha256: differs from the sealed engine executable']
    else:
        assert semantic_problems == []
    envelope = dict(schema='factory.lab-message/1', request_id=request_id, id='lab-000001', seq=1,
                    sender='lab', type='report', at='2026-12-14T15:00:00Z', body=report, files=[evidence_ref])
    assert contract_v2.schema_errors(envelope, 'lab-message-1.schema.json') == []

    store.create_task(dict(task_id=task_id, objective='Certify held-out model quality', contract_id=contract_pin['id']))
    store.put_artifact(task_id, f"lab-package:{package['package_id']}", release.canonical(package).encode(),
                       'application/json', None)
    report_id = f'{request_id}:report.json'
    store.put_artifact(task_id, report_id, release.canonical(envelope).encode(), 'application/json', None)
    attachment_id = f"{request_id}:file:{evidence_ref['sha256'][:16]}:{ATTACHMENT}"
    store.put_artifact(task_id, attachment_id, evidence_bytes, 'application/json', None)
    sources = [report_id] if tamper == 'uncollected_attachment' else [report_id, attachment_id]
    store.append_observation(task_id, dict(obs_id=f'{request_id}:report', kind='lab_report', source_artifacts=sources,
                                          values=dict(valid=True, verdict=verdict_of(report), outcome=report['outcome'],
                                                      package_id=package['package_id'], request_id=request_id)))


def test_quality_certifies_distinct_manager_collected_arms_and_recomputes_from_store(tmp_path):
    plan, launches = quality_campaign()
    with Store(tmp_path) as store:
        for role in ARMS:
            retained_arm(store, plan, launches, role)
        result = evaluate_retained_quality(store, plan, **ARMS)
        assert result['receipt']['result']['verdict'] == 'pass'
        assert result['receipt']['result']['accuracy']['n_pairs'] == 400
        assert result['receipt']['result']['perplexity']['ratio'] == pytest.approx(1.02)
        assert evaluate_retained_quality(store, plan, **ARMS) == result
        assert retained_candidate(store, *ARMS['candidate']) == {
            'identity': plan['candidate'], 'choices': CHOICES,
            'cdr_traits': ['D:D1.quant'], 'gate_policy': 'quality_non_inferiority',
        }

    task_id, _ = ARMS['candidate']
    evidence_id = result['evidence_id']
    winner = dict(candidate_id=plan['candidate']['candidate_id'], choices=CHOICES, candidate_identity=plan['candidate'])
    with Store.open_readonly(tmp_path) as store:
        assert retained_quality_passes(store, task_id, evidence_id, **winner)
        assert not retained_quality_passes(store, task_id, evidence_id, **dict(winner, candidate_id='different'))
        assert not retained_quality_passes(store, task_id, evidence_id, **dict(winner, choices={'D_pack': 'q4'}))
        assert not retained_quality_passes(store, task_id, evidence_id, **dict(
            winner, candidate_identity=dict(plan['candidate'], model_sha256='9' * 64),
        ))
        assert not retained_quality_passes(store, ARMS['reference'][0], evidence_id, **winner)


def test_real_tactic_carryover_requires_the_bound_quality_observation(tmp_path):
    plan, launches = quality_campaign()
    task_id, request_id = ARMS['candidate']
    slots = [SlotSpec('D_pack', (), (SlotOption('stock'), SlotOption('q2', cdr_traits=('D:D1.quant',))))]
    tactic = dict(outcome='winner', target_profile='bluezone-sm89', matrix_options=CHOICES,
                  measured_decode_tok_s=450, candidate_request_id=request_id)
    with Store(tmp_path) as store:
        for role in ARMS:
            retained_arm(store, plan, launches, role)
        record_tactic(store, task_id, dict(tactic, tactic_id='before-quality'))
        assert resolve_previous_best(store, target_profile='bluezone-sm89', slots=slots) is None
        result = evaluate_retained_quality(store, plan, **ARMS)
        record_tactic(store, task_id, dict(tactic, tactic_id='certified', quality_evidence_id=result['evidence_id']))
        assert resolve_previous_best(store, target_profile='bluezone-sm89', slots=slots) is None
        for i in range(25):
            record_tactic(store, task_id, dict(tactic_id=f'unrelated-{i}', outcome='regressed',
                                               matrix_options={'D_pack': f'other-{i}'}))
        assert resolve_previous_best(store, target_profile='bluezone-sm89', slots=slots,
                                     expected_quality_identity=plan['candidate']) == CHOICES


def test_quality_requires_distinct_arms_and_the_plan_pinned_in_both_packages(tmp_path):
    plan, launches = quality_campaign()
    with Store(tmp_path) as store:
        for role in ARMS:
            retained_arm(store, plan, launches, role)
        with pytest.raises(ValueError, match='independently admitted'):
            evaluate_retained_quality(store, plan, reference=ARMS['candidate'], candidate=ARMS['candidate'])
        with pytest.raises(ValueError, match='pin this quality plan'):
            evaluate_retained_quality(store, dict(plan, perplexity_max_ratio=1.04), **ARMS)
        with pytest.raises(ValueError, match='arm role'):
            evaluate_retained_quality(store, plan, reference=ARMS['candidate'], candidate=ARMS['reference'])


def test_verified_quality_failure_is_retained_and_cannot_promote(tmp_path):
    plan, launches = quality_campaign()
    with Store(tmp_path) as store:
        retained_arm(store, plan, launches, 'reference')
        retained_arm(store, plan, launches, 'candidate', perplexity=11)
        result = evaluate_retained_quality(store, plan, **ARMS)
        task_id, _ = ARMS['candidate']
        assert store.read(task_id, result['evidence_id'])['values']['verdict'] == 'fail'
        assert result['receipt']['result']['reasons'] == ['perplexity_ratio_exceeded']
        assert not retained_quality_passes(store, task_id, result['evidence_id'],
                                           candidate_id=plan['candidate']['candidate_id'], choices=CHOICES)


@pytest.mark.parametrize(('tamper', 'expected'), [
    ('report_admission', 'retained report does not match'),
    ('raw_identity', 'raw quality evidence names another execution'),
    ('report_perplexity', 'reported perplexity differs'),
    ('uncollected_attachment', 'quality evidence was not collected with this report'),
])
def test_quality_rejects_inconsistent_report_or_uncollected_evidence(tmp_path, tamper, expected):
    plan, launches = quality_campaign()
    with Store(tmp_path) as store:
        retained_arm(store, plan, launches, 'reference')
        retained_arm(store, plan, launches, 'candidate', tamper=tamper)
        with pytest.raises(ValueError, match=expected):
            evaluate_retained_quality(store, plan, **ARMS)


@pytest.mark.parametrize('artifact', ['receipt', 'reference_report'])
def test_winner_is_no_longer_eligible_after_retained_blob_tampering(tmp_path, artifact):
    plan, launches = quality_campaign()
    with Store(tmp_path) as store:
        for role in ARMS:
            retained_arm(store, plan, launches, role)
        result = evaluate_retained_quality(store, plan, **ARMS)
        candidate_task, _ = ARMS['candidate']
        if artifact == 'receipt':
            task_id, artifact_id = candidate_task, result['values']['artifact_id']
        else:
            task_id, reference_request = ARMS['reference']
            artifact_id = f'{reference_request}:report.json'
        stored = store.read_artifact(task_id, artifact_id)
        (store.home / stored['location']).write_bytes(b'{"verdict":"pass"}\n')
        assert not retained_quality_passes(store, candidate_task, result['evidence_id'],
                                           candidate_id=plan['candidate']['candidate_id'], choices=CHOICES)


@pytest.mark.parametrize('role', ['reference', 'candidate'])
def test_failed_required_check_never_certifies_completed_measurements(tmp_path, role):
    plan, launches = quality_campaign()
    with Store(tmp_path) as store:
        for arm in ARMS:
            retained_arm(store, plan, launches, arm, tamper='required_check' if arm == role else None)
        with pytest.raises(ValueError, match='required Lab checks'):
            evaluate_retained_quality(store, plan, **ARMS)
        task, request = ARMS[role]
        assert store.read(task, request + ':report')['values']['verdict'] == 'fail'
        assert store.read_artifact(task, request + ':report.json')['size'] > 0
        with pytest.raises(ValueError, match='required Lab checks'):
            retained_candidate(store, task, request)
        record_tactic(store, task, dict(outcome='winner', tactic_id='invalid-report', matrix_options=CHOICES,
                                        candidate_request_id=request, measured_decode_tok_s=500))
        assert resolve_previous_best(store) is None


def test_direct_ccs_only_accept_a_host_verified_bound_parent(tmp_path, monkeypatch):
    import json
    from jiuwenswarm.factory.ccs.cdr_wave_selector.run import select_wave
    from jiuwenswarm.factory.ccs.cdr_matrix_dispatch.run import prepare_dispatch

    plan, launches = quality_campaign()
    with Store(tmp_path) as store:
        for role in ARMS:
            retained_arm(store, plan, launches, role)
        evidence = evaluate_retained_quality(store, plan, **ARMS)
    pin = tmp_path / 'host.json'
    host = dict(store=str(tmp_path), task_id=ARMS['candidate'][0], evidence_id=evidence['evidence_id'],
                target_profile='bluezone-sm89', identity=plan['candidate'])
    pin.write_text(json.dumps(host))
    monkeypatch.setenv('FACTORY_QUALITY_PARENT', str(pin))
    from jiuwenswarm.factory.scheduler import plan_matrix_batch
    with pytest.raises(ValueError, match='passing retained'):
        plan_matrix_batch(slots=[SlotSpec('D_pack', (), (SlotOption('stock'), SlotOption('q2')))],
                          parent_winner=CHOICES, target_profile='bluezone-sm89',
                          quality_parent_identity={**plan['candidate'], 'launch_sha256': '0' * 64},
                          dimension_shape={'C': 1, 'D': 2, 'R': 1})
    slots = [dict(name='D_pack', dimension='D', options=[dict(name='stock'), dict(name='q2', cdr_traits=['D1'],
                  env_flags=launches['candidate']['env'], launch_flags={'--ctx-size': '4096'})])]
    opts = dict(slots=slots, parent_winner=CHOICES, target_profile='bluezone-sm89', max_combos=2)
    selected = select_wave(opts)['selected']
    assert dict(choices=CHOICES) in selected
    dispatch = dict(opts, campaign_id='test', output_dir=str(tmp_path / 'wave'), selected_choices=selected)
    with pytest.raises(ValueError, match='control execution evidence'):
        prepare_dispatch(dispatch)
    dispatch.update(model_packs={'stock': {'sha256': plan['candidate']['model_sha256']}},
                    compiled_receipts={'stock': {'executable_sha256': plan['candidate']['engine_sha256']}})
    from copy import deepcopy
    for change in ('binary', 'model', 'context', 'env', 'mounts', 'missing', 'bytes', 'argv', 'alias'):
        changed = deepcopy(dispatch)
        opt = changed['slots'][0]['options'][1]
        build = changed['compiled_receipts']['stock']
        if change == 'binary':
            build['executable_sha256'] = '9' * 64
        elif change == 'bytes':
            wrong = tmp_path / 'wrong-model.gguf'
            wrong.write_bytes(b'not the pinned model')
            changed['model_packs']['stock']['path'] = str(wrong)
        elif change == 'argv':
            build['launch'] = dict(launches['candidate'], argv=['--ctx-size', '4096', '--jinja'])
        elif change == 'alias':
            build['executable'] = dict(sha256='0' * 64)
        elif change == 'model':
            changed['model_packs']['stock']['sha256'] = '8' * 64
        elif change == 'context':
            opt['launch_flags']['--ctx-size'] = '8192'
        elif change == 'env':
            opt['env_flags'].clear()
        elif change == 'mounts':
            build['mounts'] = []
        else:
            del changed['model_packs']
        with pytest.raises(ValueError):
            prepare_dispatch(changed)
        assert not (tmp_path / 'wave/wave-handoff.json').exists()
    prepare_dispatch(dispatch)
    assert (tmp_path / 'wave/wave-handoff.json').is_file()
    slots[0]['options'][1].pop('cdr_traits')
    assert select_wave(opts)['selected'] == selected
    host['identity']['launch_sha256'] = '0' * 64
    pin.write_text(json.dumps(host))
    for entry, args in [(select_wave, opts), (prepare_dispatch, dispatch)]:
        with pytest.raises(ValueError, match='passing retained'):
            entry(args)


def test_missing_traits_cannot_hide_retained_requirement(tmp_path):
    from jiuwenswarm.factory.variant_matrix import plan_dimensional_wave

    plan, launches = quality_campaign()
    slots = [SlotSpec('D_pack', (), (SlotOption('stock'), SlotOption('q2')))]
    task, rid = ARMS['candidate']
    with Store(tmp_path) as store:
        retained_arm(store, plan, launches, 'candidate')
        tactic = dict(outcome='winner', target_profile='bluezone-sm89', matrix_options=CHOICES,
                      model_id='granite', measured_decode_tok_s=42)
        record_tactic(store, task, dict(tactic, tactic_id='legacy'))
        record_tactic(store, task, dict(tactic, tactic_id='measured', candidate_request_id=rid))
        assert resolve_previous_best(store, slots=slots, target_profile='bluezone-sm89', model_id='granite') is None
        with pytest.raises(ValueError, match='passing retained'):
            plan_dimensional_wave(slots, parent_winner=CHOICES, target_profile='bluezone-sm89',
                                  quality_authority=(store, plan['candidate']))



def test_scheduler_checks_factory_home_even_without_an_explicit_store(tmp_path, monkeypatch):
    from jiuwenswarm.factory.scheduler import plan_matrix_batch

    plan, launches = quality_campaign()
    task, request = ARMS['candidate']
    with Store(tmp_path) as store:
        retained_arm(store, plan, launches, 'reference')
        retained_arm(store, plan, launches, 'candidate', perplexity=11)
        result = evaluate_retained_quality(store, plan, **ARMS)
        assert result['values']['verdict'] == 'fail'
        record_tactic(store, task, dict(tactic_id='fast', matrix_options=CHOICES, outcome='winner',
                                       target_profile='bluezone-sm89', model_id='granite',
                                       measured_decode_tok_s=310, candidate_request_id=request,
                                       quality_evidence_id=result['evidence_id']))
    monkeypatch.setenv('FACTORY_HOME', str(tmp_path))
    monkeypatch.delenv('FACTORY_QUALITY_PARENT', raising=False)
    slots = [SlotSpec('D_pack', (), (SlotOption('stock'), SlotOption('q2')))]
    with pytest.raises(ValueError, match='passing retained'):
        plan_matrix_batch(slots=slots, parent_winner=CHOICES, target_profile='bluezone-sm89',
                          dimension_shape={'C': 1, 'D': 2, 'R': 1})


def test_gate_is_scoped_and_cannot_be_dropped_by_an_unlinked_legacy_winner(tmp_path, monkeypatch):
    from jiuwenswarm.factory.variant_matrix import plan_dimensional_wave

    plan, launches = quality_campaign()
    slots = [SlotSpec('D_pack', (), (SlotOption('stock'), SlotOption('q2', cdr_traits=('D:D2.layout',))))]
    target = 'bluezone-sm89'
    task, _ = ARMS['candidate']
    with Store(tmp_path) as store:
        retained_arm(store, plan, launches, 'candidate')
        legacy = dict(outcome='winner', matrix_options=CHOICES, target_profile=target, measured_decode_tok_s=80)
        record_tactic(store, task, dict(legacy, tactic_id='old', model_id='granite'))
        store.create_task(dict(task_id='other', objective='Different model'))
        record_tactic(store, 'other', dict(legacy, tactic_id='other', model_id='other'))
        assert resolve_previous_best(store, slots=slots, target_profile=target, model_id='granite') is None
        assert resolve_previous_best(store, slots=slots, target_profile=target, model_id='other') == CHOICES
    monkeypatch.setenv('FACTORY_HOME', str(tmp_path))
    monkeypatch.delenv('FACTORY_QUALITY_PARENT', raising=False)
    with pytest.raises(ValueError, match='passing retained'):
        plan_dimensional_wave(slots, parent_winner=CHOICES, target_profile=target)


def test_old_plans_remain_readable_without_issuing_a_new_certification(tmp_path):
    plan, launches = quality_campaign()
    plan.pop('protocol')
    assert normalize_quality_plan(plan) == plan
    with Store(tmp_path) as store, pytest.raises(ValueError, match='analysis only'):
        evaluate_retained_quality(store, plan, **ARMS)

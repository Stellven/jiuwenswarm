import asyncio
import hashlib
import json
import time

import pytest

from jiuwenswarm.factory import cc_factory, cc_selection, scheduler_actions
from jiuwenswarm.factory.store import Store

from test_cc_factory import CC, TARGET, intake, role_runner
from test_node_finalize import planned

TARGET_PROFILE = 'bluezone-sm89'


def measured_profile():
    return dict(schema='factory.kernel-profile/1', profiler_tier='tier3a_nsys',
                top_kernels=[dict(name=name, op_type=op, calls_per_tok=1, total_us=pct * 1000,
                                  pct_of_decode=pct, est_dram_bytes=None)
                             for name, op, pct in [('mmvq', 'MUL_MAT', 48), ('mmq', 'MUL_MAT', 8.8),
                                                   ('quant', 'QUANTIZE', 7.1), ('norm', 'RMS_NORM', 5.6)]],
                launches_per_tok=100, launch_overhead_ms=None, dram_bytes_per_tok=None,
                achieved_gbps=None, arithmetic_intensity=None, cuda_graph_active=True,
                bottleneck_class='memory_bw', recommended_cc_targets=[],
                provenance=dict(target_profile=TARGET_PROFILE, timing_source='nsys_decode_trace', quant='q2_k'))


def test_gaps_aggregate_measured_time_and_require_active_high_roi_coverage():
    from jiuwenswarm.factory.profile_gaps import detect_gaps

    profile = measured_profile()
    binding = dict(op_types=['MUL_MAT'], bottleneck_classes=['memory_bw'],
                   hardware_targets=[TARGET_PROFILE], quant_scope=['q2_k'])
    high_roi = dict(active=True, high_roi=True, profile_bindings=binding)
    gaps = detect_gaps(profile, [])
    assert [(gap['op_type'], gap['pct_of_decode']) for gap in gaps] == [('MUL_MAT', 56.8)]
    assert detect_gaps(profile, [high_roi]) == []
    combined, = detect_gaps(profile, [high_roi], groups=['QUANTIZE+RMS_NORM'])
    assert combined['op_type'] == 'QUANTIZE+RMS_NORM'
    assert combined['pct_of_decode'] == pytest.approx(12.7)
    for coverage in [high_roi | {'active': False}, high_roi | {'high_roi': False},
                     high_roi | {'profile_bindings': binding | {'quant_scope': ['q4_k']}}]:
        assert detect_gaps(profile, [coverage]) == gaps
    profile['provenance']['timing_source'] = 'gguf_model_calibrated_to_server_decode'
    assert detect_gaps(profile, []) == []


def enroll(store, tmp_path, intake, target=TARGET_PROFILE):
    path = tmp_path / 'intake.json'
    intake['targets'][0]['mutants'] = [dict(id='wrong-reserve', operation='reserve', program={'value': 3})]
    intake['targets'][0]['mutants'].append(dict(id='wrong-shards', operation='shards', program={'value': 0}))
    path.write_text(json.dumps(intake))
    config = dict(component_map=[TARGET], max_seconds=60, request_intakes={
        CC: dict(path=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest())})
    constraints = dict(target_profile=target, cc_factory=config, profile_gaps={
        'targets': {'MUL_MAT': CC}, 'cooldown_seconds': 30, 'max_attempts': 2,
        'parent_source_digest': intake['source']['sha256']})
    store._db.execute('UPDATE tasks SET constraints=?, allowed_effects=? WHERE task_id=?',
                      (json.dumps(constraints), json.dumps(['process.exec', 'workspace.read']), 'pf'))


def profile_report(store, suffix, *, intake=None, delta=0, bottleneck=None, quant=10, mismatch=False,
                   target=TARGET_PROFILE, window=100000, tokens=20, additional_kernels=()):
    from jiuwenswarm.factory.lab_agent import LabAgent
    from jiuwenswarm.factory.lab_mailbox import Mailbox
    from jiuwenswarm.factory.lab_manager import LabManager
    from test_lab_manager import good_report, lab_task, v2

    # Earlier scored-report attachments remain readable through normal Lab collection.
    lab = store.home / 'reports' / suffix
    lab.mkdir(parents=True)
    profile = measured_profile()
    profile['top_kernels'] = [dict(profile['top_kernels'][0], total_us=48000 + delta,
                                   pct_of_decode=100 * (48000 + delta) / window), *additional_kernels]
    profile['provenance'].update(target_profile=target, decode_window_us=window, capture_decode_tokens=tokens,
                                 arm='C3', workload_request_id='p512', measured_tok_s=200,
                                 quant='q2_k' if quant == 10 else None)
    if bottleneck:
        profile['bottleneck_class'] = bottleneck
    path = lab / 'kernel-profile.json'
    path.write_text(json.dumps(profile))
    samples = lab / 'samples.json'
    samples.write_text('[1]')
    contract = v2()
    contract['target']['profile'] = target
    contract_path = lab / 'contract.json'
    contract_path.write_text(json.dumps(contract))
    measured_task = 'measure-' + suffix
    enrolled = store.get_task('pf')
    store.create_task(dict(task_id=measured_task, objective='Measure the candidate', contract_id=str(contract_path),
                           constraints=enrolled['constraints'], allowed_effects=enrolled['allowed_effects']))
    manager = LabManager(store, mailbox=Mailbox(store.home / 'reports' / 'mailbox'), route='mailbox')
    candidate = dict(kind='stock', identity=dict(name='fixture'))
    if intake:
        source = intake['source']
        subject = manager.source_bundle(measured_task, source['local_path'], source['revision'], include_base=True,
                                       repository=source['locator'], worktree=mismatch)
        candidate = subject['subject']
    task = lab_task(dict(stock=dict(kind='stock', identity=dict(name='stock')), cache=candidate))
    task['contract']['id'] = contract['contract_id']
    task['tests'][1]['measure'] = ['decode_tokens_per_second']
    package = manager.compose(measured_task, task, contract_id=str(contract_path))
    request = manager.send(measured_task, package['package_id'], suffix)['request_id']
    agent = LabAgent(manager.mailbox, 'profile-fixture', 'operator', target)
    agent.accept(request)
    report = good_report()
    for result in report['results']:
        result.update(metric='decode_tokens_per_second', unit='tokens/s', samples=[200, 200])
    if intake:
        report['builds'] = {'cache': dict(head_tree=candidate['identity']['head_tree'])}
    agent.report(request, report, {'samples': samples, path.name: path})
    collected = manager.report(measured_task, request)
    assert collected['valid'], collected
    from jiuwenswarm.factory.profile_gaps import route_report
    routed = route_report(store, measured_task, collected['evidence_id'], 'pf')
    if routed:
        return routed
    return collected['evidence_id']


@pytest.mark.parametrize('correct', [True, False])
def test_profile_gap_flows_through_existing_request_and_native_qualification(planned, tmp_path, intake, monkeypatch,
                                                                           correct):
    monkeypatch.delenv('FACTORY_CC_FACTORY', raising=False)
    target = 'spark-gb10' if correct else TARGET_PROFILE
    enroll(planned, tmp_path, intake, target=target)
    evidence = profile_report(planned, 'wave-one', intake=intake, target=target)
    from jiuwenswarm.factory import api, scheduler
    turn = scheduler.issue_turn(planned, 'pf', 'integrate', 1, deadline_s=120)
    hint, = scheduler.finalize_brief(planned, 'pf', 'integrate')['profile_gap_requests']
    monkeypatch.setenv('FACTORY_AGENT_ROLE', 'scheduler')
    monkeypatch.setenv('FACTORY_SCHEDULER_TURN', turn['token'])
    outcome = api.dispatch(planned, 'pf', 'scheduler.cc_request',
                           {'inputs': dict(node_id='integrate', **hint)})['result']
    assert outcome['admitted'], outcome
    request_id = outcome['request_id']
    assert outcome['sent']['queued']
    with Store(planned.home) as restarted:
        replay = scheduler_actions.request_profile_gap(restarted, 'pf', 'integrate', evidence, 'MUL_MAT')
        assert replay['request_id'] == request_id and replay['reused']
        assert len(scheduler_actions.open_cc_requests(restarted, 'pf')) == 1

    run = cc_factory.run

    def offline_run(store, task_id, spec, request_id):
        return run(store, task_id, spec, request_id, runner=role_runner(
            builder_reserve=None if correct else {'value': 3}))

    monkeypatch.setattr(cc_factory, 'run', offline_run)
    scheduler_actions.poll_cc_requests(planned, 'pf')
    until = time.monotonic() + 30
    while not (result := cc_factory.result(planned, 'pf', request_id=request_id)) and time.monotonic() < until:
        time.sleep(0.05)
    assert result is not None
    assert result['outcome'] == ('experimental_admitted' if correct else 'capability_gap_unfilled'), result
    selected = cc_selection.resolve(planned, 'pf', request_id)
    if correct:
        from jiuwenswarm.ccv2.ccv2 import Host
        release = selected['release']
        assert len(release) == 64 and int(release, 16)
        declaration, _ = Host(planned.home / 'ccstore').release(release)
        assert declaration['profile_bindings']['op_types'] == ['MUL_MAT']
        proof = planned.read('pf', result['candidates'][0]['qualification_id'])['values']
        assert proof['native_calls']['negative_controls']
        from jiuwenswarm.factory import plan_catalog, profile_gaps, scheduler

        entries = profile_gaps.qualified_releases(planned, target, intake['source']['sha256'])
        assert entries[CC]['release'] == release
        assert plan_catalog.load(qualified=entries)['capsules'][CC]['release'] == release
        from jiuwenswarm.factory import ai_planner, node_contract, requirements, scheduler_brief, scheduler_handoff
        monkeypatch.setattr(scheduler_brief, 'ccs_root', lambda: plan_catalog.CCS)
        monkeypatch.delenv('FACTORY_AGENT_ROLE')
        monkeypatch.delenv('FACTORY_SCHEDULER_TURN')
        from jiuwenswarm.factory.node_finalize import draft_final
        from jiuwenswarm.factory.node_worker import actor_catalog
        from jiuwenswarm.factory.taskgraph import plan_get
        from test_planner_open_means_and_presets import MIMO_CONTRACT, mimo_plan_ir

        doc = requirements.load(MIMO_CONTRACT)
        ir = mimo_plan_ir()
        ir['steps'][0]['cc_hints'] = [CC]

        async def invoke(prompt, system):
            assert CC in prompt
            return {'text': json.dumps(ir), 'identity': 'offline-profile-aware-planner'}

        plan = tmp_path / 'next-wave-plan'
        status = asyncio.run(ai_planner.synthesize(doc, plan, invoke=invoke, qualified_capsules=entries))
        assert status['state'] == 'succeeded', status
        assert ai_planner.replay(plan) == [dict(round=1, same=True, passed=True, same_graph=True)]
        next_wave = scheduler_handoff.ingest_graph_for_scheduler(plan / 'graph.json', planned.home,
                                                                 task_id='next-wave', isolate_task=True)
        task_id = next_wave['task_id']
        profile_gaps.offer_releases(planned, task_id, entries)
        with Store(planned.home) as restarted:
            assert scheduler.catalog(store=restarted, task_id=task_id)[CC]['release'] == release
            task = restarted.get_task(task_id)
            node = next(row for row in plan_get(restarted, task_id)['nodes'] if row['node_id'] == 'inspect_engine')
            preliminary = scheduler.preliminary_for(task, node, node_contract.for_task(task))
            assert CC in preliminary['work']['helpful_ccs']
            final = draft_final(preliminary)
            output = final['outputs'][0]['name']
            final['ccs'] = [dict(cc=CC, outputs=[output], checker={'tools': []})]
            final['work'] = {'capability': CC + '.reserve'}
            admitted = scheduler.finalize(restarted, task_id, 'inspect_engine', final, 'Use the exact offered release')
            assert admitted['admitted'], admitted
            current = next(row for row in plan_get(restarted, task_id)['nodes'] if row['node_id'] == 'inspect_engine')
            frozen = scheduler.bind_dispatch(restarted, task_id, current)
            assert frozen['releases'][CC]['release'] == release
            actor = actor_catalog([plan_catalog.CCS], planned.home / 'ccstore', ['process.exec'], tmp_path, planned.home,
                                  task_id, 'inspect_engine')
            actual = actor.host.call(actor.release_for(CC), 'reserve', {'argument': {'tokens': -7}},
                                     grants=['process.exec'])
            assert actual['state'] == 'succeeded' and actual['outputs']['result'] == 0
    else:
        assert selected is None
        assert not planned._db.execute(
            "SELECT 1 FROM observations WHERE task_id='pf' AND kind=?", (cc_selection.KIND,)).fetchone()
        scheduler_actions.poll_cc_requests(planned, 'pf')
        assert not scheduler_actions.open_cc_requests(planned, 'pf')
        from jiuwenswarm.factory.taskgraph import plan_get
        assert not next(n for n in plan_get(planned, 'pf')['nodes'] if n['node_id'] == 'integrate').get('hold')
        from test_node_finalize import good_final
        monkeypatch.delenv('FACTORY_AGENT_ROLE')
        monkeypatch.delenv('FACTORY_SCHEDULER_TURN')
        final = scheduler.finalize(planned, 'pf', 'integrate', good_final(), 'Continue with the existing capsule')
        assert final['admitted'], final


def test_gap_retry_requires_fresh_evidence_cooldown_and_attempt_budget(planned, tmp_path, intake, monkeypatch):
    from jiuwenswarm.factory import profile_gaps

    enroll(planned, tmp_path, intake)
    monkeypatch.delenv('FACTORY_CC_FACTORY', raising=False)
    now = time.time()
    monkeypatch.setattr(profile_gaps, 'clock', lambda: now)
    first_ref = profile_report(planned, 'wave-1', intake=intake)
    first = scheduler_actions.request_profile_gap(planned, 'pf', 'integrate', first_ref, 'MUL_MAT')
    assert first['admitted']
    cc_factory.run(planned, 'pf', intake, first['request_id'], runner=role_runner(builder_reserve={'value': 3}))
    scheduler_actions.poll_cc_requests(planned, 'pf')
    second_ref = profile_report(planned, 'wave-2', intake=intake, delta=500)
    cooldown = scheduler_actions.request_profile_gap(planned, 'pf', 'integrate', second_ref, 'MUL_MAT')
    assert not cooldown['admitted'] and 'cooldown' in str(cooldown)
    now += 31
    second = scheduler_actions.request_profile_gap(planned, 'pf', 'integrate', second_ref, 'MUL_MAT')
    assert second['admitted'] and second['request_id'] != first['request_id']
    cc_factory.run(planned, 'pf', intake, second['request_id'], runner=role_runner(builder_reserve={'value': 3}))
    scheduler_actions.poll_cc_requests(planned, 'pf')
    now += 31
    final = scheduler_actions.request_profile_gap(planned, 'pf', 'integrate', profile_report(planned, 'wave-3', intake=intake, delta=1000), 'MUL_MAT')
    assert not final['admitted'] and 'attempt cap' in str(final)


def test_gap_threshold_is_strict():
    from jiuwenswarm.factory.profile_gaps import detect_gaps

    profile = measured_profile()
    profile['top_kernels'] = [dict(profile['top_kernels'][0], total_us=10000, pct_of_decode=10)]
    assert detect_gaps(profile, []) == []


@pytest.mark.parametrize('damage', ['duplicate', 'zero_calls', 'inconsistent_share'])
def test_bad_measured_rows_are_rejected_at_load(damage):
    from jiuwenswarm.factory.profile_measurements import load_profile

    profile = measured_profile()
    rows = profile['top_kernels']
    if damage == 'duplicate':
        rows.insert(0, rows[0].copy())
    elif damage == 'zero_calls':
        rows[0]['calls_per_tok'] = 0
    else:
        rows[0]['pct_of_decode'] = 900
    with pytest.raises(ValueError):
        load_profile(profile)


def test_unbound_measured_source_cannot_nominate(planned, tmp_path, intake):
    from jiuwenswarm.factory import profile_gaps

    enroll(planned, tmp_path, intake)
    config = profile_gaps.controls(planned.get_task('pf'))
    assert not profile_gaps.nominations(planned, 'pf', config, profile_report(planned, 'unbound'))


def test_relabelled_reports_share_attempt_budget(planned, tmp_path, intake, monkeypatch):
    enroll(planned, tmp_path, intake)
    monkeypatch.delenv('FACTORY_CC_FACTORY', raising=False)
    original = profile_report(planned, 'first', intake=intake)
    first = scheduler_actions.request_profile_gap(planned, 'pf', 'integrate', original, 'MUL_MAT')
    assert first['admitted']

    def profile_hash(store, route_id):
        route = store.read('pf', route_id)['values']
        report = store.read(route['source_task'], route['report_id'])
        return next(row['sha256'] for row in report['values']['files'] if row['name'] == 'kernel-profile.json')

    with Store(planned.home) as restarted:
        same_bytes = profile_report(restarted, 'renamed', intake=intake)
        reclassified = profile_report(restarted, 'reclassified', intake=intake, bottleneck='compute')
        assert same_bytes != original and profile_hash(restarted, same_bytes) == profile_hash(restarted, original)
        assert profile_hash(restarted, reclassified) != profile_hash(restarted, original)
        for evidence in (same_bytes, reclassified):
            replay = scheduler_actions.request_profile_gap(restarted, 'pf', 'integrate', evidence, 'MUL_MAT')
            assert replay['admitted'] and replay['reused'] and replay['request_id'] == first['request_id']


@pytest.mark.parametrize(('kwargs', 'reason'), [
    ({'quant': None}, 'missing measured quant'),
    ({'mismatch': True}, 'source tree contains different source bytes'),
])
def test_collected_profile_requires_matching_source_and_quant(planned, tmp_path, intake, kwargs, reason):
    from jiuwenswarm.factory import profile_gaps

    enroll(planned, tmp_path, intake)
    config = profile_gaps.controls(planned.get_task('pf'))
    ref = profile_report(planned, 'mismatched', intake=intake, **kwargs)
    assert not profile_gaps.nominations(planned, 'pf', config, ref), reason


def test_separate_wave_tasks_serialize_source_overlap_after_restart(planned, tmp_path, intake, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from jiuwenswarm.factory import profile_gaps, taskgraph

    monkeypatch.delenv('FACTORY_CC_FACTORY', raising=False)
    enroll(planned, tmp_path, intake)
    task = planned.get_task('pf')
    planned.create_task({key: task[key] for key in ('objective', 'constraints', 'allowed_effects', 'contract_id')}
                        | {'task_id': 'wave-two'})
    taskgraph.seed_plan(planned, planned.get_task('wave-two'))
    refs = [profile_report(planned, f'race-{i}', intake=intake, delta=i * 100) for i in range(2)]
    original = planned.read('pf', refs[1])['values']
    peer = profile_gaps.route_report(planned, original['source_task'], original['report_id'], 'wave-two')
    gate = Barrier(2)

    def admit(task_id, ref):
        with Store(planned.home) as store:
            gate.wait(timeout=10)
            return scheduler_actions.request_profile_gap(store, task_id, 'integrate', ref, 'MUL_MAT')

    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.submit(admit, 'pf', refs[0]), pool.submit(admit, 'wave-two', peer)
        outcomes = [a.result(timeout=20), b.result(timeout=20)]
    assert sum(result['admitted'] for result in outcomes) == 1
    assert 'pending' in str(next(result for result in outcomes if not result['admitted']))
    with Store(planned.home) as restarted:
        assert sum(len(scheduler_actions.open_cc_requests(restarted, task_id)) for task_id in ('pf', 'wave-two')) == 1


def test_managed_scheduler_qualifies_collected_gap_before_next_plan(planned, tmp_path, intake, monkeypatch):
    from contextlib import nullcontext
    import subprocess
    from struct import pack

    from jiuwenswarm.factory import api, gui_kernel_profile as gui, gui_wave_executor, gui_wave_isolation
    from jiuwenswarm.factory import kernel_profile as kp, profile_gaps, scheduler, scheduler_agent

    monkeypatch.delenv('FACTORY_CC_FACTORY', raising=False)
    enroll(planned, tmp_path, intake)
    spec = dict(campaign_id='crun-123456abcdef', iteration=1, target_profile=TARGET_PROFILE)
    directory = tmp_path / gui_wave_executor.wave_id(spec['campaign_id'], 1)
    lab = directory / 'lab'
    lab.mkdir(parents=True)
    model = tmp_path / 'test.gguf'
    metadata = b'general.file_type'
    header = b'GGUF' + pack('<IQQQ', 3, 0, 1, len(metadata)) + metadata + pack('<II', 4, 10)
    model.write_bytes(header + bytes(-len(header) % 32))
    gpu = 'GPU-8541770f-4028-4dfb-ae75-2bfa8452646f'
    gpus = {gpu: '0', gpu[:-1] + '0': '1'}
    name = directory.name + '-1'
    source = intake['source']
    tree = subprocess.check_output(
        ['git', '-C', source['local_path'], 'rev-parse', source['revision'] + '^{tree}'], text=True).strip()
    contender = dict(id=name, binary=tmp_path / 'server', task_id='pf', arm='C3',
                     source=dict(repository=source['locator'], head_tree=tree),
                     executable_sha256='b' * 64, package_id='pk')
    options = kp.policy(dict(profile_tier='tier3a'))
    handoff = dict(campaign_id=directory.name, target_profile=TARGET_PROFILE, gpu_ids=list(gpus), vram_limit_mib=16000,
                   deliveries=[dict(combo_id=name, executable_sha256=contender['executable_sha256'], quant='Q2_K')], profiling=options)
    samples = [dict(gpu=g, decode_tok_s=42, parity=True, vram_peak_mib=14000, ttft_p95_ms=10, itl_p95_ms=3)
               for g in gpus]
    winner = dict(id=name, stage1_ok=True, parity=True, decode_tok_s=42, gpu_results=dict(tier1=samples, tier2=samples))
    board = dict(campaign_id=directory.name, results=[winner])
    write = gui_wave_executor.write_json
    write(directory / 'wave-handoff.json', handoff)
    write(directory / (directory.name + '-leaderboard.json'), board)
    write(lab / 'inputs.json', dict(gpu_ids=list(gpus), sha256={'model': kp.file_digest(model)}))
    tokens = [4, 2, 1]
    write(lab / (name + '-tier2.json'), dict(samples={gpu: {gui._workload()[0]: [dict(tokens=tokens)]}}))

    def capture(module, args, **kwargs):
        assert module == 'jiuwenswarm.factory.gui_wave_lab' and args[0] == 'profile'
        job = json.loads(args[-1])
        a = dict(status='completed', source='nsys', granularity='kernel', decode_steps=2,
                 decode_wall_ms_per_tok=1, kernels_per_tok=2, trace_sha256='c' * 64,
                 token_sha256=kp.digest(tokens), generated_tokens=len(tokens),
                 cuda_graph=dict(capture='unknown', replay='observed'),
                 top_kernels=[dict(name='ggml::mul_mat_q2_k', calls_per_tok=1, total_us=800,
                                   us_per_tok=400, pct_of_decode=40)])
        return dict(schema=kp.SCHEMA, requested_tier=job['tier'], status='completed',
                    context=job['context'], tier3a=a, tier3b=dict(status='not_requested'))

    monkeypatch.setattr(gui_wave_isolation, 'gpu_locks', lambda *_: nullcontext())
    monkeypatch.setattr(gui_wave_isolation, 'lab_python', capture)
    refs = gui.finalists(directory, dict(model=model, cuda=tmp_path), gpus, [contender], [winner], options)
    ref = refs[name]
    assert gui_wave_executor._record_managed_profile(planned, directory, contender, dict(ref, sha256='f' * 64), model) is None
    receipt = gui_wave_executor._record_managed_profile(planned, directory, contender, ref, model)
    assert receipt['kind'] == profile_gaps.MANAGED_KIND
    assert gui_wave_executor._record_managed_profile(planned, directory, contender, ref, model) == receipt
    native_run = cc_factory.run
    monkeypatch.setattr(cc_factory, 'run', lambda store, task, spec, ref:
                        native_run(store, task, spec, ref, runner=role_runner()))

    async def scheduler_turn(home, task_id, node_id, *, turn, timeout):
        with Store(home) as store, monkeypatch.context() as patch:
            request, = scheduler.finalize_brief(store, task_id, node_id)['profile_gap_requests']
            patch.setenv('FACTORY_AGENT_ROLE', 'scheduler')
            patch.setenv('FACTORY_SCHEDULER_TURN', turn)
            result = api.dispatch(store, task_id, 'scheduler.cc_request',
                                  {'inputs': dict(node_id=node_id, **request)})['result']
            assert result['admitted'], result
        return 0

    monkeypatch.setattr(scheduler_agent, 'async_subprocess', scheduler_turn)
    asyncio.run(gui_wave_executor._qualify_managed_profile(planned, spec, 'pf', receipt['obs_id']))
    with Store(planned.home) as next_wave:
        entries = profile_gaps.qualified_releases(next_wave, TARGET_PROFILE, intake['source']['sha256'])
        assert set(entries) == {CC}
        assert entries[CC]['origin_task'].endswith('-iter1-profile')

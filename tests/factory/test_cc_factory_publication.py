"""Offline publication, measured replay and Planner chronology regressions."""
import asyncio
from contextlib import nullcontext
import json
from pathlib import Path
import shutil

import pytest
import yaml

from test_cc_288_profile_gap_synthesis import CC, TARGET_PROFILE, enroll, measured_profile, profile_report, role_runner
from test_cc_factory import intake
from test_node_finalize import planned


STOCK_CONTRACT = Path(__file__).with_name('fixtures') / 'bluezone-stock-contract.yaml'
PREFIX_CACHE = 'memory.build_prefix_state_cache'


def prefix_plan(*, hints=()):
    return dict(format='factory.plan-ir/1', steps=[
        dict(id='inspect_engine', kind='inspect', objective='Inspect the pinned engine.',
             cc_hints=list(hints), depends_on=[]),
        dict(id='integrate', kind='integrate', parts=['prefix-reuse'],
             objective='Implement guarded prefix reuse.', depends_on=['inspect_engine']),
        dict(id='deliver', kind='deliver', objective='Deliver checked prefix reuse source.', depends_on=['integrate']),
    ])


def scheduler_call(store, task_id, node, action, **inputs):
    from jiuwenswarm.factory import api

    return api.dispatch(store, task_id, 'scheduler.' + action, {'inputs': dict(node_id=node, **inputs)})


@pytest.mark.parametrize('installed_kind', ['absent', 'same', 'two_copies', 'unrelated_duplicate', 'competing'])
@pytest.mark.usefixtures('wave_reviewer')
def test_campaign_planner_and_scheduler_preserve_qualified_pin(tmp_path, monkeypatch, planned, intake, installed_kind):
    from jiuwenswarm.ccv2.ccv2 import Host
    from jiuwenswarm.factory import (
        agent_runtime, ai_planner, cc_factory, gui_wave_executor as wave, intent_compiler,
        node_contract, plan_catalog, profile_gaps, requirements, scheduler, scheduler_actions,
        scheduler_brief, scheduler_direct, scheduler_handoff,
    )
    from jiuwenswarm.factory.controller import Controller
    from jiuwenswarm.factory.node_finalize import draft_final
    from jiuwenswarm.factory.store import ScopeDenied, Store
    from jiuwenswarm.factory.taskgraph import plan_get, seed_plan

    spec = dict(campaign_id='crun-242424242424', iteration=2, target_profile=TARGET_PROFILE,
                dimension_shape='2x1x1', deliveries_per_run=1, prompt='Improve prefix-reuse for decode.')
    directory = tmp_path / wave.wave_id(spec['campaign_id'], spec['iteration'])
    directory.mkdir()
    home = wave._campaign_home(directory, spec)
    with Store(home) as store:
        store.create_task(dict(task_id='pf', objective='Qualify measured fixture',
                               contract_id=planned.get_task('pf')['contract_id']))
        seed_plan(store, store.get_task('pf'))
        enroll(store, tmp_path, intake)
        evidence = profile_report(store, 'qualify', intake=intake)
        turn = scheduler.issue_turn(store, 'pf', 'integrate', 1, deadline_s=120)
        with monkeypatch.context() as auth:
            auth.setenv('FACTORY_AGENT_ROLE', 'scheduler')
            auth.setenv('FACTORY_SCHEDULER_TURN', turn['token'])
            brief = scheduler_call(store, 'pf', 'integrate', 'brief')['brief']
            hint, = brief['profile_gap_requests']
            assert hint['evidence_ids'] == [evidence]
            request = scheduler_call(store, 'pf', 'integrate', 'cc_request', **hint)['result']
        assert request['admitted'], request
        cc_factory.run(store, 'pf', intake, request['request_id'], runner=role_runner())
        scheduler_actions.poll_cc_requests(store, 'pf')
        qualified = profile_gaps.qualified_releases(store, TARGET_PROFILE, revision=intake['source']['revision'])
        pin = qualified[CC]
        profile_gaps.offer_releases(store, 'pf', qualified)

    revision = intake['source']['revision']
    installed_root = tmp_path / 'installed'
    shutil.copytree(plan_catalog.CCS, installed_root)
    prefix_component, = (installed_root / Path(plan_catalog.load()['capsules'][PREFIX_CACHE]['path'])
                         .relative_to(plan_catalog.CCS)).glob('components/*/component.yaml')
    component = yaml.safe_load(prefix_component.read_text())
    component['base']['commit'] = revision
    prefix_component.write_text(yaml.safe_dump(component))
    monkeypatch.setattr(plan_catalog, 'CCS', installed_root)
    monkeypatch.setattr(scheduler_brief, 'ccs_root', lambda: installed_root)
    if installed_kind != 'absent':
        published = installed_root / 'qualified'
        shutil.copytree(pin['folder'], published)
        host = Host(home / 'ccstore')
        assert host.prepare(published) == pin['release']
        assert 'release' not in plan_catalog.load()['capsules'][CC]
        if installed_kind == 'two_copies':
            single_catalog = plan_catalog.load(qualified=qualified)
        if installed_kind in {'two_copies', 'competing'}:
            second = shutil.copytree(published, installed_root / 'second-qualified')
            assert host.prepare(second) == pin['release']
        if installed_kind == 'two_copies':
            with pytest.raises(ValueError, match=f'Duplicate capsule ID: {CC}'):
                plan_catalog.reload()
            with pytest.raises(ValueError, match=f'Duplicate capsule ID: {CC}'):
                scheduler.catalog()
        if installed_kind == 'competing':
            (published / 'README.md').write_text('Different bytes under the same declared version.')
            assert host.prepare(published) != pin['release']
        elif installed_kind == 'unrelated_duplicate':
            # Even byte-identical copies of an unrelated installed capsule are ambiguous.
            shutil.copytree(prefix_component.parents[2], installed_root / 'second-prefix')

    monkeypatch.setenv('FACTORY_BLUEZONE_ENGINE_REVISION', revision)
    profile = tmp_path / 'profile.json'
    profile.write_text(json.dumps({'top_ops': [{'op': 'MUL_MAT', 'shape': [1536, 1, 1, 1],
                                                'gpu_us_per_token': 12.0}]}))
    monkeypatch.setattr(agent_runtime, 'runtime_problems', lambda *a, **kw: [])
    monkeypatch.setattr(wave, '_inputs', lambda _, *, spec: {'profile': profile})
    monkeypatch.setattr(wave, '_gpu_ids', lambda: ['left', 'right'])
    monkeypatch.setattr(wave, 'check_isolation', lambda: None)
    monkeypatch.setattr(wave, 'gpu_locks', lambda _: nullcontext())

    async def compile_fixture(grounding, output, **kwargs):
        doc = requirements.load(STOCK_CONTRACT)
        doc['subject']['engine']['revision'] = revision
        doc['objective']['request'] += ' Improve prefix-reuse for decode.'
        output.mkdir()
        (output / 'contract.yaml').write_text(yaml.safe_dump(doc))
        return {'state': 'succeeded'}

    model_calls = []

    async def model(prompt, system):
        model_calls.append(prompt)
        assert CC in prompt
        return {'text': json.dumps(prefix_plan(hints=[CC]))}

    monkeypatch.setattr(intent_compiler, 'compile_intent', compile_fixture)
    monkeypatch.setattr(ai_planner, 'default_model_invoke', lambda: model)
    if installed_kind in {'unrelated_duplicate', 'competing'}:
        problem = (f'Duplicate capsule ID: {PREFIX_CACHE}' if installed_kind == 'unrelated_duplicate'
                   else f'Installed capsule {CC} differs from its qualified release pin')
        with pytest.raises(ValueError, match=problem):
            asyncio.run(wave.execute_wave(spec, directory))
        with Store(home) as store, pytest.raises(ValueError, match=problem):
            scheduler.catalog(store=store, task_id='pf')
        assert not model_calls
        return

    ingest = scheduler_handoff.ingest_graph_for_scheduler
    monkeypatch.setattr(scheduler_handoff, 'ingest_graph_for_scheduler',
                        lambda *args, **kwargs: ingest(*args, **dict(kwargs, mode='rehearse')))

    class SchedulerBound(Exception):
        pass

    async def bind_next_task(controller, task_id):
        store = controller.store
        task = store.get_task(task_id)
        selected = scheduler.catalog(store=store, task_id=task_id)[CC]
        assert selected['folder'] == pin['folder']
        assert selected['release'] == pin['release']
        assert selected['capabilities'] == pin['capabilities']
        node = next(row for row in plan_get(store, task_id)['nodes'] if row['node_id'] == 'inspect_engine')
        if installed_kind == 'two_copies':
            assert scheduler.finalize_brief(store, task_id, node['node_id'])['task_id'] == task_id
        preliminary = scheduler.preliminary_for(task, node, node_contract.for_task(task))
        assert CC in preliminary['work']['helpful_ccs']
        final = draft_final(preliminary)
        final['ccs'] = [dict(cc=CC, outputs=[final['outputs'][0]['name']], checker={'tools': []})]
        final['work'] = {'capability': CC + '.reserve'}
        admitted = scheduler.finalize(store, task_id, node['node_id'], final, 'Use the qualified fixture release')
        assert admitted['admitted'], admitted
        current = next(row for row in plan_get(store, task_id)['nodes'] if row['node_id'] == node['node_id'])
        binding = scheduler.bind_dispatch(store, task_id, current)
        assert binding['releases'][CC]['release'] == pin['release']
        assert scheduler.actor_kits(store, binding)[CC]['capabilities'] == pin['capabilities']
        if installed_kind == 'two_copies':
            context = scheduler_direct.build_agent_context(store.scoped(task_id), task, current, final)
            assert context['callable_tools'][CC] == sorted(pin['capabilities'])
            with pytest.raises(ScopeDenied, match='outside the authorized scope'):
                scheduler.catalog(store=store.scoped('pf'), task_id=task_id)
        raise SchedulerBound

    monkeypatch.setattr(Controller, 'run', bind_next_task)
    with pytest.raises(SchedulerBound):
        asyncio.run(wave.execute_wave(spec, directory))
    assert len(model_calls) == 1
    graph_path, = directory.glob('*/graph.json')
    graph = json.loads(graph_path.read_bytes())
    assert graph['verification']['tlc']['passed']
    assert len(graph['execution_model']['proven']) == 2
    catalog = json.loads(graph_path.with_name('catalog.json').read_bytes())
    assert catalog['capsules'][CC]['path'] == pin['folder']
    assert catalog['capsules'][CC]['release'] == pin['release']
    if installed_kind == 'two_copies':
        assert catalog == single_catalog
    other = tmp_path / 'different-bundle'
    shutil.copytree(pin['folder'], other)
    (other / 'README.md').write_text('Different release with the same ID.')
    bad_pin = dict(pin, release=Host(home / 'ccstore').prepare(other))
    with pytest.raises(ValueError, match='differs from its sealed release'):
        plan_catalog.load(qualified={CC: bad_pin})
    if installed_kind == 'two_copies':
        with (Path(pin['folder']) / 'cc.yaml').open('a') as declaration:
            declaration.write('\n# The campaign pin is stale.\n')
        with pytest.raises(ValueError, match='Package file set, bytes or sizes differ'):
            plan_catalog.load(qualified=qualified)
        with Store(home) as store, pytest.raises(ValueError, match='Package file set, bytes or sizes differ'):
            scheduler.catalog(store=store, task_id='pf')


@pytest.mark.parametrize('historical', [False, True], ids=['current', 'published-v2'])
def test_scheduler_reclassification_replays_and_only_new_timing_retries(tmp_path, monkeypatch, planned, intake,
                                                                   historical):
    from jiuwenswarm.factory import cc_factory, profile_gaps, scheduler, scheduler_actions
    from jiuwenswarm.factory.store import Store

    enroll(planned, tmp_path, intake)
    now = profile_gaps.clock()
    monkeypatch.setattr(profile_gaps, 'clock', lambda: now)
    kernel = measured_profile()['top_kernels'][2]
    original = profile_report(planned, 'original', intake=intake, window=100000.0, additional_kernels=[kernel])
    config = profile_gaps.controls(planned.get_task('pf'))
    with monkeypatch.context() as saved:
        if historical:
            # Write the receipt as the published worker did, before restarting on the new code.
            digest, insert = profile_gaps._measurement_digest, planned._insert

            def version_two(table, row):
                if table == 'observations' and row.get('kind') == profile_gaps.KIND:
                    row = dict(row, values=dict(row['values'], measurement_identity_version=2))
                return insert(table, row)

            saved.setattr(profile_gaps, '_measurement_digest', lambda *a: digest(*a, version=2))
            saved.setattr(planned, '_insert', version_two)
        first = scheduler_actions.request_profile_gap(planned, 'pf', 'integrate', original, 'MUL_MAT')
    assert first['admitted'] and not first.get('reused'), first
    cc_factory.run(planned, 'pf', intake, first['request_id'], runner=role_runner(builder_reserve={'value': 3}))
    scheduler_actions.poll_cc_requests(planned, 'pf')

    now += 31
    reclassified = dict(kernel, op_type='OTHER')
    replay = profile_report(planned, 'reclassified', intake=intake, bottleneck='compute',
                            additional_kernels=[reclassified])
    with Store(planned.home) as resumed:
        old, = profile_gaps.nominations(resumed, 'pf', config, original)
        same, = profile_gaps.nominations(resumed, 'pf', config, replay)
        assert same['profile_sha256'] != old['profile_sha256']
        turn = scheduler.issue_turn(resumed, 'pf', 'integrate', 1, deadline_s=120)
        monkeypatch.setenv('FACTORY_AGENT_ROLE', 'scheduler')
        monkeypatch.setenv('FACTORY_SCHEDULER_TURN', turn['token'])
        brief = scheduler_call(resumed, 'pf', 'integrate', 'brief')['brief']
        assert not brief.get('profile_gap_requests')
        reused = scheduler_call(resumed, 'pf', 'integrate', 'cc_request', **same['request'])['result']
        assert reused['reused'] and reused['request_id'] == first['request_id']
        assert same['measurement_sha256'] == old['measurement_sha256']
        assert [attempt['attempt'] for _, attempt in profile_gaps.prior_attempts(resumed, same)] == [1]

        fresh = profile_report(resumed, 'fresh-timing', intake=intake, delta=500,
                               additional_kernels=[reclassified])
        new, = profile_gaps.nominations(resumed, 'pf', config, fresh)
        assert new['measurement_sha256'] != same['measurement_sha256']
        hint, = scheduler_call(resumed, 'pf', 'integrate', 'brief')['brief']['profile_gap_requests']
        assert hint['evidence_ids'] == [fresh]
        admitted = scheduler_call(resumed, 'pf', 'integrate', 'cc_request', **hint)['result']
        assert admitted['admitted'] and not admitted.get('reused'), admitted
        assert [attempt['attempt'] for _, attempt in profile_gaps.prior_attempts(resumed, new)] == [1, 2]


def test_managed_scheduler_skips_legacy_measurement_and_offers_fresh_one(tmp_path, monkeypatch, planned, intake):
    from jiuwenswarm.factory import cc_factory, gui_wave_executor as wave, profile_gaps, scheduler, scheduler_agent
    from jiuwenswarm.factory import scheduler_actions
    from jiuwenswarm.factory.store import Store

    enroll(planned, tmp_path, intake)
    now = profile_gaps.clock()
    monkeypatch.setattr(profile_gaps, 'clock', lambda: now)
    old = profile_report(planned, 'old', intake=intake, window=100000.0)
    digest, insert = profile_gaps._measurement_digest, planned._insert

    def insert_legacy(table, row):
        if table == 'observations' and row.get('kind') == profile_gaps.KIND:
            row = dict(row, values={k: v for k, v in row['values'].items() if k != 'measurement_identity_version'})
        return insert(table, row)

    with monkeypatch.context() as legacy:
        legacy.setattr(profile_gaps, '_measurement_digest', lambda *a: digest(*a, version=1))
        legacy.setattr(planned, '_insert', insert_legacy)
        old_request = scheduler_actions.request_profile_gap(planned, 'pf', 'integrate', old, 'MUL_MAT')
    assert old_request['admitted'], old_request
    native_run = cc_factory.run
    native_run(planned, 'pf', intake, old_request['request_id'], runner=role_runner(builder_reserve={'value': 3}))
    scheduler_actions.poll_cc_requests(planned, 'pf')
    now += 31
    equivalent = profile_report(planned, 'equivalent', intake=intake)
    turn = scheduler.issue_turn(planned, 'pf', 'integrate', 1, deadline_s=120)
    with monkeypatch.context() as auth:
        auth.setenv('FACTORY_AGENT_ROLE', 'scheduler')
        auth.setenv('FACTORY_SCHEDULER_TURN', turn['token'])
        brief = scheduler_call(planned, 'pf', 'integrate', 'brief')['brief']
        assert not brief.get('profile_gap_requests'), brief.get('profile_gap_requests')
        reused = scheduler_call(planned, 'pf', 'integrate', 'cc_request',
                                **profile_gaps.request_packet(CC, equivalent, 'MUL_MAT'))['result']
        assert reused['reused'] and reused['request_id'] == old_request['request_id']
    scheduler.close_turn(planned, 'pf', turn['turn_id'], 0)

    spec = dict(campaign_id='crun-232323232323', iteration=2, target_profile=TARGET_PROFILE)
    managed = wave.wave_id(spec['campaign_id'], spec['iteration']) + '-profile'
    calls = []

    async def choose_gap(home, task_id, node_id, *, turn, timeout):
        calls.append((task_id, node_id))
        with Store(home) as store, monkeypatch.context() as auth:
            auth.setenv('FACTORY_AGENT_ROLE', 'scheduler')
            auth.setenv('FACTORY_SCHEDULER_TURN', turn)
            brief = scheduler_call(store, task_id, node_id, 'brief')['brief']
            hint, = brief['profile_gap_requests']
            assert hint['evidence_ids'] == [fresh_route]
            request = scheduler_call(store, task_id, node_id, 'cc_request', **hint)['result']
            assert request['admitted'] and not request.get('reused'), request
        return 0

    monkeypatch.setattr(scheduler_agent, 'async_subprocess', choose_gap)
    monkeypatch.setattr(cc_factory, 'run', lambda s, t, cfg, req: native_run(s, t, cfg, req, runner=role_runner()))

    def origin(route):
        values = planned.read('pf', route)['values']
        return values['source_task'], values['report_id']

    asyncio.run(wave._qualify_managed_profile(planned, spec, *origin(equivalent)))
    assert not calls
    now += 1
    fresh = profile_report(planned, 'fresh', intake=intake, delta=500)
    fresh_route = profile_gaps.route_report(planned, *origin(fresh), managed)
    now += 1
    latest_replay = profile_report(planned, 'latest-replay', intake=intake)
    asyncio.run(wave._qualify_managed_profile(planned, spec, *origin(latest_replay)))
    asyncio.run(wave._qualify_managed_profile(planned, spec, *origin(latest_replay)))
    assert calls == [(managed, 'qualify_gap')]
    assert len(scheduler.turn_outcomes(planned, managed, 'qualify_gap')) == 1
    qualified = profile_gaps.qualified_releases(planned, TARGET_PROFILE, intake['source']['sha256'])
    assert qualified[CC]['origin_task'] == managed


def test_planner_replays_rejected_lifecycle_reply_and_accepted_graph(tmp_path, monkeypatch):
    from jiuwenswarm.factory import ai_planner, plan_catalog, plan_select, requirements
    from jiuwenswarm.factory.final_binding import release_digest
    from test_planner_open_means_and_presets import MIMO_CONTRACT

    task = requirements.load(STOCK_CONTRACT)
    task['subject']['engine']['revision'] = requirements.engine_info(requirements.load(MIMO_CONTRACT))['revision']
    task['objective']['request'] += ' Improve prefix-reuse for decode.'
    catalog = plan_catalog.load()
    eligible = plan_select.context(task, catalog)['cc_resolution']['open_means_candidates']
    pins = {row['capsule']: release_digest(catalog['capsules'][row['capsule']]['path']) for row in eligible}
    lifecycle = dict(schema='factory.cc-scorecard/1', target_profile=TARGET_PROFILE, capsules={
        release: dict(cc_id=cc, release=release, state='archive')
        for cc, release in pins.items() if cc != PREFIX_CACHE
    })
    plan = tmp_path / 'plan'
    prompts = []

    async def model(prompt, system):
        prompts.append(prompt)
        if len(prompts) == 1:
            return {'text': json.dumps(dict(format='factory.plan-ir/1', missing_capabilities=[
                dict(part='open-means', why='The former candidate pool was blocked.'),
            ]))}
        assert 'The lifecycle selection has eligible pinned candidates.' in prompt
        return {'text': json.dumps(prefix_plan())}

    result = asyncio.run(ai_planner.synthesize(task, plan, invoke=model, cc_lifecycle=lifecycle))
    assert result['state'] == 'succeeded', result
    selection = json.loads((plan / 'selection.json').read_bytes())
    assert selection['lifecycle_offers'] == {PREFIX_CACHE: pins[PREFIX_CACHE]}
    graph = json.loads((plan / 'graph.json').read_bytes())
    assert graph['verification']['tlc']['passed'] and len(graph['execution_model']['proven']) == 2
    paths = [plan / 'plan-record.json', plan / 'graph.json',
             *(plan / 'rounds').glob('*/result.json'), *(plan / 'rounds').glob('*/prompt.txt')]
    chronology = {path: path.read_bytes() for path in paths}

    # Current policy can change later. The earlier offer is retained in that round's prompt.
    context = plan_select.context
    monkeypatch.setattr(plan_select, 'context', lambda *a, **kw: context(*a, cc_lifecycle=None))
    assert ai_planner.replay(plan) == [
        dict(round=1, same=True, passed=False),
        dict(round=2, same=True, passed=True, same_graph=True),
    ]
    assert {path: path.read_bytes() for path in paths} == chronology

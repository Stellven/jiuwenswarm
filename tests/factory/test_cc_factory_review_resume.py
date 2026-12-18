"""Lifecycle retry through the normal managed-wave and Planner entry points."""
from contextlib import nullcontext
import asyncio
import json
from pathlib import Path

import pytest
import yaml


@pytest.mark.parametrize('legacy', [False, True])
def test_parked_wave_keeps_its_batch_size(tmp_path, legacy):
    from jiuwenswarm.factory import gui_wave_executor as wave
    from jiuwenswarm.factory.store import Store

    campaign = 'crun-111111111111'
    spec = {'campaign_id': campaign}
    directory = tmp_path / wave.wave_id(campaign, 1)
    with Store(tmp_path / 'factory') as store:
        if legacy:
            wave._campaign_record(store, spec, 'cc_wave_plan', f'cc-wave-plan:{directory.name}:1', {})
        width = wave._campaign_batch_size(store, spec, directory, current=4, legacy=6)
        assert width == (6 if legacy else 4)
        assert wave._campaign_batch_size(store, spec, directory, current=2, legacy=6) == width


@pytest.mark.parametrize('state', ['archive', 'rsi_repair'])
@pytest.mark.usefixtures('wave_reviewer')
def test_managed_exhaustion_resumes_the_original_plan(tmp_path, monkeypatch, state):
    from jiuwenswarm.ccv2.ccv2 import Host
    from jiuwenswarm.factory import agent_runtime, ai_planner, cc_scorecard, gui_wave_executor as wave
    from jiuwenswarm.factory import intent_compiler, plan_catalog, plan_select, requirements
    from jiuwenswarm.factory.store import Store

    from test_planner_open_means_and_presets import MIMO_CONTRACT

    contract_file = Path(__file__).with_name('fixtures') / 'bluezone-stock-contract.yaml'
    task_input = requirements.load(contract_file)
    task_input['subject']['engine']['revision'] = requirements.engine_info(requirements.load(MIMO_CONTRACT))['revision']
    task_input['objective']['request'] += ' Improve prefix-reuse for decode.'
    contract_bytes = yaml.safe_dump(task_input).encode()
    chosen = 'memory.build_prefix_state_cache'
    selection = plan_select.context(task_input)
    candidates = selection['cc_resolution']['open_means_candidates']
    assert candidates
    repo_revision = requirements.engine_info(task_input)['revision']
    monkeypatch.setenv('FACTORY_BLUEZONE_ENGINE_REVISION', repo_revision)

    fixture_profile = tmp_path / 'op-profile.json'
    fixture_profile.write_text(json.dumps({'top_ops': [
        {'op': 'MUL_MAT', 'shape': [1536, 1, 1, 1], 'gpu_us_per_token': 12.0},
    ]}))
    monkeypatch.setattr(agent_runtime, 'runtime_problems', lambda *a, **kw: [])
    monkeypatch.setattr(wave, '_inputs', lambda _, *, spec: {'profile': fixture_profile})
    monkeypatch.setattr(wave, '_gpu_ids', lambda: ['left', 'right'])
    monkeypatch.setattr(wave, 'check_isolation', lambda: None)
    monkeypatch.setattr(wave, 'gpu_locks', lambda _: nullcontext())

    async def no_model(*args, **kwargs):
        pytest.fail('A parked lifecycle must avoid Planner model and capability synthesis')

    monkeypatch.setattr(ai_planner, 'default_model_invoke', lambda: no_model)
    monkeypatch.setattr(ai_planner, '_handle_capability_gaps', no_model)

    compiled = []

    async def emit_fixture(grounding, directory, **kwargs):
        compiled.append(directory.name)
        directory.mkdir()
        (directory / 'contract.yaml').write_bytes(contract_bytes)
        return {'state': 'succeeded'}

    monkeypatch.setattr(intent_compiler, 'compile_intent', emit_fixture)

    campaign = 'crun-111111111111'
    completed = 6 if state == 'archive' else 3
    end = completed + 3
    spec = dict(campaign_id=campaign, target_profile=wave.BLUEZONE, prompt='Improve decode',
                dimension_shape='2x1x1', deliveries_per_run=1)
    catalog = plan_catalog.load()['capsules']
    home = tmp_path / campaign / 'factory'
    with Store(home) as store:
        store.create_task(dict(task_id='previous-owner', objective='Record candidate evidence'))
    host = Host(home / 'ccstore')

    def result(key, role, speed=20):
        pair = [dict(gpu=gpu, parity=True, gpu_seconds=4, decode_tok_s=speed,
                     vram_peak_mib=10, ttft_p95_ms=12, itl_p95_ms=4)
                for gpu in ('left', 'right')]
        return dict(id=key, role=role, quant='Q2_K', stage1_ok=True, parity=True,
                    decode_tok_s=speed, gpu_results=dict(tier1=pair, tier2=pair))

    for number in range(1, completed + 1):
        old = tmp_path / wave.wave_id(campaign, number)
        old.mkdir()
        current = dict(spec, iteration=number)
        receipts, outcomes, lanes = [], [], []
        for index, row in enumerate(candidates):
            cc = row['capsule']
            pin = host.prepare(catalog[cc]['path'])
            key = f'{old.name}-{index}'
            delivery = dict(id=key, cc_scorecard_owner=dict(
                home=home, task_id='previous-owner', node_id='integrate', cc_id=cc, release=pin))
            if state == 'archive':
                delivery['executable_sha256'] = 'a' * 64
                outcomes.append(result(key, 'candidate'))
            else:
                outcomes.append(dict(id=key, status='build_failed'))
            lanes.append(delivery)
        if state == 'archive':
            outcomes.append(result('stock', 'baseline'))
        handoff = dict(deliveries=[dict(combo_id=row['id']) for row in lanes],
                       gpu_ids=['left', 'right'], vram_limit_mib=20)
        wave._update_cc_scorecard(old, current, lanes, outcomes,
                                  certified=state == 'archive', diagnostic=state == 'rsi_repair',
                                  handoff=handoff, board={'results': outcomes})

    directory = tmp_path / wave.wave_id(campaign, end)
    directory.mkdir()
    spec['iteration'] = end
    initial = asyncio.run(wave.execute_wave(spec, directory))
    again = asyncio.run(wave.execute_wave(spec, directory))
    assert initial['status'] == again['status'] == 'awaiting_lifecycle'
    assert initial['plan_id'] == again['plan_id']
    assert len(compiled) == 1
    assert initial['lifecycle_blockers'] == again['lifecycle_blockers']
    assert {row['state'] for row in initial['lifecycle_blockers']} == {state}
    assert {row['cc'] for row in initial['lifecycle_blockers']} == {row['capsule'] for row in candidates}
    assert not list(directory.rglob('graph.json'))


    # A file-only lifecycle update cannot affect eligibility.
    fake = {'schema': cc_scorecard.FORMAT, 'capsules': {
        row['release']: dict(cc_id=row['cc'], release=row['release'], state='promote', median_tok_s_delta=2)
        for row in initial['lifecycle_blockers']
    }}
    wave.write_json(directory / cc_scorecard.FILENAME, fake)
    assert asyncio.run(wave.execute_wave(spec, directory)) == again
    # A catalog with no eligible entries must keep its blockers and stay out of the CC request path.
    with monkeypatch.context() as patch:
        empty = tmp_path / 'empty-inventory'
        empty.mkdir()
        patch.setattr(plan_catalog, 'CCS', empty)
        assert asyncio.run(wave.execute_wave(spec, directory)) == again
    plan = directory / initial['plan_id']
    assert not (plan / 'cc_request.json').exists()
    input_path = plan / 'task_input.yaml'
    input_path.write_bytes(contract_bytes + b'\n# changed while parked\n')
    with pytest.raises(ValueError, match='TaskInput differs'):
        asyncio.run(wave.execute_wave(spec, directory))
    input_path.write_bytes(contract_bytes)

    if state == 'archive':
        # Reconcile two late paired Lab commits from earlier waves. The archived pin stays exact.
        for number in (completed + 1, completed + 2):
            old = tmp_path / wave.wave_id(campaign, number)
            old.mkdir()
            key = old.name + '-recovered'
            delivery = dict(id=key, executable_sha256='a' * 64, cc_scorecard_owner=dict(
                home=home, task_id='previous-owner', node_id='integrate',
                cc_id=chosen, release=host.prepare(catalog[chosen]['path'])))
            outcomes = [result(key, 'candidate', speed=25), result('stock', 'baseline')]
            handoff = dict(deliveries=[dict(combo_id=key)], gpu_ids=['left', 'right'], vram_limit_mib=20)
            current = dict(spec, iteration=number)
            wave._update_cc_scorecard(old, current, [delivery], outcomes,
                                      certified=True, handoff=handoff, board={'results': outcomes})
        refreshed_pin = host.prepare(catalog[chosen]['path'])
    else:
        # Stage an exact new revision in the host's installed inventory. The failed revision
        # remains blocked. Standalone task registrations cannot change campaign eligibility.
        import shutil

        from jiuwenswarm.factory import capsules, scheduler_brief

        installed_root = tmp_path / 'installed'
        shutil.copytree(plan_catalog.CCS, installed_root, symlinks=True)
        repaired = installed_root / Path(catalog[chosen]['path']).relative_to(plan_catalog.CCS)
        declaration = repaired / 'cc.yaml'
        doc = yaml.safe_load(declaration.read_text())
        doc['version'] = '99.0.0'
        declaration.write_text(yaml.safe_dump(doc))
        refreshed_pin = host.prepare(repaired)
        monkeypatch.setattr(plan_catalog, 'CCS', installed_root)
        monkeypatch.setattr(capsules, 'CCS', installed_root)
        monkeypatch.setattr(scheduler_brief, 'ccs_root', lambda: installed_root)

    model_calls = []

    async def model(prompt, system):
        model_calls.append(prompt)
        if len(model_calls) == 1:
            # A stale model gap claim cannot open a synthesis request when an eligible lane exists.
            return {'text': json.dumps({'format': 'factory.plan-ir/1', 'missing_capabilities': [
                {'part': 'open-means', 'why': 'The former candidate pool was blocked.'}]})}
        return {'text': json.dumps({'format': 'factory.plan-ir/1', 'steps': [
            dict(id='inspect_engine', kind='inspect', objective='Inspect the pinned engine.', depends_on=[]),
            dict(id='integrate', kind='integrate', parts=['prefix-reuse'], objective='Implement guarded prefix reuse.',
                 depends_on=['inspect_engine']),
            dict(id='deliver', kind='deliver', objective='Deliver checked prefix reuse source.', depends_on=['integrate']),
        ]})}

    class ReachedScheduler(Exception):
        pass

    from jiuwenswarm.factory import scheduler_handoff

    admit = scheduler_handoff.ingest_graph_for_scheduler

    def check_admission(graph, factory_home, **kwargs):
        # Rehearsal uses the same graph proof and seeds the real Scheduler without a live source checkout.
        receipt = admit(graph, factory_home, **dict(kwargs, mode='rehearse'))
        assert receipt['graph']['nodes']
        assert receipt['source_intent_id'] == compiled[0]
        raise ReachedScheduler

    monkeypatch.setattr(ai_planner, 'default_model_invoke', lambda: model)
    monkeypatch.setattr(scheduler_handoff, 'ingest_graph_for_scheduler', check_admission)
    with pytest.raises(ReachedScheduler):
        asyncio.run(wave.execute_wave(spec, directory))
    selection = wave.read_object(plan / 'selection.json')
    assert selection['lifecycle_offers'] == {chosen: refreshed_pin}
    graph = wave.read_object(plan / 'graph.json')
    assert graph['verification']['tlc']['passed']
    assert len(graph['execution_model']['proven']) == 2
    assert not (plan / 'cc_request.json').exists()
    assert len(model_calls) == 2 and len(compiled) == 1

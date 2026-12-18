"""Reviewer-authored checks for equivalent measured evidence and release-specific history."""
import asyncio
from contextlib import nullcontext
import json
from pathlib import Path
import shutil

import pytest
import yaml

from test_cc_factory import intake
from test_node_finalize import planned


def test_equivalent_number_representations_share_queue_attempt(tmp_path, monkeypatch, planned, intake):
    from jiuwenswarm.factory import cc_factory, profile_gaps, scheduler_actions
    import test_cc_288_profile_gap_synthesis as fixtures

    fixtures.enroll(planned, tmp_path, intake)
    now = profile_gaps.clock()
    monkeypatch.setattr(profile_gaps, 'clock', lambda: now)
    first_ref = fixtures.profile_report(planned, 'integer-window', intake=intake)
    args = (planned, 'pf', 'integrate')
    first = scheduler_actions.request_profile_gap(*args, first_ref, 'MUL_MAT')
    assert first['admitted']
    cc_factory.run(planned, 'pf', intake, first['request_id'],
                   runner=fixtures.role_runner(builder_reserve={'value': 3}))
    scheduler_actions.poll_cc_requests(planned, 'pf')
    now += 31
    second_ref = fixtures.profile_report(planned, 'float-window', intake=intake, window=100000.0)
    second = scheduler_actions.request_profile_gap(*args, second_ref, 'MUL_MAT')
    assert second.get('reused') and second['request_id'] == first['request_id'], (first, second)


@pytest.mark.usefixtures('wave_reviewer')
def test_managed_rollback_keeps_release_specific_archive(tmp_path, monkeypatch):
    from jiuwenswarm.ccv2.ccv2 import Host
    from jiuwenswarm.factory import agent_runtime, ai_planner, cc_scorecard, gui_wave_executor as wave
    from jiuwenswarm.factory import intent_compiler, plan_catalog, plan_select, requirements
    from jiuwenswarm.factory.store import Store

    contract_file = Path(__file__).with_name('fixtures') / 'bluezone-stock-contract.yaml'
    task_input = requirements.load(contract_file)
    selection = plan_select.context(task_input)
    candidates = [item['capsule'] for item in selection['cc_resolution']['open_means_candidates']]
    assert candidates
    chosen = candidates[0]
    catalog = plan_catalog.load()['capsules']
    campaign = 'crun-333333333333'
    spec = dict(campaign_id=campaign, target_profile=wave.BLUEZONE, prompt='Improve decode',
                iteration=8, dimension_shape='2x1x1', deliveries_per_run=1)
    campaign_home = tmp_path / campaign / 'factory'
    with Store(campaign_home) as store:
        store.create_task(dict(task_id='owner', objective='Record local fixture evidence'))
    host = Host(campaign_home / 'ccstore')
    installed = {cc: host.prepare(catalog[cc]['path']) for cc in candidates}
    variant = tmp_path / 'other-release'
    shutil.copytree(catalog[chosen]['path'], variant)
    path = variant / 'cc.yaml'
    declaration = yaml.safe_load(path.read_text())
    declaration['version'] = '99.0.0'
    path.write_text(yaml.safe_dump(declaration))
    other_release = host.prepare(variant)
    assert other_release != installed[chosen]

    def result(key, role):
        paired = [dict(gpu=gpu, parity=True, gpu_seconds=4, decode_tok_s=20,
                       vram_peak_mib=10, ttft_p95_ms=12, itl_p95_ms=4)
                  for gpu in ('left', 'right')]
        return dict(id=key, role=role, quant='Q2_K', stage1_ok=True, parity=True,
                    decode_tok_s=20, gpu_results=dict(tier1=paired, tier2=paired))

    last_card = None
    for number in range(1, 8):
        folder = tmp_path / wave.wave_id(campaign, number)
        folder.mkdir()
        current = dict(spec, iteration=number)
        inventory = installed if number <= 6 else {chosen: other_release}
        deliveries, results = [], []
        for index, (cc, release) in enumerate(inventory.items()):
            ident = f'{folder.name}-{index}'
            owner = dict(home=campaign_home, task_id='owner', node_id='integrate', cc_id=cc, release=release)
            deliveries.append(dict(id=ident, executable_sha256='a' * 64, cc_scorecard_owner=owner))
            results.append(result(ident, 'candidate'))
        results.append(result('stock', 'baseline'))
        handoff = dict(deliveries=[dict(combo_id=row['id']) for row in deliveries],
                       gpu_ids=['left', 'right'], vram_limit_mib=20)
        last_card = wave._update_cc_scorecard(
            folder, current, deliveries, results,
            certified=True, handoff=handoff, board={'results': results},
        )
        if number == 6:
            assert last_card['capsules'][installed[chosen]]['state'] == 'archive'

    assert last_card['capsules'][installed[chosen]]['state'] == 'archive'
    assert last_card['capsules'][other_release]['dispatches'] == 1
    folder = tmp_path / wave.wave_id(campaign, 8)
    folder.mkdir()
    history = wave._wave_receipt_history(folder, spec)
    old_view = cc_scorecard.compute_scorecard(history, releases={chosen: installed[chosen]},
                                               target_profile=wave.BLUEZONE)
    assert old_view['capsules'][installed[chosen]]['state'] == 'archive'
    fixture_profile = tmp_path / 'timings.json'
    fixture_profile.write_text(json.dumps({'top_ops': [
        {'op': 'MUL_MAT', 'shape': [1536, 1, 1, 1], 'gpu_us_per_token': 12.0},
    ]}))
    monkeypatch.setenv('FACTORY_BLUEZONE_ENGINE_REVISION', requirements.engine_info(task_input)['revision'])
    monkeypatch.setattr(agent_runtime, 'runtime_problems', lambda *a, **kw: [])
    monkeypatch.setattr(wave, '_inputs', lambda _, *, spec: {'profile': fixture_profile})
    monkeypatch.setattr(wave, '_gpu_ids', lambda: ['left', 'right'])
    monkeypatch.setattr(wave, 'check_isolation', lambda: None)
    monkeypatch.setattr(wave, 'gpu_locks', lambda _: nullcontext())

    async def compile_fixture(grounding, directory, **kwargs):
        directory.mkdir()
        (directory / 'contract.yaml').write_bytes(contract_file.read_bytes())
        return {'state': 'succeeded'}

    async def no_model(*args, **kwargs):
        pytest.fail(f'Managed Planner reached its model with archived installed release {chosen} '
                    f'{installed[chosen]} absent from the last scorecard: '
                    f'{installed[chosen] not in last_card["capsules"]}; '
                    f'newest measured release {other_release}')

    monkeypatch.setattr(intent_compiler, 'compile_intent', compile_fixture)
    monkeypatch.setattr(ai_planner, 'default_model_invoke', lambda: no_model)
    outcome = asyncio.run(wave.execute_wave(spec, folder))
    assert outcome['status'] == 'awaiting_lifecycle'
    assert {item['release'] for item in outcome['lifecycle_blockers']} == set(installed.values())


def test_extra_admission_preserves_the_scheduler_inventory(planned):
    from jiuwenswarm.ccv2.ccv2 import Host
    from jiuwenswarm.factory import plan_catalog, scheduler, scheduler_brief, taskgraph
    from test_node_finalize import good_final

    cc = 'review.installed_helper'
    bundle = scheduler_brief.ccs_root() / 'installed-helper'
    shutil.copytree(plan_catalog.CCS / 'source_workbench', bundle)
    raw = bundle / 'cc.yaml'
    declaration = yaml.safe_load(raw.read_text())
    declaration['id'] = cc
    raw.write_text(yaml.safe_dump(declaration))
    assert cc in scheduler.catalog()
    planned._db.execute('UPDATE tasks SET allowed_effects=? WHERE task_id=?',
                        (json.dumps(['process.exec', 'workspace.read']), 'pf'))
    assert scheduler.finalize(planned, 'pf', 'integrate', good_final(), 'Use the declared checker.')['admitted']
    current = next(row for row in taskgraph.plan_get(planned, 'pf')['nodes'] if row['node_id'] == 'integrate')
    frozen = scheduler.bind_dispatch(planned, 'pf', current)
    additions = scheduler.admit_extra_capsules(planned, 'pf', 'integrate', [cc],
                                               reason='Read the admitted source context.')
    release = Host(planned.home / 'ccstore').prepare(bundle)
    assert additions['capsules'][cc]['release'] == release
    declaration['version'] = '99.0.0'
    raw.write_text(yaml.safe_dump(declaration))
    assert Host(planned.home / 'ccstore').prepare(bundle) != release
    assert scheduler.admit_extra_capsules(planned, 'pf', 'integrate', [cc], reason='Retry admission.') == {}
    assert scheduler.actor_kits(planned, frozen)[cc]['release'] == release



def test_supplemental_admission_uses_the_registered_release(tmp_path, planned, intake):
    from jiuwenswarm.ccv2.ccv2 import Host
    from jiuwenswarm.factory import cc_factory, scheduler, scheduler_actions, scheduler_brief, taskgraph
    from test_cc_288_profile_gap_synthesis import CC, enroll, profile_report, role_runner
    from test_node_finalize import good_final

    enroll(planned, tmp_path, intake)
    report = profile_report(planned, 'reserved', intake=intake)
    requested = scheduler_actions.request_profile_gap(planned, 'pf', 'integrate', report, 'MUL_MAT')
    assert requested['admitted'], requested
    cc_factory.run(planned, 'pf', intake, requested['request_id'], runner=role_runner())
    resolved, = scheduler_actions.poll_cc_requests(planned, 'pf')
    reserved = resolved['selected']
    assert reserved['cc'] == CC
    assert scheduler.finalize(planned, 'pf', 'integrate', good_final(), 'Keep the original node assignment.')['admitted']
    node = next(row for row in taskgraph.plan_get(planned, 'pf')['nodes'] if row['node_id'] == 'integrate')
    frozen = scheduler.bind_dispatch(planned, 'pf', node)
    assert CC not in frozen['releases']

    installed = scheduler_brief.ccs_root() / 'new-source'
    shutil.copytree(reserved['folder'], installed)
    manifest = installed / 'cc.yaml'
    declaration = yaml.safe_load(manifest.read_text())
    declaration['version'] = '99.0.0'
    manifest.write_text(yaml.safe_dump(declaration))
    assert Host(planned.home / 'ccstore').prepare(installed) != reserved['release']
    admitted = scheduler.admit_extra_capsules(planned, 'pf', 'integrate', [CC], reason='Use the qualified operation.')
    pin = admitted['capsules'][CC]
    assert pin['release'] == reserved['release']
    assert set(pin['capabilities']) == set(reserved['capabilities'])
    assert scheduler.actor_kits(planned, frozen)[CC]['release'] == pin['release']


@pytest.mark.parametrize('tokens', ['20', True, 20.0, 0, -1, 257, None, 1, 256])
def test_scored_profile_capture_token_bounds(tmp_path, planned, intake, tokens):
    from jiuwenswarm.factory import profile_gaps, scheduler_actions
    from test_cc_288_profile_gap_synthesis import enroll, profile_report

    enroll(planned, tmp_path, intake)
    report = profile_report(planned, 'typed-count', intake=intake, tokens=tokens)
    config = profile_gaps.controls(planned.get_task('pf'))
    nominations = profile_gaps.nominations(planned, 'pf', config, report)
    result = scheduler_actions.request_profile_gap(planned, 'pf', 'integrate', report, 'MUL_MAT')
    valid = type(tokens) is int and 1 <= tokens <= 256
    if valid:
        receipt = planned.read('pf', report)['values']
        collected = planned.read(receipt['source_task'], receipt['report_id'])
    else:
        collected = planned.read('measure-typed-count', report)
    assert bool(collected['values'].get('profile_measurements')) is valid
    assert bool(nominations) is valid
    assert result['admitted'] is valid


def test_gap_coverage_follows_the_installed_release(tmp_path, monkeypatch):
    from jiuwenswarm.ccv2.ccv2 import Host
    from jiuwenswarm.factory import cc_scorecard, gui_wave_executor as wave, plan_catalog, scheduler_brief
    from jiuwenswarm.factory.store import Store
    from test_cc_288_profile_gap_synthesis import measured_profile
    from test_cc_289_canonical_bindings import BINDING

    root = tmp_path / 'capsules'
    active = root / 'profile-helper'
    shutil.copytree(plan_catalog.CCS / 'source_workbench', active)
    manifest = active / 'cc.yaml'
    declaration = yaml.safe_load(manifest.read_text())
    cc = 'test.profile_helper'
    declaration.update(id=cc, profile_bindings=BINDING)
    manifest.write_text(yaml.safe_dump(declaration))
    monkeypatch.setattr(scheduler_brief, 'ccs_root', lambda: root)
    campaign = 'crun-444444444444'
    home = tmp_path / campaign / 'factory'
    host = Host(home / 'ccstore')
    promoted = host.prepare(active)
    other = tmp_path / 'other'
    shutil.copytree(active, other)
    (other / 'cc.yaml').write_text(yaml.safe_dump(dict(declaration, version='99.0.0')))
    experimental = host.prepare(other)

    def result(ident, role, speed):
        pair = [dict(gpu=gpu, parity=True, gpu_seconds=4, decode_tok_s=speed, vram_peak_mib=10,
                     ttft_p95_ms=12, itl_p95_ms=4) for gpu in ('left', 'right')]
        return dict(id=ident, role=role, quant='Q2_K', stage1_ok=True, parity=True, decode_tok_s=speed,
                    gpu_results=dict(tier1=pair, tier2=pair))

    with Store(home) as store:
        store.create_task(dict(task_id='owner', objective='Record coverage'))
        for number in range(1, 8):
            folder = tmp_path / wave.wave_id(campaign, number)
            folder.mkdir()
            spec = dict(campaign_id=campaign, target_profile=wave.BLUEZONE, iteration=number)
            ident = folder.name + '-1'
            pin = promoted if number <= 6 else experimental
            delivery = dict(id=ident, executable_sha256='a' * 64, cc_scorecard_owner=dict(
                home=home, task_id='owner', node_id='integrate', cc_id=cc, release=pin))
            results = [result(ident, 'candidate', 25), result('stock', 'baseline', 20)]
            handoff = dict(deliveries=[dict(combo_id=ident)], gpu_ids=['left', 'right'], vram_limit_mib=20)
            wave._update_cc_scorecard(folder, spec, [delivery], results,
                                      certified=True, handoff=handoff, board={'results': results})
        profile = measured_profile()
        assert cc_scorecard.registered_coverage(store, wave.BLUEZONE, profile=profile) == [
            dict(active=True, high_roi=True, profile_bindings=BINDING)
        ]
        # Merely having the old release in the ledger is insufficient after the installation changes.
        manifest.write_bytes((other / 'cc.yaml').read_bytes())
        assert cc_scorecard.registered_coverage(store, wave.BLUEZONE, profile=profile) == []

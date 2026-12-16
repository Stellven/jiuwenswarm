import json

import pytest

from jiuwenswarm.factory import scheduler
from jiuwenswarm.factory.variant_matrix import SlotOption, SlotSpec
from test_node_finalize import planned
from test_node_kit_fixtures import contract_capsules

TARGET = 'bluezone-sm89'
RELEASES = {f'test.{key}': key * 64 for key in 'abcdef'}


def receipt(cc, wave, delta=1, *, build=True, parity=True, target=TARGET):
    return dict(dispatch_id=f'{cc}-{wave}', wave_id=f'wave-{wave}', wave_number=wave,
                target_profile=target, cc_id=cc, release=RELEASES[cc],
                build_passed=build, parity_passed=parity if build else None,
                control_tok_s=20 if build and parity else None,
                candidate_tok_s=20 + delta if build and parity else None,
                gpu_minutes=2.5, finding_id=f'finding-{cc}-{wave}')


def paired_receipts(cc, deltas):
    return [receipt(cc, wave, delta) for wave, delta in enumerate(deltas, 1)]


def test_scorecard_replays_deterministically_from_multiple_waves(tmp_path):
    from jiuwenswarm.factory.cc_scorecard import write_scorecard

    rows = paired_receipts('test.a', [2, 4, 6, 8, 10, 12])
    rows += [receipt('test.a', 7, build=False), receipt('test.a', 8, parity=False)]
    rows += [receipt('test.a', 9, 200, target='spark-gb10'), rows[0]]
    first = write_scorecard(tmp_path, rows, releases=RELEASES, target_profile=TARGET)
    artifact = tmp_path / 'cc-scorecard.json'
    first_bytes = artifact.read_bytes()
    assert first == json.loads(first_bytes)
    assert write_scorecard(tmp_path, list(reversed(rows)), releases=RELEASES, target_profile=TARGET) == first
    assert first_bytes == artifact.read_bytes()
    scores = first['capsules'][RELEASES['test.a']]
    assert scores['dispatches'] == 8
    assert scores['build_pass_rate'] == 7 / 8
    assert scores['parity_pass_rate'] == 6 / 7
    assert scores['median_tok_s_delta'] == 7
    assert scores['best_speedup'] == 1.6
    assert scores['gpu_minutes_spent'] == 20
    assert scores['last_win_wave'] == 'wave-6'
    assert scores['state'] == 'promote'
    cold = first['capsules'][RELEASES['test.f']]
    assert cold['state'] == 'experimental' and cold['dispatches'] == 0
    with pytest.raises(ValueError, match='Conflicting'):
        write_scorecard(tmp_path, [*rows, rows[0] | {'gpu_minutes': 11}],
                        releases=RELEASES, target_profile=TARGET)
    assert artifact.read_bytes() == first_bytes


def test_lifecycle_requires_independent_waves_and_routes_exact_repair():
    from jiuwenswarm.factory.cc_scorecard import compute_scorecard

    rows = paired_receipts('test.a', [1, 2, 1, 2, 1, 2])
    rows += paired_receipts('test.b', [-2, -3, -1, -2, -3, -4])
    rows += [receipt('test.c', wave, build=wave % 2 == 0, parity=False) for wave in range(1, 7)]
    rows += paired_receipts('test.d', [-3, -2, 4, 5, 6, 10])
    rows += [receipt('test.e', 1) | {'dispatch_id': f'same-wave-{i}'} for i in range(12)]
    report = compute_scorecard(rows, releases=RELEASES, target_profile=TARGET)
    scores = {entry['cc_id']: entry for entry in report['capsules'].values()}
    assert {cc: value['state'] for cc, value in scores.items()} == {
        'test.a': 'promote', 'test.b': 'archive', 'test.c': 'rsi_repair',
        'test.d': 'experimental', 'test.e': 'experimental', 'test.f': 'experimental'}
    nomination, = report['rsi_nominations']
    assert nomination['cc'] == 'test.c'
    assert nomination['parent_release'] == RELEASES['test.c']
    assert nomination['finding_ids'] == [f'finding-test.c-{wave}' for wave in range(1, 7)]
    assert scores['test.d']['median_tok_s_delta'] > 0
    assert scores['test.d']['median_ci_lower'] < 0
    flat = compute_scorecard(paired_receipts('test.f', [0] * 6), releases=RELEASES, target_profile=TARGET)
    assert flat['capsules'][RELEASES['test.f']]['state'] == 'archive'


def test_future_lane_cap_preserves_frozen_parent_and_cold_opportunity():
    from jiuwenswarm.factory.cc_scorecard import compute_scorecard
    from jiuwenswarm.factory.plan_catalog import bound_active_lanes

    rows = paired_receipts('test.a', [1, 2, 1, 2, 1, 2])
    rows += paired_receipts('test.b', [-2, -3, -1, -2, -3, -4])
    rows += paired_receipts('test.c', [2, 3, 2, 3, 2, 3])
    scoreboard = compute_scorecard(rows, releases=RELEASES, target_profile=TARGET)
    assert bound_active_lanes(RELEASES, scoreboard, cap=2) == ('test.c', 'test.d')
    slots = [SlotSpec(cc, (), (SlotOption('stock'), SlotOption('patch')), dimension='C', cc_id=cc, cc_release=release)
             for cc, release in RELEASES.items()]
    parent = {'test.b': 'patch'}
    combos = scheduler.plan_matrix_batch(slots, dimension_shape='8x1x1', max_combos=8,
                                         target_profile=TARGET, parent_winner=parent,
                                         cc_scorecard=scoreboard, active_lane_cap=2)
    assert combos
    assert all(combo.choices['test.b'] == 'patch' for combo in combos)
    assert all(combo.choices['test.a'] == 'stock' for combo in combos)
    assert {cc for combo in combos for cc, name in combo.choices.items()
            if name == 'patch' and cc != 'test.b'} == {'test.c', 'test.d'}


def test_planner_applies_lifecycle_to_eligible_open_means_candidates():
    from jiuwenswarm.factory import cc_scorecard, plan_select, requirements
    from test_planner_open_means_and_presets import MIMO_CONTRACT

    document = requirements.load(MIMO_CONTRACT)
    profile = requirements.target_info(document)['profile']
    baseline = plan_select.context(document)
    assert len(baseline['cc_resolution']['open_means_candidates']) > cc_scorecard.DEFAULT_CAP
    card = cc_scorecard.compute_scorecard([], releases={}, target_profile=profile)
    bounded = plan_select.context(document, cc_lifecycle=card)
    assert len(bounded['candidates']) <= cc_scorecard.DEFAULT_CAP
    assert 0 < len(bounded['cc_resolution']['open_means_candidates']) <= cc_scorecard.DEFAULT_CAP
    assert bounded['missing_capabilities'] == baseline['missing_capabilities']


def test_managed_wave_projects_real_receipt_shape_and_persists_exact_pin(tmp_path, monkeypatch):
    from jiuwenswarm.ccv2.ccv2 import Host
    from jiuwenswarm.factory import cc_scorecard, gui_wave_executor, plan_catalog
    from jiuwenswarm.factory.store import Store
    from test_rsi_cc_flow import TRACE

    spec = dict(campaign_id='crun-123456abcdef', iteration=1, target_profile=TARGET)
    wave = tmp_path / gui_wave_executor.wave_id(spec['campaign_id'], 1)
    home = gui_wave_executor._campaign_home(wave, spec)
    capsule = plan_catalog.CCS / 'cuda_op_timer'
    release = Host(home / 'ccstore').prepare(capsule)
    with Store(home) as store:
        store.create_task(dict(task_id='task', objective='Collect comparable decode evidence'))
    wave.mkdir()
    owner = dict(home=home, task_id='task', node_id='integrate', cc_id='profiler.cuda_op_timer', release=release)
    delivery = dict(id='candidate', cc_scorecard_owner=owner, executable_sha256='a' * 64)
    def pair(rate):
        return [dict(gpu=gpu, parity=True, gpu_seconds=75, decode_tok_s=rate,
                     vram_peak_mib=10, ttft_p95_ms=12, itl_p95_ms=4) for gpu in ('left', 'right')]

    def good(id, rate, role='candidate'):
        return dict(id=id, role=role, quant='Q2_K', stage1_ok=True, parity=True, decode_tok_s=rate,
                    gpu_results=dict(tier1=pair(rate), tier2=pair(rate)))

    board = [good('stock', 20, 'baseline'), good('candidate', 25)]
    handoff = dict(gpu_ids=['left', 'right'], vram_limit_mib=20,
                   deliveries=[dict(combo_id='candidate', executable_sha256='a' * 64)])
    score = gui_wave_executor._update_cc_scorecard(wave, spec, [delivery], board,
                                                   certified=True, handoff=handoff, board={'results': board})
    assert score['capsules'][release]['median_tok_s_delta'] == 5
    assert score['capsules'][release]['gpu_minutes_spent'] == 5
    assert score['capsules'][release]['state'] == 'experimental'
    with Store(home) as store:
        saved, = cc_scorecard.stored_receipts(store, TARGET)
        assert saved['release'] == release
        assert store.read('task', saved['finding_id'])['values']['node_id'] == 'integrate'
    following = tmp_path / gui_wave_executor.wave_id('crun-123456abcdef', 2)
    assert gui_wave_executor._wave_receipt_history(following, spec | {'iteration': 2}) == [saved]
    (wave / 'cc-wave-receipts.json').write_text('tampered')
    assert gui_wave_executor._wave_receipt_history(following, spec | {'iteration': 2}) == [saved]

    for iteration in range(2, 5):
        failed_wave = tmp_path / gui_wave_executor.wave_id(spec['campaign_id'], iteration)
        failed_wave.mkdir()
        wave_spec = spec | {'iteration': iteration}
        history = gui_wave_executor._wave_receipt_history(failed_wave, wave_spec)
        candidate_id = f'{failed_wave.name}-1'
        lane = dict(id=candidate_id, cc_scorecard_owner=owner)
        failed = dict(id=candidate_id, status='build_failed')
        if iteration == 4:
            def interrupt(*args):
                raise RuntimeError('Publication interrupted')

            with monkeypatch.context() as patch:
                patch.setattr(cc_scorecard, 'publish_repair_nomination', interrupt)
                with pytest.raises(RuntimeError, match='interrupted'):
                    gui_wave_executor._update_cc_scorecard(failed_wave, wave_spec, [lane], [failed],
                                                           diagnostic=True, board={'results': [failed]})
            assert gui_wave_executor._wave_receipt_history(failed_wave, wave_spec | {'iteration': 5}) == history
        score = gui_wave_executor._update_cc_scorecard(failed_wave, wave_spec, [lane], [failed],
                                                       diagnostic=True, board={'results': [failed]})
    assert score['capsules'][release]['state'] == 'rsi_repair'
    with Store(home) as store:
        trace = TRACE['Trace'](store._db, home, 'task', True).capsule_evidence()
        nomination, = trace['cc_roi_repair_nominations']
        assert nomination['values']['parent_release'] == release
        assert nomination['values']['node_id'] == 'integrate'
        assert nomination['values']['finding_id'] == 'cc-wave-finding:' + candidate_id


@pytest.mark.parametrize('state', ['archive', 'rsi_repair'])
def test_exhausted_catalog_is_a_lifecycle_stop(state, tmp_path):
    import asyncio

    from jiuwenswarm.factory import ai_planner, plan_select, requirements
    from jiuwenswarm.factory.cc_scorecard import FORMAT
    from test_planner_open_means_and_presets import MIMO_CONTRACT, mimo_plan_ir

    doc = requirements.load(MIMO_CONTRACT)
    baseline = plan_select.context(doc)
    from jiuwenswarm.factory import plan_catalog
    from jiuwenswarm.factory.final_binding import release_digest
    catalog = plan_catalog.load()['capsules']
    pins = {row['capsule']: release_digest(catalog[row['capsule']]['path'])
            for row in baseline['cc_resolution']['open_means_candidates']}
    card = dict(schema=FORMAT, target_profile=requirements.target_info(doc)['profile'],
                capsules={pin: dict(cc_id=cc, release=pin, state=state) for cc, pin in pins.items()})

    async def unexpected(*args, **kwargs):
        pytest.fail('Exhausted lanes must park before model planning or capability synthesis')

    status = asyncio.run(ai_planner.synthesize(doc, tmp_path, cc_lifecycle=card,
                                               invoke=unexpected, request_cc=unexpected))
    assert status['state'] == 'awaiting_lifecycle'
    assert status['lifecycle_blockers']
    assert not (tmp_path / 'graph.json').exists()

    active = {'memory.build_prefix_state_cache', 'engine.build_host_expert_store'}
    recovered = dict(card, capsules={pin: row if row['cc_id'] not in active else
                    dict(row, state='promote', median_tok_s_delta=2) for pin, row in card['capsules'].items()})

    async def model(prompt, system):
        return {'text': json.dumps(mimo_plan_ir()), 'identity': 'offline-resume-model'}

    resumed = asyncio.run(ai_planner.resume(tmp_path, invoke=model, request_cc=unexpected, cc_lifecycle=recovered))
    assert resumed['state'] == 'succeeded', resumed
    graph = json.loads((tmp_path / 'graph.json').read_text())
    assert graph['verification']['tlc']['passed']
    assert len(graph['execution_model']['proven']) == 2
    from jiuwenswarm.factory import scheduler_handoff
    handoff = scheduler_handoff.ingest_graph_for_scheduler(tmp_path / 'graph.json', tmp_path / 'factory')
    assert handoff['graph']['nodes']


def test_one_deciding_outlier_cannot_promote():
    from jiuwenswarm.factory.cc_scorecard import compute_scorecard

    for deltas, expected in [([0, 0, 0, 1, 1, 200], 'experimental'), ([0, 0, 0, 0, 0, 200], 'archive')]:
        result = compute_scorecard(paired_receipts('test.a', deltas), releases=RELEASES, target_profile=TARGET)
        assert result['capsules'][RELEASES['test.a']]['state'] == expected
    for partner in (19, 20):
        rows = paired_receipts('test.a', [0] * 6)
        rows[-1] |= dict(candidate_tok_s=(220 + partner) / 2,
                         device_pairs=[dict(gpu='left', control=20, candidate=220),
                                       dict(gpu='right', control=20, candidate=partner)])
        score = compute_scorecard(rows, releases=RELEASES, target_profile=TARGET)['capsules'][RELEASES['test.a']]
        assert score['state'] == 'archive' and score['last_win_wave'] is None


def test_cold_offers_progress_without_dispatches(tmp_path):
    from jiuwenswarm.factory.cc_scorecard import FORMAT
    from jiuwenswarm.factory.gui_wave_executor import _lane_offer_history, _record_lane_offers, wave_id, write_json
    from jiuwenswarm.factory.plan_catalog import bound_active_lanes

    pins = {f'test.cold{i:02}': f'{i:064x}' for i in range(12)}
    seen = set()
    campaign = 'crun-123456abcdef'
    for iteration in range(1, 4):
        directory = tmp_path / wave_id(campaign, iteration)
        spec = dict(campaign_id=campaign, target_profile=TARGET, iteration=iteration)
        offers = _lane_offer_history(directory, spec)
        card = dict(schema=FORMAT, capsules={}, lane_offers=offers)
        selected = bound_active_lanes(pins, card, cap=4)
        seen.update(selected)
        plan = directory / f'plan-{iteration}'
        write_json(plan / 'selection.json', dict(lifecycle_offers={cc: pins[cc] for cc in selected}))
        _record_lane_offers(directory, spec, plan)
        _record_lane_offers(directory, spec, plan)
        assert sum(_lane_offer_history(directory, spec).values()) == 4 * iteration
    assert seen == set(pins)


@pytest.mark.parametrize('screened', [False, True])
def test_lane_budget_caps_alternatives_in_one_slot(screened):
    from jiuwenswarm.factory.variant_matrix import screening_option_sha256

    slots = [SlotSpec('slot', (), tuple(SlotOption(o) for o in ('stock', 'one', 'two', 'three')),
                      dimension='C', cc_id='test.a')]
    context = dict(base_commit='a' * 40, pack_manifest_sha256='b' * 64, target_profile=TARGET)
    rejection = dict(context, slot='slot', option='one', reason='stage1_gate_failed',
                     option_sha256=screening_option_sha256(slots[0], slots[0].options[1]))
    combos = scheduler.plan_matrix_batch(
        slots, dimension_shape='8x1x1', max_combos=8, active_lane_cap=1,
        screening_context=context, screened_out=[rejection] if screened else [],
    )
    assert [combo.choices for combo in combos] == [{'slot': 'stock'}, {'slot': 'two' if screened else 'one'}]


@pytest.mark.parametrize('ranking_mode', ['per_dimension', 'post_cartesian'])
def test_lane_budget_keeps_explicit_stock_and_frozen_parent(ranking_mode):
    slots = [
        SlotSpec('prior', (), (SlotOption('stock'), SlotOption('parent')), dimension='R'),
        SlotSpec('lane', (), (SlotOption('stock'), SlotOption('first'), SlotOption('second')), dimension='C'),
    ]
    combos = scheduler.plan_matrix_batch(
        slots, dimension_shape='8x1x1', parent_winner={'prior': 'parent'},
        include_stock_control=True, max_combos=8, active_lane_cap=1, ranking_mode=ranking_mode)
    choices = [combo.choices for combo in combos]
    assert {'prior': 'stock', 'lane': 'stock'} in choices
    assert {'prior': 'parent', 'lane': 'stock'} in choices
    assert {'prior': 'parent', 'lane': 'first'} in choices
    assert len(choices) == 3


def test_uncommitted_wave_receipt_copy_is_ignored(tmp_path):
    from jiuwenswarm.factory import gui_wave_executor as wave

    campaign = 'crun-123456abcdef'
    prior = tmp_path / wave.wave_id(campaign, 1)
    prior.mkdir()
    row = receipt('test.a', 1) | {'wave_id': prior.name}
    wave.write_json(prior / 'cc-wave-receipts.json',
                    dict(wave_id=prior.name, target_profile=TARGET, dispatches=[row]))
    assert wave._wave_receipt_history(tmp_path / wave.wave_id(campaign, 2),
                                      dict(campaign_id=campaign, iteration=2, target_profile=TARGET)) == []


@pytest.mark.parametrize('second_gpu', [19, 20])
def test_tier_one_ranks_paired_wins_over_a_single_gpu_spike(second_gpu):
    from jiuwenswarm.factory.gui_wave_lab import rank_finalists

    def pair(left, right):
        return [dict(gpu=gpu, decode_tok_s=rate, parity=True) for gpu, rate in zip(('left', 'right'), (left, right))]

    stock = pair(20, 20)
    rows = [dict(id='outlier', stage1_ok=True, gpu_results={'tier1': pair(220, second_gpu)}),
            dict(id='repeatable', stage1_ok=True, gpu_results={'tier1': pair(22, 22)})]
    assert rank_finalists(rows, stock)[0]['id'] == 'repeatable'



def test_completed_owner_nomination_requires_an_enrolled_active_route(tmp_path):
    from jiuwenswarm.factory import cc_scorecard, rsi_cc_requests, taskgraph
    from jiuwenswarm.factory.store import Store
    from test_rsi_cc_flow import contract_file

    contract = contract_file(tmp_path)
    with Store(tmp_path / 'factory') as store:
        for task in ('historical', 'repair', 'unrelated'):
            store.create_task(dict(task_id=task, objective='Repair capsule', contract_id=str(contract)))
            taskgraph.seed_plan(store, store.get_task(task))
        graph = taskgraph.plan_get(store, 'historical')
        store.append_observation('historical', dict(kind=taskgraph.KIND, values=dict(
            task_id='historical', rev=graph['rev'] + 1, parent_rev=graph['rev'], decision_rev=1,
            origin='decision', patch={'update': [dict(node_id='inspect', state='done',
                                                       reason='Historical checked consumer', evidence_ids=['historical'])]})))
        assert taskgraph.plan_get(store, 'historical')['nodes'][0]['state'] == 'done'
        observed = store.append_observation('historical', dict(
            kind='cc_wave_finding', host_run=cc_scorecard.PROVENANCE,
            values=dict(node_id='inspect', cc_id='test.a', release=RELEASES['test.a'],
                        build_passed=False, parity_passed=None)))
        nomination = cc_scorecard.publish_repair_nomination(store, 'historical', dict(
            cc='test.a', parent_release=RELEASES['test.a'], finding_id=observed['obs_id'], why='Repeat build failure'))
        with pytest.raises(ValueError, match='enrolled'):
            rsi_cc_requests.route_nomination(store, 'historical', nomination['obs_id'], 'unrelated', 'inspect')


def test_wave_owner_comes_from_accepted_sealed_source_diff(contract_capsules, planned, tmp_path):
    from jiuwenswarm.factory import final_binding, gui_wave_executor
    from jiuwenswarm.factory.node_check import NodeChecks
    from jiuwenswarm.factory.taskgraph import plan_get, plan_patch
    from test_node_finalize import CC, good_final
    from test_node_check import git
    from test_node_kit_fixtures import RoleReviewer, complete_diff

    assert scheduler.finalize(planned, 'pf', 'integrate', good_final(), 'Check the source change')['admitted']
    repo = tmp_path / 'candidate'
    repo.mkdir()
    git(repo, 'init', '-q')
    (repo / 'a.c').write_text('int a;\n')
    git(repo, 'add', 'a.c')
    git(repo, 'commit', '-qm', 'base')
    (repo / 'a.c').write_text('int a = 2;\n')
    checks = NodeChecks(planned, reviewer=RoleReviewer(), ccs_roots=[contract_capsules])
    accepted, _ = complete_diff(checks, 'pf', repo)
    graph = plan_get(planned, 'pf')
    completed = plan_patch(planned, 'pf', {'update': [dict(node_id='integrate', state='done', evidence_ids=accepted)]},
                           graph['rev'], 1)
    by_id = {node['node_id']: node for node in completed['nodes']}
    delivery = next(row for row in by_id.values() if row['kind'] == 'deliver')
    owner = gui_wave_executor._scorecard_owner(planned, planned.get_task('pf'), completed['nodes'], delivery)
    frozen = final_binding.frozen_binding(planned, 'pf', 'integrate')
    assert owner == dict(cc_id=CC, release=frozen['releases'][CC]['release'],
                         node_id='integrate', task_id='pf', home=planned.home)


def test_managed_campaign_resumes_same_exhausted_iteration(tmp_path):
    from jiuwenswarm.factory.cockpit_adapters import ContinuousRunController

    class WaveExecutor:
        def __init__(self):
            self.root = tmp_path
            self.calls = []

        def command_for(self, target):
            return ['managed-worker']

        def reviewer_blocker(self):
            return None

        def run(self, campaign, iteration, spec, command):
            self.calls.append((campaign['campaign_id'], iteration))
            if len(self.calls) == 1:
                return dict(status='awaiting_lifecycle', note='pool exhausted', plan_id='old-plan',
                            lifecycle_blockers=[dict(cc='test.a', release=RELEASES['test.a'], state='archive')])
            return dict(status='completed', best_candidate_id='new-winner')

    executor = WaveExecutor()
    controller = ContinuousRunController(wave_executor=executor)
    started = controller.start_campaign(dict(prompt='Improve decode', iterations_k=1))
    campaign_id = started['campaign_id']
    controller._threads[campaign_id].join(timeout=5)
    parked, = controller.status()['campaigns']
    assert parked['status'] == 'awaiting_lifecycle' and parked['completed_iterations'] == 0
    controller.start_campaign(dict(resume_campaign_id=campaign_id))
    controller._threads[campaign_id].join(timeout=5)
    resumed, = controller.status()['campaigns']
    assert resumed['status'] == 'completed' and resumed['completed_iterations'] == 1
    assert executor.calls == [(campaign_id, 1), (campaign_id, 1)]

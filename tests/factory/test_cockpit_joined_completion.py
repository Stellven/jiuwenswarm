"""CPU-only regression for the public Cockpit completion boundary (#331)."""
import json
import subprocess
from types import SimpleNamespace

from fastapi import HTTPException
import pytest

from jiuwenswarm.factory import gui_wave_executor as waves
from jiuwenswarm.gateway.channel_manager.web.factory_cockpit_http import FactoryCockpitService

from test_node_kit_fixtures import contract_capsules  # noqa: F401


PROMPT = 'Improve Granite decode throughput on Bluezone and keep exact greedy parity.'


@pytest.mark.parametrize('intent_service', [None, SimpleNamespace(start_run=lambda _: {'id': 'intent-accepted'})],
                         ids=['declarative', 'intent-accepted'])
def test_dispatch_receipt_does_not_complete_public_campaign(intent_service):
    service = FactoryCockpitService(intent_service=intent_service)
    started = service.start_continuous_run({'prompt': PROMPT, 'iterations_k': 2})
    assert started['status'] == 'running'
    service.continuous_controller.wait_for_campaign(started['campaign_id'])
    campaign, = service.continuous_runs_status()['campaigns']
    assert campaign['status'] in {'dispatched', 'dispatched_declarative'}
    assert campaign['completed_iterations'] == 0
    assert campaign['iterations'][1]['status'] == 'pending'


def test_measured_worker_receipt_without_native_task_does_not_complete(tmp_path, monkeypatch):
    class Process:
        def __init__(self, argv, **_kwargs):
            from pathlib import Path

            request, output = map(Path, argv[-2:])
            spec = waves.read_object(request)
            wave = spec['wave_id']
            candidate = wave + '-1'
            pair = [{'gpu': gpu, 'parity': True, 'decode_tok_s': 471.24,
                     'vram_peak_mib': 6100, 'ttft_p95_ms': 90, 'itl_p95_ms': 4}
                    for gpu in ('fixture-a', 'fixture-b')]
            waves.write_json(output.parent / f'{wave}-leaderboard.json', {'campaign_id': wave, 'results': [
                {'id': candidate, 'parity': True, 'stage1_ok': True, 'decode_tok_s': 471.24,
                 'gpu_results': {'tier1': pair, 'tier2': pair}},
            ]})
            waves.write_json(output.parent / 'wave-handoff.json', {
                'schema': 'factory.wave-handoff/1', 'campaign_id': wave,
                'continuous_campaign_id': spec['campaign_id'], 'target_profile': spec['target_profile'],
                'deliveries': [{'combo_id': candidate}],
            })
            waves.write_json(output, {'status': 'completed', 'wave_id': wave,
                                      'winner': {'id': candidate, 'decode_tok_s': 471.24}})

        def wait(self, **_kwargs):
            return 0

    monkeypatch.setattr(waves, 'subprocess', SimpleNamespace(Popen=Process, DEVNULL=subprocess.DEVNULL, STDOUT=subprocess.STDOUT))
    monkeypatch.setattr(waves.WaveExecutor, '_terminate', staticmethod(lambda _process: None))
    monkeypatch.setattr(waves.WaveExecutor, 'command_for', lambda *_: ['fixture-worker'])
    service = FactoryCockpitService(wave_executor=waves.WaveExecutor(tmp_path))
    started = service.start_continuous_run({'prompt': PROMPT, 'iterations_k': 1})
    service.continuous_controller.wait_for_campaign(started['campaign_id'])
    campaign, = service.continuous_runs_status()['campaigns']
    assert campaign['status'] != 'completed'
    assert campaign['completed_iterations'] == 0


def _write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    waves.write_json(path, value)


def _engine(directory):
    from test_lab_build import git

    root = directory / 'fixture-engine'
    root.mkdir()
    git(root, 'init', '-q')
    (root / 'CMakeLists.txt').write_text(
        'cmake_minimum_required(VERSION 3.14)\nproject(fixture C)\n'
        'set(CMAKE_BUILD_RPATH_USE_ORIGIN ON)\n'
        'set(CMAKE_RUNTIME_OUTPUT_DIRECTORY ${CMAKE_BINARY_DIR}/bin)\n'
        'set(CMAKE_LIBRARY_OUTPUT_DIRECTORY ${CMAKE_BINARY_DIR}/bin)\n'
        'add_library(kernel SHARED kernel.c)\nadd_executable(llama-server main.c)\n'
        'target_link_libraries(llama-server PRIVATE kernel)\n'
    )
    (root / 'main.c').write_text('#include <stdio.h>\nint coefficient(void);\n'
                                 'int main(void) { printf("%d\\n", coefficient()); }\n')
    (root / 'kernel.c').write_text('int coefficient(void) { return 1; }\n')
    git(root, 'add', '-A')
    git(root, 'commit', '-qm', 'fixture base')
    return root, git(root, 'rev-parse', 'HEAD')


def _native_delivery(directory, spec, root, base, batch, budget, versions, previous):
    from pathlib import Path

    from jiuwenswarm.factory import final_binding, lab_build, lab_manager, node_contract, run_record, taskgraph
    from jiuwenswarm.factory.scheduler_handoff import HANDOFF, compute_run_id
    from jiuwenswarm.factory.store import Store
    from test_lab_manager import lab_task
    from test_node_contracts import finalize_planned_node, tiny_nodes, write_contract

    wave = spec['wave_id']
    task_id = f'{wave}-batch{batch}'
    home = directory / f'factory-{batch}'
    run_id = compute_run_id(home, task_id)
    intent_id, plan_id = f'intent-fixture-{batch}', f'plan-fixture-{batch}'
    stamp = 10 * batch
    _write(directory / intent_id / 'status.json', {'state': 'succeeded', 'delivery_mode': 'source_only',
                                                  'delivery_count': budget, 'started': stamp, 'finished': stamp + 1})
    contract = directory / intent_id / 'contract.yaml'
    contract.write_text('schema: intent.contract/2\n')
    digest = lab_build.sha256_file(contract)
    intent = waves.read_object(contract.parent / 'status.json')
    _write(contract.parent / 'status.json', dict(intent, contract_sha256=digest))
    _write(directory / plan_id / 'status.json', {'state': 'succeeded', 'intent_run_id': intent_id,
                                                'contract_digest': digest, 'started': stamp + 2, 'finished': stamp + 3})
    plan_record = directory / plan_id / 'plan-record.json'
    _write(plan_record, {'format': 'factory.plan-record/1', 'outcome': 'accepted', 'intent_run_id': intent_id})
    state = home / 'sessions' / f'{task_id}.state.json'
    _write(state, {'outcome': 'delivered', 'started': stamp + 5, 'finished': stamp + 6})
    nodes = []
    for i, _ in enumerate(versions, 1):
        node = dict(tiny_nodes()['nodes'][-1], node_id=f'deliver_{i}')
        node.pop('predecessors')
        node.pop('inputs')
        nodes.append(node)
    retained = home / 'planner_handoff'
    retained.mkdir()
    contract_id = write_contract(retained, dict(format=node_contract.FORMAT, nodes=nodes))
    contract_sha = lab_build.sha256_file(Path(contract_id))
    with Store(home) as store:
        task = store.create_task(dict(task_id=task_id, objective=spec['prompt'], target=spec['target_profile'],
                                     contract_id=contract_id,
                                     constraints={'lab_delivery': 'custody', 'contract_sha256': contract_sha},
                                     operator_labels={'scheduler_mode': 'live', 'source_plan_id': plan_id,
                                                      'source_intent_id': intent_id, 'source_contract_digest': digest}))
        from jiuwenswarm.factory.contract import load_for_task

        accepted = run_record.retain_contract(store, task, load_for_task(task, contract_id), contract_sha,
            planner_handoff=dict(source_plan_id=plan_id, source_intent_id=intent_id, run_id=run_id,
                                 plan_record_sha256=lab_build.sha256_file(plan_record)))
        _write(retained / 'metadata.json', {
            'schema': HANDOFF, 'task_id': task_id, 'run_id': run_id, 'mode': 'live', 'contract_sha256': contract_sha,
            'source_plan_id': plan_id, 'source_intent_id': intent_id, 'source_contract_digest': digest,
            'planner_handoff_receipt': accepted['obs_id'], 'created_at': stamp + 4,
        })
        taskgraph.seed_plan(store, task)
        manager = lab_manager.LabManager(store, route='mailbox')
        for node, coefficient in zip(nodes, versions, strict=True):
            node_id = node['node_id']
            finalize_planned_node(store, task_id, node_id)
            final_binding.freeze_binding(store, task_id, node_id)
            (root / 'kernel.c').write_text(f'int coefficient(void) {{ return {coefficient}; }}\n')
            bundled = manager.source_bundle(task_id, root, base, include_base=True)
            composed = manager.compose(task_id, lab_task(dict(stock=bundled['subject'], cache=bundled['subject'])),
                                       contract_id=contract_id, node_id=node_id)
            sent = manager.send(task_id, composed['package_id'], node_id, actor_node=node_id)
            rev = taskgraph.plan_get(store, task_id)['rev']
            with store._transaction():
                taskgraph._apply_patch(store, task_id, {'complete': [dict(
                    node_id=node_id, evidence_ids=[sent['request_id'] + ':request'],
                )]}, rev, 0, scheduler=True)
        ref = dict(task_id=task_id, run_id=run_id, intent_id=intent_id, plan_id=plan_id)
        sources, pin = waves._join_batch(directory, waves._wave_binding(directory, spec), batch, budget,
                                         ref, previous, store, seal=True)
    return dict(ref, batch_receipt=pin[0]), sources, pin


def _write_joined_wave(directory, spec, monkeypatch, *, defect=None, batches=((2,),)):
    from contextlib import nullcontext
    from pathlib import Path
    import subprocess

    from jiuwenswarm.factory import gui_wave_lab, lab_build

    wave, gpus = spec['wave_id'], ['fixture-a', 'fixture-b']
    root, base = _engine(directory)
    runtime_recipe = dict(targets=['llama-server'], executable='bin/llama-server', flags=[],
                          runtime=None, library_roots=[], env={})
    recipes = {'source-only': runtime_recipe}

    def build(bundle, cache):
        return lab_build.assemble(bundle, cache, recipes=recipes, jobs=1, image=False)

    model = directory / 'model-fixture'
    model.write_bytes(b'CPU fixture model identity')
    stock_bundle = directory / 'stock.tar'
    lab_build.make_bundle(root, base, stock_bundle, include_base=True)
    stock = Path(build(stock_bundle, directory / 'stock')['app']) / 'llama-server'
    pipeline, deliveries, trees, previous = [], [], set(), (None, None)
    for batch, (budget, versions) in enumerate(zip(waves._batch_sizes(spec['deliveries_per_run']), batches,
                                                  strict=True), 1):
        ref, sources, previous = _native_delivery(directory, spec, root, base, batch, budget, versions, previous)
        pipeline.append(ref)
        waves._add_deliveries(directory, deliveries, sources, trees, batch, budget)

    rates = {stock: 303.13}
    for i, row in enumerate(deliveries, 1):
        cache = directory / 'builds' / f".{row['id']}"
        built = build(row['bundle'], cache)
        binary, runtime = gui_wave_lab.built_runtime(cache, built)
        assert runtime['executable_sha256'] == lab_build.sha256_file(stock)
        assert subprocess.check_output([str(binary)]) != subprocess.check_output([str(stock)])
        _write(directory / 'builds' / f"{row['id']}.json", dict(built, source_bundle_sha256=row['bundle_sha256']))
        row.update(binary=binary, runtime=runtime, executable_sha256=built['executable_sha256'])
        rates[binary] = 471.24 if i == len(deliveries) else 400 + i

    def measure(binary_path, _inputs, _gpu, _device, tier, _budget):
        performance = {'tokens': [1, 2, 3], 'text': 'A nonempty fixture completion', 'stop_type': 'eos',
                       'decode_tok_s': rates[binary_path], 'ttft_ms': 12, 'itl_p95_ms': 4}
        return {item['id']: [performance] * tier for item in gui_wave_lab.WORKLOADS if item['tier'] <= tier}, 6100

    monkeypatch.setattr(gui_wave_lab, 'gpu_locks', lambda _: nullcontext())
    monkeypatch.setattr(gui_wave_lab, '_measure_on_gpu', measure)
    binding = waves._wave_binding(directory, spec)
    results = gui_wave_lab.benchmark(directory, {'stock': stock, 'model': model}, dict.fromkeys(gpus), deliveries,
                                     16376, binding, pipeline)
    board = dict(campaign_id=wave, target=spec['target_profile'], results=results)
    _write(directory / f'{wave}-leaderboard.json', board)
    handoff = dict(schema='factory.wave-handoff/1', campaign_id=wave, continuous_campaign_id=spec['campaign_id'],
                   target_profile=spec['target_profile'], gpu_ids=gpus, vram_limit_mib=16376, pipeline=pipeline,
                   deliveries=[{**{key: row[key] for key in waves.DELIVERY_FIELDS},
                                'combo_id': row['id'], 'executable_sha256': row['executable_sha256']}
                               for row in deliveries])
    _write(directory / 'wave-handoff.json', handoff)
    contender = deliveries[-1]
    candidate = contender['id']
    source = contender['source']
    retained = dict(id=candidate, decode_tok_s=471.24, base_commit=source['base_commit'],
                    head_tree=source['head_tree'], commit=waves._retain_winner_source(directory, contender))
    if defect != 'legacy':
        waves._retain_measurement(directory, binding, pipeline, contender, retained)
    _write(directory / 'wave-result.json', {'status': 'completed', 'wave_id': wave, 'winner': retained})

    tier_two = directory / 'lab' / f'{candidate}-tier2.json'
    if defect == 'missing_lab':
        tier_two.unlink()
    elif defect in {'blank', 'parity'}:
        lab = waves.read_object(tier_two)
        sample = lab['samples'][gpus[0]]['code_gen'][0]
        if defect == 'blank':
            sample['text'] = ' '
        else:
            sample['tokens'] = [1, 2, 4]
        _write(tier_two, lab)
    elif defect == 'executable':
        with contender['binary'].open('ab') as stream:
            stream.write(b'changed bytes')
    elif defect == 'wrong_campaign':
        _write(directory / 'wave-handoff.json', dict(handoff, continuous_campaign_id='crun-abcdef123456'))
    elif defect == 'unclosed':
        task_id = pipeline[0]['task_id']
        _write(directory / 'factory-1' / 'sessions' / f'{task_id}.state.json', {'outcome': 'partial'})
    return contender, pipeline

@pytest.mark.parametrize(('defect', 'diagnostic'), [
    (None, None), ('wrong_campaign', 'campaign iteration'), ('unclosed', 'no current delivery closure'),
    ('executable', 'executable differs'), ('missing_lab', 'tier2.json'), ('blank', 'empty or invalid'),
    ('parity', 'exact parity'), ('legacy', 'gui_wave_measurement pin'),
])
def test_campaign_accepts_only_joined_worker_receipts(tmp_path, monkeypatch, contract_capsules, defect, diagnostic):
    from pathlib import Path
    from threading import Event

    entered, release = Event(), Event()

    class Process:
        def __init__(self, argv, **_kwargs):
            self.request, self.outcome = map(Path, argv[-2:])

        def wait(self, **_kwargs):
            entered.set()
            assert release.wait(5)
            _write_joined_wave(self.outcome.parent, waves.read_object(self.request), monkeypatch, defect=defect)
            return 0

    monkeypatch.setattr(waves, 'subprocess', SimpleNamespace(Popen=Process, DEVNULL=subprocess.DEVNULL, STDOUT=subprocess.STDOUT))
    monkeypatch.setattr(waves.WaveExecutor, '_terminate', staticmethod(lambda _process: None))
    monkeypatch.setattr(waves.WaveExecutor, 'command_for', lambda *_: ['fixture-worker'])
    # The synthetic worker emits the joined receipts without materializing a Git checkout.
    monkeypatch.setattr(waves, '_retained_parent_mirror', lambda directory, _: directory / 'winner-source')
    service = FactoryCockpitService(wave_executor=waves.WaveExecutor(tmp_path))
    started = service.start_continuous_run({'prompt': PROMPT, 'iterations_k': 1 if defect else 2,
                                         'deliveries_per_run': 1})
    try:
        assert entered.wait(5), service.continuous_runs_status()
        waiting, = service.continuous_runs_status()['campaigns']
        assert waiting['status'] == 'running' and waiting['completed_iterations'] == 0
        with pytest.raises(HTTPException, match='already running'):
            service.start_continuous_run({'prompt': PROMPT, 'iterations_k': 1})
    finally:
        release.set()
    service.continuous_controller.wait_for_campaign(started['campaign_id'], timeout=20)
    campaign, = service.continuous_runs_status()['campaigns']
    if diagnostic:
        assert campaign['status'] == 'failed', campaign
        assert campaign['completed_iterations'] == 0
        assert diagnostic in campaign['error'], campaign
    else:
        assert campaign['status'] == 'completed', campaign
        assert campaign['completed_iterations'] == 2
        assert campaign['best_tok_s'] == 471.24
        first, second = campaign['iterations']
        request = waves.read_object(tmp_path / second['wave_id'] / 'wave-request.json')
        assert request['parent']['id'] == first['best_candidate_id']
        proof = second['completion']
        assert proof['state'] == 'verified'
        assert proof['factory_task_id'] == f"{campaign['wave_id']}-batch1"
        assert proof['rsi'] == 'not_evaluated'


def test_retained_claim_waits_for_joined_evidence_in_iteration_order(tmp_path, monkeypatch, contract_capsules):
    service = FactoryCockpitService(wave_executor=waves.WaveExecutor(tmp_path))
    campaign_id = 'crun-0123456789ab'
    specs = [dict(campaign_id=campaign_id, wave_id=waves.wave_id(campaign_id, idx), iteration=idx,
                  target_profile=waves.BLUEZONE, prompt=PROMPT, deliveries_per_run=1) for idx in (1, 2)]
    receipt = tmp_path / '.campaigns' / f'{campaign_id}.json'
    _write(receipt, {'schema': 'factory.continuous-run/1', 'campaign_id': campaign_id,
          'target_profile': waves.BLUEZONE, 'current_iteration': 2, 'iterations_k': 2,
          'completed_iterations': 2, 'status': 'completed', 'updated_at': 10, 'best_tok_s': 999,
          'iterations': [dict(status='completed', **spec) for spec in reversed(specs)]})
    original = receipt.read_bytes()

    def add_wave(spec):
        directory = tmp_path / spec['wave_id']
        _write(directory / 'wave-request.json', spec)
        _write_joined_wave(directory, spec, monkeypatch)

    add_wave(specs[1])
    observation, = service.continuous_runs_status()['campaigns']
    assert observation['status'] == 'completion_unverified'
    assert observation['reported_status'] == 'completed'
    assert observation['completed_iterations'] == 0
    assert observation['best_tok_s'] is None
    assert 'Missing wave evidence' in observation['iterations'][0]['completion']['reason']
    assert 'Earlier campaign iteration' in observation['iterations'][1]['completion']['reason']

    add_wave(specs[0])
    observation, = service.continuous_runs_status()['campaigns']
    assert observation['status'] == 'completed'
    assert observation['completed_iterations'] == 2
    assert observation['best_tok_s'] == 471.24
    assert receipt.read_bytes() == original


def _fixture_wave(root, monkeypatch, *, campaign='crun-0123456789ab', budget=1, batches=((2,),)):
    wave = waves.wave_id(campaign, 1)
    directory = root / wave
    spec = dict(campaign_id=campaign, wave_id=wave, iteration=1, target_profile=waves.BLUEZONE,
                prompt=PROMPT, deliveries_per_run=budget)
    _write(directory / 'wave-request.json', spec)
    winner, pipeline = _write_joined_wave(directory, spec, monkeypatch, batches=batches)
    return directory, winner, pipeline


def _verify(directory):
    request = waves.read_object(directory / 'wave-request.json')
    return waves.verified_completion(directory, request['campaign_id'], request['iteration'], waves.BLUEZONE)


@pytest.mark.parametrize(('budget', 'batches'), [(17, ((2, 3), (4,))), (17, ((2, 3), (2, 4)))])
def test_two_batch_replay_requires_full_native_closure(tmp_path, monkeypatch, contract_capsules, budget, batches):
    from jiuwenswarm.factory import taskgraph
    from jiuwenswarm.factory.store import Store

    directory, winner, pipeline = _fixture_wave(tmp_path, monkeypatch, budget=budget, batches=batches)
    path = directory / 'wave-handoff.json'
    original = path.read_bytes()
    handoff = waves.read_object(path)
    assert [row['factory_batch'] for row in handoff['deliveries']] == [1, 1, 2]
    assert _verify(directory)['completion']['factory_task_id'] == pipeline[1]['task_id']
    assert _verify(directory)['best_candidate_id'] == winner['id']
    first, second = pipeline
    first_home = directory / 'factory-1'
    with Store.open_readonly(first_home) as store:
        kept = waves._delivery_sources(store, first['task_id'], directory)
    assert len(kept) == 2
    assert [source['source'] for source in kept] == [row['source'] for row in handoff['deliveries'][:2]]

    first_state = first_home / 'sessions' / f"{first['task_id']}.state.json"
    closed = first_state.read_bytes()
    _write(first_state, dict(outcome='partial'))
    with pytest.raises(ValueError, match='no current delivery closure'):
        _verify(directory)
    first_state.write_bytes(closed)

    moved = directory / 'moved'
    first_home.rename(moved)
    with pytest.raises(ValueError, match='Missing wave evidence: factory.sqlite'):
        _verify(directory)
    moved.rename(first_home)

    for ref, reason in (([second], 'every distinct native Factory batch'), ([first, first], 'every distinct native Factory batch'),
                        ([second, first], 'Planner handoff'),
                        ([dict(first, task_id='plain-wrong-owner'), second], 'Planner handoff')):
        _write(path, dict(handoff, pipeline=ref))
        with pytest.raises(ValueError, match=reason):
            _verify(directory)
    for field, invalid in [('node_id', 'other-node'), ('package_id', 'labpkg-other'),
                           ('bundle_sha256', '0' * 64), ('factory_batch', 1)]:
        rows = handoff['deliveries']
        _write(path, dict(handoff, deliveries=[*rows[:-1], dict(rows[-1], **{field: invalid})]))
        with pytest.raises(ValueError, match='ordered native Factory sources'):
            _verify(directory)
    path.write_bytes(original)
    assert _verify(directory)['completion']['state'] == 'verified'

    with Store(first_home) as store:
        taskgraph.operator_patch(store, first['task_id'], 'reopen', 'deliver_2', 'Replay unclosed sibling')
    with pytest.raises(ValueError, match='no current delivery closure'):
        _verify(directory)


def test_paired_receipts_cannot_replay_from_another_wave(tmp_path, monkeypatch, contract_capsules):
    from jiuwenswarm.factory import lab_build

    directory, winner, pipeline = _fixture_wave(tmp_path, monkeypatch)
    donor, donor_winner, _ = _fixture_wave(tmp_path, monkeypatch, campaign='crun-0123456789ac')
    assert _verify(directory)['completion']['state'] == _verify(donor)['completion']['state'] == 'verified'
    for tier in (1, 2):
        path = directory / 'lab' / f"{winner['id']}-tier{tier}.json"
        original = path.read_bytes()
        _write(path, dict(waves.read_object(path), executable_sha256='9' * 64))
        with pytest.raises(ValueError, match='linked executable'):
            _verify(directory)
        path.write_bytes(original)

    receipt_files = {}
    for tier in (1, 2):
        for own_arm, donor_arm in ((winner['id'], donor_winner['id']), ('stock-q2-k', 'stock-q2-k')):
            own = directory / 'lab' / f'{own_arm}-tier{tier}.json'
            foreign = donor / 'lab' / f'{donor_arm}-tier{tier}.json'
            expected = waves.read_object(own)
            copied = waves.read_object(foreign)
            for field in ('executable_sha256', 'model_sha256', 'runtime', 'results'):
                assert expected[field] == copied[field]
            receipt_files[own] = own.read_bytes()
            own.write_bytes(foreign.read_bytes())
    with pytest.raises(ValueError, match='owning wave'):
        _verify(directory)

    for own, data in receipt_files.items():
        receipt = json.loads(data)
        for workloads in receipt['samples'].values():
            for repeats in workloads.values():
                for sample in repeats:
                    sample['text'] = 'Distinct fixture text with the same tokens, stops, rates and provenance'
        _write(own, receipt)
    with pytest.raises(ValueError, match='native Factory measurement pin'):
        _verify(directory)
    for own, data in receipt_files.items():
        own.write_bytes(data)

    ref, = pipeline
    status = directory / ref['intent_id'] / 'status.json'
    original = status.read_bytes()
    _write(status, dict(waves.read_object(status), finished=100))
    with pytest.raises(ValueError, match='timestamps are out of order'):
        _verify(directory)
    status.write_bytes(original)

    hashed = []
    sha256_file = lab_build.sha256_file

    def observe_hash(path):
        hashed.append(path.name)
        return sha256_file(path)

    monkeypatch.setattr(lab_build, 'sha256_file', observe_hash)
    assert _verify(directory)['completion']['state'] == _verify(directory)['completion']['state'] == 'verified'
    assert 'llama-server' not in hashed and 'libkernel.so' not in hashed
    library = winner['binary'].parent / 'libkernel.so'
    with library.open('r+b') as stream:
        stream.seek(-1, 2)
        byte = stream.read(1)
        stream.seek(-1, 2)
        stream.write(bytes([byte[0] ^ 1]))
    with pytest.raises(ValueError, match='staged runtime differs'):
        _verify(directory)
    assert 'libkernel.so' in hashed

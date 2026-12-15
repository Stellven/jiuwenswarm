"""CPU-only regression for the public Cockpit completion boundary (#331)."""
from types import SimpleNamespace

from fastapi import HTTPException
import pytest

from jiuwenswarm.factory import gui_wave_executor as waves
from jiuwenswarm.gateway.channel_manager.web.factory_cockpit_http import FactoryCockpitService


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

    monkeypatch.setattr(waves.subprocess, 'Popen', Process)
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


def _native_delivery(directory, spec, monkeypatch, *, closed=True):
    import hashlib
    import io
    import json
    import tarfile

    from jiuwenswarm.factory import final_binding, lab_build, lab_manager, node_check, run_record, scheduler, taskgraph
    from jiuwenswarm.factory.scheduler_handoff import HANDOFF, compute_run_id
    from jiuwenswarm.factory.store import Store

    wave = spec['wave_id']
    task_id, node_id = f'{wave}-native-task', 'deliver'
    home = directory / 'factory-1'
    run_id = compute_run_id(home, task_id)
    intent_id, plan_id = 'intent-fixture', 'plan-fixture'
    contract = b'schema: intent.contract/2\n'
    digest = hashlib.sha256(contract).hexdigest()
    _write(directory / intent_id / 'status.json', {'state': 'succeeded', 'contract_sha256': digest})
    (directory / intent_id / 'contract.yaml').write_bytes(contract)
    _write(directory / plan_id / 'status.json', {'state': 'succeeded', 'intent_run_id': intent_id,
                                                'contract_digest': digest})
    plan_record = directory / plan_id / 'plan-record.json'
    _write(plan_record, {'format': 'factory.plan-record/1', 'outcome': 'accepted', 'intent_run_id': intent_id})
    _write(home / 'sessions' / f'{task_id}.state.json', {'outcome': 'delivered'})
    source = dict(base_commit='a' * 40, head_tree='b' * 40,
                  patch={'size': 7}, base_bundle={'name': 'base.bundle'})
    bundle = io.BytesIO()
    with tarfile.open(fileobj=bundle, mode='w') as archive:
        document = json.dumps(dict(schema=lab_build.SOURCE, recipe='source-only', source=source, deps=[])).encode()
        member = tarfile.TarInfo('source.json')
        member.size = len(document)
        archive.addfile(member, io.BytesIO(document))
    artifact_id, package_id = 'candidate-source', 'labpkg-fixture'
    # The fixture supplies the bounded verifier outcome and the frozen dispatch at the host boundary.
    # Closure, graph replay, custody lookup, and package/artifact reads use the real SQLite stores.
    binding = dict(node_id=node_id, digest='fixture-binding', final_digest='f' * 64)
    monkeypatch.setattr(final_binding, 'frozen_binding', lambda *_: binding)
    monkeypatch.setattr(final_binding, 'require_binding_current', lambda *_: None)
    monkeypatch.setattr(node_check, 'gate', lambda *_: None)
    contract_sha = hashlib.sha256(b'CPU Factory input contract fixture').hexdigest()
    with Store(home) as store:
        store.create_task(dict(task_id=task_id, objective=spec['prompt'], target=spec['target_profile'],
                               constraints={'lab_delivery': 'custody', 'contract_sha256': contract_sha}, operator_labels={
                                   'scheduler_mode': 'live', 'source_plan_id': plan_id,
                                   'source_intent_id': intent_id, 'source_contract_digest': digest,
                               }))
        accepted = scheduler.host_record(store, task_id, run_record.CONTRACT_KIND, {
            'sha256': contract_sha, 'revision': 1, 'planner_handoff': {
                'source_plan_id': plan_id, 'source_intent_id': intent_id, 'run_id': run_id,
                'plan_record_sha256': lab_build.sha256_file(plan_record),
            },
        }, by='scheduler_handoff', module=run_record.__name__, limitations='CPU fixture intake')
        _write(home / 'planner_handoff/metadata.json', {
            'schema': HANDOFF, 'task_id': task_id, 'run_id': run_id, 'mode': 'live', 'contract_sha256': contract_sha,
            'source_plan_id': plan_id, 'source_intent_id': intent_id, 'source_contract_digest': digest,
            'planner_handoff_receipt': accepted['obs_id'],
        })
        with store._transaction():
            taskgraph._apply_patch(store, task_id, {'add': [
                {'node_id': node_id, 'kind': 'deliver', 'title': 'Seal candidate delivery'},
            ]}, 0, 0, seed=True)
        bundle_ref = store.put_artifact(task_id, artifact_id, bundle.getvalue(), lab_build.MEDIA_TYPE, None)
        package = dict(schema=lab_manager.PACKAGE, package_id=package_id,
                       origin=dict(task_id=task_id, node_id=node_id), contract={'sha256': contract_sha, 'document': {
                           'arms': [{'id': 'candidate', 'role': 'candidate'}],
                       }}, lab_task={'arms': {'candidate': {'subject': 'candidate'}},
                                     'extensions': {lab_manager.DELIVERY_ORIGIN: {'run_id': run_id}}},
                       subjects={'candidate': {'kind': 'source', 'identity': dict(source, artifact_id=artifact_id),
                                               'payload': {'format': 'source-bundle', 'artifact_id': artifact_id,
                                                           'sha256': bundle_ref['sha256']}}})
        package_ref = f'lab-package:{package_id}'
        package_bytes = lab_manager.canonical(package).encode()
        store.put_artifact(task_id, package_ref, package_bytes, 'application/json', None)
        store.append_observation(task_id, dict(kind='lab_request', obs_id='fixture:request',
            source_artifacts=[package_ref], values={
                'request_id': 'fixture', 'run_id': run_id, 'package_id': package_id,
                'package_sha256': hashlib.sha256(package_bytes).hexdigest(),
                'delivery': dict(node_id=node_id, dispatch=binding['digest'],
                                 final_digest=binding['final_digest'], custody=True),
            }))
        with store._transaction():
            taskgraph._apply_patch(store, task_id, {'finalize': [dict(
                node_id=node_id, digest=binding['final_digest'], check={'outputs': [{'kind': 'lab_request', 'name': 'request'}]},
            )]}, 1, 0, scheduler=True)
        if closed:
            with store._transaction():
                taskgraph._apply_patch(store, task_id, {'complete': [dict(
                    node_id=node_id, evidence_ids=['fixture:request'],
                )]}, 2, 0, scheduler=True)
    return ({'task_id': task_id, 'run_id': run_id, 'intent_id': intent_id, 'plan_id': plan_id},
            {'package_id': package_id, 'node_id': node_id, 'source': source, 'factory_batch': 1,
             'bundle_sha256': bundle_ref['sha256']})


def _write_joined_wave(directory, spec, monkeypatch, *, defect=None):
    from jiuwenswarm.factory import gui_wave_lab, lab_build

    pipeline, delivery = _native_delivery(directory, spec, monkeypatch, closed=defect != 'unclosed')
    wave, gpus = spec['wave_id'], ['fixture-a', 'fixture-b']
    candidate = f'{wave}-1'
    binary = directory / 'builds' / f'.{candidate}' / 'app' / 'llama-server'
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b'CPU fixture executable bytes')
    executable = lab_build.sha256_file(binary)
    _write(directory / 'builds' / f'{candidate}.json', {
        'schema': lab_build.BUILD, 'status': 'succeeded', 'recipe': 'source-only', 'app': str(binary.parent),
        'base_commit': delivery['source']['base_commit'], 'head_tree': delivery['source']['head_tree'],
        'source_bundle_sha256': delivery['bundle_sha256'], 'executable_sha256': executable,
    })
    if defect == 'executable':
        binary.write_bytes(b'Other executable bytes')
    from contextlib import nullcontext

    stock, model = directory / 'stock-server', directory / 'model-fixture'
    stock.write_bytes(b'CPU stock fixture bytes')
    model.write_bytes(b'CPU fixture model identity')

    def measure(binary_path, _inputs, _gpu, _device, tier, _budget):
        rate = 303.13 if binary_path == stock else 471.24
        performance = {'tokens': [1, 2, 3], 'text': 'A nonempty fixture completion', 'stop_type': 'eos',
                       'decode_tok_s': rate, 'ttft_ms': 12, 'itl_p95_ms': 4}
        return {item['id']: [performance] * tier for item in gui_wave_lab.WORKLOADS if item['tier'] <= tier}, 6100

    monkeypatch.setattr(gui_wave_lab, 'gpu_locks', lambda _: nullcontext())
    monkeypatch.setattr(gui_wave_lab, '_measure_on_gpu', measure)
    board = gui_wave_lab.benchmark(directory, {'stock': stock, 'model': model}, dict.fromkeys(gpus), [
        {'id': candidate, 'binary': binary, 'executable_sha256': executable},
    ], 16376)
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
    _write(directory / f'{wave}-leaderboard.json', {'campaign_id': wave, 'target': spec['target_profile'],
                                                   'results': board})
    _write(directory / 'wave-handoff.json', dict(schema='factory.wave-handoff/1', campaign_id=wave,
           continuous_campaign_id='crun-abcdef123456' if defect == 'wrong_campaign' else spec['campaign_id'],
           target_profile=spec['target_profile'], gpu_ids=gpus, vram_limit_mib=16376, pipeline=[pipeline],
           deliveries=[dict(delivery, combo_id=candidate, executable_sha256=executable)]))
    _write(directory / 'wave-result.json', {'status': 'completed', 'wave_id': wave, 'intent_id': pipeline['intent_id'],
          'winner': dict(id=candidate, decode_tok_s=471.24, base_commit=delivery['source']['base_commit'],
                         head_tree=delivery['source']['head_tree'], commit='c' * 40)})


@pytest.mark.parametrize(('defect', 'diagnostic'), [
    (None, None), ('wrong_campaign', 'campaign iteration'), ('unclosed', 'no current delivery closure'),
    ('executable', 'executable differs'), ('missing_lab', 'tier2.json'), ('blank', 'empty or invalid'),
    ('parity', 'exact parity'),
])
def test_campaign_accepts_only_joined_worker_receipts(tmp_path, monkeypatch, defect, diagnostic):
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

    monkeypatch.setattr(waves.subprocess, 'Popen', Process)
    monkeypatch.setattr(waves.WaveExecutor, '_terminate', staticmethod(lambda _process: None))
    monkeypatch.setattr(waves.WaveExecutor, 'command_for', lambda *_: ['fixture-worker'])
    # The synthetic worker emits the joined receipts without materializing a Git checkout.
    monkeypatch.setattr(waves, '_retained_parent_mirror', lambda directory, _: directory / 'winner-source')
    service = FactoryCockpitService(wave_executor=waves.WaveExecutor(tmp_path))
    started = service.start_continuous_run({'prompt': PROMPT, 'iterations_k': 1 if defect else 2})
    try:
        assert entered.wait(5)
        waiting, = service.continuous_runs_status()['campaigns']
        assert waiting['status'] == 'running' and waiting['completed_iterations'] == 0
        with pytest.raises(HTTPException, match='already running'):
            service.start_continuous_run({'prompt': PROMPT, 'iterations_k': 1})
    finally:
        release.set()
    service.continuous_controller.wait_for_campaign(started['campaign_id'])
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
        assert proof['factory_task_id'] == f"{campaign['wave_id']}-native-task"
        assert proof['rsi'] == 'not_evaluated'


def test_retained_claim_waits_for_joined_evidence_in_iteration_order(tmp_path, monkeypatch):
    service = FactoryCockpitService(wave_executor=waves.WaveExecutor(tmp_path))
    campaign_id = 'crun-0123456789ab'
    specs = [dict(campaign_id=campaign_id, wave_id=waves.wave_id(campaign_id, idx), iteration=idx,
                  target_profile=waves.BLUEZONE, prompt=PROMPT) for idx in (1, 2)]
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

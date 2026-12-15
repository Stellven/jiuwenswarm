"""Synthetic CPU regressions for the fresh Cockpit worker boundary."""
from contextlib import nullcontext
import json
from pathlib import Path
import subprocess

import pytest

from jiuwenswarm.factory import bluezone_runtime, fresh_bluezone as fresh, fresh_bluezone_evidence as evidence
from jiuwenswarm.factory import gui_wave_executor as worker
from jiuwenswarm.factory import gui_wave_lab as lab, lab_build
from jiuwenswarm.factory.cockpit_adapters import FactoryLoopAdapter

CAMPAIGN = 'crun-0123456789ab'
WAVE = worker.wave_id(CAMPAIGN, 1)


def test_failed_wave_exposes_only_its_own_artifacts(tmp_path):
    directory = tmp_path / WAVE
    directory.mkdir()
    worker.write_json(directory / 'wave-request.json', {
        'wave_id': WAVE, 'campaign_id': CAMPAIGN, 'iteration': 1, fresh.MODE: {},
    })
    worker.write_json(directory / 'wave-result.json', {'wave_id': WAVE, 'status': 'failed'})
    worker.write_json(directory / 'batch-1.json', {'task_id': 'task-1', 'admitted': ['deliver-1']})
    worker.write_json(directory / f'{WAVE}-leaderboard.json', {'campaign_id': WAVE, 'results': [{
        'id': f'{WAVE}-1', 'quant': 'Q4_K_M', 'stage1_ok': True, 'parity': True, 'decode_tok_s': 320,
    }]})
    (tmp_path / 'other-report.md').write_text('Other wave')
    (directory / 'batch-2.json').symlink_to(directory / 'batch-1.json')
    adapter = FactoryLoopAdapter(extra_store_dirs=[tmp_path])
    assert adapter.resolve_wave_artifact(WAVE, 'batch-1.json') == directory / 'batch-1.json'
    with pytest.raises(FileNotFoundError):
        adapter.resolve_wave_artifact(WAVE, 'other-report.md')
    with pytest.raises(FileNotFoundError):
        adapter.resolve_wave_artifact(WAVE, 'batch-2.json')
    view = adapter._scan_cdr_waves()
    wave, = view['waves']
    assert wave['candidates'][0]['decode_tok_s'] == 320
    assert not wave['candidates'][0]['eligible']
    assert wave['best_candidate_id'] is None
    assert view['carryover_progression'] == []


def test_parent_refuses_colluding_summaries_without_native_evidence(tmp_path, monkeypatch):
    identity = {'seed': {'commit': 'a' * 40}}
    gpus = ['gpu-a', 'gpu-b']
    pair = [{'gpu': gpu, 'parity': True, 'decode_tok_s': 320, 'vram_peak_mib': 1000,
             'ttft_p95_ms': 2, 'itl_p95_ms': 1} for gpu in gpus]
    results = [{'id': f'{WAVE}-{index}', 'cell': cell, 'quant': 'Q4_K_M', 'parity': True,
                'decode_tok_s': 320, 'stage1_ok': True, 'gpu_results': {'tier1': pair, 'tier2': pair}}
               for index, cell in enumerate(fresh.CELLS, 1)]
    deliveries = [{'combo_id': row['id'], 'cell': row['cell'],
                   'source': {'head_tree': f'{index:040x}', 'base_commit': 'a' * 40}}
                  for index, row in enumerate(results, 1)]
    for rows in (results, deliveries):
        rows[0]['cell'], rows[1]['cell'] = rows[1]['cell'], rows[0]['cell']
    results += [dict(results[0], id='stock-q4-k-m', role='baseline')]

    def spawn(command, **_):
        output = Path(command[-1])
        worker.write_json(output.parent / 'wave-handoff.json', {
            'schema': 'factory.wave-handoff/1', 'campaign_id': WAVE, 'target_profile': fresh.TARGET,
            'fresh_inputs': identity, 'requested_cells': fresh.CELLS, 'deliveries': deliveries,
            'gpu_ids': gpus, 'vram_limit_mib': 4096,
        })
        worker.write_json(output.parent / f'{WAVE}-leaderboard.json', {'campaign_id': WAVE, 'results': results})
        worker.write_json(output, {'wave_id': WAVE, 'status': 'completed',
                                  'winner': {'id': results[0]['id'], 'decode_tok_s': 320}})
        return type('Exited', (), {'wait': lambda self, timeout=None: 0})()

    monkeypatch.setattr(worker.subprocess, 'Popen', spawn)
    monkeypatch.setattr(worker.WaveExecutor, '_terminate', staticmethod(lambda _: None))
    with pytest.raises((ValueError, OSError)):
        worker.WaveExecutor(tmp_path).run({'campaign_id': CAMPAIGN}, 1, {
            'target_profile': fresh.TARGET, 'iteration': 1, fresh.MODE: identity,
        }, ['fixture'])
    assert worker.read_object(tmp_path / WAVE / 'wave-result.json')['status'] == 'failed'


def test_batch_intent_bytes_are_bound_to_scheduler_admission(tmp_path, monkeypatch, contract_capsules):
    from jiuwenswarm.factory import node_contract, scheduler_handoff
    from jiuwenswarm.factory.release_gate import ontology
    from test_node_contracts import STAR, tiny_nodes

    wave = tmp_path / WAVE
    intent_id, plan_id = 'intent-20261215T000000Z-000001', 'plan-20261215T000000Z-000002'
    intent = wave / intent_id / 'contract.yaml'
    intent.parent.mkdir(parents=True)
    intent.write_text('contract: {id: fixture}\n')
    digest = lab_build.sha256_file(intent)
    node_id, cell, seed = 'deliver_1', fresh.CELLS[0], 'b' * 40
    graph = dict(schema='factory.taskgraph/1', nodes=[{'kind': 'deliver', 'node_id': node_id}],
                 graph_id=plan_id, planner_run_id=plan_id, intent_run_id=intent_id, contract_digest=digest,
                 execution_model={'proven': True, 'max_parallel': 1},
                 verification={'static_checks': {'passed': True}, 'tlc': {'passed': True}},
                 delivery_routes=[{'deliver_node_id': node_id, 'delivery_mode': 'source_only',
                                   'pack_id': ontology.PACK, 'pack_manifest_sha256': ontology._digest(ontology.MANIFEST)}])
    contract = json.loads(STAR.read_bytes())
    node = tiny_nodes()['nodes'][-1]
    node.pop('predecessors')
    node.pop('inputs')
    node.update(stage='preliminary', node_id=node_id)
    contract['extensions']['factory.node-contracts'] = dict(format=node_contract.FORMAT, nodes=[node])
    task = dict(task_id='fixture', target='bluezone-sm89', objective='Deliver fixture source',
                source={'subpath': 'engine', 'pre_integration_commit': seed}, allowed_effects=[],
                initial_run_config={}, component_cc='test.build_thing', budget={'max_turns': 20, 'wall_clock_s': 120})
    plan = dict(format='factory.plan/1', planner='fixture',
                nodes=[{'node_id': node_id, 'node_contract': node_id, 'depends_on': []}])
    plan_dir = wave / plan_id
    graph_path = scheduler_handoff.write_deliverable(dict(graph=graph, task=task, contract=contract, plan=plan), plan_dir)
    worker.write_json(plan_dir / 'plan-record.json', {
        'format': 'factory.plan-record/1', 'outcome': 'accepted', 'intent_run_id': intent_id, 'contract_digest': digest,
        'outputs': {name: lab_build.sha256_file(plan_dir / name) for name in scheduler_handoff.DELIVERABLE},
    })
    admission = scheduler_handoff.ingest_graph_for_scheduler(graph_path, wave / 'factory-1', mode='rehearse')
    assert admission['source_contract_digest'] == digest
    custody = {key: 'fixture-' + key for key in evidence.CUSTODY_KEYS}
    custody.update(node_id=node_id, cell=list(cell), source={'base_commit': seed, 'head_tree': 'c' * 40})
    monkeypatch.setattr(evidence, 'custody_rows', lambda *_: [dict(custody, id=WAVE + '-1')])
    monkeypatch.setattr(fresh, 'batches', lambda: [(cell,)])
    monkeypatch.setattr(fresh, 'CAP', 1)
    batch = dict(batch_id=WAVE + '-batch1', wave_id=WAVE, requested_cells=[list(cell)], requested_size=1,
                 intent_id=intent_id, plan_id=plan_id, task_id=admission['task_id'], run_id=admission['run_id'],
                 contract_sha256=digest, graph_sha256=lab_build.sha256_file(graph_path),
                 cells={node_id: list(cell)}, source_custody=[custody], admitted=[node_id], scheduler_outcome='delivered')
    batch_path = wave / 'batch-1.json'
    pins = {'seed': {'commit': seed}}
    worker.write_json(batch_path, batch)
    assert set(evidence._batch_sources(wave, {'pipeline': [batch]}, pins)) == {WAVE + '-1'}

    with intent.open('ab') as output:
        output.write(b'# Different bytes with the same parsed contract\n')
    batch['contract_sha256'] = lab_build.sha256_file(intent)
    worker.write_json(batch_path, batch)
    with pytest.raises(ValueError, match='Planner-admitted contract'):
        evidence._batch_sources(wave, {'pipeline': [batch]}, pins)


def _samples(tier, rate=300):
    return {workload['id']: [dict(tokens=[1, 2], text='same', stop_type='eos', decode_tok_s=rate,
                                 server_decode_tok_s=rate, client_decode_tok_s=rate, ttft_ms=2, itl_p95_ms=1)
                            for _ in range(tier)] for workload in lab.WORKLOADS if workload['tier'] <= tier}


@pytest.mark.parametrize('tier', [1, 2])
def test_fresh_pair_requires_all_native_workloads_on_each_device(tmp_path, tier):
    path = tmp_path / 'lab'
    path.mkdir()
    gpus = {'gpu-a', 'gpu-b'}
    sha = 'a' * 64
    metadata = {'runtime_libraries': {}, 'executable_sha256': sha}
    traces = {gpu: {'@executable': sha} for gpu in gpus}
    stock = {gpu: _samples(tier) for gpu in gpus}
    candidate = {gpu: _samples(tier, rate=340) for gpu in gpus}

    def check(samples, control=None):
        results = [lab.sample_result(gpu, sample, 1000, control[gpu] if control else sample)
                   for gpu, sample in samples.items()]
        row = {'id': 'pair', 'gpu_results': {f'tier{tier}': results}}
        worker.write_json(path / f'pair-tier{tier}.json', dict(metadata, results=results, samples=samples,
                                                               loaded_runtime_libraries=traces))
        return evidence._paired_tier(tmp_path, row, tier, metadata, gpus, 4096, control)

    assert check(stock) == stock
    assert check(candidate, stock) == candidate
    traces['gpu-a'] = {}
    with pytest.raises(ValueError, match='mapping lacks the admitted executable'):
        check(candidate, stock)
    traces['gpu-a'] = {'@executable': sha}
    del candidate['gpu-a']['code_gen'][0]['server_decode_tok_s']
    with pytest.raises(ValueError, match='invalid native samples'):
        check(candidate, stock)
    missing = 'code_gen' if tier == 1 else 'structured_json'
    for samples in (stock, candidate):
        for gpu in gpus:
            del samples[gpu][missing]
    with pytest.raises(ValueError, match='required workloads'):
        check(candidate, stock)


def test_incomplete_device_measurement_retains_other_device_receipt(tmp_path, monkeypatch):
    model, stock, candidate = (tmp_path / name for name in ('fixture.gguf', 'stock', 'candidate'))
    for path in (model, stock, candidate):
        path.write_bytes(path.name.encode())
    manifest = dict(fresh.MODEL, sha256=lab_build.sha256_file(model), size=model.stat().st_size)
    monkeypatch.setattr('jiuwenswarm.factory.release_gate.contract.MODEL', manifest)
    monkeypatch.setattr(lab, 'gpu_locks', lambda _: nullcontext())

    def measure(binary, _inputs, gpu, _device, tier, _limit, _runtime, _libraries):
        samples = _samples(tier)
        if binary == candidate and gpu == 'gpu-b':
            del samples['code_gen']
        return samples, 1000, {'@executable': lab_build.sha256_file(binary)}

    monkeypatch.setattr(lab, '_measure_on_gpu', measure)
    result, baseline = lab.benchmark(
        tmp_path, {'model': model, 'stock': stock, 'cuda': tmp_path}, {'gpu-a': '0', 'gpu-b': '1'},
        [{'id': 'candidate', 'binary': candidate, 'executable_sha256': lab_build.sha256_file(candidate),
          'runtime_libraries': {}}],
        4096, fresh={'stock': {'executable_sha256': lab_build.sha256_file(stock), 'runtime_libraries': {}},
                     'cuda_runtime_libraries': {}},
    )
    assert baseline['parity'] and not result['stage1_ok']
    receipt = worker.read_object(tmp_path / 'lab/candidate-tier1.json')
    assert receipt['samples'] == {'gpu-a': _samples(1)}
    assert set(receipt['loaded_runtime_libraries']) == {'gpu-a'}
    assert 'required workloads' in receipt['results'][1]['error']
    assert not (tmp_path / 'lab/candidate-tier2.json').exists()


@pytest.mark.parametrize('location', ['app', 'cuda'])
def test_replaced_loaded_library_cannot_reuse_stock_pin(tmp_path, monkeypatch, location):
    cuda = tmp_path / 'cuda'
    cuda.mkdir()
    app = tmp_path / 'app'
    app.mkdir()
    model = tmp_path / 'fixture.gguf'
    model.write_bytes(b'synthetic model')
    manifest = dict(fresh.MODEL, sha256=lab_build.sha256_file(model), size=model.stat().st_size)
    monkeypatch.setattr('jiuwenswarm.factory.release_gate.contract.MODEL', manifest)
    library_dir = app
    if location == 'cuda':
        library_dir = cuda / 'targets/x86_64-linux/lib'
        library_dir.mkdir(parents=True)
        (cuda / 'lib64').symlink_to(library_dir)
    library = library_dir / 'libfixture.so.1'
    (library_dir / 'libfixture.so').symlink_to(library.name)
    source = tmp_path / 'rate.c'

    def compile_library(rate):
        source.write_text(f'int rate(void) {{ return {rate}; }}\n')
        replacement = library.with_suffix('.new')
        subprocess.run(['cc', '-shared', '-fPIC', '-Wl,-soname,libfixture.so.1', '-o', replacement, source], check=True)
        replacement.replace(library)

    compile_library(300)
    main = tmp_path / 'main.c'
    main.write_text('#include <stdio.h>\nint rate(void);\n'
                    'int main(void) { printf("%d\\n", rate()); fflush(stdout); return getchar() == EOF; }\n')
    stock = app / 'llama-server'
    subprocess.run(['cc', '-o', stock, main, '-L' + str(library_dir), '-lfixture'], check=True)
    inputs = {'model': model, 'stock': stock, 'cuda': cuda}
    digest = lab_build.sha256_file(library)
    app_pin = {'libfixture.so': digest, library.name: digest} if location == 'app' else {}
    cuda_pin = {'cuda/lib64/libfixture.so': digest, 'cuda/lib64/libfixture.so.1': digest,
                'cuda/targets/x86_64-linux/lib/libfixture.so.1': digest} if location == 'cuda' else {}
    executable = lab_build.sha256_file(stock)
    identity = {'stock': {'executable_sha256': executable, 'runtime_libraries': app_pin},
                'cuda_runtime_libraries': cuda_pin}
    monkeypatch.setattr(lab, 'gpu_locks', lambda _: nullcontext())

    def measure(binary, files, gpu, _device, tier, _limit, runtime, runtime_pin):
        command, env = lab._server(binary, files, gpu, '127.0.0.2', runtime)
        with subprocess.Popen(command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
            try:
                value = int(child.stdout.readline())
                loaded = bluezone_runtime.loaded_libraries(child.pid, binary, files['cuda'], runtime_pin)
            finally:
                child.communicate(input=b'\n', timeout=5)
        return _samples(tier, rate=value), 1000, loaded

    monkeypatch.setattr(lab, '_measure_on_gpu', measure)
    first, second = tmp_path / 'first', tmp_path / 'second'
    first.mkdir()
    second.mkdir()
    gpus = {'gpu-a': '0', 'gpu-b': '1'}
    assert lab.benchmark(first, inputs, gpus, [], 4096, fresh=identity)[0]['decode_tok_s'] == 300
    key = library.name if location == 'app' else f'cuda/{library.relative_to(cuda)}'
    assert worker.read_object(first / 'lab/stock-q4-k-m-tier1.json')['loaded_runtime_libraries'] == {
        gpu: {'@executable': executable, key: digest} for gpu in gpus
    }
    command, env = lab._server(stock, inputs, 'gpu-a', '127.0.0.2')
    with subprocess.Popen(command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
        try:
            assert child.stdout.readline().strip() == b'300'
            compile_library(470)
            with pytest.raises(ValueError, match='no longer available|replaced while mapped'):
                bluezone_runtime.loaded_libraries(child.pid, stock, cuda, {**app_pin, **cuda_pin})
        finally:
            child.communicate(input=b'\n', timeout=5)
    with pytest.raises(ValueError, match='outside its admitted manifest'):
        measure(stock, inputs, 'gpu-a', '0', 1, 4096, {}, {**app_pin, **cuda_pin})
    assert lab_build.sha256_file(stock) == executable
    with pytest.raises(ValueError, match='runtime librar'):
        lab.benchmark(second, inputs, gpus, [], 4096, fresh=identity)

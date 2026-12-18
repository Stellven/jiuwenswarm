"""Regress workload attribution and provenance in the engine profile."""

import json
from pathlib import Path
import subprocess

import pytest

from jiuwenswarm.factory import engine_cuda_op_probe as probe, engine_experiment as worker
from jiuwenswarm.factory import engine_runtime_profile as runtime
from jiuwenswarm.factory import engine_source_cycle as source_cycle, lab_build
from jiuwenswarm.factory.engine_experiment_delivery import ATTACHMENTS, EXTENSION, report_fields
from jiuwenswarm.factory.release import digest_of
from jiuwenswarm.factory.store import Store


@pytest.fixture
def measured_parent(tmp_path, request):
    def encode(value):
        return worker.compact_json(value).encode()

    home = tmp_path / 'previous-stage' / 'factory'
    task = 'engine-profile-fixture'
    request_id = 'labreq-' + 'a' * 24
    package_id = 'labpkg-investigation'
    gpu = 'GPU-00000000-0000-0000-0000-000000000001'
    route = dict(factory_id='factory', case_id='b' * 64, head_tree='c' * 40, executable_sha256='d' * 64)
    recipe = dict(flash_attention=False, speculation=None)
    request_row = dict(schema=worker.REQUEST_SCHEMA, case_id=route['case_id'], factory_id=route['factory_id'],
                   job_id='8' * 64, config_sha256='4' * 64, recipe=recipe,
                   proposal_sha256='5' * 64, parent_report_sha256='6' * 64)
    release = dict(source=dict(head_tree=route['head_tree']))
    package = dict(package_id=package_id, release=dict(document=release, digest=digest_of(release)),
                   contract=dict(document=dict(extensions={
                       EXTENSION: dict(request=request_row, executable_sha256=route['executable_sha256']),
                   }, workload=dict(requests=[dict(id='z-long'), dict(id='a-short')]))))
    delivery = dict(request_id=request_id, package_id=package_id, release_digest=digest_of(release))
    workload_path = tmp_path / 'panel.json'
    workload_path.write_bytes(encode([dict(id='z-long'), dict(id='a-short')]))
    config = dict(workloads=str(workload_path), workloads_sha256=worker.file_digest(workload_path),
                  gpu_uuid=gpu, model_sha256='e' * 64, reference_sha256='f' * 64,
                  root=str(tmp_path / 'current-stage'))
    rows, trace = {}, ['backend_startup: #keys_del=500000']
    for index, (name, processed) in enumerate((('z-long', 144), ('a-short', 11))):
        rows[name] = []
        for rep in range(2):
            task_number = index * 10 + rep
            prefill, decode = processed * 0.7 + rep, 330.125 + rep
            rows[name].append(dict(server_timings=dict(
                prompt_ms=prefill, predicted_ms=decode, prompt_n=processed, predicted_n=37,
                draft_n=3, draft_n_accepted=2,
            )))
            trace.extend([
                f'0.01.224.493 I slot launch_slot_: id 0 | task {task_number} | processing task, is_child = 0',
                f'0.01.261.945 I common_cache_move: refresh: #keys_del={index + 2}, #values_del=0',
                '0.01.301.102 I update: accepted 4/ 5 draft tokens',
                f'0.01.776.216 I slot print_timing: id 0 | task {task_number} | prompt eval time = {prefill:.2f} ms / {processed} tokens',
                f'0.01.776.221 I slot print_timing: id 0 | task {task_number} | eval time = {decode:.2f} ms / 37 tokens',
            ])
    metrics = dict(tok_s=112.1, ttft_ms=30.1, itl_p50_ms=4, itl_p95_ms=10, itl_p99_ms=12)
    # The persisted sample map can sort JSON keys. The panel owns request order.
    sample_bytes = json.dumps(rows, sort_keys=True).encode()
    report = dict(stable=True, parity=True, workloads={name: metrics for name in rows}, tok_s=112.1,
                  peak_vram_mib=128, samples_sha256=worker.sha256(sample_bytes), gpu_uuid=gpu,
                  parity_by_workload={name: True for name in rows},
                  **{key: config[key] for key in ('workloads_sha256', 'reference_sha256', 'model_sha256')})
    mode = getattr(request, 'param', False)
    if mode is True:
        report['cpu_profile'] = dict(schema='ai4r-cpu-samples-v1', status='measured', interval_us=5000,
            sampler_sha256='7' * 64, workloads={'z-long': {'phases': {'token_stream': dict(sample_count=20,
                hotspots=[dict(function='cache_refresh', module='llama-server', file='src/cache.cpp',
                               line=17, samples=12)])}}})
    measurement_extra = {}
    if mode in ('cuda', 'cuda_query'):
        config['cuda_op_probe'] = dict(schema=probe.SCHEMA, workload_id='z-long')
        events = [
            dict(batch=144, graphs=1), dict(batch=1, graphs=9),
            dict(batch=1, op='SSM_SCAN', shape=[128, 1, 1, 1], calls=360, gpu_us=900),
        ]
        if mode == 'cuda_query':
            events.extend(dict(batch=1, op='ADD', shape=[size, 1, 1, 1], calls=9, gpu_us=100)
                          for size in range(1, probe.TOP_K + 1))
            events.append(dict(batch=1, op='MUL_MAT', shape=[1536, 1, 1, 1], calls=27, gpu_us=90))
            checkout = tmp_path / 'engine'
            target = checkout / 'ggml/src/compute.cu'
            target.parent.mkdir(parents=True)
            original = ('static void dispatch(int op) {\n'
                        '  switch (op) {\n'
                        '    case GGML_OP_MUL_MAT: launch_parent(); break;\n'
                        '  }\n'
                        '}\n')
            target.write_text(original)
            subprocess.run(['git', 'init', '-q', checkout], check=True)
            subprocess.run(['git', '-C', checkout, 'add', '.'], check=True)
            subprocess.run(['git', '-C', checkout, '-c', 'user.name=Fixture',
                            '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'Base'], check=True)
            base = subprocess.check_output(['git', '-C', checkout, 'rev-parse', 'HEAD'], text=True).strip()
            target.write_text(original.replace('launch_parent', 'launch_pinned_candidate'))
            bundle_path = tmp_path / 'source.tar'
            bundle = lab_build.make_bundle(checkout, base, bundle_path, include_base=True)
            route['head_tree'] = bundle['head_tree']
            release['source']['head_tree'] = bundle['head_tree']
            package['release']['digest'] = delivery['release_digest'] = digest_of(release)
            config.update(factory_id=route['factory_id'], case_id=route['case_id'], head_tree=bundle['head_tree'],
                          bundle=str(bundle_path), bundle_sha256=bundle['sha256'], cache=str(tmp_path / 'cache'),
                          cuda=str(tmp_path / 'cuda'), lock_dir=str(tmp_path / 'lock'), model=str(tmp_path / 'model'),
                          reference=str(tmp_path / 'reference'), gpu_index=0, reference_index=0,
                          repeats=2, switches={})
            config_path = tmp_path / 'parent-worker.json'
            config_path.write_bytes(encode(config))
            request_row['config_sha256'] = route['config_sha256'] = worker.file_digest(config_path)
            route.update(gpu_uuid=gpu, source=dict(parent_config=str(config_path), autonomous=True), adaptive=dict(tested=[]))
        cuda_trace = '\n'.join(probe.PREFIX + json.dumps(row) for row in events)
        report['cuda_op_probe'] = dict(probe.binding(config, route, recipe), **probe.summarize(cuda_trace, 10))
        measurement_extra['cuda_op_trace'] = cuda_trace
    build = dict(head_tree=route['head_tree'], executable_sha256=route['executable_sha256'],
                 build_key='2' * 64, status='succeeded', image_built=False)
    build_bytes = encode(build)
    report_json = worker.compact_json(report)
    response = dict(schema=worker.RESPONSE_SCHEMA, request=request_row, delivery=delivery, scheduler=None,
                    build={key: build[key] for key in worker.BUILD_FIELDS}, report_json=report_json,
                    report_sha256=worker.sha256(report_json.encode()), build_receipt_sha256=worker.sha256(build_bytes))
    attachments = dict(zip(ATTACHMENTS, (
        encode(response), encode(dict(report, executable_sha256=route['executable_sha256'], **measurement_extra)),
        sample_bytes, build_bytes, b'128\n', '\n'.join(trace).encode(),
    )))
    with Store(home) as store:
        store.create_task(dict(task_id=task, objective="Profile a retained source parent"))
        refs, official, sources = [], [], []
        for name, raw in attachments.items():
            pin = dict(name=name, sha256=worker.sha256(raw), size=len(raw))
            aid = f'{request_id}:file:{pin["sha256"][:16]}:{name}'
            store.put_artifact(task, aid, raw, 'application/octet-stream', None)
            official.append(pin)
            refs.append(dict(pin, artifact_id=aid))
            sources.append(aid)
        body = {**delivery, **report_fields(response, ('z-long', 'a-short')), 'files': official}
        envelope = encode(dict(request_id=request_id, type='report', sender='lab', body=body, files=official))
        aid = request_id + ':report.json'
        store.put_artifact(task, aid, envelope, 'application/json', None)
        store.put_artifact(task, 'lab-package:' + package_id, encode(package), 'application/json', None)
        store.append_observation(task, dict(obs_id=request_id + ':report', kind='lab_report',
            source_artifacts=[aid, *sources], values=dict(valid=True, files=refs, release_digest=delivery['release_digest'])))
    managed = dict(**delivery, factory_home=str(home), task_id=task, report_sha256=worker.sha256(envelope),
                   engine_id=route['executable_sha256'], job_id=request_row['job_id'])
    evidence = dict(job_id=request_row['job_id'], recipe=recipe, report=report,
                    report_sha256=response['report_sha256'], managed=managed)
    return config, route, evidence, attachments[runtime.LOG]


def test_profile_uses_prior_manager_custody_and_native_workload_order(measured_parent):
    config, route, evidence, _ = measured_parent
    profile = runtime.profile(config, route, evidence)
    assert profile['status'] == 'workload-counters'
    assert profile['workloads']['z-long'] == dict(
        n=2, prompt_ms=101.3, decode_ms=330.625, tok_s=112.1, ttft_ms=30.1, itl_p95_ms=10,
        counter_sums=dict(keys_del=4, values_del=0, accepted=4, drafted=6),
    )
    assert profile['workloads']['a-short']['counter_sums']['keys_del'] == 6
    assert profile['signals']['keys_del']['sum'] == 10
    assert profile['signals']['values_del']['max'] == 0
    assert profile['signals']['accepted']['sum'] == 8
    assert profile['signals']['drafted']['sum'] == 12
    assert len(worker.compact_json(profile).encode()) <= runtime.MAX_PROFILE_BYTES


def test_profile_rejects_unrelated_or_tampered_evidence(measured_parent):
    config, route, evidence, _ = measured_parent
    with pytest.raises(ValueError, match='passing parent'):
        runtime.profile(config, {**route, 'executable_sha256': '0' * 64}, evidence)
    with pytest.raises(ValueError, match='verified Manager envelope'):
        runtime.profile(config, route, {**evidence, 'managed': {**evidence['managed'], 'report_sha256': '0' * 64}})
    with pytest.raises(ValueError, match='Manager attachment'):
        runtime.profile(config, route, {**evidence, 'engine_log_sha256': '0' * 64})


def test_profile_does_not_assign_log_counters_to_unaligned_workloads(measured_parent, monkeypatch):
    config, route, evidence, raw = measured_parent
    original = runtime._log_requests
    monkeypatch.setattr(runtime, '_log_requests', lambda _: original(raw)[1:])
    profile = runtime.profile(config, route, evidence)
    assert profile['status'] == 'run-counters'
    assert profile['workloads']['z-long']['counter_sums'] == dict(drafted=6, accepted=4)
    assert profile['signals']['keys_del']['sum'] == 8


@pytest.mark.parametrize('measured_parent', [True], indirect=True)
def test_verified_sampler_profile_keeps_native_stage_clock_and_per_workload_cpu_work(measured_parent):
    config, route, evidence, _ = measured_parent
    config['instrumentation'] = {'schema': 'ai4r-cpu-samples-v1', 'sampler_sha256': '7' * 64}
    profile = runtime.profile(config, route, evidence)
    bottlenecks = profile['bottlenecks']
    assert bottlenecks['status'] == 'cpu-hotspots'
    assert bottlenecks['workloads']['z-long']['primary'] == 'decode'
    assert bottlenecks['workloads']['a-short']['primary'] == 'decode'
    assert bottlenecks['targets'][0]['symbol'] == 'cache_refresh'
    assert bottlenecks['targets'][0]['workload'] == 'z-long'


@pytest.mark.parametrize('measured_parent', ['cuda'], indirect=True)
def test_cuda_operator_profile_comes_from_verified_manager_attachment(measured_parent, monkeypatch):
    config, route, evidence, _ = measured_parent
    profile = runtime.profile(config, route, evidence)
    assert profile['cuda_op_probe'] == evidence['report']['cuda_op_probe']
    assert profile['cuda_op_probe']['top_ops'][0]['gpu_us_per_token'] == 100
    assert profile['workloads']['z-long']['tok_s'] == 112.1

    native = runtime._native_receipt

    def altered(*args):
        *data, measurement = native(*args)
        tampered = worker.object_json(measurement)
        tampered['cuda_op_trace'] = tampered['cuda_op_trace'].replace('900', '901')
        return *data, worker.compact_json(tampered).encode()

    monkeypatch.setattr(runtime, '_native_receipt', altered)
    with pytest.raises(ValueError, match='trace differs'):
        runtime.profile(config, route, evidence)


@pytest.mark.parametrize('measured_parent', ['cuda_query'], indirect=True)
def test_targeted_cuda_source_reads_singleton_below_compact_rank_without_edit_authority(measured_parent):
    config, route, evidence, _ = measured_parent
    query = dict(op='MUL_MAT', shape=[1536, 1, 1, 1])
    request = {**evidence, 'source_query': query}
    before = set(Path(config['root']).parent.iterdir())
    assert all(item['op'] != query['op'] for item in evidence['report']['cuda_op_probe']['top_ops'])
    response = source_cycle.prepare('discover', route, evidence=request)
    assert response['schema'] == 'factory.engine-cuda-source-inspection/1'
    assert response['status'] == 'static_candidates'
    assert response['query'] == query
    assert response['parent_config_sha256'] == route['config_sha256']
    assert response['report_sha256'] == evidence['managed']['report_sha256']
    assert response['evidence']['operation'] == {**query, 'calls': 27, 'gpu_us_per_token': 10}
    assert response['resolved_dispatch']['status'] == 'unavailable'
    row, = response['candidates']
    assert row['path'] == 'ggml/src/compute.cu'
    assert row['parent_head_tree'] == route['head_tree']
    assert 'launch_pinned_candidate' in row['content']
    assert 'launch_parent' not in row['content']
    assert 'ranking' not in response and len(json.dumps(response).encode()) <= 11999
    assert set(Path(config['root']).parent.iterdir()) == before
    absent = source_cycle.prepare('discover', route, evidence={**request, 'source_query': {**query, 'shape': [1537, 1, 1, 1]}})
    assert absent['status'] == 'unavailable' and absent['reason'] == 'operation_shape_not_observed'
    ranked = source_cycle.prepare('discover', route, evidence=evidence)
    assert ranked['ranking']['target'] is None and not ranked['candidates']
    corrupt = {**request, 'managed': {**request['managed'], 'report_sha256': '0' * 64}}
    with pytest.raises(ValueError, match='verified Manager envelope'):
        source_cycle.prepare('discover', route, evidence=corrupt)
    other = Path(route['source']['parent_config']).with_name('different-worker.json')
    other.write_bytes(worker.compact_json(config).encode() + b'\n')
    rebound = {**route, 'config_sha256': worker.file_digest(other),
               'source': {**route['source'], 'parent_config': str(other)}}
    with pytest.raises(ValueError, match='passing parent'):
        source_cycle.prepare('discover', rebound, evidence=request)
    with pytest.raises(ValueError, match='read-only'):
        source_cycle.prepare('stage', route, evidence=request)
    with pytest.raises(ValueError, match='no edit proposal'):
        source_cycle.prepare('discover', route, proposal={}, evidence=request)
    with pytest.raises(ValueError, match='four bounded shape'):
        source_cycle.prepare('discover', route, evidence={**request, 'source_query': {**query, 'shape': [True, 1, 1, 1]}})

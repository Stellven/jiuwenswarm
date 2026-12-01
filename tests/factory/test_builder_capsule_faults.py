"""Exercise planted faults using capsule checkers and bounded CPU evidence."""

import json
import subprocess
import sys

import pytest

from jiuwenswarm.factory.node_check import assess
from test_capsule_product_checks import CCS, call


def helper(capsule, name, *args):
    return subprocess.run(
        [sys.executable, str(CCS / capsule / 'helpers' / name), *map(str, args)],
        capture_output=True, text=True, check=False, timeout=15,
    )


def test_mapper_dropped_first_uncached_row(tmp_path):
    log = tmp_path / 'stderr'
    prefix = 'batch_layout_mapper: '
    log.write_text(prefix + 'active n_batch=8 n_ubatch=4 limit=4\n'
                   + prefix + 'layout length=8 cached_prefix=2 begin=2 end=5 max_rows=4\n'
                   + prefix + 'layout length=8 cached_prefix=2 begin=5 end=8 max_rows=4\n')
    args = ('batch_layout_mapper', 'check_markers.py', log, '--name', 'batch_layout_mapper',
            '--require', 'active', '--layout', 8, 2)
    good = helper(*args)
    assert good.returncode == 0, good.stderr
    log.write_text(log.read_text().replace('begin=2', 'begin=3'))
    bad = helper(*args)
    assert bad.returncode == 1 and 'uncached_row_coverage' in bad.stdout


def test_mapper_bypass_has_no_active_work(tmp_path):
    log = tmp_path / 'stderr'
    prefix = 'batch_layout_mapper: '
    log.write_text(prefix + 'inactive (multiple slots)\n' + prefix + 'stats decisions=0 rows=0 bypasses=1\n')
    args = ('batch_layout_mapper', 'check_markers.py', log, '--name', 'batch_layout_mapper', '--expect-bypass')
    good = helper(*args)
    assert good.returncode == 0, good.stderr
    log.write_text(log.read_text() + prefix + 'active n_batch=8 n_ubatch=4 limit=4\n')
    bad = helper(*args)
    assert bad.returncode == 1 and 'multislot_stock_bypass' in bad.stdout


def test_predictor_marker_without_outcomes(tmp_path):
    log = tmp_path / 'stderr'
    log.write_text('expert_demand_predictor: active\nexpert_demand_predictor: stats '
                   'hits=2 misses=1 bytes_useful_at_consumption=8 wasted_bytes=0 lead_ns_total=4 lead_samples=2\n')
    args = ('expert_demand_predictor', 'check_markers.py', log, '--require-active', '--require-outcomes')
    good = helper(*args)
    assert good.returncode == 0, good.stderr
    log.write_text(log.read_text().replace('hits=2 misses=1', 'hits=0 misses=0'))
    bad = helper(*args)
    assert bad.returncode == 1 and 'prediction_outcomes' in bad.stdout


def test_bank_duplicate_hot_node_counter(tmp_path):
    log = tmp_path / 'stderr'
    log.write_text('expert_precision_bank: stats layers=1 banked_layers=1 experts=8 hot_experts=2 '
                   'cold_experts=6 hot_nodes=2 cold_nodes=2\n')
    args = ('expert_precision_bank', 'check_stats.py', log, '--expect', 'engaged')
    good = helper(*args)
    assert good.returncode == 0, good.stderr
    log.write_text(log.read_text().replace('hot_nodes=2', 'hot_nodes=0 hot_nodes=2'))
    bad = helper(*args)
    assert bad.returncode == 1 and 'bank_stats_fields' in bad.stdout


def test_recorder_exit_counter_disagrees_with_trace(tmp_path):
    trace, manifest, log = (tmp_path / name for name in ('trace', 'manifest', 'stderr'))
    trace.write_text('{"type":"event","microbatch":0,"layer":0}\n'
                     '{"type":"summary","expected":2,"written":1,"lost":1}\n')
    manifest.write_text('[[0,0],[0,1]]')
    log.write_text('runtime_event_recorder: stats events=1 lost=1 bytes=102\n')
    args = ('observability_event_recorder', 'check_jsonl.py', trace, manifest, '--expect-loss', '--stats-log', log)
    good = helper(*args)
    assert good.returncode == 0, good.stderr
    log.write_text(log.read_text().replace('lost=1', 'lost=0'))
    bad = helper(*args)
    assert bad.returncode == 1 and 'exit_loss_accounting' in bad.stderr


def test_placement_contradictory_effective_mode(tmp_path):
    log = tmp_path / 'stderr'
    log.write_text('load_tensors: detail (load_mode = mmap)\n'
                   'weight_placement_planner: active\nweight_placement_planner: stats rows=2\n')
    args = ('weight_placement_planner', 'check_markers.py', log, '--name', 'weight_placement_planner',
            '--expect-active', '--load-mode', 'mmap')
    good = helper(*args)
    assert good.returncode == 0, good.stderr
    log.write_text('load_tensors: detail (load_mode = buffered)\n' + log.read_text())
    bad = helper(*args)
    assert bad.returncode == 1 and 'effective_load_mode' in bad.stdout


def test_cache_stock_bypass_has_zero_lease_work(tmp_path):
    log = tmp_path / 'stderr'
    log.write_text('expert_weight_cache: inactive (unsupported load mode)\n'
                   'expert_weight_cache: stats leases=0 reuses=0 evictions=0 bytes_copied_saved=0 peak_bytes=0\n')
    args = ('expert_weight_cache', 'check_cache_stats.py', log, '--name', 'expert_weight_cache',
            '--admitted-bytes', 1024, '--expect', 'bypass')
    good = helper(*args)
    assert good.returncode == 0, good.stderr
    log.write_text(log.read_text().replace('leases=0', 'leases=1'))
    bad = helper(*args)
    assert bad.returncode == 1 and 'stock_bypass' in bad.stdout


@pytest.mark.parametrize('capsule,operation,route,row', [
    ('expert_streaming', 'verify_effective_config', 'inspector.verify_effective_config', 'effective_config'),
    ('integration_skill', 'verify_effective_config', 'inspector.verify_effective_config', 'effective_config'),
    ('strata_prefill_workbench', 'verify_profile', 'prefill_workbench.verify_profile', 'prefill_chunk_request'),
    ('strata_throughput_workbench', 'verify_profile', 'throughput_workbench.verify_profile', 'single_throughput_setting'),
])
def test_host_gets_staged_capsule_verdict(monkeypatch, capsys, capsule, operation, route, row):
    from io import StringIO
    from jiuwenswarm.factory import job_packages, telemetry

    engine_lines = ['expert_config: effective fill=1']
    monkeypatch.setattr(telemetry, 'set_turn_env', lambda: None)
    monkeypatch.setattr(telemetry, 'emit', lambda *args, **kwargs: None)

    def backend(argv, **kwargs):
        assert argv[-1] == route
        output = {'engine_lines': engine_lines} if route.startswith('inspector.') else {'result': {}}
        return subprocess.CompletedProcess(argv, 0, json.dumps({'outcome': 'ok', 'outputs': output}), '')

    monkeypatch.setattr(job_packages.subprocess, 'run', backend)
    declaration = (CCS / capsule / 'cc.yaml').read_text()
    capsule_id = next(line.split()[1] for line in declaration.splitlines() if line.startswith('id:'))

    def run():
        monkeypatch.setattr(sys, 'stdin', StringIO(json.dumps({'capability': operation, 'inputs': {}})))
        job_packages.main(capsule_id)
        return json.loads(capsys.readouterr().out)['outputs']

    output = run()
    assert assess({'state': 'succeeded', 'outputs': output}, 'native CC execution')[0]
    assert output['checks'][0]['name'] == row
    if route.startswith('inspector.'):
        engine_lines.clear()
        bad = run()
        assert not assess({'state': 'succeeded', 'outputs': bad}, None)[0]
        assert bad['checks'][0]['status'] == 'fail'


@pytest.mark.parametrize('capsule,row', [
    ('strata_prefill_workbench', 'prefill_chunk_request'),
    ('strata_throughput_workbench', 'single_throughput_setting'),
])
def test_strata_profile_checker_refuses_planted_change(store, monkeypatch, tmp_path, capsule, row):
    from jiuwenswarm.ccv2.ccv2 import Host
    from jiuwenswarm.factory import prefill_workbench, throughput_workbench
    from test_throughput_workbench import profile

    monkeypatch.setenv('FACTORY_HOME', str(store.home))
    monkeypatch.setenv('FACTORY_TASK_ID', 't')
    monkeypatch.delenv('FACTORY_BRIDGE_DIR', raising=False)
    host = Host(tmp_path / 'ccstore', session_grants=['process.exec'], python=sys.executable)
    release = host.prepare(CCS / capsule)
    base = profile()
    if capsule == 'strata_prefill_workbench':
        candidate = prefill_workbench.apply(base, 512)['profile']
        inputs = dict(profile=candidate, chunk_tokens=512)
        fault = dict(profile=candidate, chunk_tokens=1024)
        expected = 'Profile does not already request expected chunk'
    else:
        change = dict(setting='engram_threads', value=4)
        candidate = throughput_workbench.apply(base, **change)['profile']
        inputs = dict(base_profile=base, candidate_profile=candidate, **change)
        tampered = dict(candidate, environment=dict(candidate['environment'], DS4_ENGRAM_CACHE_MB='128'))
        fault = dict(inputs, candidate_profile=tampered)
        expected = 'Candidate differs from the exact bounded single-setting transform'
    good = host.call(release, 'verify_profile', inputs)
    assert assess(good, 'native CC execution')[0], good
    assert good['outputs']['checks'][0]['name'] == row
    bad = host.call(release, 'verify_profile', fault)
    passed, _, detail = assess(bad, 'native CC execution')
    assert not passed and expected in detail


@pytest.mark.parametrize('name', [
    'expert_fill', 'expert_pregate', 'expert_readiness', 'inflight_join', 'mmap_advice',
    'phase_stats', 'router_prefetch', 'thread_names',
])
def test_nested_shipped_patch_identity(name, tmp_path):
    import shutil
    from jiuwenswarm.factory.ccs.expert_streaming.component_checker import check

    folder = CCS / 'expert_streaming' / 'components' / name
    shutil.copytree(folder, tmp_path / name)
    component = tmp_path / name
    assert check(component, {})['done']
    patch = next(component.glob('*.patch'))
    patch.write_bytes(patch.read_bytes() + b'\nchanged bytes\n')
    result = check(component, {})
    assert not result['done']
    assert result['checks'][0]['name'] == 'component_patch_identity'


def test_streaming_switch_without_engagement(tmp_path):
    from jiuwenswarm.ccv2.ccv2 import Host

    host = Host(tmp_path / 'store', session_grants=['process.exec'], python=sys.executable)
    release = host.prepare(CCS / 'expert_streaming' / 'components' / 'mmap_advice')
    evidence = {
        'stock': {'stdout': 'same tokens', 'stderr': ''},
        'candidate': {'stdout': 'same tokens', 'stderr': 'llama_mmap: LLAMA_MMAP_ADVICE=random'},
    }

    good = host.call(release, 'verify', {'evidence': evidence})
    assert assess(good, 'runtime acceptance')[0], good
    evidence['candidate']['stderr'] = 'requested LLAMA_MMAP_ADVICE=random'
    bad = host.call(release, 'verify', {'evidence': evidence})
    assert not assess(bad, 'runtime acceptance')[0]
    assert next(r for r in bad['outputs']['checks'] if r['name'] == 'engagement_1')['status'] == 'fail'


def run_checker_python(capsule, script, values):
    # Each capsule has private helper module names. Use its own interpreter so
    # importing a local helper cannot replace another capsule's module.
    result = subprocess.run(
        [sys.executable, '-c', script], cwd=CCS / capsule, input=json.dumps(values),
        capture_output=True, text=True, check=True, timeout=15,
    )
    return json.loads(result.stdout)


def test_fill_reports_gate_on_read_errors():
    script = '''
import json
import sys
from run import stats_problems
print(json.dumps(stats_problems(*json.load(sys.stdin))))
'''
    fields = ('calls', 'selected', 'gpu_cached', 'unmapped', 'host_resident_bytes', 'bytes_read',
              'budget_skipped_bytes', 'reads', 'read_errors', 'fill_us')
    gate_on = dict.fromkeys(fields, 0) | dict(calls=1, selected=1)
    read_all = gate_on | dict(reads=1, bytes_read=16)
    assert not run_checker_python('expert_fill', script, [gate_on, read_all])
    bad = run_checker_python('expert_fill', script, [gate_on | {'read_errors': 1}, read_all])
    assert any('gate set: read_errors=1' in finding for finding in bad)


def test_scale_wiring_parity_pack_cannot_contain_nvfp4(tmp_path):
    from jiuwenswarm.factory.ccs.muse_nvfp4_reader.tests.muse_pack_fixture import write_gguf

    script = '''
import json
from pathlib import Path
import sys
from run import pack_inputs
packs = {name: Path(path) for name, path in json.load(sys.stdin).items()}
print(json.dumps(pack_inputs({}, packs)))
'''
    packs = {name: tmp_path / (name + '.gguf') for name in ('bf16_pack', 'nvfp4_pack', 'ref_pack')}
    name = 'blk.1.ffn_gate_exps'
    write_gguf(packs['nvfp4_pack'], [(name + '.weight', [64, 1, 1], 'nvfp4', None),
                                    (name + '.scale', [1], 'f32', None)], {})
    write_gguf(packs['bf16_pack'], [(name + '.weight', [64, 1, 1], 'bf16', None)], {})
    write_gguf(packs['ref_pack'], [(name + '.weight', [64, 1, 1], 'f32', None)], {})
    inputs = {name: str(path) for name, path in packs.items()}
    assert all(r['status'] == 'pass' for r in run_checker_python('expert_scale_wiring', script, inputs))
    write_gguf(packs['bf16_pack'], [(name + '.weight', [64, 1, 1], 'nvfp4', None)], {})
    statuses = {r['name']: r['status'] for r in run_checker_python('expert_scale_wiring', script, inputs)}
    assert statuses['parity_pack_scale_free'] == 'fail'


def test_reader_rejects_missing_expert_count_metadata(tmp_path):
    from jiuwenswarm.factory.ccs.muse_nvfp4_reader.tests import muse_pack_fixture as fixture

    source = fixture.make_checkpoint(tmp_path / 'checkpoint')
    pack = tmp_path / 'pack.gguf'
    metadata = {'general.architecture': 'muse-spark', 'muse-spark.expert_count': fixture.E,
                'muse-spark.block_count': fixture.LAYERS}
    fixture.write_gguf(pack, fixture.rows(), metadata)
    inputs = dict(pack=str(pack), source_index=str(source))
    good = call('muse_nvfp4_reader', 'verify_pack', inputs)
    assert good['done'], good
    del metadata['muse-spark.expert_count']
    fixture.write_gguf(pack, fixture.rows(), metadata)
    bad = call('muse_nvfp4_reader', 'verify_pack', inputs)
    assert not bad['done'] and next(r for r in bad['checks'] if r['name'] == 'expert_count_metadata')['status'] == 'fail'


def test_prefill_detects_different_runtime_context(tmp_path):
    import runpy

    tests = CCS / 'prefill_batch_sizing' / 'tests' / 'test_prefill_batch_capabilities.py'
    fixture = runpy.run_path(str(tests))
    assert fixture['verified'](tmp_path)['done']
    log = (fixture['FIX'] / 'Bub.server.log').read_text()
    bad_log = tmp_path / 'wrong-context.log'
    import re
    bad_log.write_text(re.sub(r'(llama_context: n_ctx\s+= )\d+', r'\g<1>256', log))
    bad = fixture['verified'](tmp_path, server_log=str(bad_log))
    assert not bad['done'] and next(r for r in bad['checks'] if r['name'] == 'context_applied')['status'] == 'fail'


def test_gpu_kernel_oracle_catches_dropped_repeated_choice():
    request = dict(experts=2, rows=1, cols=3, tokens=1, top_k=2,
                   weights=[1, 2, 3, 2, 3, 4], inputs=[1, 0, 1], routes=[1, 1], gates=[0.25, 0.75])
    product = call('gpu_kernel_lab', 'evaluate', {'request': request})['result']
    good = call('gpu_kernel_lab', 'check_reference', dict(request=request, product=product))
    assert good['done'], good
    bad = call('gpu_kernel_lab', 'check_reference', dict(request=request, product=product | {'output': [1.5]}))
    assert not bad['done'] and bad['checks'][0]['name'] == 'fp64_route_replay'


def test_prefix_fixture_requires_configured_reuse():
    from test_prefix_reuse_cpu_fixture import log_slice

    shared = list(range(769))
    startup = 'n_swa = 512\nCPU_Mapped model buffer size = 240 MiB\ncontext checkpoints enabled, max = 32\n'
    common = dict(model_sha256='a' * 64, executable_sha256='b' * 64, cache_prompt=True)
    configured = dict(common, extra_args=['--swa-full', '--ctx-checkpoints', '32'],
                      startup_log=startup + 'using full-size SWA cache\n')
    stock = dict(common, extra_args=[], startup_log=startup,
                 request_logs=[log_slice().decode(), log_slice(task=42).decode()])
    fixture = dict(model=dict(sha256='a' * 64, bytes=250_000_000, window_tokens=512),
                   executable_sha256='b' * 64, request_tokens=[shared + [900] * 17, shared + [901] * 17],
                   configurations=dict(stock=stock, configured=configured))
    configured['request_logs'] = [log_slice().decode(), log_slice(769, task=42).decode()]
    good = call('kv_reuse_lab', 'verify_cpu_fixture', {'evidence': fixture})
    assert good['done'], good
    configured['request_logs'][1] = log_slice(task=42).decode()
    bad = call('kv_reuse_lab', 'verify_cpu_fixture', {'evidence': fixture})
    assert not bad['done'] and next(r for r in bad['checks'] if r['name'] == 'configured_cache_log')['status'] == 'fail'


def test_pack_compiler_preserves_engine_architecture(tmp_path):
    import runpy

    folder = CCS / 'weight_pack_compiler' / 'tests'
    fixture = runpy.run_path(str(folder / 'wpc_gguf_fixture.py'))
    source = fixture['make_source'](tmp_path)
    result = fixture['make_q2'](tmp_path, imatrix_name='imatrix.gguf')
    inputs = dict(pack=str(result[0]), source_pack=str(source[0]), target='q2_k',
                  expect_bytes_range=[0, 10_000_000])
    good = call('weight_pack_compiler', 'verify_pack', inputs)
    assert good['done'], good
    for shard in result:
        content = shard.read_bytes()
        match = b'muse-spark'
        assert match in content
        shard.write_bytes(content.replace(match, b'other-arch', 1))
    bad = call('weight_pack_compiler', 'verify_pack', inputs)
    assert not bad['done'] and next(r for r in bad['checks'] if r['name'] == 'architecture_preserved')['status'] == 'fail'


@pytest.mark.parametrize('fault', ['duplicate_layer', 'no_zero_slots'])
def test_precision_pack_rejects_invalid_bank_metadata(tmp_path, monkeypatch, fault):
    import struct
    from jiuwenswarm.factory.ccs.muse_nvfp4_reader.tests import muse_pack_fixture as fixture

    monkeypatch.setitem(fixture.TYPES, 'i32', (26, 1, 4))
    scalar = fixture._kv

    def encode(key, value):
        if isinstance(value, list):
            return (fixture._str(key) + struct.pack('<IIQ', 9, 4, len(value))
                    + struct.pack(f'<{len(value)}I', *value))
        return scalar(key, value)

    monkeypatch.setattr(fixture, '_kv', encode)
    stock, banked = (tmp_path / filename for filename in ('stock.gguf', 'banked.gguf'))
    fixture.write_gguf(stock, [('blk.0.ffn_gate_exps.weight', [1, 1, 2], 'f32', fixture.floats(3, 7))], {})
    tensors = [
        ('blk.0.expert_bank_map.weight', [2, 2], 'i32', struct.pack('<4i', 0, 0, 1, 0)),
        ('blk.0.ffn_gate_exps_cold.weight', [1, 1, 2], 'f32', fixture.floats(3, 0)),
        ('blk.0.ffn_gate_exps_hot.weight', [1, 1, 2], 'f32', fixture.floats(7, 0)),
    ]
    meta = {'expert_precision.version': 1, 'expert_precision.banked_layers': [0],
            'expert_precision.hot_type': 'f32', 'expert_precision.zero_slots': 1}
    fixture.write_gguf(banked, tensors, meta)
    inputs = dict(source=str(stock), pack=str(banked), budget_extra_bytes=1024)
    good = call('expert_precision_pack', 'verify', inputs)
    assert good['done'], good
    if fault == 'duplicate_layer':
        meta['expert_precision.banked_layers'] = [0, 0]
    else:
        del meta['expert_precision.zero_slots']
        tensors[1:] = [
            ('blk.0.ffn_gate_exps_cold.weight', [1, 1, 1], 'f32', fixture.floats(3)),
            ('blk.0.ffn_gate_exps_hot.weight', [1, 1, 1], 'f32', fixture.floats(7)),
        ]
    fixture.write_gguf(banked, tensors, meta)
    bad = call('expert_precision_pack', 'verify', inputs)
    assert not bad['done'] and next(r for r in bad['checks'] if r['name'] == 'pack_format')['status'] == 'fail'


@pytest.mark.parametrize('capsule,operation,row,product_key,fault', [
    ('expert_weight_residency', 'plan', 'training_manifest', 'training_demands', 200_000),
    ('expert_weight_streaming', 'ranges', 'packed_ranges', 'offset', 200_000),
])
def test_expert_weight_components_check_planted_fault(capsule, operation, row, product_key, fault):
    inputs = json.loads((CCS / capsule / 'fixtures' / 'example.json').read_text())
    source = {'inputs': inputs}
    product = call(capsule, operation, source)
    good = call(capsule, 'check', dict(operation=operation, source=source, product=product))
    assert good['done'], good
    key = 'selected' if operation == 'plan' else 'ranges'
    product['result'][key][0][product_key] = fault
    bad = call(capsule, 'check', dict(operation=operation, source=source, product=product))
    assert not bad['done'] and bad['checks'][0]['name'] == row

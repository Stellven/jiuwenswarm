import json
from pathlib import Path
import sqlite3
import subprocess

import jsonschema
import pytest

from jiuwenswarm.factory import kernel_profile as kp, kernel_trace as trace


def context():
    return dict(candidate_id='one', target_profile='bluezone-sm89',
                gpu_uuid='GPU-8541770f-4028-4dfb-ae75-2bfa8452646f',
                **{f'{k}_sha256': 'a' * 64 for k in ('executable', 'parent', 'launch', 'model', 'workload')})


@pytest.fixture
def database(tmp_path):
    path = tmp_path / 'trace.sqlite'
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE TARGET_INFO_SESSION_START_TIME(utcEpochNs);
            INSERT INTO TARGET_INFO_SESSION_START_TIME VALUES(1000000);
            CREATE TABLE StringIds(id,value);
            INSERT INTO StringIds VALUES(1,'op<int>'),(2,'op<float>'),(3,'cudaGraphLaunch_v10000'),
             (4,'cudaLaunchKernelExC_v11060'),(5,'cudaStreamSynchronize_v3020'),(6,'prefill');
            CREATE TABLE CUPTI_ACTIVITY_KIND_KERNEL(start,end,demangledName,deviceId,globalPid,graphNodeId);
            INSERT INTO CUPTI_ACTIVITY_KIND_KERNEL VALUES(1,100,6,0,0,0),(90,180,1,0,0,2),(120,190,2,0,0,0);
            CREATE TABLE CUPTI_ACTIVITY_KIND_RUNTIME(start,end,nameId,globalTid,returnValue);
            INSERT INTO CUPTI_ACTIVITY_KIND_RUNTIME VALUES(110,115,3,1,0),(189,195,4,1,0),
                (101,120,5,1,0),(198,199,3,16777216,0);
        """)
    db.close()
    return path


@pytest.fixture
def report(database):
    a = trace.analyze(database, (1000100, 0), (1000200, 100), 2)
    return dict(schema=kp.SCHEMA, requested_tier='tier3a', status='completed', context=context(),
                tier3a=a, tier3b={'status': 'not_requested'})


def test_overlap_boundaries_and_full_symbols(report):
    doc = kp.read(json.dumps(report).encode(), context())
    jsonschema.validate(doc, json.loads((Path(kp.__file__).parent / 'schemas/kernel-profile-1.schema.json').read_text()))
    a = doc['tier3a']
    assert [row['pct_of_decode'] for row in a['top_kernels']] == [80, 70]
    assert [row['name'] for row in a['top_kernels']] == ['op<int>', 'op<float>']
    assert a['gpu_busy_ms_per_tok'] == 45e-6 and a['launches_per_tok'] == 1
    assert a['launch_overhead_ms'] == 2.5e-6 and a['gpu_gap_ms_per_tok'] == 5e-6
    assert a['cuda_graph']['replay'] == 'observed' and a['cuda_graph']['capture'] == 'unknown'
    assert kp.summary(doc)['top_kernels'][0]['name'] == 'op<int>'


def test_rejects_wrong_scope_or_drift(database, report):
    with pytest.raises(ValueError, match='identity'):
        kp.validate(report, dict(context(), candidate_id='other'))
    with pytest.raises(ValueError, match='clock'):
        trace.analyze(database, (1000100, 0), (1000200, 5000), 2)
    with sqlite3.connect(database) as db:
        db.execute('UPDATE CUPTI_ACTIVITY_KIND_KERNEL SET deviceId=1 WHERE demangledName=2')
    db.close()
    with pytest.raises(ValueError, match='ambiguous'):
        trace.analyze(database, (1000100, 0), (1000200, 100), 2)
    report['tier3a']['top_kernels'][0]['us_per_tok'] *= 2
    with pytest.raises(ValueError, match='inconsistent'):
        kp.validate(report)


@pytest.mark.parametrize('opts', [{'kernel_profile': 1}, {'finalists': True}, {'finalists': 5},
                                 {'profile_tier': 'off', 'kernel_profile': True}, {'command': '/unsafe'}])
def test_invalid_plan(opts):
    with pytest.raises(ValueError):
        kp.policy(opts)


def test_timeout_independent_of_score(monkeypatch, tmp_path):
    def timeout(*_):
        raise subprocess.TimeoutExpired('trace', 1)
    monkeypatch.setattr(kp, '_timing', timeout)
    payload = dict(n_predict=32)
    ctx = dict(context(), executable_sha256=kp.file_digest(__file__), workload_sha256=kp.digest(payload))
    existing = set(tmp_path.iterdir())
    result = kp.collect(ctx, 'auto', [__file__], dict(CUDA_VISIBLE_DEVICES=ctx['gpu_uuid']),
                        'http://127.0.0.2:5175', payload, workspace=tmp_path)
    assert result['status'] == 'failed' and result['tier3a']['reason'] == 'capture_timeout'
    assert set(tmp_path.iterdir()) == existing


def test_gui_winner_feedback_and_rsi_artifact(tmp_path, monkeypatch, report):
    from contextlib import nullcontext
    import runpy
    from jiuwenswarm.factory import gui_kernel_profile as gui, gui_wave_executor as ex, gui_wave_isolation as isolation
    from jiuwenswarm.factory.store import Store

    prior = tmp_path / ex.wave_id('crun-12345678abcd', 1)
    second = tmp_path / ex.wave_id('crun-12345678abcd', 2)
    lab = prior / 'lab'
    lab.mkdir(parents=True)
    gpu = context()['gpu_uuid']
    gpus = {gpu: '0', gpu[:-1] + '0': '1'}
    name = prior.name + '-1'
    contender = dict(id=name, binary=tmp_path / 'server')
    options = kp.policy(dict(profile_tier='tier3a'))
    runtime = {'switches': {'LLAMA_MAMBA_BLOCK_FUSE': True}}
    handoff = dict(campaign_id=prior.name, target_profile='bluezone-sm89', gpu_ids=list(gpus), vram_limit_mib=16000,
                   deliveries=[dict(combo_id=name, executable_sha256='b'*64, runtime=runtime)], profiling=options)
    samples = [dict(gpu=g, decode_tok_s=42, parity=True, vram_peak_mib=14000, ttft_p95_ms=10, itl_p95_ms=3)
               for g in gpus]
    winner = dict(id=name, stage1_ok=True, parity=True, decode_tok_s=42, gpu_results=dict(tier1=samples, tier2=samples))
    stock = dict(winner, id='stock-q2-k', role='baseline', decode_tok_s=50)
    board = dict(campaign_id=prior.name, results=[dict(winner, id='failed', parity=False, decode_tok_s=90),
                                                 stock, winner])
    ex.write_json(prior / 'wave-handoff.json', handoff)
    ex.write_json(prior / (prior.name+'-leaderboard.json'), board)
    ex.write_json(lab / 'inputs.json', dict(gpu_ids=list(gpus), sha256={'model': 'a'*64}))
    tokens = [4, 2, 1]
    ex.write_json(lab / (name + '-tier2.json'),
                  dict(runtime=runtime, samples={gpu: {gui._workload()[0]: [dict(tokens=tokens)]}}))
    calls = []

    def capture(module, args, **kwargs):
        calls.append(args[0])
        assert args[0] == 'profile' and kwargs['devices'][0] == '/dev/nvidia0'
        job = json.loads(args[-1])
        assert job['runtime'] == runtime
        report['tier3a']['token_sha256'] = kp.digest(tokens)
        return dict(report, context=job['context'])

    monkeypatch.setattr(isolation, 'lab_python', capture)
    monkeypatch.setattr(isolation, 'gpu_locks', lambda _: nullcontext())
    args = (prior, dict(model=tmp_path / 'model', cuda=tmp_path / 'cuda'), gpus, [contender],
            ex._ranked(handoff, board), options)
    refs = gui.finalists(*args)
    assert gui.finalists(*args) == refs and calls == ['profile']
    ex.write_json(prior / 'wave-result.json', dict(wave_id=prior.name, status='completed',
                                                   winner=dict(id=name, kernel_profile=refs[name]), kernel_profiles=refs))
    from jiuwenswarm.factory.cockpit_adapters import FactoryLoopAdapter
    wave, = FactoryLoopAdapter(extra_store_dirs=[tmp_path])._scan_cdr_waves()['waves']
    assert wave['best_candidate_id'] == name and wave['best_decode_tok_s'] == 42
    assert [c['id'] for c in wave['candidates'] if c.get('kernel_profile')] == [name]
    parent = dict(wave_id=prior.name, id=name, kernel_profile=refs[name])
    observation = gui.feedback(second, parent)
    assert observation['values']['top_kernels'][0]['name'] == 'op<int>'
    assert gui.feedback(second, dict(parent, id=name+'1')) is None
    evidence = lab / name / kp.FILE
    home = tmp_path / 'store'
    trace = runpy.run_path(str(Path(__file__).resolve().parents[2] /
                               'packages/software-factory-rsi/integrations/m2/trace.py'))['Trace']
    with Store(home) as store:
        store.create_task(dict(task_id='wave', objective='Use measured costs', contract_id='wave'))
        aid = 'gui:' + kp.FILE
        store.put_artifact('wave', aid, evidence.read_bytes(), 'application/json', None)
        store.append_observation('wave', dict(observation, source_artifacts=[aid]))
        profiles = trace(store._db, home, 'wave', True).kernel_profiles({})
        assert profiles[0]['measured_ai_ratio'] is None and len(profiles[0]['top_kernels']) == 2
    evidence.write_bytes(b'{}')
    assert gui.feedback(second, parent) is None
    assert gui.finalists(*args)[name]['status'] == 'failed'
    assert calls == ['profile'] and ex._winner(handoff, board) == winner


@pytest.mark.parametrize('edge', [None, (98, 101), (194, 202)])
def test_nvtx_complete_interior_step_only(database, edge):
    with sqlite3.connect(database) as db:
        db.executescript("""
            CREATE TABLE NVTX_EVENTS(start,end,text,textId,globalTid,eventType);
            INSERT INTO NVTX_EVENTS VALUES (10,80,'factory_decode_step',NULL,1,59),
                (101,135,'factory_decode_step',NULL,1,59),(138,194,'factory_decode_step',NULL,1,59);
            UPDATE CUPTI_ACTIVITY_KIND_KERNEL SET start=110,end=130 WHERE demangledName=1;
            UPDATE CUPTI_ACTIVITY_KIND_KERNEL SET start=141,end=190 WHERE demangledName=2;
        """)
        if edge:
            db.execute('INSERT INTO CUPTI_ACTIVITY_KIND_KERNEL VALUES (?,?,1,0,0,0)', edge)
    db.close()
    state = trace.analyze(database, (1000100, 0), (1000200, 100), 2)
    assert state['kernels_per_tok'] == (1.5 if edge else 1)
    assert state['counter_range'] == dict(marker=trace.MARKER, ordinal=3, kernels=1, start_ns=138, end_ns=194,
                                          symbols_sha256=kp.digest(['op<float>']))
    with sqlite3.connect(database) as db:
        db.execute("UPDATE NVTX_EVENTS SET end=180 WHERE start=138")
    db.close()
    assert trace.analyze(database, (1000100, 0), (1000200, 100), 2)['counter_range'] is None


def test_nvtx_selects_a_representative_step_and_rejects_ambiguous_counts(database):
    def scope():
        return trace.analyze(database, (1000100, 0), (1000200, 100), 3)['counter_range']

    with sqlite3.connect(database) as db:
        db.executescript("""
            CREATE TABLE NVTX_EVENTS(start,end,text,textId,globalTid,eventType);
            INSERT INTO NVTX_EVENTS VALUES (10,80,'factory_decode_step',NULL,1,59),
                (101,130,'factory_decode_step',NULL,1,59),(131,160,'factory_decode_step',NULL,1,59),
                (161,190,'factory_decode_step',NULL,1,59);
            DELETE FROM CUPTI_ACTIVITY_KIND_RUNTIME;
            DELETE FROM CUPTI_ACTIVITY_KIND_KERNEL;
            INSERT INTO CUPTI_ACTIVITY_KIND_KERNEL VALUES (105,125,1,0,0,0),(135,145,1,0,0,0),
                (147,150,2,0,0,0),(165,185,1,0,0,0);
        """)
        selected = scope()
        assert selected['ordinal'] in (2, 4) and selected['kernels'] == 1
        assert selected['symbols_sha256'] == kp.digest(['op<int>'])
        # The old global average would accept counts [1, 2, 3] despite no typical step.
        db.execute('INSERT INTO CUPTI_ACTIVITY_KIND_KERNEL VALUES (166,175,2,0,0,0),(177,180,2,0,0,0)')
        db.commit()
        assert scope() is None
        db.execute('DELETE FROM CUPTI_ACTIVITY_KIND_KERNEL WHERE start >= 161 OR start = 147')
        db.commit()
        assert scope() is None  # An empty marker rules out a complete decode.
    db.close()


@pytest.mark.parametrize('mode', ['app-range', 'kernel'])
def test_ncu_expands_graph_nodes_only_for_kernel_replay(tmp_path, monkeypatch, mode):
    from jiuwenswarm.factory import kernel_counters as kc

    def inspect(cmd, **kwargs):
        assert cmd[cmd.index('--replay-mode') + 1] == mode
        if mode == 'kernel':
            assert cmd[cmd.index('--graph-profiling') + 1] == 'node'
        else:
            assert '--graph-profiling' not in cmd
        raise subprocess.TimeoutExpired('ncu', 1)

    monkeypatch.setattr(subprocess, 'Popen', inspect)
    with pytest.raises(subprocess.TimeoutExpired):
        kc._capture('ncu', tmp_path / 'job', {}, 3, mode, kc.OPS if mode == 'kernel' else kc.TRAFFIC, 1)


def csv_text(metrics, samples):
    import csv
    import io
    out = io.StringIO()
    file = csv.writer(out)
    file.writerow(['ID', 'Process ID', 'Kernel Name', 'Device', *metrics])
    units = ['byte', 'byte', 'nsecond'] if len(metrics) == 3 else ['inst'] * len(metrics)
    file.writerow(['', '', '', '', *units])
    for i, (name, values) in enumerate(samples):
        file.writerow([i, '234', name, '0', *values])
    return out.getvalue()


@pytest.fixture
def marked(report, monkeypatch):
    from jiuwenswarm.factory import kernel_counters as kc
    monkeypatch.setattr(kp, 'tool', lambda _: '/operator/bin/ncu')
    monkeypatch.setattr(kc, 'access', lambda: 'unverified')
    monkeypatch.setenv('FACTORY_LAB_FP32_PEAK_TFLOPS', '40')
    report['tier3a']['counter_range'] = dict(marker=trace.MARKER, ordinal=9, kernels=2,
                                            symbols_sha256=kp.digest(['op<float>', 'op<int>']))
    report['tier3a']['token_sha256'] = 'a'*64
    report['requested_tier'] = 'tier3b'
    return report


def test_counter_replay_physics(marked, monkeypatch, tmp_path):
    from jiuwenswarm.factory import kernel_counters as kc
    from jiuwenswarm.factory.ccs.roofline_kernel_profiler.run import _profile_decode

    def collect(tool, job, env, ordinal, mode, metrics, deadline):
        assert ordinal == 9
        if mode == 'app-range':
            assert metrics == kc.TRAFFIC
            return csv_text(metrics, [('range', ['3,000', 1000, 20])]), 1
        assert mode == 'kernel' and metrics == kc.OPS
        return csv_text(metrics, [(name, [100, 200, 300] + [0]*7) for name in ['op<int>', 'op<float>']]), 3

    monkeypatch.setattr(kc, '_capture', collect)
    counters = marked['tier3b'] = kc.collect(marked['tier3a'], [], {}, 'endpoint', {}, tmp_path, 30)
    assert counters['status'] == 'completed'
    assert counters['achieved_bw_gb_s'] == 200 and counters['flops_per_tok'] == 1800
    assert counters['arithmetic_intensity_ratio'] == pytest.approx(.45 / (40000 / 736))
    jsonschema.validate(marked, json.loads((Path(kp.__file__).parent / 'schemas/kernel-profile-1.schema.json').read_text()))
    profile = _profile_decode(dict(target_profile='bluezone-sm89', measured_tok_s=52, active_bytes_gb=3,
                                   kernel_profile=marked, profile_context=marked['context']))['profile']
    assert profile['calibration'] == 'measured' and profile['achieved_bw_gb_s'] == 200
    for field in ('observed_kernels', 'achieved_bw_gb_s', 'arithmetic_intensity_ratio', 'flops_per_tok'):
        with pytest.raises(ValueError):
            kp.validate(dict(marked, tier3b=dict(counters, **{field: 42})))


@pytest.mark.parametrize('failure', ['permission', 'timeout', 'no_scope', 'no_tool', 'restricted',
                                     'mixed', 'missing_peak', 'wrong_name', 'wrong_units', 'partial', 'duplicate'])
def test_no_false_calibration(marked, monkeypatch, tmp_path, failure):
    from jiuwenswarm.factory import kernel_counters as kc

    def collect(tool, job, env, ordinal, mode, metrics, deadline):
        if failure == 'permission':
            return '==ERROR== ERR_NVGPUCTRPERM', 1
        if failure == 'timeout':
            raise subprocess.TimeoutExpired('ncu', 1)
        if mode == 'app-range':
            data = csv_text(metrics, [('range', [400, 100, 5])] * (2 if failure == 'duplicate' else 1))
            return data.replace('nsecond', 'msecond') if failure == 'wrong_units' else data, 1
        names = ['op<int>', 'unrelated' if failure == 'wrong_name' else 'op<float>']
        if failure == 'partial':
            names.pop()
        return csv_text(metrics, [(name, [100]*3 + [0]*6 + [int(failure == 'mixed')]) for name in names]), 1

    monkeypatch.setattr(kc, '_capture', collect)
    if failure == 'no_tool':
        monkeypatch.setattr(kp, 'tool', lambda _: None)
    if failure == 'no_scope':
        marked['tier3a']['counter_range'] = None
    if failure == 'restricted':
        monkeypatch.setattr(kc, 'access', lambda: 'admin_only')
    if failure == 'missing_peak':
        monkeypatch.delenv('FACTORY_LAB_FP32_PEAK_TFLOPS')
    b = marked['tier3b'] = kc.collect(marked['tier3a'], [], {}, 'endpoint', {}, tmp_path, 30)
    marked['status'] = 'partial'
    assert b['status'] != 'completed' and kp.summary(marked)['measured_ai_ratio'] is None
    assert kp.outcome(marked['tier3a'], b, 'auto') == 'completed'
    if failure in ('mixed', 'missing_peak', 'wrong_name', 'partial'):
        assert b['status'] == 'partial' and b['achieved_bw_gb_s'] == 100
    if failure in ('permission', 'restricted'):
        assert b['reason'] == 'counter_permission_denied'

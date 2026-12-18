"""Exercise the graph-disabled probe and its native trace provenance."""

import json
from pathlib import Path

import pytest

from jiuwenswarm.factory import engine_cuda_op_probe as probe, engine_experiment_lab as lab


GPU = 'GPU-00000000-0000-0000-0000-000000000001'
RECIPE = {'flash_attention': True, 'speculation': None}
WORKLOAD = {'id': 'w', 'prompt': 'Pinned test prompt', 'n_predict': 12, 'tier': 2}


def _trace(steps):
    return '\n'.join(probe.PREFIX + json.dumps(row) for row in [
        dict(batch=steps + 1, graphs=1),
        dict(batch=steps + 1, op='MUL_MAT', calls=1, shape=[2, 3, 4, 5], gpu_us=9100),
        dict(batch=1, graphs=steps),
        dict(batch=1, op='MUL_MAT_ID+ADD', calls=96, shape=[128, 1, 1, 1], gpu_us=36),
        dict(batch=1, op='SSM_SCAN', calls=256, shape=[1536, 1, 1, 1], gpu_us=72),
    ])


def _inputs(tmp_path):
    app = tmp_path / 'app'
    app.mkdir()
    model = tmp_path / 'model'
    model.write_bytes(b'pinned model')
    cuda = tmp_path / 'cuda'
    cuda.mkdir()
    binary = app / 'llama-server'
    binary.write_bytes(b'pinned executable')
    lib = app / 'libggml-cuda.so'
    lib.write_bytes(b'embedded hook\0LLAMA_CUDA_OP_PROFILE\0')
    config = dict(
        gpu_uuid=GPU, gpu_index=0, reference_index=0, repeats=2, switches={}, model=str(model), cuda=str(cuda),
        lock_dir=tmp_path, cuda_op_probe=dict(schema=probe.SCHEMA, workload_id=WORKLOAD['id']),
        model_sha256=lab.sha256_file(model), workloads_sha256='b' * 64, reference_sha256='c' * 64,
    )
    build = dict(app=str(app), executable_sha256=lab.sha256_file(binary),
                 runtime_libraries={lib.name: lab.sha256_file(lib)})
    sample = dict(
        tokens=list(range(12)), prompt_tokens=10, text='generated', stop_type='limit',
        tok_s=123, ttft_ms=2, itl_ms=[1] * 11, server_timings=dict(predicted_n=12, prompt_n=10),
    )
    return config, build, {WORKLOAD['id']: [sample, sample]}


def test_branch_requires_same_native_call_site_shape_and_diagnostic(tmp_path):
    config, build, _ = _inputs(tmp_path)
    cc = 'd' * 64
    branch = config['cuda_branch'] = dict(op='MUL_MAT_ID+ADD', shape=[128, 1, 1, 1], cc_sha256=cc)

    def trace(hits=2, site=cc):
        records = [json.loads(line[len(probe.PREFIX):]) for line in _trace(9).splitlines()]
        for row in records:
            if 'op' in row:
                row.update(site=site, hits=hits if row['op'] == branch['op'] else 1)
        return '\n'.join(probe.PREFIX + json.dumps(row) for row in records)

    raw = trace()
    summary = {**probe.binding(config, build, RECIPE), **probe.summarize(raw, 10, branch)}
    assert probe.verify(summary, raw, config, build, RECIPE)['branch'] == dict(
        branch, hits=2, calls=96, gpu_us_per_token=4)
    assert 'branch' not in probe.summarize(raw, 10, dict(branch, shape=[64, 1, 1, 1]))
    assert probe.summarize(trace(0), 10, branch)['branch']['hits'] == 0
    for bad in (trace(97), trace(-1), trace(True), trace(site='f' * 64), _trace(9)):
        with pytest.raises(ValueError):
            probe.summarize(bad, 10, branch)
    summary['branch']['hits'] = 90
    with pytest.raises(ValueError):
        probe.verify(summary, raw, config, build, RECIPE)


def test_cuda_probe_shares_the_lease_and_keeps_benchmark_evidence_separate(tmp_path, monkeypatch):
    config, build, measured = _inputs(tmp_path)
    active = []
    calls = []

    class Lease:
        def __enter__(self):
            active.append('gpu')

        def __exit__(self, *_):
            assert active.pop() == 'gpu'

    class Monitor:
        running = True

        def poll(self):
            return None if self.running else 0

        def terminate(self):
            self.running = False

        def wait(self, timeout):
            assert not self.running

    monitor = Monitor()

    def popen(command, *, stdout, **_):
        assert command[0] == 'nvidia-smi'
        stdout.write('127\n')
        return monitor

    def sandbox(module, args, *, readonly, devices, timeout):
        calls.append(module)
        assert active == ['gpu'] and devices == ('device',)
        assert all(isinstance(path, Path) for path in readonly)
        command, env, endpoint, *inputs = json.loads(args[0])
        assert command[0] == str(Path(build['app']) / 'llama-server')
        assert endpoint == 'http://127.0.0.2:5175' and env['CUDA_VISIBLE_DEVICES'] == GPU
        assert not set(probe.PROFILE_ENV).intersection(env)
        if module.endswith('experiment_lab'):
            assert monitor.running and inputs == [[WORKLOAD], 2, None, False]
            return {'samples': measured, 'log': 'original throughput log'}
        assert module.endswith('cuda_op_probe') and not monitor.running
        assert inputs == [{**WORKLOAD, 'n_predict': 10}]
        return {'trace': _trace(9), 'tokens': list(range(10)), 'prompt_tokens': 10}

    monkeypatch.setattr(lab, '_inputs', lambda *_: ([WORKLOAD], measured))
    monkeypatch.setattr(lab, '_is_idle', lambda *_: None)
    monkeypatch.setattr(lab, '_devices', lambda *_: ('device',))
    monkeypatch.setattr(lab, 'gpu_locks', lambda *_args, **_kwargs: Lease())
    monkeypatch.setattr(lab.subprocess, 'Popen', popen)
    monkeypatch.setattr(lab, 'lab_python', sandbox)

    job = tmp_path / 'job'
    report = lab.measure(build, config, RECIPE, job)
    assert calls == ['jiuwenswarm.factory.engine_experiment_lab', 'jiuwenswarm.factory.engine_cuda_op_probe']
    assert report['tok_s'] == 123 and report['parity'] and report['peak_vram_mib'] == 127
    assert json.loads((job / 'samples.json').read_bytes()) == measured
    assert (job / 'engine.log').read_text() == 'original throughput log'
    assert report['cuda_op_probe']['status'] == 'measured'
    assert report['cuda_op_probe']['top_ops'] == [
        dict(op='SSM_SCAN', symbols=['ssm_scan'], calls=256, shape=[1536, 1, 1, 1], gpu_us_per_token=8),
        dict(op='MUL_MAT_ID+ADD', symbols=['mul_mat_id', 'add'], calls=96, shape=[128, 1, 1, 1], gpu_us_per_token=4),
    ]
    attachment = json.loads((job / 'measurement.json').read_bytes())
    assert attachment['cuda_op_trace'] == _trace(9)
    assert probe.verify(attachment['cuda_op_probe'], attachment['cuda_op_trace'], config, build, RECIPE)
    with pytest.raises(ValueError, match='trace differs'):
        probe.verify(attachment['cuda_op_probe'], _trace(8), config, build, RECIPE)


def test_cuda_probe_isolates_env_and_does_not_retain_diagnostic_throughput(monkeypatch):
    env = {'CUDA_VISIBLE_DEVICES': GPU}

    def run(command, launch, endpoint, workloads, repeats):
        assert command == ['/llama-server', '--no-warmup']
        assert launch == {**env, **probe.PROFILE_ENV}
        assert endpoint == 'endpoint' and repeats == 1 and workloads == [WORKLOAD]
        return dict(log='server startup\n' + _trace(9), samples={'w': [
            dict(tokens=list(range(10)), prompt_tokens=10, tok_s=0.5, server_timings={'predicted_n': 10}),
        ]})

    monkeypatch.setattr(lab, '_run', run)
    assert probe._capture(['/llama-server'], env, 'endpoint', WORKLOAD) == {
        'trace': _trace(9), 'tokens': list(range(10)), 'prompt_tokens': 10,
    }
    assert env == {'CUDA_VISIBLE_DEVICES': GPU}


def test_cuda_probe_retains_long_granite_fusion_labels():
    op = ('MUL_MAT_ID+MUL_MAT_ID+GLU+MUL_MAT_ID+MUL+VIEW+VIEW+VIEW+VIEW+VIEW+VIEW+'
          'ADD+ADD+ADD+ADD+ADD+MUL_MAT+MUL_MAT+GLU+MUL_MAT+ADD+SCALE+ADD')
    row = dict(batch=1, op=op, shape=[1536, 1, 1, 1], calls=360, gpu_us=6814.144002)
    summary = probe.summarize('\n'.join([_trace(9), probe.PREFIX + json.dumps(row)]), 10)
    assert summary['top_ops'][0] == dict(
        op=op, symbols=['mul_mat_id', 'glu', 'mul', 'view', 'add', 'mul_mat', 'scale'],
        shape=row['shape'], calls=360, gpu_us_per_token=757.127,
    )


def test_cuda_probe_reports_unavailable_runtime_and_rejects_unaligned_trace(tmp_path):
    config, build, measured = _inputs(tmp_path)
    binary = Path(build['app']) / 'llama-server'

    def capture(tokens, trace):
        return lambda *_args, **_kwargs: dict(trace=trace, tokens=tokens, prompt_tokens=10)

    def run(sandbox):
        return probe.collect(config, build, RECIPE, [str(binary)], {}, '', [WORKLOAD], measured,
                             mounts=(), devices=(), lab_python=sandbox)

    profile, trace = run(capture(list(range(10)), _trace(4)))
    assert profile['status'] == 'partial'
    assert profile['coverage']['observed_decode_steps'] == 4
    assert profile['coverage']['expected_decode_steps'] == 9
    assert probe.verify(profile, trace, config, build, RECIPE)
    profile, trace = run(capture([1] * 10, _trace(9)))
    assert profile['status'] == 'failed' and profile['reason'] == 'diagnostic_workload_mismatch'
    assert 'top_ops' not in profile
    profile, trace = run(capture(list(range(10)), ''))
    assert profile['status'] == 'unavailable' and profile['reason'] == 'operator_hook_emitted_no_events'
    assert not trace and 'top_ops' not in profile
    (binary.parent / 'libggml-cuda.so').write_bytes(b'no hook')
    profile, trace = run(capture(list(range(10)), _trace(9)))
    assert profile['status'] == 'unavailable' and profile['reason'] == 'operator_hook_missing'
    assert not trace and 'top_ops' not in profile

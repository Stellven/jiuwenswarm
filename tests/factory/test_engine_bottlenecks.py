"""Verify that request-clock and sampled CPU observations retain separate attribution."""

from jiuwenswarm.factory import engine_bottlenecks as detector


def _sample(prefill, decode):
    return dict(server_timings=dict(prompt_ms=prefill, predicted_ms=decode), ttft_ms=80, itl_ms=[3, 7])


def _phase(*hotspots, total=100):
    return dict(sample_count=total, hotspots=list(hotspots))


def _hotspot(symbol, count, module='llama-server', file='src/runtime.cpp', line=81):
    return dict(function=symbol, samples=count, module=module, file=file, line=line,
                share=0.99, estimated_cpu_ms=9000)


def test_dominant_stage_requires_consistent_repetitions():
    result = detector.analyze({
        'prompt-heavy': [_sample(60, 20), _sample(64, 25)],
        'decode-heavy': [_sample(12, 73), _sample(14, 78)],
        'changes-between-repeats': [_sample(60, 40), _sample(3, 4)],
        'unavailable-native-timers': [_sample(60, None), _sample(62, 4)],
    }, None)
    assert result['status'] == 'stage-timing'
    assert [row['primary'] for row in result['workloads'].values()] == [
        'prefill', 'decode', 'mixed', 'unattributed',
    ]
    assert result['workloads']['prompt-heavy'] == dict(primary='prefill', prefill_ms=62,
        decode_ms=22.5, prefill_share=0.7337, client_ttft_ms=80, client_stream_ms=10)
    assert result['targets'] == []


def test_wait_and_driver_samples_do_not_become_source_work_or_gpu_timings():
    profile = dict(schema=detector.CPU_SCHEMA, interval_us=5000, status='measured', workloads={
        'small': dict(phases={'token_stream': _phase(
            _hotspot('cuStreamSynchronize', 50, 'libcuda.so.1'),
            _hotspot('strchr', 15, 'libc.so.6'),
            _hotspot('llama_compute_graph(int)', 10),
            _hotspot('rare', 2),
        )}),
        'large': dict(phases={'time_to_first_token': _phase(_hotspot('underpowered', 7), total=7)}),
    })
    result = detector.analyze({'small': [_sample(15, 44), _sample(16, 46)],
                               'large': [_sample(62, 20), _sample(64, 18)]}, profile)
    assert result['status'] == 'cpu-hotspots'
    assert result['workloads']['small']['cpu']['token_stream'] == dict(sample_count=100, wait_share=0.5)
    assert result['targets'] == [
        dict(symbol='llama_compute_graph(int)', module='llama-server', file='src/runtime.cpp', line=81,
             workload='small', phase='token_stream', samples=10, share=0.1, estimated_cpu_ms=50),
    ]


def test_missing_or_overlapping_sampler_counts_supply_no_source_targets():
    for status, phase in (
        ('unavailable', _phase(_hotspot('build_graph', 50))),
        ('insufficient', _phase(_hotspot('build_graph', 50))),
        ('measured', _phase(_hotspot('build_graph', 65), _hotspot('llama_decode', 40))),
    ):
        profile = dict(schema=detector.CPU_SCHEMA, interval_us=5000, status=status, workloads={
            'test': dict(phases={'token_stream': phase}),
        })
        result = detector.analyze({'test': [_sample(12, 64), _sample(11, 67)]}, profile)
        assert result['status'] == 'stage-timing'
        assert not result['targets']

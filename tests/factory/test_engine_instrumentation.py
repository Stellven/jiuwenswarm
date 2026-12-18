import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from jiuwenswarm.factory.engine_instrumentation import (
    PHASES, compile_cpu_profiler, cpu_profiler_env, summarize_cpu_profile,
)


_FIXTURE = r"""
#define _POSIX_C_SOURCE 200809L
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <time.h>

static long long timestamp(void)
{
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return (long long)now.tv_sec * 1000000000 + now.tv_nsec;
}

__attribute__((noinline)) static void *fixture_hot(void *duration)
{
    int milliseconds = *(int *)duration;
    long long end = timestamp() + milliseconds * 1000000LL;
    volatile uint32_t state = 1;
    do {
        for (int index = 0; index < 40000; index++)
            state = 1664525U * state + 1013904223U;
    } while (timestamp() < end);
    return NULL;
}

static void phase(void)
{
    pthread_t worker;
    int milliseconds = 600;
    if (pthread_create(&worker, NULL, fixture_hot, &milliseconds) != 0)
        return;
    fixture_hot(&milliseconds);
    pthread_join(worker, NULL);
}

int main(void)
{
    struct timespec startup = { .tv_nsec = 150000000 };
    nanosleep(&startup, NULL);
    long long start = timestamp();
    phase();
    long long middle = timestamp();
    phase();
    printf("%lld %lld %lld\n", start, middle, timestamp());
    return 0;
}
"""


@pytest.mark.skipif(
    sys.platform != 'linux' or not all(shutil.which(tool) for tool in ('cc', 'addr2line')),
    reason='Linux and the native compiler and symbolizer are required',
)
def test_private_sampler_attributes_optimized_busy_threads(tmp_path):
    sampler_dir = tmp_path / 'sampler'
    repeated_dir = tmp_path / 'repeated'
    for directory in (sampler_dir, repeated_dir):
        directory.mkdir()
    sampler = compile_cpu_profiler(sampler_dir)
    repeated = compile_cpu_profiler(repeated_dir)
    assert hashlib.sha256(sampler.read_bytes()).digest() == hashlib.sha256(repeated.read_bytes()).digest()

    app = tmp_path / 'app'
    app.mkdir()
    source = app / 'fixture.c'
    source.write_text(_FIXTURE)
    binary = app / 'llama-server'
    subprocess.run(
        ['cc', '-O2', '-g', '-pthread', '-o', str(binary), str(source)], check=True, timeout=15,
    )
    base = tmp_path / 'profile'
    output = subprocess.check_output(
        [str(binary)], env=cpu_profiler_env(sampler, base), text=True, timeout=10,
    )
    start, middle, end = map(int, output.split())
    profile = summarize_cpu_profile(base, [('busy', 0, start, middle, end)], app)
    assert profile['status'] == 'measured'
    assert profile['resolved_count'] >= 12
    assert profile['sampled_thread_count'] >= 2
    assert profile['window_sample_count'] == profile['resolved_count'] + profile['unresolved_count']
    workload = profile['workloads']['busy']
    assert workload['observed_repeats'] == 1
    assert workload['repetitions'] == [{
        'index': 0, 'phase_sample_counts': {
            phase: workload['phases'][phase]['sample_count'] for phase in PHASES
        },
    }]
    assert profile['window_sample_count'] == sum(phase['sample_count'] for phase in workload['phases'].values())
    for phase in PHASES:
        row = workload['phases'][phase]
        assert row['sample_count'] >= 12
        assert row['hotspots'][0]['function'] == 'fixture_hot'
        assert Path(row['hotspots'][0]['file']).name == 'fixture.c'
        assert row['hotspots'][0]['line'] > 0
    assert str(tmp_path) not in json.dumps(profile)


def test_missing_and_overlapping_trace(tmp_path):
    result = summarize_cpu_profile(tmp_path / 'absent', [('first', 0, 100, 160, 200)], tmp_path)
    assert result['status'] == 'unavailable'
    assert result['window_sample_count'] == 0
    with pytest.raises(ValueError, match='overlapping'):
        summarize_cpu_profile(
            tmp_path / 'absent',
            [('first', 0, 100, 160, 200), ('second', 0, 180, 220, 300)],
            tmp_path,
        )

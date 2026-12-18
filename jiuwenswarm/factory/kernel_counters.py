"""Measure one NVTX-marked decode step. Never infer whole-step traffic from sampled launches."""
from __future__ import annotations

import csv
import io
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

from . import kernel_profile as kp, kernel_trace

READ = 'dram__bytes_read.sum'
WRITE = 'dram__bytes_write.sum'
DURATION = 'gpu__time_duration.sum'
TRAFFIC = (READ, WRITE, DURATION)
OPS = tuple(f'sm__sass_thread_inst_executed_op_{precision}{op}_pred_on.sum'
            for precision in 'fhd' for op in ('add', 'mul', 'fma')) + ('sm__inst_executed_pipe_tensor.sum',)
MAX_CSV = 32 * 1024 * 1024
MAX_KERNELS = 20_000
BANDWIDTH = 736.0  # GB/s, bluezone-sm89 GDDR6X


def access():
    """Capability hint only. The actual ncu result takes precedence."""
    try:
        params = Path('/proc/driver/nvidia/params').read_text()
        restricted = any(s.split() == ['RmProfilingAdminOnly:', '1'] for s in params.splitlines())
        caps = next(s.split()[1] for s in Path('/proc/self/status').read_text().splitlines()
                    if s.startswith('CapEff:'))
        if restricted and not int(caps, 16) & (1 << 21):
            return 'admin_only'
    except (OSError, StopIteration, ValueError):
        pass
    return 'unverified'


def _number(text):
    number = float(text.replace(',', ''))
    if not math.isfinite(number) or number < 0 or not number.is_integer():
        raise ValueError('invalid_counter')
    return int(number)


def rows(text, metrics):
    """Nsight Compute raw CSV has a header, a base-unit row, then one row per result."""
    if 'ERR_NVGPUCTRPERM' in text:
        raise PermissionError('counter_permission_denied')
    if '==ERROR==' in text:
        raise ValueError('counter_capture_failed')
    reader = csv.reader(io.StringIO(text))
    header = next((r for r in reader if r and r[0] == 'ID'), None)
    units = next(reader, [])
    if (not header or len(units) != len(header) or 'Kernel Name' not in header
            or any(header.count(m) != 1 for m in metrics)):
        raise ValueError('missing_counter_columns')
    indexes = [header.index(m) for m in metrics]
    for i in indexes:
        expected = ('byte', 'bytes') if header[i] in (READ, WRITE) else (
            ('ns', 'nsecond') if header[i] == DURATION else ('inst', 'instruction'))
        if units[i].lower() not in expected:
            raise ValueError('counter_units')
    ids, devices, result = set(), set(), []
    for row in reader:
        if not row or row[0].startswith('=='):
            continue
        if len(row) != len(header) or row[0] in ids or len(result) >= MAX_KERNELS:
            raise ValueError('ambiguous_counter_rows')
        ids.add(row[0])
        devices.add(tuple(row[header.index(k)] for k in ('Process ID', 'Device', 'Context') if k in header))
        result.append((row[header.index('Kernel Name')], [_number(row[i]) for i in indexes]))
    if not result or len(devices) != 1:
        raise ValueError('ambiguous_counter_device')
    return result


def traffic(text, scope):
    measured = rows(text, TRAFFIC)
    if len(measured) != 1:
        raise ValueError('expected_one_range')
    read, written, ns = measured[0][1]
    if not ns or not read + written:
        raise ValueError('empty_traffic')
    return dict(status='partial', source='ncu', range=scope, cache_control='none', clock_control='none',
                replay='app-range', dram_bytes_read_per_tok=read, dram_bytes_write_per_tok=written,
                duration_ns=ns, achieved_bw_gb_s=(read + written) / ns, arithmetic_intensity_ratio=None)


def intensity(data, text, peak):
    kernels = rows(text, OPS)
    scope = data['range']
    if (len(kernels) != scope['kernels'] or
            kp.digest(sorted(name for name, _ in kernels)) != scope['symbols_sha256']):
        raise ValueError('incomplete_step_coverage')
    counts = [sum(values) for values in zip(*(values for _, values in kernels), strict=True)]
    result = dict(data, fp_replay='kernel', raw_ops=dict(zip(OPS, counts, strict=True)),
                  observed_kernels=len(kernels), observed_symbols_sha256=scope['symbols_sha256'])
    if any(counts[3:]):
        return dict(result, reason='mixed_precision_or_tensor_ops')
    flops = counts[0] + counts[1] + counts[2] * 2
    if not flops or not kp._positive(peak):
        return dict(result, reason='unverified_fp32_peak_or_work')
    ai = flops / (data['dram_bytes_read_per_tok'] + data['dram_bytes_write_per_tok'])
    ridge = peak * 1000 / BANDWIDTH
    return dict(result, status='completed', precision='fp32', flops_per_tok=flops, fma_weight=2,
                peak_tflops=peak, peak_bw_gb_s=BANDWIDTH, flops_per_byte=ai,
                ridge_flops_per_byte=ridge, arithmetic_intensity_ratio=ai / ridge)


def validate(b, timing, tier):
    status = b['status']
    if (tier == 'tier3a') != (status == 'not_requested'):
        raise ValueError('unexpected counter tier')
    if status != 'completed' and b.get('arithmetic_intensity_ratio') is not None:
        raise ValueError('unverified calibration')
    if status not in ('completed', 'partial'):
        if any(b.get(k) is not None for k in ('achieved_bw_gb_s', 'dram_bytes_read_per_tok',
                                              'dram_bytes_write_per_tok', 'flops_per_tok')):
            raise ValueError('unverified counters')
        return
    scope = timing.get('counter_range')
    read, written, ns = (b.get(k) for k in ('dram_bytes_read_per_tok', 'dram_bytes_write_per_tok', 'duration_ns'))
    if (timing['status'] != 'completed' or b.get('source') != 'ncu' or b.get('range') != scope
            or not isinstance(scope, dict) or scope.get('marker') != kernel_trace.MARKER
            or type(scope.get('ordinal')) is not int or scope['ordinal'] < 1
            or type(scope.get('kernels')) is not int or not 1 <= scope['kernels'] <= MAX_KERNELS
            or not kp.HEX.fullmatch(str(scope.get('symbols_sha256')))
            or any(type(x) is not int or x < 0 for x in (read, written, ns)) or not ns or not read + written
            or b.get('achieved_bw_gb_s') != (read + written) / ns or b.get('replay') != 'app-range'):
        raise ValueError('unverified DRAM range')
    if status != 'completed':
        return
    counts = b.get('raw_ops')
    if (not isinstance(counts, dict) or set(counts) != set(OPS)
            or any(type(n) is not int or n < 0 for n in counts.values())
            or any(counts[k] for k in OPS[3:]) or not kp._positive(b.get('peak_tflops'))
            or b.get('precision') != 'fp32' or b.get('peak_bw_gb_s') != BANDWIDTH or b.get('fma_weight') != 2
            or b.get('observed_kernels') != scope['kernels'] or b.get('fp_replay') != 'kernel'
            or b.get('observed_symbols_sha256') != scope['symbols_sha256']):
        raise ValueError('unverified floating-point scope')
    flops = counts[OPS[0]] + counts[OPS[1]] + 2 * counts[OPS[2]]
    ridge = b['peak_tflops'] * 1000 / BANDWIDTH
    ai = flops / (read + written)
    if (not flops or flops != b.get('flops_per_tok') or ai != b.get('flops_per_byte')
            or ridge != b.get('ridge_flops_per_byte') or b.get('arithmetic_intensity_ratio') != ai / ridge):
        raise ValueError('inconsistent intensity')


def _replay(path):
    """ncu can relaunch this driver for every pass. Recheck the exact output after each pass."""
    job = json.loads(path.read_bytes())
    deadline = time.monotonic() + job['timeout']
    endpoint, payload = job['endpoint'], job['payload']
    with kp.server(job['command'], os.environ.copy(), endpoint, path.parent, deadline, grouped=True):
        kp.stream(endpoint, dict(payload, n_predict=8), deadline)
        tokens, _ = kp.stream(endpoint, payload, deadline)
    if kp.digest(tokens) != job['token_sha256']:
        raise ValueError('counter_replay_token_mismatch')
    with (path.parent / 'passes').open('a') as stream:
        stream.write('1')


def _capture(tool, job, env, ordinal, mode, metrics, deadline):
    root = job.parent
    output = root / (mode + '.csv')
    graph_options = ['--graph-profiling', 'node'] if mode == 'kernel' else []
    cmd = [tool, '--target-processes', 'all', *graph_options, '--nvtx', '--nvtx-include', kernel_trace.MARKER + '/',
           '--range-filter', f'::{ordinal}', '--replay-mode', mode, '--cache-control', 'none',
           '--clock-control', 'none', '--csv', '--page', 'raw', '--print-units', 'base',
           '--print-kernel-base', 'demangled', '--metrics', ','.join(metrics), '--log-file', str(output),
           sys.executable, '-m', 'jiuwenswarm.factory.kernel_counters', str(job)]
    passes = root / 'passes'
    passes.write_bytes(b'')
    with (root / 'ncu.log').open('wb') as log:
        proc = subprocess.Popen(cmd, cwd=root, stdin=subprocess.DEVNULL, stdout=log,
                                stderr=log, env=env, start_new_session=True)
        try:
            proc.wait(timeout=kp._remaining(deadline))
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
    with output.open('rb') as source:
        data = source.read(MAX_CSV + 1)
    if b'ERR_NVGPUCTRPERM' in data:
        raise PermissionError('counter_permission_denied')
    count = passes.stat().st_size
    if proc.returncode or not count or len(data) > MAX_CSV:
        raise ValueError('counter_replay_failed')
    return data.decode('utf-8-sig'), count


def collect(timing, command, env, endpoint, payload, root, timeout):
    tool = kp.tool('ncu')
    policy = access()
    scope = timing.get('counter_range')
    info = dict(tool_available=bool(tool), access=policy, range_verified=bool(scope))
    if not tool or policy == 'admin_only' or not scope:
        reason = 'counter_permission_denied' if policy == 'admin_only' else 'no_ncu' if not tool else 'no_verified_step'
        return dict(info, status='unavailable', reason=reason)
    deadline = time.monotonic() + timeout
    job = root / 'counter-job.json'
    result = dict(info, status='failed')
    try:
        job.write_text(json.dumps(dict(command=command, endpoint=endpoint, payload=payload,
                                       timeout=timeout, token_sha256=timing['token_sha256'])))
        env = dict(env, PYTHONPATH=str(Path(__file__).resolve().parents[2]))
        raw, passes = _capture(tool, job, env, scope['ordinal'], 'app-range', TRAFFIC, deadline)
        result.update(traffic(raw, scope), traffic_passes=passes, access='observed')
        raw, passes = _capture(tool, job, env, scope['ordinal'], 'kernel', OPS, deadline)
        peak = float(os.environ.get('FACTORY_LAB_FP32_PEAK_TFLOPS') or 0)
        result = intensity(dict(result, fp_passes=passes), raw, peak)
    except PermissionError:
        result.update(reason='counter_permission_denied', access='denied')
        if result['status'] == 'failed':
            result['status'] = 'unavailable'
    except (TimeoutError, subprocess.TimeoutExpired):
        result.update(reason='counter_timeout')
    except (ValueError, KeyError, OSError, TypeError, csv.Error, RuntimeError, subprocess.SubprocessError) as exc:
        result.update(reason=str(exc) if str(exc).isidentifier() and len(str(exc)) < 64 else 'counter_capture_failed')
    return result


if __name__ == '__main__':
    _replay(Path(sys.argv[1]))

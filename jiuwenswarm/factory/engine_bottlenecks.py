"""Attribute native request time and on-CPU samples without conflating their clocks."""

from collections import Counter
import math
import re
from statistics import mean


SCHEMA = 'factory.engine-bottlenecks/1'
CPU_SCHEMA = 'ai4r-cpu-samples-v1'
MAX_TARGETS = 6
_MIN_PHASE_SAMPLES = 12
_MIN_HOTSPOT_SAMPLES = 3
_MIN_HOTSPOT_SHARE = 0.05
_PHASES = ('time_to_first_token', 'token_stream')
_WAIT = re.compile(
    r'\b(?:.*_)?(?:wait|poll|spin|barrier)(?:_\w+)?\b|synchroni[sz]|futex|nanosleep|sched_yield|'
    r'pthread_cond|pthread_mutex|pthread_rwlock|condition_variable|semaphore|atomic::wait|'
    r'cuda.*(?:query|event_sync|stream_sync|ctx_sync)|cu(?:event|stream|ctx)(?:query|sync)',
    re.I,
)
_RUNTIME = re.compile(
    r'^(?:ld-linux|libc\.so|libm\.so|libpthread|librt\.so|libdl\.so|libgcc|libstdc\+\+|'
    r'libcuda\.so|libcudart\.so|libcu(?:blas|dnn)|\[)',
    re.I,
)
_SYMBOL = re.compile(r'[ -~]{1,160}\Z')
_PATH = re.compile(r'[A-Za-z0-9_.+/-]{1,220}\Z')
_MODULE = re.compile(r'[A-Za-z0-9_.+\[\]-]{1,108}\Z')


def duration(value):
    if type(value) in (float, int) and 0 <= value < 1e12 and math.isfinite(value):
        return value
    return None


def _native_stage(values):
    parts = []
    for sample in values:
        timings = sample.get('server_timings', {})
        prefill, decode = (duration(timings.get(name)) for name in ('prompt_ms', 'predicted_ms'))
        if prefill is None or decode is None or prefill + decode == 0:
            return {'primary': 'unattributed'}
        parts.append((prefill, decode))
    prefill, decode = (mean(stage) for stage in zip(*parts))
    share = prefill / (prefill + decode)
    primary = 'mixed'
    if share >= 0.6 and all(a > b for a, b in parts):
        primary = 'prefill'
    elif share <= 0.4 and all(b > a for a, b in parts):
        primary = 'decode'
    return dict(primary=primary, prefill_ms=round(prefill, 3), decode_ms=round(decode, 3),
                prefill_share=round(share, 4))


def _client_clocks(row, values):
    ttft = [duration(sample.get('ttft_ms')) for sample in values]
    if all(value is not None for value in ttft):
        row['client_ttft_ms'] = round(mean(ttft), 3)
    intervals = [sample.get('itl_ms') for sample in values]
    if all(isinstance(items, list) and items
           and all(duration(item) is not None for item in items) for items in intervals):
        row['client_stream_ms'] = round(mean(sum(items) for items in intervals), 3)


def _target(row):
    symbol, module = row.get('function'), row.get('module')
    if not (isinstance(symbol, str) and _SYMBOL.fullmatch(symbol) and isinstance(module, str)
            and _MODULE.fullmatch(module)):
        return None
    result = dict(symbol=symbol, module=module)
    file = row.get('file')
    if (isinstance(file, str) and _PATH.fullmatch(file)
            and all(part not in ('', '.', '..') for part in file.split('/'))):
        result['file'] = file
        line = row.get('line')
        if type(line) is int and 0 < line < 10_000_000:
            result['line'] = line
    return result


def _cpu_phase(document, interval, workload, phase):
    if not isinstance(document, dict):
        return None, []
    total = document.get('sample_count')
    if type(total) is not int or not 0 <= total <= 10_000_000:
        return None, []
    rows = document.get('hotspots')
    summary = dict(sample_count=total)
    if not total or not isinstance(rows, list):
        return summary, []
    unresolved = document.get('unresolved_count')
    if type(unresolved) is int and 0 <= unresolved <= total:
        summary['unresolved_share'] = round(unresolved / total, 4)
    if (len(rows) > 128 or any(not isinstance(row, dict) or type(row.get('samples')) is not int
                              or row['samples'] < 1 for row in rows)
            or sum(row['samples'] for row in rows) > total):
        return summary, []
    wait_samples = 0
    targets = []
    for row in rows:
        target = _target(row)
        if target is None:
            continue
        samples = row['samples']
        symbol = target['symbol'].split('(', 1)[0]
        if _WAIT.search(symbol):
            wait_samples += samples
            continue
        share = samples / total
        if (total >= _MIN_PHASE_SAMPLES and samples >= _MIN_HOTSPOT_SAMPLES
                and share >= _MIN_HOTSPOT_SHARE and not _RUNTIME.match(target['module'])):
            targets.append(dict(target, workload=workload, phase=phase, samples=samples, share=round(share, 4),
                                estimated_cpu_ms=round(samples * interval / 1000, 3)))
    summary['wait_share'] = round(wait_samples / total, 4)
    return summary, targets


def analyze(samples, cpu_profile):
    """Build a compact profile of verified, repeated workload observations."""
    cpu_status = cpu_profile.get('status') if isinstance(cpu_profile, dict) else None
    interval = cpu_profile.get('interval_us') if isinstance(cpu_profile, dict) else None
    cpu_usable = (isinstance(cpu_profile, dict) and cpu_profile.get('schema') == CPU_SCHEMA
                  and cpu_status in ('measured', 'insufficient') and type(interval) is int
                  and 1 <= interval <= 1_000_000 and isinstance(cpu_profile.get('workloads'), dict))
    workloads, targets = {}, []
    for workload, values in samples.items():
        row = _native_stage(values)
        _client_clocks(row, values)
        if cpu_usable:
            sampled = cpu_profile['workloads'].get(workload)
            phases = sampled.get('phases') if isinstance(sampled, dict) else None
            if isinstance(phases, dict):
                row['cpu'] = {}
                for phase in _PHASES:
                    summary, candidates = _cpu_phase(phases.get(phase), interval, workload, phase)
                    if summary is not None:
                        row['cpu'][phase] = summary
                    if cpu_status == 'measured':
                        targets.extend(candidates)
        workloads[workload] = row
    # Present each workload's best available sample before a second from any
    # workload. A long-running request should not erase a short request's hotspot.
    counts = Counter()
    ranked = sorted(targets, key=lambda t: (-t['samples'], -t['share'], t['workload'],
                                             t['phase'], t['symbol'], t.get('file', ''), t.get('line', 0)))
    selected = []
    for candidate in ranked:
        key = candidate['workload']
        counts[key] += 1
        selected.append((counts[key], candidate))
    selected.sort(key=lambda item: item[0])
    limits = [
        'Prefill and decode shares use native engine timers. Client first-token and token-stream clocks overlap those timers.',
        'No GPU kernel, off-CPU or transport time is attributed. CPU sample estimates may exceed wall time across threads.',
    ]
    if cpu_usable:
        limits.append('Wait share is a lower bound from resolved on-CPU wait symbols. Hotspot counts cover a function and source file.')
    if not targets:
        limits.append('No resolved non-wait CPU hotspot met the sample threshold.')
    if cpu_usable and cpu_status == 'measured' and targets:
        status = 'cpu-hotspots'
    else:
        status = 'stage-timing' if any(row['primary'] != 'unattributed' for row in workloads.values()) else 'unavailable'
    return dict(schema=SCHEMA, status=status, workloads=workloads,
                targets=[row for _, row in selected[:MAX_TARGETS]], limits=limits)

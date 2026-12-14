"""Bounded Nsight SQLite analysis. Only the profiled process and decode window count."""
from bisect import bisect_right
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path
import re
import sqlite3
import time

MAX_EVENTS = 500_000
MARKER = 'factory_decode_step'


def anchor():
    before = time.monotonic_ns()
    wall = time.time_ns()
    after = time.monotonic_ns()
    return wall, (before + after) // 2


def window(epoch, first, last):
    elapsed = last[1] - first[1]
    drift = abs(last[0] - first[0] - elapsed)
    if elapsed <= 0 or first[0] < epoch or drift > min(1_000_000, elapsed // 20):
        raise ValueError('unaligned_decode_clock')
    start = first[0] - epoch
    return start, start + elapsed


def _union(rows):
    merged = []
    for left, right in sorted(rows):
        if right <= left:
            continue
        if merged and merged[-1][1] >= left:
            merged[-1] = (merged[-1][0], max(merged[-1][1], right))
        else:
            merged.append((left, right))
    return merged


def _span(rows):
    return sum(right - left for left, right in _union(rows))


def _bounded(cursor):
    for n, row in enumerate(cursor):
        if n >= MAX_EVENTS:
            raise ValueError('trace_event_limit')
        yield row


def analyze(path, first, last, steps, *, deadline=None):
    if type(steps) is not int or not 1 <= steps <= 256:
        raise ValueError('invalid_decode_steps')
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
        db.execute('PRAGMA trusted_schema=OFF')
        if deadline is not None:
            db.set_progress_handler(lambda: time.monotonic() > deadline, 20000)
        row = db.execute('SELECT utcEpochNs FROM TARGET_INFO_SESSION_START_TIME').fetchone()
        if not row or type(row[0]) is not int:
            raise ValueError('missing_session_clock')
        lo, hi = window(row[0], first, last)
        data = _analyze(db, lo, hi, steps)
        data['window'] = dict(source='client_first_last_token_estimate', start_ns=lo, end_ns=hi,
                              realtime_ns=first[0], monotonic_ns=first[1],
                              clock_drift_ns=abs(last[0] - first[0] - (hi - lo)))
        return data


def _counter_range(db, lo, hi, pid, device, steps, intervals):
    """NVTX push/pop is per host thread. Select a complete, interior step following warm-up."""
    from .kernel_profile import digest
    try:
        markers = list(_bounded(db.execute("""
            SELECT n.start,n.end FROM NVTX_EVENTS n LEFT JOIN StringIds s ON n.textId=s.id
            WHERE n.eventType=59 AND coalesce(n.text,s.value)=? AND (n.globalTid >> 24)=(? >> 24)
            ORDER BY n.start""", (MARKER, pid))))
    except sqlite3.OperationalError:
        return None
    if (not markers or any(not end or end <= start for start, end in markers)
            or any(a[1] > b[0] for a, b in zip(markers, markers[1:]))):
        return None
    inside = [(i, start, end) for i, (start, end) in enumerate(markers, 1) if lo <= start < end <= hi]
    if len(inside) != steps or inside[0][0] < 2:
        return None
    # The client window can include neighbouring work. Only count kernels inside a marked step.
    ends = [end for _, _, end in inside]
    counts = [0] * steps
    for left, right in intervals:
        index = bisect_right(ends, left)
        if index == steps or right <= inside[index][1]:
            continue
        if left < inside[index][1] or right > ends[index]:
            return None  # A kernel straddles a step boundary.
        counts[index] += 1
    typical, support = Counter(counts).most_common(1)[0]
    if not all(counts) or max(counts) > 20000 or support * 2 <= steps:
        return None
    # Prefer the middle of the decode and keep the original ordinal, including warm-up.
    index = min((i for i, n in enumerate(counts) if n == typical), key=lambda i: abs(i - steps // 2))
    ordinal, start, end = inside[index]
    events = list(_bounded(db.execute("""
        SELECT k.start,k.end,s.value FROM CUPTI_ACTIVITY_KIND_KERNEL k JOIN StringIds s ON k.demangledName=s.id
        WHERE k.globalPid=? AND k.deviceId=? AND k.start<? AND k.end>?""", (pid, device, end, start))))
    if len(events) != typical or any(a < start or b > end for a, b, _ in events):
        return None
    return dict(marker=MARKER, ordinal=ordinal, kernels=len(events), start_ns=start, end_ns=end,
                symbols_sha256=digest(sorted(name for _, _, name in events)))


def _analyze(db, lo, hi, steps):
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    columns = {r[1] for r in db.execute('PRAGMA table_info(CUPTI_ACTIVITY_KIND_KERNEL)')}
    if 'demangledName' not in columns:
        raise ValueError('no_full_kernel_symbols')
    graph = 'k.graphNodeId' if 'graphNodeId' in columns else 'NULL'
    kernels = db.execute(f"""SELECT k.start, k.end, s.value, k.deviceId, k.globalPid, {graph}
        FROM CUPTI_ACTIVITY_KIND_KERNEL k LEFT JOIN StringIds s ON k.demangledName=s.id
        WHERE k.start < ? AND k.end > ?""", (hi, lo))
    intervals, devices = [], set()
    costs = defaultdict(int)
    calls = defaultdict(int)
    graph_nodes = 0
    for start, end, symbol, device, pid, node in _bounded(kernels):
        if not symbol or len(symbol) > 4096 or end <= start:
            raise ValueError('invalid_kernel_event')
        devices.add((device, pid))
        start, end = max(lo, start), min(hi, end)
        intervals.append((start, end))
        costs[symbol] += end - start
        calls[symbol] += 1
        graph_nodes += bool(node)
    if not intervals:
        raise ValueError('empty_decode_window')
    if len(devices) != 1:
        raise ValueError('ambiguous_device_or_process')
    device, pid = devices.pop()
    duration = hi - lo
    top = [dict(name=name, calls_per_tok=calls[name] / steps, total_us=costs[name] / 1e3,
                us_per_tok=costs[name] / (1e3 * steps), pct_of_decode=100 * costs[name] / duration)
           for name in sorted(costs, key=lambda s: (-costs[s], s))[:15]]
    transfers = []
    for table in ('CUPTI_ACTIVITY_KIND_MEMCPY', 'CUPTI_ACTIVITY_KIND_MEMSET'):
        if table in tables:
            rows = db.execute(f'SELECT start,end FROM {table} WHERE deviceId=? AND globalPid=? AND start<? AND end>?',
                              (device, pid, hi, lo))
            transfers.extend((max(lo, a), min(hi, b)) for a, b in _bounded(rows))
    gpu = _union(intervals + transfers)
    launches, syncs = [], []
    replays = captures = 0
    runtime = 'CUPTI_ACTIVITY_KIND_RUNTIME' in tables
    if runtime:
        events = db.execute("""SELECT r.start,r.end,s.value FROM CUPTI_ACTIVITY_KIND_RUNTIME r
            JOIN StringIds s ON s.id=r.nameId WHERE (r.globalTid >> 24) = (? >> 24)
            AND r.start<? AND r.end>? AND r.returnValue=0""", (pid, hi, lo))
        for start, end, name in _bounded(events):
            api = re.sub(r'_v\d+$', '', name)
            interval = max(lo, start), min(hi, end)
            if api.startswith(('cudaLaunchKernel', 'cudaLaunchCooperativeKernel', 'cudaGraphLaunch')):
                launches.append(interval)
                replays += api.startswith('cudaGraphLaunch')
            if 'Synchronize' in api or api in ('cudaMemcpy', 'cudaMemcpy2D', 'cudaMemcpy3D'):
                syncs.append(interval)
            captures += api.startswith('cudaStreamEndCapture')
    if replays and not graph_nodes:
        raise ValueError('graph_nodes_not_expanded')
    per_ms = 1e6 * steps
    # Intersection of launch API time with gaps in measured GPU activity.
    # The remaining gaps are not evidence of launch overhead.
    overlap = _span(gpu + launches) - _span(gpu) if launches else None
    scope = _counter_range(db, lo, hi, pid, device, steps, intervals) if 'NVTX_EVENTS' in tables else None
    return dict(status='completed', source='nsys', granularity='kernel', decode_steps=steps,
                counter_range=scope,
                decode_wall_ms_per_tok=duration / per_ms, gpu_busy_ms_per_tok=_span(gpu) / per_ms,
                kernel_busy_ms_per_tok=_span(intervals) / per_ms, copy_ms_per_tok=_span(transfers) / per_ms,
                gpu_gap_ms_per_tok=(duration - _span(gpu)) / per_ms,
                host_sync_ms_per_tok=_span(syncs) / per_ms if runtime else None,
                launch_overhead_ms=overlap / per_ms if overlap is not None else None,
                launch_boundary='launch_api_outside_traced_gpu_activity_per_token',
                kernels_per_tok=len(intervals) / steps,
                launches_per_tok=len(launches) / steps if launches else None,
                cuda_graph=dict(replay='observed' if replays or graph_nodes else 'unknown',
                                capture='observed' if captures else 'unknown',
                                graph_launches_per_tok=replays / steps if runtime else None,
                                nodes=graph_nodes if 'graphNodeId' in columns else None),
                top_kernels=top)

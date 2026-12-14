"""Bounded Nsight SQLite analysis. Only the profiled process and decode window count."""
from collections import defaultdict
from contextlib import closing
from pathlib import Path
import re
import sqlite3
import time

MAX_EVENTS = 500_000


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
    pids = {pid for _, pid in devices}
    if len(pids) != 1:
        raise ValueError('ambiguous CUDA process')
    pid, = pids
    duration = hi - lo
    kernels_before, = db.execute(
        'SELECT count(*) FROM CUPTI_ACTIVITY_KIND_KERNEL WHERE globalPid=? AND start<?', (pid, lo)
    ).fetchone()
    top = [dict(name=name, calls_per_tok=calls[name] / steps, total_us=costs[name] / 1e3,
                us_per_tok=costs[name] / (1e3 * steps), pct_of_decode=100 * costs[name] / duration)
           for name in sorted(costs, key=lambda s: (-costs[s], s))]
    transfers = []
    for table in ('CUPTI_ACTIVITY_KIND_MEMCPY', 'CUPTI_ACTIVITY_KIND_MEMSET'):
        if table in tables:
            rows = db.execute(f'SELECT start,end,deviceId FROM {table} WHERE globalPid=? AND start<? AND end>?',
                              (pid, hi, lo))
            transfers.extend((max(lo, a), min(hi, b)) for a, b, device in _bounded(rows)
                             if (device, pid) in devices)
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
    return dict(status='completed', source='nsys', granularity='kernel', decode_steps=steps,
                decode_wall_ms_per_tok=duration / per_ms, gpu_busy_ms_per_tok=_span(gpu) / per_ms,
                device_count=len(devices), kernels_before_decode=kernels_before,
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


def _stream(endpoint, payload, timeout):
    import json
    import urllib.request

    http = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(
        endpoint + '/completion',
        data=json.dumps(dict(payload, stream=True, return_tokens=True)).encode(),
        headers={'Content-Type': 'application/json'},
    )
    clocks = []
    deadline = time.monotonic() + timeout
    with http.open(request, timeout=timeout) as reply:
        for raw in reply:
            if time.monotonic() >= deadline:
                raise TimeoutError('decode capture deadline')
            if not raw.startswith(b'data: '):
                continue
            body = json.loads(raw[6:])
            if body.get('stop') is True:
                if body.get('truncated') or len(clocks) < 2:
                    raise ValueError('no complete incremental decode window')
                return clocks[0], clocks[-1], len(clocks) - 1
            if tokens := body.get('tokens'):
                if len(tokens) != 1 or len(clocks) >= payload['n_predict']:
                    raise ValueError('ambiguous incremental decode window')
                clocks.append(anchor())
    raise ValueError('incomplete decode stream')


def replay(command, env, port, payload, directory, *, prefix=(), profiler=False):
    """Run one diagnostic request in a reaped subprocess group, under the caller's GPU lease."""
    import json
    import os
    import signal
    import subprocess
    import urllib.request

    host = command[command.index('--host') + 1] if '--host' in command else '127.0.0.1'
    if host not in ('127.0.0.1', '127.0.0.2', '127.0.0.3'):
        raise ValueError('profile replay requires a local loopback binding')
    endpoint = f'http://{host}:{port}'
    http = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    log = directory / 'server.log'
    with log.open('wb') as stream:
        proc = subprocess.Popen([*prefix, *command], env=env, cwd=directory, stdout=stream,
                                stderr=subprocess.STDOUT, start_new_session=True)
        try:
            deadline = time.monotonic() + 90
            while proc.poll() is None and time.monotonic() < deadline:
                try:
                    with http.open(endpoint + '/health', timeout=1) as reply:
                        if json.load(reply).get('status') == 'ok':
                            break
                except OSError:
                    time.sleep(.1)
            else:
                raise RuntimeError('profile replay did not become healthy')
            return _stream(endpoint, payload, 60)
        finally:
            if proc.poll() is None:
                proc.send_signal(signal.SIGINT if profiler else signal.SIGTERM)
                try:
                    proc.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

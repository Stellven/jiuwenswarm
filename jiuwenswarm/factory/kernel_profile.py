"""Tier 3 diagnostics. The host owns the command, GPU lease, binaries and budgets."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import subprocess
import tempfile
import time
import urllib.request

from . import kernel_trace

SCHEMA = 'factory.kernel-profile/1'
EXTENSION = 'factory.kernel-profile'
FILE = 'kernel-profile.json'
MAX_BYTES = 512 * 1024
MAX_TRACE = 1024 ** 3
MAX_DECODE_STEPS = 256
HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))
HEX = re.compile('[a-f0-9]{64}')


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False, ensure_ascii=False,
                                     separators=(',', ':')).encode()).hexdigest()


def file_digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def workload_digest(payload):
    if 'prompt' in payload:
        payload = dict(payload, prompt=hashlib.sha256(payload['prompt'].encode()).hexdigest())
    return digest(payload)


def policy(options):
    """One canonical representation, absent by default. Never accept command lines."""
    if not isinstance(options, dict) or options.keys() - {'profile_tier', 'kernel_profile', 'finalists', 'strict'}:
        raise ValueError('invalid profiling options')
    enabled = options.get('kernel_profile')
    tier = options.get('profile_tier', 'auto' if enabled else 'off')
    count, strict = options.get('finalists', 1), options.get('strict', False)
    if (tier not in ('off', 'tier3a', 'tier3b', 'auto') or type(strict) is not bool
            or type(count) is not int or count not in (1, 3)
            or 'kernel_profile' in options and (type(enabled) is not bool or enabled != (tier != 'off'))):
        raise ValueError('invalid kernel profiling policy')
    return dict(profile_tier=tier, finalists=count, strict=strict) if tier != 'off' else None


def validate_context(context):
    if not isinstance(context, dict) or set(context) != {
            'candidate_id', 'target_profile', 'gpu_uuid', 'executable_sha256', 'model_sha256',
            'workload_sha256', 'launch_sha256', 'parent_sha256'}:
        raise ValueError('missing profile identity')
    for key in ('executable_sha256', 'model_sha256', 'workload_sha256', 'launch_sha256', 'parent_sha256'):
        if not isinstance(context.get(key), str) or not HEX.fullmatch(context[key]):
            raise ValueError(f'invalid profile {key}')
    if (context.get('target_profile') != 'bluezone-sm89'
            or not isinstance(context.get('candidate_id'), str)
            or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.+-]{0,191}', context['candidate_id'])
            or not isinstance(context.get('gpu_uuid'), str)
            or not re.fullmatch(r'GPU-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', context['gpu_uuid'])):
        raise ValueError('invalid profile target or candidate')


def _positive(value):
    return type(value) in (int, float) and 0 < value < math.inf


def validate(doc, expected=None):
    if (not isinstance(doc, dict) or doc.get('schema') != SCHEMA
            or set(doc) != {'schema', 'requested_tier', 'status', 'context', 'tier3a', 'tier3b'}):
        raise ValueError('invalid kernel profile schema')
    if len(json.dumps(doc, allow_nan=False).encode()) > MAX_BYTES:
        raise ValueError('oversize kernel profile')
    validate_context(doc.get('context'))
    if expected is not None and doc['context'] != expected:
        raise ValueError('profile identity mismatch')
    a, b = doc.get('tier3a'), doc.get('tier3b')
    if (doc.get('requested_tier') not in ('auto', 'tier3a', 'tier3b')
            or not isinstance(a, dict) or not isinstance(b, dict)
            or a.get('status') not in ('completed', 'partial', 'unavailable', 'failed')
            or b.get('status') not in ('not_requested', 'unavailable', 'partial', 'failed', 'completed')):
        raise ValueError('invalid profile status')
    rows = a.get('top_kernels')
    if not isinstance(rows, list) or len(rows) > 15:
        raise ValueError('invalid kernel ranking')
    if a['status'] == 'completed':
        steps = a.get('decode_steps')
        if (a.get('source') != 'nsys' or a.get('granularity') != 'kernel' or not rows
                or type(steps) is not int or not 1 <= steps <= MAX_DECODE_STEPS
                or not _positive(a.get('decode_wall_ms_per_tok'))):
            raise ValueError('incomplete kernel timing')
        graph = a.get('cuda_graph')
        if (not isinstance(graph, dict) or any(graph.get(k) not in ('observed', 'unknown')
                                               for k in ('capture', 'replay'))
                or not _positive(a.get('kernels_per_tok'))):
            raise ValueError('invalid graph or kernel evidence')
        previous = math.inf
        seen = set()
        for row in rows:
            if (not isinstance(row, dict) or set(row) != {'name', 'total_us', 'calls_per_tok', 'us_per_tok', 'pct_of_decode'}
                    or not isinstance(row.get('name'), str) or any(ord(c) < 32 for c in row['name'])
                    or not 0 < len(row['name']) <= 4096 or row['name'] in seen
                    or not all(_positive(row.get(k)) for k in ('calls_per_tok', 'total_us', 'us_per_tok', 'pct_of_decode'))
                    or row['total_us'] > previous
                    or not math.isclose(row['us_per_tok'] * steps, row['total_us'], rel_tol=1e-6)
                    or not math.isclose(row['pct_of_decode'], row['us_per_tok'] / (10 * a['decode_wall_ms_per_tok']),
                                        rel_tol=1e-6)):
                raise ValueError('inconsistent kernel timing')
            seen.add(row['name'])
            previous = row['total_us']
        for key in ('launches_per_tok', 'launch_overhead_ms', 'host_sync_ms_per_tok', 'gpu_gap_ms_per_tok'):
            value = a.get(key)
            if value is not None and (type(value) not in (float, int) or value < 0):
                raise ValueError('invalid launch or sync timing')
    elif rows or any(a.get(k) is not None for k in ('launches_per_tok', 'launch_overhead_ms', 'cuda_graph')):
        raise ValueError('non-kernel evidence cannot supply kernels')
    elif a['status'] == 'partial':
        if (a.get('granularity') != 'operator' or a.get('source') != 'cuda_op_timer'
                or not isinstance(a.get('top_ops'), list) or not 1 <= len(a['top_ops']) <= 15
                or type(a.get('decode_steps')) is not int or not 1 <= a['decode_steps'] <= MAX_DECODE_STEPS):
            raise ValueError('invalid operator evidence')
    elif a.get('decode_steps') is not None:
        raise ValueError('unobserved steps')
    from .kernel_counters import validate as validate_counters
    validate_counters(b, a, doc['requested_tier'])
    if doc.get('status') != outcome(a, b, doc['requested_tier']):
        raise ValueError('inconsistent diagnostic status')
    return doc


def outcome(a, b, tier):
    if a['status'] != 'completed':
        return a['status']
    if tier == 'tier3b' and b['status'] != 'completed':
        return 'partial'
    return 'completed'


def read(data, expected=None):
    if len(data) > MAX_BYTES:
        raise ValueError('oversize kernel profile')
    return validate(json.loads(data), expected)


def summary(doc):
    validate(doc)
    a, b = doc['tier3a'], doc['tier3b']
    top = [{**row, 'name': row['name'][:192], 'symbol_sha256': digest(row['name'])}
           for row in a['top_kernels'][:5]]
    return dict(status=doc['status'], context=doc['context'], source=a.get('source'),
                timing_reason=a.get('reason'), counter_reason=b.get('reason'), kernels_per_tok=a.get('kernels_per_tok'),
                top_kernels=top, launch_overhead_ms=a.get('launch_overhead_ms'),
                launches_per_tok=a.get('launches_per_tok'), cuda_graph=a.get('cuda_graph'),
                counters=b['status'], measured_ai_ratio=b.get('arithmetic_intensity_ratio'),
                achieved_bw_gb_s=b.get('achieved_bw_gb_s'), dram_bytes_read_per_tok=b.get('dram_bytes_read_per_tok'),
                dram_bytes_write_per_tok=b.get('dram_bytes_write_per_tok'), flops_per_tok=b.get('flops_per_tok'))


def tool(name):
    configured = os.environ.get(f'FACTORY_LAB_{name.upper()}_BIN')
    candidate = configured or shutil.which(name)
    if candidate and os.path.isabs(candidate) and Path(candidate).is_file() and os.access(candidate, os.X_OK):
        return candidate
    return None


def _remaining(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError('capture deadline')
    return left


@contextmanager
def server(command, env, endpoint, directory, deadline, *, profiler=False, grouped=False):
    with (directory / 'server.log').open('wb') as log:
        proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                cwd=directory, env=env, start_new_session=not grouped)
        try:
            while proc.poll() is None:
                try:
                    with HTTP.open(endpoint + '/health', timeout=min(1, _remaining(deadline))) as reply:
                        if json.loads(reply.read(4096)).get('status') == 'ok':
                            break
                except OSError:
                    _remaining(deadline)
                time.sleep(.1)
            else:
                raise RuntimeError('profile_server_exit')
            yield
        finally:
            if proc.poll() is None:
                proc.send_signal(signal.SIGINT if profiler else signal.SIGTERM)
                try:
                    proc.wait(timeout=max(.1, min(30, deadline - time.monotonic())))
                except subprocess.TimeoutExpired:
                    if grouped:
                        proc.kill()
                    else:
                        os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()
                    raise TimeoutError('profile_stop_timeout')
            # Reap any server left behind by a failed profiler front end.
            if not grouped:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


def stream(endpoint, payload, deadline):
    req = urllib.request.Request(endpoint + '/completion', json.dumps(
        dict(payload, stream=True, return_tokens=True)).encode(), {'Content-Type': 'application/json'})
    tokens, clocks = [], []
    with HTTP.open(req, timeout=min(45, _remaining(deadline))) as response:
        for line in response:
            _remaining(deadline)
            if not line.startswith(b'data: '):
                continue
            event = json.loads(line[6:])
            ids = event.get('tokens') or []
            if event.get('stop') is True:
                if event.get('truncated'):
                    raise ValueError('profile_context_truncated')
                break
            if ids:
                if len(ids) != 1 or type(ids[0]) is not int or len(tokens) >= payload['n_predict']:
                    raise ValueError('ambiguous_stream_token')
                clocks.append(kernel_trace.anchor())
                tokens.extend(ids)
        else:
            raise ValueError('incomplete_token_stream')
    if len(tokens) < 2:
        raise ValueError('no_decode')
    return tokens, clocks


def _timing(command, env, endpoint, payload, expected, root, nsys, deadline):
    base = root / 'capture'
    prefix = [nsys, 'profile', '--sample=none', '--cpuctxsw=none', '--trace=cuda,nvtx',
              '--cuda-graph-trace=node', '-o', str(base)] if nsys else []
    if not nsys:
        env = dict(env, LLAMA_CUDA_OP_PROFILE='1')
    with server([*prefix, *command], env, endpoint, root, deadline, profiler=bool(nsys)):
        if nsys:
            stream(endpoint, dict(payload, n_predict=8), deadline)
        tokens, clocks = stream(endpoint, payload, deadline)
    if expected is not None and tokens != expected[:payload['n_predict']]:
        raise ValueError('profile_token_mismatch')
    if not nsys:
        from .capability_capsules.cuda_op_timer.run import parse
        with (root / 'server.log').open('rb') as log:
            text = log.read(4 * 1024 * 1024).decode(errors='replace')
        if 'LLAMA_CUDA_OP_PROFILE ' not in text:
            return dict(status='unavailable', reason='no_nsys_or_operator_hook', top_kernels=[])
        ops = parse(text, 15)
        if ops['decode_steps'] != len(tokens) - 1:
            raise ValueError('operator_step_mismatch')
        return dict(status='partial', source='cuda_op_timer', granularity='operator',
                    decode_steps=ops['decode_steps'], top_ops=ops['top_ops'], top_kernels=[])
    report = base.with_suffix('.nsys-rep')
    database = base.with_suffix('.sqlite')
    if not 0 < report.stat().st_size <= MAX_TRACE:
        raise ValueError('invalid_trace_size')
    subprocess.run([nsys, 'export', '--type=sqlite', '-o', str(database), str(report)],
                   timeout=_remaining(deadline), check=True, env=env, cwd=root,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if database.stat().st_size > MAX_TRACE:
        raise ValueError('oversize_database')
    timing = kernel_trace.analyze(database, clocks[0], clocks[-1], len(tokens) - 1, deadline=deadline)
    timing.update(trace_sha256=file_digest(report), token_sha256=digest(tokens), generated_tokens=len(tokens))
    return timing


def collect(context, tier, command, env, endpoint, payload, expected=None, *, workspace=None, timeout=180):
    """Caller holds the physical device lease. Never use timing from this pass for scoring."""
    validate_context(context)
    if (tier not in ('tier3a', 'tier3b', 'auto') or env.get('CUDA_VISIBLE_DEVICES') != context['gpu_uuid']
            or file_digest(command[0]) != context['executable_sha256'] or workload_digest(payload) != context['workload_sha256']
            or not re.fullmatch(r'http://127\.0\.0\.[12]:[0-9]{1,5}', endpoint)):
        raise ValueError('unbound diagnostic launch')
    count = payload.get('n_predict')
    if type(count) is not int or count < 2:
        raise ValueError('diagnostics require at least two output tokens')
    request = dict(payload, n_predict=min(count, 33))
    nsys = tool('nsys')
    env = dict(env, FACTORY_PROFILE_DECODE_MARKERS='1' if tier != 'tier3a' else '0')
    with tempfile.TemporaryDirectory(dir=workspace, prefix='tier3-') as scratch:
        root = Path(scratch).resolve()
        try:
            a = _timing(command, env, endpoint, request, expected, root, nsys, time.monotonic() + timeout)
        except (subprocess.TimeoutExpired, TimeoutError):
            a = dict(status='failed', reason='capture_timeout', top_kernels=[])
        except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError, KeyError, TypeError) as exc:
            reason = str(exc) if re.fullmatch('[a-z_]{1,64}', str(exc)) else 'capture_failed'
            a = dict(status='failed', reason=reason, top_kernels=[])
        if tier == 'tier3a':
            b = dict(status='not_requested')
        elif a['status'] != 'completed':
            b = dict(status='unavailable', reason='no_kernel_timeline')
        else:
            from . import kernel_counters
            b = kernel_counters.collect(a, command, env, endpoint, request, root, timeout)
    return validate(dict(schema=SCHEMA, context=context, requested_tier=tier, tier3a=a, tier3b=b,
                         status=outcome(a, b, tier)), context)

"""Recompute resident decode screening results from the driver's complete NDJSON log."""
import math
from statistics import fmean

from .evidence_digest import strict_json
from .release import digest_of

ORDER = ('standard', 'flash', 'flash', 'standard')
MAX_BYTES = 2 << 20
_VISIT_FIELDS = {'event', 'pid', 'context', 'variant', 'iteration', 'prompt_tokens', 'tokens', 'decode_ms',
                 'attention_ops', 'flash_ops', 'reset', 'graph'}


class RejectedComparison(ValueError):
    """A complete trace failed an output or timing check. Its timings are diagnostic only."""

    def __init__(self, diagnostics):
        self.diagnostics = diagnostics
        failures = diagnostics['rejections']
        detail = ', '.join(f"{key} ({', '.join(reasons)})" for key, reasons in failures.items())
        super().__init__('Resident comparison rejected: ' + detail)


def _require(condition, reason):
    if not condition:
        raise ValueError('Resident comparison: ' + reason)


def _positive(value):
    return type(value) in (float, int) and value > 0 and math.isfinite(value)


def _process(raw, count, gpu_uuid):
    lines = raw.splitlines()
    _require(len(lines) == count + 2, 'incomplete or extra events')
    rows = [strict_json(line) for line in lines]
    load, done = rows[0], rows[-1]
    _require(all(isinstance(row, dict) and type(row.get('pid')) is int
                 and row['pid'] == load['pid'] > 0 for row in rows), 'unexpected process')
    _require(load.keys() == {'event', 'pid', 'gpu_uuid', 'load_ms'} and load['event'] == 'load'
             and load['gpu_uuid'] == gpu_uuid and _positive(load['load_ms']), 'invalid model load')
    _require(done.keys() == {'event', 'pid', 'visits', 'model_loads', 'warmup_ms', 'total_ms'}
             and done['event'] == 'done'
             and type(done['model_loads']) is int and done['model_loads'] == 1
             and type(done['visits']) is int and done['visits'] == count
             and _positive(done['total_ms']), 'invalid completion')
    visits = rows[1:-1]
    durations = [load['load_ms']]
    for index, row in enumerate(visits, 1):
        _require(row.keys() == _VISIT_FIELDS and row['event'] == 'visit'
                 and type(row['iteration']) is int and row['iteration'] == index, 'unexpected visit or order')
        samples = row['decode_ms']
        _require(isinstance(samples, list) and all(_positive(ms) for ms in samples), 'invalid decode timing')
        durations.append(math.fsum(samples))
    # Charge the disposable context for each exercised kernel to elapsed time, never to decode samples.
    warmup = done['warmup_ms']
    _require(isinstance(warmup, dict) and warmup.keys() == {visit['variant'] for visit in visits}
             and all(_positive(ms) for ms in warmup.values()), 'invalid per-variant warmup')
    warmup_ms = math.fsum(warmup.values())
    durations.append(warmup_ms)
    _require(done['total_ms'] >= math.fsum(durations), 'experiment duration shorter than observed work')
    return visits, load['pid'], load['load_ms'], warmup_ms, done['total_ms']


def _visit(row, context, variant):
    _require(row['context'] == context['id'] and row['variant'] == variant, 'unexpected context or variant')
    _require(row['reset'] == 'new_context' and row['graph'] == 'rebuilt', 'state isolation not observed')
    n = context['n_predict']
    prompt, tokens, samples = row['prompt_tokens'], row['tokens'], row['decode_ms']
    _require(type(prompt) is int and 0 < prompt <= context['n_ctx'] - (n - 1), 'invalid prompt length')
    _require(isinstance(tokens, list) and len(tokens) == n and all(
        type(token) is int and 0 <= token < 2**31 for token in tokens), 'invalid greedy output')
    _require(len(samples) == n - 1, 'invalid decode sample count')
    active, inactive = row['attention_ops'], row['flash_ops']
    if variant == 'flash':
        active, inactive = inactive, active
    _require(type(active) is int and active > 0 and active % (n - 1) == 0
             and type(inactive) is int and inactive == 0, 'attention switch not observed on GPU')
    return active // (n - 1)


def _summary(visits, n_samples):
    mean = fmean(visits)
    variation = (max(visits) - min(visits)) / mean
    return dict(visits=len(visits), samples=n_samples * len(visits), mean_ms_per_token=mean, variation=variation)


def _summarize(visits, contexts, rounds, limit):
    results, rejections = {}, {}
    layers = None
    ordered = iter(visits)
    for context in contexts:
        key, n, window = context['id'], context['n_predict'], context['n_ctx']
        _require(isinstance(key, str) and key and key not in results and type(n) is int and 2 <= n <= 128
                 and type(window) is int and 32 <= window <= 8192, 'invalid context')
        means = {'standard': [], 'flash': []}
        control = None
        mismatches = set()
        for variant in ORDER * rounds:
            visit = next(ordered)
            observed = _visit(visit, context, variant)
            # Both CUDA implementations must visit the same layers on every token.
            if layers is None:
                layers = observed
            _require(layers == observed, 'inconsistent attention layer count')
            if control is None:
                control = visit
            _require(visit['prompt_tokens'] == control['prompt_tokens'], 'prompt length differs from control')
            if visit['tokens'] != control['tokens']:
                mismatches.add(variant)
            means[variant].append(fmean(visit['decode_ms']))
        stats = {arm: _summary(values, n - 1) for arm, values in means.items()}
        speedup = stats['standard']['mean_ms_per_token'] / stats['flash']['mean_ms_per_token']
        _require(_positive(speedup), 'invalid timing ratio')
        reasons = [arm + '_output_mismatch' for arm in sorted(mismatches)]
        reasons.extend(arm + '_unstable_timing' for arm, values in stats.items() if values['variation'] > limit)
        result = dict(prompt_tokens=control['prompt_tokens'], **stats)
        result['baseline_tokens_sha256' if mismatches else 'tokens_sha256'] = digest_of(control['tokens'])
        if reasons:
            rejections[key] = reasons
        else:
            result['speedup'] = speedup
        results[key] = result
    return results, rejections


def _replay(runs, plan, *, isolated):
    try:
        rounds, contexts, limit = plan['rounds'], plan['contexts'], plan['max_variation']
        _require(type(rounds) is int and 1 <= rounds <= 10 and isinstance(contexts, list) and 1 <= len(contexts) <= 8
                 and _positive(limit) and limit <= 1, 'invalid measurement policy')
        count = rounds * len(ORDER) * len(contexts)
        _require(isinstance(runs, list) and len(runs) == (count if isolated else 1)
                 and all(isinstance(raw, bytes) and raw for raw in runs)
                 and sum(map(len, runs)) <= MAX_BYTES, 'missing or oversized event log')
        events, pids, loads, warmups, totals = [], [], [], [], []
        for raw in runs:
            visits, pid, load_ms, warmup_ms, total_ms = _process(raw, 1 if isolated else count, plan['gpu_uuid'])
            events.extend(visits)
            pids.append(pid)
            loads.append(load_ms)
            warmups.append(warmup_ms)
            totals.append(total_ms)
        identity = dict(mode='isolated', pids=pids) if isolated else dict(mode='resident', pid=pids[0])
        contexts, rejections = _summarize(events, contexts, rounds, limit)
        result = dict(**identity, gpu_uuid=plan['gpu_uuid'], model_loads=len(runs),
                      load_ms=math.fsum(loads), warmup_ms=math.fsum(warmups), total_ms=math.fsum(totals),
                      order=[row['variant'] for row in events], contexts=contexts)
        # Wait until every event is structurally verified before exposing even diagnostic timings.
        if rejections:
            raise RejectedComparison(dict(result, rejections=rejections))
        return result
    except (KeyError, TypeError, ArithmeticError, RecursionError) as exc:
        raise ValueError('Malformed resident comparison evidence or plan') from exc


def replay(raw: bytes, plan: dict) -> dict:
    """Verify one process reused its model across every measured visit."""
    return _replay([raw], plan, isolated=False)


def replay_isolated(raw_runs: list[bytes], plan: dict) -> dict:
    """Verify a load-per-visit screening control with identical ABBA and stability checks."""
    return _replay(raw_runs, plan, isolated=True)

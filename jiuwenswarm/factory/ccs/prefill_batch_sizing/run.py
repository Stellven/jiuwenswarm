"""CC v2 native entry of engine.size_prefill_batch: one JSON packet on stdin, one JSON result on stdout.

plan    pick the server's logical/physical batch (-b/-ub) so each expected prompt is prefilled in as few
        micro-batches as the device memory budget allows. With CPU-resident (mmap, --cpu-moe) experts every
        micro-batch streams the routed expert weights again, so prefill time grows with the micro-batch
        count, not with the token count.
verify  check one capped server load (its log) and lab rows of the same requests at the default and the
        planned batch: the batch was applied, every planned prompt fits one micro-batch, the measured device
        buffers fit the budget, and the greedy outputs agree (byte-identical, or a long common prefix when a
        different batch split changes the float summation order).
fill    (plan input fill_moe_cache_headroom_mib) after the batch is chosen, give the rest of the device budget to
        the MoE expert cache: --moe-cache-mib = budget - headroom - (model + KV + compute at the planned batch),
        in whole GiB. Unified memory left idle under the budget is expert bytes streamed from disk again; verify
        then checks the server sized its cache to the plan.
Reads files only; starts nothing.
"""
import json
import math
import os
import re
import sys
from hashlib import sha256
from pathlib import Path

from jiuwenswarm.factory.store import FactoryError, Store

STATIC, NATIVE, RUNTIME = 'fixture', 'native CC execution', 'runtime acceptance'
ORDER = (STATIC, NATIVE, 'compile', RUNTIME)
MIN_UBATCH = 512
RESIZABLE_BUFFERS = ('kv', 'compute', 'host_compute')


def check(name, status, detail, stage):
    return dict(name=name, status=status, detail=detail, stage=stage)


def result(checks, need=None, **extra):
    failed = [c for c in checks if c['status'] == 'fail']
    reached = None
    for stage in ORDER:
        mine = [c for c in checks if c['stage'] == stage]
        if any(c['status'] in ('fail', 'skipped') for c in mine):
            break
        if any(c['status'] == 'pass' for c in mine):
            reached = stage
    why = [f"{c['name']}: {c['detail']}" for c in failed]
    if need and (reached is None or ORDER.index(reached) < ORDER.index(need)):
        why.append(f'stage {need} not reached (reached {reached})')
    return dict(done=bool(checks) and not why, checks=checks, stage_reached=reached, not_done_because=why, **extra)


# ---- the server log ------------------------------------------------------------------------
MIB = r'\s*([0-9.]+) MiB'


def parse_log(text):
    """The numbers a llama-server load prints at -lv 4 (stock 9048bad8 wording)."""
    def first(pattern, cast=int):
        m = re.search(pattern, text)
        return cast(m.group(1)) if m else None
    device = {}
    for name, pattern in (('model', r'CUDA0 model buffer size =' + MIB), ('kv', r'CUDA0 KV buffer size =' + MIB),
                          ('moe_cache', r'CUDA0 MoE cache size =' + MIB), ('compute', r'CUDA0 compute buffer size =' + MIB),
                          ('host_compute', r'CUDA_Host compute buffer size =' + MIB)):
        values = [float(v) for v in re.findall(pattern, text)]
        if values:
            device[name] = round(sum(values), 2)
    return dict(n_ctx=first(r'llama_context: n_ctx\s+= (\d+)'), n_batch=first(r'llama_context: n_batch\s+= (\d+)'),
                n_ubatch=first(r'llama_context: n_ubatch\s+= (\d+)'), device_mib=device,
                mapped_mib=round(sum(float(v) for v in re.findall(r'CPU_Mapped model buffer size =' + MIB, text)), 2))


def _text(value, name):
    if not isinstance(value, str) or not value:
        raise ValueError(f'{name} is a path or the log text')
    path = Path(value)
    return path.read_text(errors='replace') if '\n' not in value and path.is_file() else value


def _prompts(inputs):
    sizes = inputs['prompt_tokens']
    if not isinstance(sizes, list) or not sizes or not all(type(s) is int and s > 0 for s in sizes):
        raise ValueError('prompt_tokens is a nonempty list of positive token counts')
    return sorted(set(sizes))


def _budget(inputs):
    budget = inputs['device_budget_mib']
    if not isinstance(budget, (int, float)) or budget <= 0:
        raise ValueError('device_budget_mib is a positive number')
    return float(budget)


# ---- plan ------------------------------------------------------------------------------------
def estimate(base, ubatch):
    """Legacy estimate with fixed measured model, cache and KV and linearly scaled compute."""
    d, scale = base['device_mib'], ubatch / base['n_ubatch']
    fixed = d.get('model', 0) + d.get('moe_cache', 0) + d.get('kv', 0)
    scaled = sum(d.get(k, 0) for k in ('compute', 'host_compute')) * max(1.0, scale)
    return round(fixed + scaled, 1)


def _log_evidence(value, name):
    if not isinstance(value, str) or not value:
        raise ValueError(f'{name} is a path or the log text')
    if '\n' in value:
        raw, source = value.encode('utf-8'), {'source': 'inline text'}
    else:
        path = Path(value)
        raw, source = path.read_bytes(), {'path': str(path.resolve())}
    return raw.decode('utf-8', errors='replace'), dict(source, sha256=sha256(raw).hexdigest())


def _reference_layout(log, parsed, name):
    def field(pattern):
        matches = re.findall(pattern, log)
        if len(matches) != 1:
            raise ValueError(f'{name} must contain one load with complete layout metadata: {pattern}')
        return matches[0]

    architecture = {key: field(rf'print_info: {key}\s+= ([^\r\n]+)') for key in
                    ('arch', 'n_layer', 'n_embd', 'n_head', 'n_head_kv', 'n_swa')}
    context = {key: field(rf'llama_context: {key}\s+= ([^\r\n]+)') for key in
               ('n_ctx', 'n_seq_max', 'causal_attn', 'flash_attn', 'kv_unified')}
    kv_layout = re.findall(r'llama_kv_cache: size = [^\r\n]+?,\s*(\d+ layers,\s*\d+/\d+ seqs)\), '
                           r'K \(([^)]+)\):[^\r\n]+?, V \(([^)]+)\):', log)
    graph_ubatch, graph = field(r'sched_reserve: graph \(pp bs=(\d+), (tg bs=[^\r\n]+)')
    device = parsed['device_mib']
    if (not kv_layout or not all(device.get(key, 0) > 0 for key in ('model', 'moe_cache', *RESIZABLE_BUFFERS))
            or int(graph_ubatch) != parsed['n_ubatch']):
        raise ValueError(f'{name} lacks comparable device buffers, KV layout or prefill graph')
    return dict(architecture=architecture, context=context, kv_layout=kv_layout, graph=graph,
                cuda_device=field(r'common_param:\s+- CUDA0\s+: ([^\r\n]+?) \('),
                cuda_build=field(r'system_info: [^\r\n]+?\| CUDA : ([^\r\n]+?) \| CPU :'),
                load_mode=field(r'load_tensors: loading model tensors[^\r\n]+\(load_mode = ([^)]+)\)'),
                offload=field(r'load_tensors: offloaded (\d+/\d+) layers to GPU'),
                flash_attention=field(r'resolve_fused_ops: Flash Attention ([^\r\n]+)'),
                cpu_misses=field(r'CUDA0 MoE cache size = [^\r\n]+?, (\d+)% of the misses on the CPU'))


def _measured_reference(reference, baseline_text, base, baseline_source, n_ctx):
    if not isinstance(reference, dict) or reference.keys() != {'baseline_log', 'candidate_log'}:
        raise ValueError('measured_reference requires baseline_log and candidate_log')
    low_text, low_source = _log_evidence(reference['baseline_log'], 'measured_reference.baseline_log')
    high_text, high_source = _log_evidence(reference['candidate_log'], 'measured_reference.candidate_log')
    low, high = parse_log(low_text), parse_log(high_text)
    layouts = [_reference_layout(log, parsed, name) for log, parsed, name in
               ((baseline_text, base, 'baseline_log'), (low_text, low, 'measured_reference.baseline_log'),
                (high_text, high, 'measured_reference.candidate_log'))]
    if layouts[0] != layouts[1] or layouts[1] != layouts[2] or n_ctx != base['n_ctx']:
        raise ValueError('measured_reference layout or target context differs from the fresh baseline')
    if not base['n_batch'] or (base['n_batch'], base['n_ubatch']) != (low['n_batch'], low['n_ubatch']):
        raise ValueError('measured_reference baseline batch differs from the fresh baseline')
    if not low['n_ubatch'] < high['n_ubatch'] or high['n_batch'] != max(low['n_batch'], high['n_ubatch']):
        raise ValueError('measured_reference candidate must increase ubatch with the planned logical batch')

    def origin(log):
        build = re.findall(r'common_params_print_info: build (\d+ \([^)]+\))', log)
        model = re.findall(r"srv\s+load_model: loading model '([^'\r\n]+)'", log)
        if len(build) != 1 or len(model) != 1:
            raise ValueError('measured_reference requires each log to identify its build and model')
        return dict(build=build[0], model=model[0])

    low_origin, high_origin = origin(low_text), origin(high_text)
    if (low_origin != high_origin or '(unknown)' in low_origin['build'] or low['mapped_mib'] != high['mapped_mib']
            or any(low['device_mib'][k] != high['device_mib'][k] for k in ('model', 'moe_cache'))):
        raise ValueError('measured_reference pair must use the same identifiable build, model and cache size')
    if any(base['device_mib'][k] != low['device_mib'][k] for k in ('model', *RESIZABLE_BUFFERS)):
        raise ValueError('measured_reference baseline model, KV or compute MiB differs from the fresh baseline')

    delta = {k: round(high['device_mib'][k] - low['device_mib'][k], 2) for k in RESIZABLE_BUFFERS}
    return dict(fresh_baseline=dict(baseline_source, **origin(baseline_text), **base),
                baseline=dict(low_source, **low_origin, **low), candidate=dict(high_source, **high_origin, **high),
                delta_mib=delta)


def _headroom(inputs, key='fill_moe_cache_headroom_mib'):
    value = inputs.get(key)
    if value is None:
        return None
    if type(value) is not int or value < 0:
        raise ValueError(f'{key} is a non-negative integer (MiB)')
    return value


def plan(inputs):
    reference, baseline_source = None, None
    if 'measured_reference' in inputs:
        baseline_text, baseline_source = _log_evidence(inputs['baseline_log'], 'baseline_log')
    else:
        baseline_text = _text(inputs['baseline_log'], 'baseline_log')
    base = parse_log(baseline_text)
    if not all(base[k] for k in ('n_ctx', 'n_batch', 'n_ubatch')) or not {'model', 'kv', 'compute'} <= base['device_mib'].keys():
        raise ValueError('baseline_log lacks context, batch or model/KV/compute buffers (run the server at -lv 4)')
    prompts, budget = _prompts(inputs), _budget(inputs)
    n_ctx = inputs.get('n_ctx') or base['n_ctx']
    # KV and the attention part of the compute buffer grow with the context; a log at a smaller context cannot
    # bound them. The estimate is only trusted from a baseline at (at least) the target context.
    ctx_ok = not base['n_ctx'] or n_ctx <= base['n_ctx']
    if baseline_source is not None:
        reference = _measured_reference(inputs['measured_reference'], baseline_text, base, baseline_source, n_ctx)
    want = min(n_ctx, 2 ** math.ceil(math.log2(max(prompts))))
    ubatch, tried = max(want, MIN_UBATCH), []
    while True:
        measured = reference is not None and ubatch == reference['candidate']['n_ubatch']
        need = (round(sum(base['device_mib'].values()) + sum(reference['delta_mib'].values()), 1)
                if measured else estimate(base, ubatch))
        tried.append(dict(ubatch=ubatch, estimate_mib=need, fits=need <= budget,
                          **({'estimate_method': 'measured_reference' if measured else 'linear'} if reference else {})))
        if need <= budget or ubatch <= MIN_UBATCH:
            break
        ubatch //= 2
    fits = tried[-1]['fits']
    headroom, cache = _headroom(inputs), None
    if headroom is not None and fits:
        others = tried[-1]['estimate_mib'] - base['device_mib'].get('moe_cache', 0)
        cache = int((budget - headroom - others) // 1024) * 1024
        cache = max(cache, int(base['device_mib'].get('moe_cache', 0) // 1024) * 1024)
        tried[-1]['estimate_mib'] = round(others + cache, 1)
    batch = max(ubatch, base['n_batch'] or 0)
    passes = {str(p): dict(before=math.ceil(p / base['n_ubatch']), after=math.ceil(p / ubatch)) for p in prompts}
    args = ['-b', str(batch), '-ub', str(ubatch)] + (['--moe-cache-mib', str(cache)] if cache else [])
    doc = dict(format='factory.prefill-batch-plan/1', batch=batch, ubatch=ubatch, args=args,
               reference=dict(n_ubatch=base['n_ubatch'], n_batch=base['n_batch'], n_ctx=n_ctx, device_mib=base['device_mib']),
               device_budget_mib=budget, estimate_mib=tried[-1]['estimate_mib'], tried=tried, prompt_tokens=prompts,
               micro_batches=passes, fits=fits,
               **({'measured_reference': reference} if reference else {}),
               **(dict(moe_cache_mib=cache, headroom_mib=headroom,
                       moe_cache_from_mib=base['device_mib'].get('moe_cache', 0)) if cache else {}),
               rationale=(f'Each prefill micro-batch streams the CPU-resident experts again; ubatch {ubatch} prefills '
                          + ', '.join(f'{p} tokens in {v["after"]} (was {v["before"]})' for p, v in passes.items())
                          + f' micro-batch(es); estimated device {tried[-1]["estimate_mib"]:.0f} MiB of {budget:.0f}.'
                          + (f' The rest of the budget less {headroom} MiB headroom goes to the MoE cache: {cache} MiB '
                             f'(was {base["device_mib"].get("moe_cache", 0):.0f}).' if cache else '')))
    checks = [check('baseline_log', 'pass', f"ubatch {base['n_ubatch']}, device {sum(base['device_mib'].values()):.0f} MiB", NATIVE),
              check('baseline_context', 'pass' if ctx_ok else 'fail',
                    f"baseline n_ctx {base['n_ctx']}, target {n_ctx}" + ('' if ctx_ok else ': load the baseline at the target context'), NATIVE),
              *([check('measured_reference', 'pass',
                       f"matched load layout; KV and compute deltas (MiB): {json.dumps(reference['delta_mib'])}; "
                       f"selected estimate: {tried[-1]['estimate_method']}", NATIVE)] if reference else []),
              check('fits_budget', 'pass' if fits else 'fail',
                    f"{tried[-1]['estimate_mib']:.0f} MiB estimated vs {budget:.0f} MiB budget at ubatch {ubatch}", NATIVE),
              *([check('moe_cache_filled', 'pass' if cache else 'fail',
                       f"--moe-cache-mib {cache}, estimate {tried[-1]['estimate_mib']:.0f} MiB with {headroom} MiB headroom"
                       if cache else 'no room: the batch does not fit the budget', NATIVE)] if headroom is not None else []),
              check('fewer_micro_batches', 'pass' if any(v['after'] < v['before'] for v in passes.values()) else 'info',
                    json.dumps(passes), NATIVE)]
    if inputs.get('plan_out'):
        Path(inputs['plan_out']).write_text(json.dumps(doc, indent=1))
    return result(checks, plan=doc)


# ---- verify ----------------------------------------------------------------------------------
def _rows(value, name):
    rows = value if isinstance(value, list) else json.loads(_text(value, name))
    if not isinstance(rows, list) or not rows or not all(isinstance(r, dict) and 'request' in r for r in rows):
        raise ValueError(f'{name} is a list of lab rows with request, output_sha256 and text_head')
    return rows


def _prefix(a, b):
    return next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))


def verify(inputs):
    doc = inputs['plan'] if isinstance(inputs['plan'], dict) else json.loads(_text(inputs['plan'], 'plan'))
    budget = _budget(inputs)
    checks = []
    ok_format = doc.get('format') == 'factory.prefill-batch-plan/1' and type(doc.get('ubatch')) is int and type(doc.get('batch')) is int
    checks.append(check('plan_format', 'pass' if ok_format else 'fail', 'factory.prefill-batch-plan/1' if ok_format else 'not a plan', NATIVE))
    if not ok_format:
        return result(checks, RUNTIME)
    prompts = _prompts(inputs) if 'prompt_tokens' in inputs else _prompts(doc)
    args = ['-b', str(doc['batch']), '-ub', str(doc['ubatch'])]
    if 'moe_cache_mib' in doc:
        args.extend(['--moe-cache-mib', str(doc['moe_cache_mib'])])
    estimate = doc.get('estimate_mib')
    applies = (doc.get('args') == args and doc.get('fits') is True
               and type(estimate) in (float, int) and math.isfinite(estimate)
               and 0 < estimate <= doc['device_budget_mib'])
    checks.append(check('plan_arguments', 'pass' if applies else 'fail',
                        f"issued arguments {doc.get('args')}, expected {args}, estimate {estimate}", NATIVE))
    over = [p for p in prompts if p > doc['ubatch']]
    checks.append(check('one_micro_batch', 'pass' if not over else 'fail',
                        f"ubatch {doc['ubatch']} covers {prompts}" if not over else f'prompts {over} still need several micro-batches', NATIVE))
    checks.append(check('batch_covers_ubatch', 'pass' if doc['batch'] >= doc['ubatch'] else 'fail',
                        f"-b {doc['batch']} -ub {doc['ubatch']}", NATIVE))
    log = parse_log(_text(inputs['server_log'], 'server_log'))
    context = doc['reference']['n_ctx']
    checks.append(check('context_applied', 'pass' if type(context) is int and context > 0 and log['n_ctx'] == context else 'fail',
                        f"server n_ctx {log['n_ctx']} vs plan {context}", RUNTIME))
    applied = log['n_ubatch'] == doc['ubatch'] and log['n_batch'] == doc['batch']
    checks.append(check('batch_applied', 'pass' if applied else 'fail',
                        f"server n_batch {log['n_batch']} n_ubatch {log['n_ubatch']} vs plan {doc['batch']}/{doc['ubatch']}", RUNTIME))
    device = sum(log['device_mib'].values())
    required_buffers = {'model', 'kv', 'compute'} | set(doc.get('reference', {}).get('device_mib', {}))
    missing = sorted(required_buffers - log['device_mib'].keys())
    if missing:
        checks.append(check('device_budget', 'fail', f'server_log lacks measured buffers (-lv 4): {missing}', RUNTIME))
    else:
        checks.append(check('device_budget', 'pass' if device <= budget else 'fail',
                            f"{device:.0f} MiB measured ({', '.join(f'{k} {v:.0f}' for k, v in log['device_mib'].items())}) vs {budget:.0f} MiB", RUNTIME))
        planned = doc.get('moe_cache_mib')
        if planned:
            got = log['device_mib'].get('moe_cache', 0)
            # The server rounds the cache down to whole expert slots (61440 MiB asked printed 61425 on Muse).
            checks.append(check('moe_cache_applied', 'pass' if planned - 1024 <= got <= planned else 'fail',
                                f'server MoE cache {got:.0f} MiB vs planned --moe-cache-mib {planned}', RUNTIME))
        headroom = _headroom(inputs)
        if headroom is not None:
            filled = bool(planned) and device + headroom + 2048 >= budget
            checks.append(check('budget_filled', 'pass' if filled else 'fail',
                                f'{device:.0f} MiB used + {headroom} MiB headroom vs {budget:.0f} MiB budget'
                                + ('' if planned else ': the plan does not size the MoE cache')
                                + ('' if filled or not planned else ': the compute estimate was high; plan again with '
                                   "this load's log as baseline_log (compute measured at the planned batch)"), RUNTIME))
        estimate_mib = doc.get('estimate_mib')
        if isinstance(estimate_mib, (int, float)):
            checks.append(check('estimate_safe', 'pass' if device <= estimate_mib * 1.02 else 'fail',
                                f'measured {device:.0f} MiB vs planned estimate {estimate_mib:.0f} MiB', RUNTIME))
    base, cand = _rows(inputs['baseline_rows'], 'baseline_rows'), _rows(inputs['candidate_rows'], 'candidate_rows')
    min_agree = inputs.get('min_agree_chars', 64)
    if type(min_agree) is not int or min_agree <= 0:
        raise ValueError('min_agree_chars must be a positive integer')

    def indexed(rows):
        keyed = {}
        for row in rows:
            repetition = row['repeat'] if 'repeat' in row else row['rep']
            state = row['state']
            if type(repetition) is not int or repetition < 0 or state not in ('cold', 'warm'):
                raise ValueError(f"Invalid state or repetition for {row['request']}")
            key = (row['request'], state, repetition)
            if key in keyed:
                raise ValueError(f'duplicate request and repetition: {key}')
            keyed[key] = row
        return keyed

    base, cand = indexed(base), indexed(cand)
    def tokens(row):
        count = row.get('prompt_tokens', row.get('prompt_n'))
        if type(count) is not int or count <= 0:
            raise ValueError(f"{row['request']}: missing measured prompt token count")
        return count

    sizes = {tokens(row) for row in cand.values()}
    complete = len({k[0] for k in cand}) >= len(prompts) and set(prompts) <= sizes
    checks.append(check('prompt_coverage', 'pass' if complete else 'fail',
                        f'{len({k[0] for k in cand})} requests for prompt sizes {prompts}', RUNTIME))
    by_request = {}
    for request in {key[0] for key in base.keys() | cand.keys()}:
        states = {state for name, state, _ in cand if name == request}
        if states != {'cold', 'warm'}:
            by_request[request] = [(False, 'candidate needs cold and warm repetitions')]
    for key in sorted(base.keys() | cand.keys()):
        b, c = base.get(key), cand.get(key)
        if b is None or c is None:
            ok, detail = False, f'missing baseline or candidate row for {key}'
        elif tokens(b) != tokens(c):
            ok, detail = False, f'baseline and candidate measured different prompt lengths for {key}'
        elif re.fullmatch(r'[a-f0-9]{64}', b.get('output_sha256', '')) and b['output_sha256'] == c.get('output_sha256'):
            ok, detail = True, 'greedy output byte-identical to the default batch'
        else:
            n = _prefix(b.get('text_head', ''), c.get('text_head', ''))
            ok, detail = n >= min_agree, f'outputs agree for the first {n} characters; required {min_agree}'
        by_request.setdefault(key[0], []).append((ok, detail))
    for request, comparisons in by_request.items():
        problems = [detail for ok, detail in comparisons if not ok]
        checks.append(check(f'output_agreement:{request}', 'fail' if problems else 'pass',
                            ', '.join(dict.fromkeys(problems or [detail for _, detail in comparisons])), RUNTIME))
    return result(checks, RUNTIME, measured=dict(device_mib=log['device_mib'], n_batch=log['n_batch'], n_ubatch=log['n_ubatch']))


def launch_options(args):
    from jiuwenswarm.factory.capped_run import SERVER_FLAGS

    options = {}
    pos = 0
    while pos < len(args):
        flag = args[pos]
        size = SERVER_FLAGS[flag]
        if flag in options or pos + size >= len(args):
            raise ValueError(f'Duplicate or incomplete server argument {flag}')
        options[flag] = args[pos + 1:pos + size + 1]
        pos += size + 1
    return options


def verify_capped(inputs):
    task = os.environ['FACTORY_TASK_ID']
    ids = inputs['evidence_ids']
    keys = inputs['attempt_keys']
    if (not isinstance(ids, list) or len(ids) != 2 or len(set(ids)) != 2
            or set(keys) != {'baseline', 'candidate'} or len(set(keys.values())) != 2):
        raise ValueError('Supply distinct baseline and candidate serve observations and attempt keys')
    plan_doc = json.loads(_text(inputs['plan'], 'plan'))
    requests, logs, rows = {}, {}, {}
    with Store(os.environ['FACTORY_HOME']) as host:
        store = host.scoped(task)
        for role, obs_id in zip(('baseline', 'candidate'), ids):
            obs = store.read(task, obs_id)
            doc = obs['values']
            aid = doc['attempt_id']
            attempt = store.read(task, aid)
            req, measured = doc['request'], doc['result']
            if (obs['kind'] != 'capped_run' or obs['host_run']['module'] != 'jiuwenswarm.factory.capped_run'
                    or obs['host_run']['attempt_id'] != aid or doc['format'] != 'factory.capped-run/1'
                    or doc['outcome'] != 'ok' or doc['error'] is not None or doc['recipe'] != 'serve'
                    or req['recipe'] != 'serve' or attempt['request'] != req or attempt['state'] != 'succeeded'
                    or attempt['kind'] != 'model_run' or attempt['idem_key'] != keys[role]
                    or doc['node_id'] != inputs['node_id'] or req['node_id'] != inputs['node_id']
                    or any(req[k] != measured[k] for k in ('model', 'build', 'server_args'))):
                raise ValueError(f'{role} must name its contracted successful host serve attempt')

            def artifact(name):
                key = f'run-{aid[:12]}-{name}'
                if key not in obs['source_artifacts']:
                    raise ValueError(f'{role} observation lacks retained {name}')
                return store.artifact_bytes(task, key)

            requests[role] = req
            logs[role] = artifact('server.log').decode()
            rows[role] = json.loads(artifact('rows.json'))
            expected = {(p['id'], rep) for p in req['prompts'] for rep in range(req['repeat'])}
            if {(r['request'], r['rep']) for r in rows[role]} != expected:
                raise ValueError(f'{role} rows differ from requested repetitions')
            for row in rows[role]:
                row['state'] = 'cold' if row['rep'] == 0 else 'warm'
                if not row['text'].strip() or sha256(row['text'].encode()).hexdigest() != row['output_sha256']:
                    raise ValueError(f'{role} output text differs from its recorded digest')
                row['text_head'] = row['text']
    base, candidate = requests['baseline'], requests['candidate']
    if any(base[key] != candidate[key] for key in ('model', 'build', 'server', 'env', 'prompts', 'repeat')):
        raise ValueError('Baseline and candidate must use the same model, executable, environment and requests')
    baseline = parse_log(logs['baseline'])
    if any(plan_doc['reference'][k] != baseline[k] for k in ('n_batch', 'n_ubatch', 'device_mib')):
        raise ValueError('Plan reference differs from the retained baseline load')
    if 'measured_reference' in plan_doc:
        digest = sha256(logs['baseline'].encode()).hexdigest()
        if plan_doc['measured_reference']['fresh_baseline']['sha256'] != digest:
            raise ValueError('Calibrated plan cites a different fresh baseline log')
    if baseline['n_ctx'] != parse_log(logs['candidate'])['n_ctx']:
        raise ValueError('Baseline and candidate context lengths differ')
    options = launch_options(base['server_args'])
    for flag, field in (('-b', 'n_batch'), ('-ub', 'n_ubatch')):
        if flag in options and options[flag] != [str(baseline[field])]:
            raise ValueError(f'Baseline launch option {flag} differs from the retained log')
    options.update(launch_options(plan_doc['args']))
    if launch_options(candidate['server_args']) != options:
        raise ValueError('Candidate launch arguments differ from the baseline with the planned overrides')
    return verify(dict(inputs, plan=plan_doc, server_log=logs['candidate'],
                       baseline_rows=rows['baseline'], candidate_rows=rows['candidate']))


def main():
    packet = json.load(sys.stdin)
    capability = packet.get('capability')
    handlers = {'plan': plan, 'verify': verify, 'verify_capped': verify_capped}
    if capability not in handlers:
        print(json.dumps({'outcome': 'error', 'error': {'code': 'INVALID_INPUT', 'message': 'Expected plan, verify or verify_capped'}}))
        return
    try:
        outputs = handlers[capability](packet.get('inputs', {}))
    except (KeyError, OSError, TypeError, ValueError, FactoryError) as exc:
        outputs = result([check('input', 'fail', f'{type(exc).__name__}: {exc}', NATIVE)], None if capability == 'plan' else RUNTIME)
    print(json.dumps({'outcome': 'ok', 'outputs': outputs}))


if __name__ == '__main__':
    main()

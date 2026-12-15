"""Manager-owned eligibility and screening receipts for a single Spark decode pair."""
from __future__ import annotations

import hashlib
from pathlib import Path
import re

from . import lab_runner
from .release import digest_of
from .store import FactoryError

EXTENSION = 'factory.resident-comparison'
VERSION = 'llama-flash-v1'
COMPONENT = 'llama.flash_attention'
TARGET = 'spark-gb10'
MEMORY_GUARD_GIB = 8
PAIR = dict(version=VERSION, baseline='standard', candidate='flash')


class Ineligible(FactoryError):
    code = 'RESIDENT_INELIGIBLE'


def _require(condition, reason):
    if not condition:
        raise Ineligible(reason)


def require_ordinary_contract(contract):
    extensions = contract.get('extensions')
    if isinstance(extensions, dict) and EXTENSION in extensions:
        raise Ineligible('Use lab.ab_submit with explicit selection for this screening contract')


def advertised(image):
    """The same immutable image advertises the selectable pair to the host and Scheduler."""
    from .targets import labels
    actual = image.get('Config', {}).get('Labels') or {}
    driver = actual.get('factory.resident-driver-sha256')
    if (image.get('Architecture') == 'arm64' and actual.get(EXTENSION) == VERSION
            and all(actual.get(k) == v for k, v in labels(TARGET).items())
            and isinstance(driver, str) and re.fullmatch('[a-f0-9]{64}', driver)):
        return dict(PAIR, mode='resident')
    return None


def policy_for(task, contract, selection, component, rounds, base_env, candidate_env):
    """The client selects a registered pair. It cannot submit workload, binary or reset policy."""
    _require(selection in (dict(PAIR, mode='resident'), dict(PAIR, mode='isolated')),
             'Unsupported resident selection. Use the ordinary isolated A/B contract.')
    _require(component == COMPONENT and base_env == candidate_env == {},
             'Only the built-in attention switch with no arm overrides supports reset')
    _require(task.get('constraints', {}).get('contract_sha256') == hashlib.sha256(contract.path.read_bytes()).hexdigest()
             and not contract.get('adapter') and contract.get('schema') != 'factory.contract/2',
             'Use a pinned format-1 screening contract')
    _require(isinstance(contract.get('scope'), str) and contract['scope'].strip()
             and isinstance(contract.get('extensions'), dict), 'Pin screening scope and extensions')
    policy = contract['extensions'].get(EXTENSION)
    fields = {'version', 'purpose', 'image_id', 'driver_sha256', 'gpu_uuid', 'max_variation', 'rounds', 'time_budget_s'}
    _require(isinstance(policy, dict) and fields <= policy.keys() <= fields | {'decode_screen'}
             and set(contract['extensions']) == {EXTENSION} and policy['version'] == VERSION
             and policy['purpose'] == 'fast_screening' and contract.get('purpose', 'fast_screening') == 'fast_screening',
             'The operator must approve a dedicated fast_screening policy')
    limit = policy['max_variation']
    _require(type(limit) in (float, int) and 0 < limit <= 1
             and type(rounds) is int and type(policy['rounds']) is int and 1 <= rounds == policy['rounds'] <= 10
             and type(policy['time_budget_s']) is int and 1 <= policy['time_budget_s'] <= 3600,
             'Invalid timing stability, round count or experiment budget')
    _require(re.fullmatch(r'GPU-[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}', str(policy['gpu_uuid'])),
             'Pin one physical GPU UUID')
    model, work = contract.get('model'), contract.get('workload')
    _require(isinstance(model, dict) and isinstance(model.get('path'), str)
             and Path(model['path']).is_absolute() and Path(model['path']).suffix == '.gguf'
             and type(model.get('size')) is int and model['size'] > 0
             and isinstance(model.get('sha256'), str) and re.fullmatch('[a-f0-9]{64}', model['sha256']),
             'One absolute GGUF path with byte size and SHA-256 is required')
    _require(isinstance(work, dict) and set(work) == {'tool', 'contexts'} and work['tool'] == 'llama-resident'
             and isinstance(work['contexts'], list) and 1 <= len(work['contexts']) <= 8,
             'Pin one to eight llama-resident contexts')
    seen = set()
    for row in work['contexts']:
        _require(isinstance(row, dict) and set(row) == {'id', 'prompt', 'n_predict', 'n_ctx'}
                 and isinstance(row['id'], str) and re.fullmatch('[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}', row['id'])
                 and row['id'] not in seen and isinstance(row['prompt'], str) and 0 < len(row['prompt'].encode()) <= 65536
                 and type(row['n_ctx']) is int and 32 <= row['n_ctx'] <= 8192
                 and type(row['n_predict']) is int and 2 <= row['n_predict'] <= min(128, row['n_ctx']),
                 'Invalid or duplicate decode context')
        seen.add(row['id'])
    return policy


def bind(store, task, contract, admissions, selection, policy):
    base, candidate = admissions
    _require(base['image']['id'] == candidate['image']['id'] == policy['image_id']
             and base['build_attempt_id'] == candidate['build_attempt_id']
             and base['target_profile'] == candidate['target_profile'] == TARGET,
             'Both variants must share one admitted GB10 image and build. Use isolated A/B for other builds.')
    image = lab_runner.inspect_image(policy['image_id'])
    _require(image['Id'] == policy['image_id'] and advertised(image)
             and image['Config']['Labels']['factory.resident-driver-sha256'] == policy['driver_sha256'],
             'The admitted image does not advertise the pinned resident driver')
    work = contract['workload']
    plan = dict(policy, **selection, target_profile=TARGET, model_sha256=contract['model']['sha256'],
                model_id=Path(contract['model']['path']).name, build_attempt_id=base['build_attempt_id'],
                contexts=work['contexts'], workload_sha256=digest_of(work),
                contract_sha256=task['constraints']['contract_sha256'], task_id=task['task_id'])
    if 'decode_screen' in policy:
        ref = policy['decode_screen']
        _require(isinstance(ref, dict) and set(ref) == {'task_id', 'request_id'}, 'Invalid decode screen reference')
        plan['decode_screen'] = _verified_screen(store, plan)
    plan['plan_sha256'] = digest_of(plan)
    return dict(id='ab', order='ABBA', rounds=plan['rounds'], tool=work['tool'], extensions={EXTENSION: plan})


def _verified_screen(store, plan):
    from .resident_screen import require_screen

    ref = plan['decode_screen']
    _require(store is not None, 'Missing Manager store for decode screen')
    try:
        return require_screen(store, ref['task_id'], ref['request_id'], plan['image_id'],
                              plan['model_sha256'], plan['contexts'])
    except ValueError as exc:
        raise Ineligible(str(exc)) from exc


def get_plan(request):
    return request.get('spec', {}).get('extensions', {}).get(EXTENSION)


def _verify_samples(raw, pid, guard_gib):
    from .evidence_digest import strict_json

    _require(type(pid) is int and 0 < pid < 2**31, 'Invalid host process ID')
    _require(guard_gib == MEMORY_GUARD_GIB, 'Invalid host memory guard')
    previous = 0
    observed = False
    for line in raw.splitlines():
        row = strict_json(line)
        timestamp, available = row['monotonic_ns'], row['available_bytes']
        _require(type(timestamp) is int and timestamp > previous, 'Invalid host sample order')
        previous = timestamp
        _require(type(available) is int and available >= guard_gib * 2**30, 'Host memory guard violated')
        counters = row['memory_events']
        _require(isinstance(counters, dict) and all(type(v) is int and v >= 0 for v in counters.values())
                 and all(counters.get(k) == 0 for k in ('oom', 'oom_kill', 'oom_group_kill')),
                 'Missing or unsafe cgroup memory counters')
        # Samples before CUDA initialization or after teardown may show no compute process.
        owners = row['gpu_processes']
        _require(isinstance(owners, list) and len(owners) <= 1
                 and all(type(owner) is int and owner == pid for owner in owners),
                 'Invalid GPU owner or overlapping process')
        observed |= bool(owners)
    _require(observed, 'Missing GPU owner')


def _recorded_runs(plan, run_id, files):
    from .evidence_digest import strict_json
    from .resident_worker import command, invocations

    runs, containers = [], set()
    for index, arm in enumerate(invocations(plan)):
        raw = files[f'input-{index}.json']
        prefix = f'process-{index}/'

        def read(name):
            return strict_json(files[prefix + name])

        report = read('report.json')
        recovery = read('recovery.json')
        cid = read('container.json')['container_id']
        _require(report['image'] == plan['image_id'] and report['engine_argv'] == command(plan, run_id)
                 and report['evidence_completeness'] == 'complete'
                 and 'cleanup_error' not in report and 'error' not in report
                 and report['quiescent'] is True and report['container_removed'] is True
                 and re.fullmatch('[a-f0-9]{64}', cid) and cid not in containers
                 and recovery['container_id'] == cid and recovery['removed'] is True
                 and recovery['container_missing'] is False and recovery['was_running'] is False
                 and all(record['reason'] == 'completed' and record['container_oom_killed'] is False
                         and type(record['container_exit_code']) is int and record['container_exit_code'] == 0
                         for record in (report, recovery)),
                 'Incomplete process, cleanup or image evidence')
        containers.add(cid)
        pid = read('host-process.json')['identity']['pid']
        _verify_samples(files[prefix + 'samples.jsonl'], pid, report['guard_gib'])
        header, events = files[prefix + 'stdout.log'].split(b'\n', 1)
        _require(strict_json(raw) == arm and strict_json(header) == dict(
            event='bound', attempt=run_id, plan_sha256=plan['plan_sha256'], input_sha256=hashlib.sha256(raw).hexdigest()
        ), 'The observed launch differs from this attempt or workload')
        runs.append(events)
    _require({name for name in files if name.endswith('/stdout.log')} ==
             {f'process-{i}/stdout.log' for i in range(len(runs))}, 'Unexpected extra measurement')
    return runs


def analyse(attempt, content, *, store=None):
    """Screening is never a performance gate or an independent acceptance baseline."""
    from .evidence_digest import strict_json
    from .resident_evidence import RejectedComparison, replay, replay_isolated

    request = attempt['request']
    run_id = attempt['attempt_id']
    plan = get_plan(request)
    acceptance = dict(type='screening', verdict='invalid', reasons=['Requires independent acceptance validation'])
    facts = {key: val for key, val in plan.items() if key != 'contexts'}
    receipt = dict(schema='factory.resident-receipt/1', attempt_id=run_id, **facts)
    problems = []
    try:
        worker = strict_json(content['worker.json'])
        if worker.get('error_code') == Ineligible.code:
            receipt.update(mode='ineligible', fallback_reason=worker.get('reason'), error_code=Ineligible.code)
            raise Ineligible('Physical target unavailable')
        _require(attempt['state'] == 'succeeded' and worker['execution_outcome'] == 'ok',
                 'Job did not complete: ' + str(worker.get('reason', attempt['state']))[:200])
        _require(attempt['resources'].get('concurrent_jobs') == [], 'Concurrent jobs or missing queue telemetry')
        _require(attempt.get('cleanup_state') == 'process_groups_reaped;containers_unverified',
                 'Missing queue process group cleanup')
        elapsed = worker['elapsed_ms']
        _require(worker['lab_run_id'] == run_id and worker['plan_sha256'] == plan['plan_sha256']
                 and type(elapsed) in (int, float) and 0 < elapsed <= 1000 * plan['time_budget_s'],
                 'Invalid job binding or elapsed time')
        # An attachment can disappear between admission and the terminal upload.
        if 'decode_screen' in plan:
            _require(_verified_screen(store, plan) == plan['decode_screen'], 'Prior decode screen changed')
        runs = _recorded_runs(plan, run_id, content)
        try:
            stats = replay(runs[0], plan) if plan['mode'] == 'resident' else replay_isolated(runs, plan)
        except RejectedComparison as exc:
            stats = exc.diagnostics
            problems.append(str(exc))
        _require(stats['total_ms'] <= elapsed, 'Driver time exceeds experiment time')
        receipt.update(stats, elapsed_ms=elapsed)
    except (Ineligible, ValueError, KeyError, TypeError, AttributeError, RecursionError, ArithmeticError) as exc:
        problems.append(str(exc)[:300])
    verdict = 'inconclusive' if problems else 'screening_pass'
    receipt.update(verdict=verdict, problems=problems)
    receipt['sha256'] = digest_of(receipt)
    values = dict(component=request['component'], purpose='fast_screening', scope='screening', gate=verdict, acceptance=acceptance,
                  resident_comparison=receipt, engagement=[], problems=problems)
    outcome = 'measurement_failed' if problems else 'ok'
    if attempt['state'] == 'cancelled':
        outcome = 'cancelled'
    elif receipt['mode'] == 'ineligible':
        outcome = 'wrong_target'
    evaluation = dict(execution_outcome=outcome, correctness='unknown' if problems else 'pass',
                      evidence_completeness='partial' if problems else 'complete', acceptance=acceptance)
    return values, evaluation, dict(screening_only=True, receipt_sha256=receipt['sha256'], verdict=verdict)

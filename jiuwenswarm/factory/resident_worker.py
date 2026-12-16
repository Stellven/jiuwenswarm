"""Execute one sealed resident comparison under the existing A/B job and container guardian."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import signal
import subprocess
import time

from . import lab_recorder, lab_runner
from .contract import atomic_json
from .evidence_digest import strict_json
from .release import digest_of
from .resident_ab import MEMORY_GUARD_GIB, Ineligible, advertised, get_plan
from .resident_evidence import ORDER
from .store import Store

# No client-selected executable, environment, flags or filesystem mounts.
DRIVER = '/opt/resident/resident-llama'
ENV = {'LD_LIBRARY_PATH': '/opt/resident:/usr/local/cuda/lib64:/usr/local/nvidia/lib64'}
EXEC = """import hashlib, json, os, sys
driver, expected, attempt, plan_sha = sys.argv[1:]
with open(driver, 'rb') as binary:
    if hashlib.file_digest(binary, 'sha256').hexdigest() != expected:
        raise ValueError('Resident driver differs from admitted build')
with open('/screen.json', 'rb') as plan:
    digest = hashlib.sha256(plan.read()).hexdigest()
    plan.seek(0)
    os.dup2(plan.fileno(), 0)
print(json.dumps(dict(event='bound', attempt=attempt, plan_sha256=plan_sha, input_sha256=digest)), flush=True)
os.execv(driver, [driver, '/model.gguf'])
"""


def command(plan, attempt):
    return ['/usr/bin/python3', '-c', EXEC, DRIVER, plan['driver_sha256'], attempt, plan['plan_sha256']]


def invocations(plan):
    if plan['mode'] == 'resident':
        yield dict(mode='resident', rounds=plan['rounds'], contexts=plan['contexts'])
    else:
        for context in plan['contexts']:
            for variant in ORDER * plan['rounds']:
                yield dict(mode='isolated', variant=variant, rounds=1, contexts=[context])


def _gpu_processes():
    result = subprocess.check_output(['nvidia-smi', '-i', '0', '--query-compute-apps=pid', '--format=csv,noheader,nounits'],
                                     timeout=5, text=True)
    return [int(pid) for pid in result.splitlines() if pid.strip()]


def _check_device(plan):
    device = subprocess.check_output(['nvidia-smi', '-i', '0', '--query-gpu=uuid,name', '--format=csv,noheader'],
                                     timeout=5, text=True).strip()
    uuid, _, name = device.partition(',')
    if uuid != plan['gpu_uuid'] or 'GB10' not in name:
        raise Ineligible('The selected GB10 is not the pinned physical GPU')


def _measure(root, request, deadline):
    plan = get_plan(request)
    if plan['plan_sha256'] != digest_of({k: v for k, v in plan.items() if k != 'plan_sha256'}):
        raise ValueError('Changed comparison plan')
    _check_device(plan)
    image = lab_runner.inspect_image(plan['image_id'])
    if image['Id'] != plan['image_id'] or not advertised(image):
        raise ValueError('Resident image changed')
    model = Path(request['contract']['model']['path']).resolve(strict=True)
    stat = model.stat()
    with model.open('rb') as stream:
        if (stat.st_size != request['contract']['model']['size'] or
                hashlib.file_digest(stream, 'sha256').hexdigest() != plan['model_sha256']):
            raise ValueError('Resident weights differ from the sealed model')
    for index, arm in enumerate(invocations(plan)):
        path = root / f'input-{index}.json'
        atomic_json(path, arm)
        if _gpu_processes():
            raise ValueError('Unrelated GPU work before measurement')
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('Experiment budget exhausted')
        result = lab_recorder.run_container(
            command(plan, root.name), output=root / f'process-{index}', image=plan['image_id'],
            mounts=[(model, '/model.gguf'), (path, '/screen.json')], gpu=True, environment=ENV,
            timeout_s=remaining, lease_root=Path(os.environ['FACTORY_HOME']).parent / 'lab-lease',
            interval_ms=250, guard_gib=MEMORY_GUARD_GIB, observe_gpu=_gpu_processes)
        if result['reason'] != 'completed' or result['evidence_completeness'] != 'complete':
            raise RuntimeError('Resident driver: ' + result['reason'])
        current = model.stat()
        if (stat.st_dev, stat.st_ino, stat.st_ctime_ns) != (current.st_dev, current.st_ino, current.st_ctime_ns):
            raise ValueError('Model changed during measurement')
        if time.monotonic() > deadline:
            raise TimeoutError('Experiment budget exhausted')


def _seal(root, task, run, request, worker):
    atomic_json(root / 'config.json', dict(request, lab_run_id=run))
    atomic_json(root / 'worker.json', worker)
    files = {}
    for path in sorted(root.rglob('*')):
        # Docker inspect includes inherited environment values. Keep it local to the recorder.
        if path.is_file() and path.name not in {'manifest.json', 'ack.json', 'inspect-created.json', 'inspect-final.json'}:
            with path.open('rb') as stream:
                files[str(path.relative_to(root))] = hashlib.file_digest(stream, 'sha256').hexdigest()
    atomic_json(root / 'manifest.json', dict(task_id=task, lab_run_id=run, files=files))


def _pending_cleanup(root, attempt):
    """Limit retries to the process slots of this terminal, queue-owned attempt."""
    if (root.name != attempt['attempt_id'] or root.is_symlink() or attempt['kind'] != 'lab'
            or attempt['state'] not in {'succeeded', 'failed', 'cancelled'}
            or attempt['request'].get('resident') is not True):
        raise ValueError('Expected a terminal resident Lab attempt')
    for index, _ in enumerate(invocations(get_plan(attempt['request']))):
        process = root / f'process-{index}'
        if process.is_symlink():
            raise ValueError('Resident recorder directory cannot be redirected')
        if not (process / 'intent.json').is_file():
            continue
        # A partial report can accompany either a successful cleanup or a leaked
        # container. Only the recovery receipt establishes removal.
        for name in ('recovery.json', 'cleanup-retry.json'):
            path = process / name
            if path.is_file() and strict_json(path.read_bytes()).get('removed') is True:
                break
        else:
            yield process


def needs_recovery(root, attempt):
    return not (root / 'manifest.json').exists() or any(_pending_cleanup(root, attempt))


def recover(root, attempt):
    """Under the jobs lock, retry only owned cleanup. Never upgrade or reseal a result."""
    from .lab_lifecycle import load_intent, recover_run

    sealed = (root / 'manifest.json').exists()
    for process in _pending_cleanup(root, attempt):
        if load_intent(process)['image'] != get_plan(attempt['request'])['image_id']:
            raise ValueError('Recorder image differs from the resident plan')
        interrupted = not sealed and not (process / 'manifest.json').exists() and not (process / 'report.json').exists()
        prior_receipt = (process / 'recovery.json').exists()
        record = recover_run(process, seal=interrupted)
        if record['removed'] is not True:
            raise RuntimeError('Resident container cleanup remains unconfirmed')
        # recover_run preserves the first recovery receipt, even when it recorded
        # a failure. Record later success separately from the measured evidence.
        if prior_receipt:
            atomic_json(process / 'cleanup-retry.json', record)
    if sealed:
        return
    root.mkdir(parents=True, exist_ok=True)
    cancelled = attempt['state'] == 'cancelled'
    reason = 'recorder_lost'
    if cancelled and not any(root.glob('process-*')):
        reason = 'cancelled_before_launch'
    elif not attempt['jobq_id'] and 'submit_error' in attempt['resources']:
        reason = 'queue_submission_failed'
    _seal(root, attempt['task_id'], attempt['attempt_id'], attempt['request'],
          dict(execution_outcome='cancelled' if cancelled else 'measurement_failed', reason=reason))


def run(root, task, run_id, request):
    # jobq owns cancellation. Raising here lets the recorder's finally block reap the
    # exact container, while its independent guardian covers an uncatchable kill.
    def stop(*_):
        raise KeyboardInterrupt

    from .jobs import Jobs
    with Store(Path(os.environ['FACTORY_HOME'])) as store:
        jobs = Jobs(store)
        # The queue can start before submit returns or lose its acknowledgement.
        with jobs.locked():
            attempt = jobs._recover(store._get('attempts', task, run_id))
            if (attempt['request'] != request or not attempt['jobq_id']
                    or attempt['jobq_id'] != os.environ.get('JOBQ_JOB_ID')):
                raise ValueError('Resident request differs from its durable job')
    root.mkdir(parents=True, exist_ok=False)
    plan = get_plan(request)
    worker = dict(execution_outcome='measurement_failed', plan_sha256=plan['plan_sha256'], lab_run_id=run_id)
    started = time.monotonic()
    previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        _measure(root, request, started + plan['time_budget_s'])
        worker.update(execution_outcome='ok')
    except Ineligible as exc:
        worker.update(execution_outcome='wrong_target', reason=str(exc), error_code=exc.code)
    except KeyboardInterrupt:
        worker.update(execution_outcome='cancelled', reason='cancelled')
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
        worker['reason'] = str(exc)[:300]
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        worker['elapsed_ms'] = (time.monotonic() - started) * 1000
        _seal(root, task, run_id, request, worker)
    # The Manager collects only after a terminal job acknowledgement, including
    # the queue's overlap and cancellation facts that a running worker cannot see.
    return 0 if worker['execution_outcome'] == 'ok' else 1

"""Continue the original schedule after a bounded, verified wave recovery."""
import asyncio
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
import sqlite3
import time

from . import gui_wave_executor as wave
from . import gui_wave_recovery as recovery, run_pause
from .contract import atomic_json
from .gui_wave_isolation import file_lease, gpu_locks
from .scheduler_actions import authorize_transport_repair
from .store import FactoryError, Store, encoded


@dataclass
class Stage:
    report: dict
    path: Path
    campaign: dict
    directory: Path
    request: dict = field(default_factory=dict)
    batches: list = field(default_factory=list)
    completion: dict | None = None
    native_pins: dict | None = None


class _DispatchCheckpointChanged(recovery.RecoveryError):
    pass


def _stage_checkpoint(stage, *, release=None):
    report = {key: value for key, value in stage.report.items() if key != 'checkpoint'}
    signatures = [batch.signature for batch in stage.batches]
    native_pins = stage.native_pins
    if release is not None:
        # Project the native commit from the authorized snapshot. Everything
        # else must still match when the retained stage is read for dispatch.
        report['action'] = 'resume_batch'
        signatures[-1] = dict(signatures[-1], pause_release=release['obs_id'],
                              pause_release_receipt=recovery.digest(encoded(release).encode()))
        native_pins = dict(native_pins, pause=None)
    pins = [stage.campaign, stage.request, signatures, report]
    if native_pins is not None:
        pins.append(native_pins)
    return recovery.digest(encoded(pins).encode())


def _next_request(root, campaign, idx):
    prior = next((row.get('best_candidate_id') for row in reversed(campaign['iterations'][:idx - 1])
                  if row.get('best_candidate_id')), None)
    parent_token = 'latest' if campaign['carry_over_best'] else campaign['initial_parent_winner']
    resolved = (prior or 'latest') if campaign['carry_over_best'] else campaign['initial_parent_winner']
    spec = {key: campaign[key] for key in ('iterations_k', 'prompt', 'target_profile', 'dimension_shape',
                                           'deliveries_per_run')}
    spec.update({key: campaign[key] for key in ('profile_tier', 'profiling') if key in campaign})
    spec.update(iteration=idx, campaign_id=campaign['campaign_id'], wave_id=wave.wave_id(campaign['campaign_id'], idx),
                parent_winner=parent_token, resolved_parent_winner=resolved)
    spec['parent'] = wave.WaveExecutor(root)._parent(campaign, spec)
    return spec


def _lab_boundary(directory):
    lab = directory / 'lab'
    if not lab.exists() and not lab.is_symlink():
        return None
    recovery.retained_path(lab, directory=True)
    if not any(lab.iterdir()):
        return None
    if (lab / 'inputs.json').is_file():
        pins = recovery.object_file(lab / 'inputs.json')
        if pins.get('quant') == 'Q4_K_M' and pins.get('suite') == 'bluezone-varied-decode-v1':
            return 'legacy_q4_k_m_varied_decode'
    return 'lab_already_started'


def _stage(root, campaign_id, anchor, *, q4=False):
    path, campaign, _, _ = recovery._campaign(root, campaign_id, anchor)
    idx = campaign['current_iteration']
    completed = campaign['completed_iterations']
    schema_rows = campaign['iterations']
    recovery.require(type(idx) is int and type(completed) is int
                     and anchor <= idx <= len(schema_rows) and idx - 1 <= completed <= idx,
                     'Campaign checkpoint does not continue the authorized iteration')
    report = dict(campaign_id=campaign_id, iteration=idx, completed_iterations=completed,
                  iterations_k=campaign['iterations_k'], remaining_iterations=len(schema_rows) - idx)
    directory = root / wave.wave_id(campaign_id, idx)
    report['wave_id'] = directory.name
    stage = Stage(report, path, campaign, directory)
    if campaign['status'] not in {'running', 'stopping_after_current'}:
        report['action'] = 'campaign_inactive'
        report['campaign_status'] = campaign['status']
        return stage
    recovery.retained_path(root / '.gui-wave.lock')
    recovery.require(
        all(row['iteration'] == i and row['status'] == 'completed'
            and row['wave_id'] == wave.wave_id(campaign_id, i)
            for i, row in enumerate(schema_rows[:completed], 1)),
        'Earlier iteration history differs from the retained schedule',
    )
    if completed == idx:
        recovery.require(idx < len(schema_rows) and not campaign['stop_after_current'],
                         'Campaign is stopped at an iteration boundary')
        idx += 1
        row = schema_rows[idx - 1]
        recovery.require(row['iteration'] == idx and row['status'] == 'pending'
                         and row['deliveries_budget'] == campaign['deliveries_per_run'],
                         'Next iteration does not match the original schedule')
        directory = stage.directory = root / wave.wave_id(campaign_id, idx)
        stage.request = _next_request(root, campaign, idx)
        if directory.exists() or directory.is_symlink():
            recovery.require(recovery.object_file(directory / 'wave-request.json') == stage.request
                             and {p.name for p in directory.iterdir()} == {'wave-request.json'},
                             'The next wave has an ambiguous existing checkpoint')
        report.update(action='start_next_iteration', iteration=idx, remaining_iterations=len(schema_rows) - idx,
                      planned_batch_sizes=wave.wave_batch_sizes(stage.request['deliveries_per_run']))
    else:
        stage.request = recovery._active_request(campaign, schema_rows[idx - 1], directory, idx)
        result = directory / 'wave-result.json'
        if result.exists() or result.is_symlink():
            if q4:
                recovery.require(_lab_boundary(directory) == 'legacy_q4_k_m_varied_decode',
                                 'Completion does not use the authorized Q4 Lab protocol')
            stage.completion, evidence = recovery.certify_completion(directory, stage.request)
            report.update(action='consume_completion',
                          checkpoint=recovery.digest(encoded([campaign, stage.request, evidence]).encode()))
            return stage
        if list(directory.glob('factory-*')):
            stage.batches = [recovery.inspect_batch(directory, stage.request, home)
                             for home in recovery.batch_dirs(directory)]
        referenced = {id_ for batch in stage.batches for id_ in
                      (batch.pipeline['intent_id'], batch.pipeline['plan_id'])}
        existing = {p.name for pattern in ('intent-*', 'plan-*') for p in directory.glob(pattern)}
        recovery.require(existing == referenced, 'Unadmitted Intent or Planner work requires reconciliation')
        recovery.require(all(batch.state == 'batch_delivered' for batch in stage.batches[:-1]),
                         'A later Factory batch overlaps unfinished prior work')
        remaining = stage.request['deliveries_per_run'] - sum(batch.count for batch in stage.batches)
        report.update(action='continue_wave', admitted_batches=len(stage.batches),
                      admitted_deliveries=stage.request['deliveries_per_run'] - remaining,
                      unadmitted_deliveries=remaining,
                      planned_batch_sizes=wave.wave_batch_sizes(remaining))
        profile = directory / 'op-profile-sm89.md'
        if profile.exists() or profile.is_symlink():
            report['operation_profile_sha256'] = recovery.file_digest(profile)
        ontology = directory / 'ontology'
        if ontology.exists() or ontology.is_symlink():
            recovery.retained_path(ontology, directory=True)
        if stage.batches and stage.batches[-1].state != 'batch_delivered':
            report['action'] = stage.batches[-1].state
        boundary = _lab_boundary(directory)
        if boundary and not (q4 and boundary == 'legacy_q4_k_m_varied_decode'):
            report.update(action='lab_compatibility_blocked', lab_checkpoint=boundary)
        elif any((directory / name).exists() or (directory / name).is_symlink() for name in (
            'builds', 'winner-source', 'wave-handoff.json', f'{directory.name}-leaderboard.json',
            'batch-failures.json',
        )):
            report['action'] = 'wave_stage_unresolved'
    report['wave_id'] = stage.directory.name
    if q4:
        stage.native_pins = {
            'gpu_inputs': recovery._gpu_pin(stage.directory)[1] if stage.directory.exists() else None,
            'wave_request': recovery.file_digest(stage.directory / 'wave-request.json')
            if stage.directory.exists() else None,
            'pause': stage.batches[-1].pause if stage.batches else None,
        }
    report['checkpoint'] = _stage_checkpoint(stage)
    return stage


def _begin_iteration(stage):
    from .cockpit_adapters import iso_utc

    campaign, request, directory = stage.campaign, stage.request, stage.directory
    idx = request['iteration']
    if not directory.exists():
        directory.mkdir(mode=0o700)
        atomic_json(directory / 'wave-request.json', request)
    now = time.time()
    row = campaign['iterations'][idx - 1]
    row.update(status='running', wave_id=directory.name, started_at=now,
               parent_winner=request['parent_winner'], resolved_parent_winner=request['resolved_parent_winner'])
    campaign.update(current_iteration=idx, wave_id=directory.name, updated_at=now, updated_at_iso=iso_utc(now))
    campaign.pop('phase', None)
    atomic_json(stage.path, campaign)


def continue_campaign(root, campaign_id, anchor, *, expected=None, rollback=False):
    stage = _stage(root, campaign_id, anchor)
    report = stage.report
    runnable = {'resume_batch', 'continue_wave', 'start_next_iteration'}
    if rollback:
        return dict(report, rollback='quiesce_runner_and_preserve_checkpoints', files_changed=0)
    if expected is None or report['action'] not in runnable | {'consume_completion'}:
        return report

    with ExitStack() as campaign_locks:
        campaign_locks.enter_context(file_lease(root / '.gui-wave.lock', wave.WAVE_CONFLICT))
        stage = _stage(root, campaign_id, anchor)
        recovery.require(stage.report == report and stage.report['checkpoint'] == expected,
                         'Recovery checkpoint changed; repeat the diagnostic')
        return _continue_locked(root, campaign_id, anchor, stage, campaign_locks)


def _lock_stores(locks, stage, owned):
    homes = recovery.batch_dirs(stage.directory) if list(stage.directory.glob('factory-*')) else []
    for home in homes:
        if home not in owned:
            locks.enter_context(file_lease(home / 'controller.lock', 'Another controller owns the retained Factory store'))
            owned.add(home)


def _continue_locked(root, campaign_id, anchor, stage, locks, *, runtime=None, gpus=None,
                     lease=None, owned=None, validate_runtime=None, dispatch_check=None):
    runnable = {'resume_batch', 'continue_wave', 'start_next_iteration'}
    execute = runtime.execute_wave if runtime else wave.execute_wave
    while True:
        action = stage.report['action']
        if action not in runnable | {'consume_completion'}:
            return stage.report
        if action in runnable and gpus is None:
            try:
                wave.worker_preflight()
            except ValueError as exc:
                raise recovery.RecoveryError(str(exc)) from None
            gpus = wave._gpu_ids()
            lease = locks.enter_context(gpu_locks(gpus))
        with ExitStack() as wave_locks:
            if owned is None:
                _lock_stores(wave_locks, stage, set())
            else:
                _lock_stores(locks, stage, owned)
            if validate_runtime is not None:
                validate_runtime(stage)
                pinned, _ = recovery._gpu_pin(stage.directory)
                recovery.require(not pinned or set(gpus) == pinned, 'Physical GPUs differ from retained Lab pins')
            refreshed = (dispatch_check() if dispatch_check is not None
                         else _stage(root, campaign_id, anchor, q4=runtime is not None))
            recovery.require(refreshed.report == stage.report, 'Wave state changed while acquiring ownership')
            stage = refreshed
            idx = stage.report['iteration']
            if action == 'consume_completion':
                recovery.consume_completion(root, campaign_id, idx, stage.completion)
            elif action == 'start_next_iteration':
                _begin_iteration(stage)
            elif action == 'resume_batch':
                batch = stage.batches[-1]
                status = recovery.resume_admitted_batch(batch, dispatch_check=dispatch_check)
                dispatch_check = None
                if status.get('outcome') != 'delivered':
                    return dict(stage.report, action='factory_batch_unsettled')
            else:
                result = asyncio.run(execute(stage.request, stage.directory, retained_batches=stage.batches,
                                             physical_gpus=gpus, gpu_lease=lease))
                atomic_json(stage.directory / 'wave-result.json', result)
        stage = _stage(root, campaign_id, anchor, q4=runtime is not None)


def paused_stage(root, campaign_id, anchor, task_id):
    stage = _stage(root, campaign_id, anchor, q4=True)
    recovery.require(stage.report['action'] == 'factory_paused', 'No eligible Factory pause is in force')
    batch = stage.batches[-1]
    recovery.require(stage.report['iteration'] == anchor and stage.campaign['iterations_k'] == 5
                     and stage.request['deliveries_per_run'] == 128 and batch.task_id == task_id
                     and batch.pause is not None, 'The pause is outside the authorized scope or has unresolved work')
    return stage


def resume_paused_campaign(root, campaign_id, anchor, task_id, *, runtime, authorize, claimed, released,
                           validate_runtime):
    """Compare, release the native pause, and continue with one incumbent lease owner."""
    with ExitStack() as locks:
        locks.enter_context(file_lease(root / '.gui-wave.lock', wave.WAVE_CONFLICT))
        stage = paused_stage(root, campaign_id, anchor, task_id)
        owned = set()
        _lock_stores(locks, stage, owned)
        stage = paused_stage(root, campaign_id, anchor, task_id)
        authorize(stage)
        wave.worker_preflight()
        gpus = wave._gpu_ids()
        pinned, _ = recovery._gpu_pin(stage.directory)
        recovery.require(not pinned or set(gpus) == pinned, 'Physical GPUs differ from retained Lab pins')
        lease = locks.enter_context(gpu_locks(gpus))
        batch = stage.batches[-1]

        def verify():
            current = paused_stage(root, campaign_id, anchor, task_id)
            recovery.require(current.report == stage.report, 'The native recovery checkpoint changed')
            return authorize(current)

        repair = verify()
        if repair is not None:
            with recovery.readonly_store(batch.home) as store:
                authorize_transport_repair(store, task_id, batch.pause, repair)
        receipt_id = claimed(stage)
        with Store(batch.home) as store:
            release = run_pause.resume(store, task_id, f'Cockpit recovery {receipt_id}',
                                       expected=batch.pause, verify=verify, repair=repair)
        released(release['obs_id'])
        expected = _stage_checkpoint(stage, release=release)

        def checked_stage():
            try:
                current = _stage(root, campaign_id, anchor, q4=True)
            except (ValueError, OSError, TypeError, KeyError, FactoryError, sqlite3.Error) as exc:
                raise _DispatchCheckpointChanged('The released Factory checkpoint could not be verified') from exc
            if current.report.get('checkpoint') != expected:
                raise _DispatchCheckpointChanged('The released Factory checkpoint changed')
            return current

        try:
            resumed = checked_stage()
            return _continue_locked(root, campaign_id, anchor, resumed, locks, runtime=runtime, gpus=gpus,
                                    lease=lease, owned=owned, validate_runtime=validate_runtime,
                                    dispatch_check=checked_stage)
        except _DispatchCheckpointChanged:
            return dict(stage.report, action='native_recovery_checkpoint_changed')

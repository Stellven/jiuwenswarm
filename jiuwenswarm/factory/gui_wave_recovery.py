"""Operator recovery of one already admitted Bluezone wave boundary."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace

import yaml

from . import requirements, run_pause, scheduler_handoff, taskgraph
from .config import expand_sources
from .contract import atomic_json
from .controller import ACTIVE, TERMINAL, Controller
from .gui_wave_executor import (
    BLUEZONE, WAVE_CONFLICT, _delivery_sources, _gpu_ids, _speed, completed_wave,
    read_object, reviewer_configured, wave_id, worker_environment, worker_preflight,
)
from .gui_wave_isolation import GPU_UUID, file_lease, gpu_locks
from .run_record import planner_handoff_receipt
from .store import FactoryError, Store, encoded
from .targets import profile
from .variant_matrix import parse_dimension_shape


class RecoveryError(ValueError):
    """A bounded diagnostic that can be printed without task or provider data."""


def require(condition, message):
    if not condition:
        raise RecoveryError(message)


def retained_path(path, *, directory=False):
    """Disallow aliases, escaping paths and non-regular files in retained state."""
    path = Path(path)
    require(path.resolve(strict=True) == path, 'Retained path is an alias')
    mode = path.lstat().st_mode
    require((stat.S_ISDIR if directory else stat.S_ISREG)(mode), 'Invalid retained file type')
    return path


def digest(data):
    return hashlib.sha256(data).hexdigest()


def file_digest(path):
    with retained_path(path).open('rb') as file:
        return hashlib.file_digest(file, 'sha256').hexdigest()


def object_file(path):
    return read_object(retained_path(path))


def child_id(value, prefix):
    require(isinstance(value, str) and re.fullmatch(prefix + r'-[A-Za-z0-9-]+', value),
            'Invalid retained pipeline ID')
    return value


def batch_dirs(directory):
    homes = sorted(directory.glob('factory-*'))
    require(homes and all(re.fullmatch(r'factory-[1-9][0-9]*', h.name) for h in homes),
            'Missing or malformed retained Factory stores')
    homes.sort(key=lambda h: int(h.name.removeprefix('factory-')))
    require([home.name for home in homes] == [f'factory-{i}' for i in range(1, len(homes) + 1)],
            'Retained Factory stores are not a contiguous prefix')
    return [retained_path(home, directory=True) for home in homes]


def _file_identity(path):
    if path.exists() or path.is_symlink():
        info = retained_path(path).stat()
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
    return None


@contextmanager
def readonly_store(home):
    # A SQLite WAL reader can create or write SHM even with mode=ro. Copy only
    # the database and WAL, and reject a snapshot that raced a writer.
    files = [home / name for name in ('factory.sqlite', 'factory.sqlite-wal')]
    require(not (home / 'factory.sqlite-journal').exists(), 'Factory database has a rollback journal')
    before = [_file_identity(path) for path in files]
    require(before[0] is not None, 'Missing retained Factory database')
    with TemporaryDirectory(prefix='factory-recovery-') as scratch:
        dest = Path(scratch)
        for path, identity in zip(files, before, strict=True):
            if identity:
                shutil.copyfile(path, dest / path.name)
        require(before == [_file_identity(path) for path in files]
                and not (home / 'factory.sqlite-journal').exists(), 'Factory database changed during inspection')
        with Store.open_readonly(dest) as store:
            store.home = home  # Keep artifact custody at its original location.
            yield store


@dataclass
class Batch:
    home: Path
    task_id: str
    pipeline: dict
    signature: dict
    count: int
    grants: list
    state: str
    sources: list
    revision: str
    source_mirror: Path | None
    parent: dict
    pause: dict | None = None


def _check_intent(directory, request, task_id, metadata, graph, accepted):
    intent = directory / child_id(metadata.get('source_intent_id'), 'intent')
    status = object_file(intent / 'status.json')
    grounding = object_file(intent / 'raw_input.json')
    contract_file = retained_path(intent / 'contract.yaml')
    contract_digest = file_digest(contract_file)
    contract = requirements.load(contract_file)
    anchor = grounding['anchors']
    require(status.get('state') == 'succeeded' and status.get('outcome') == 'accepted'
            and status.get('contract_sha256') == metadata.get('source_contract_digest')
            == graph.get('contract_digest') == accepted.get('contract_digest') == contract_digest
            and status.get('delivery_mode') == metadata.get('delivery_mode') == graph.get('delivery_mode')
            == 'source_only', 'Intent and Planner contract lineage differs')
    require(grounding.get('schema') == 'intent.task-input/1' and grounding.get('task_id') == task_id
            and grounding['intent']['goal'].startswith(request['prompt'])
            and anchor.get('target_spec') == requirements.target_info(contract)['profile'] == BLUEZONE
            and parse_dimension_shape(grounding['execution_constraints']['dimension_shape'])
            == parse_dimension_shape(request['dimension_shape']),
            'Retained task input differs from the wave request')
    parent = request.get('parent') or {}
    if not parent and status.get('parent_run'):
        # Older Bluezone workers could ground the first wave on their locally
        # certified seed even when the operator's parent selection was empty.
        from .lab_build import _git
        seed = retained_path(directory / 'seed-source', directory=True)
        planned_parent = graph['provenance']['parent']
        parent = dict(wave_id=planned_parent['run_id'], commit=planned_parent['commit'],
                      head_tree=planned_parent['tree'])
        require(parent['commit'] == anchor['engine']['revision'] == _git(seed, 'rev-parse', 'HEAD')
                and parent['head_tree'] == _git(seed, 'rev-parse', 'HEAD^{tree}'),
                'Retained seed source differs from the admitted parent')
    require(all(status.get(f'parent_{key}') == parent.get(field)
                for key, field in (('run', 'wave_id'), ('commit', 'commit'), ('tree', 'head_tree'))),
            'Retained Intent has different parent lineage')
    count = status.get('delivery_count')
    require(type(count) is int and 0 < count <= request['deliveries_per_run']
            and len(graph['delivery_routes']) == count, 'Invalid admitted delivery count')
    return contract_digest, count, requirements.engine_info(contract)['revision'], anchor['engine']['revision'], parent


def _factory_pause_checkpoint(store, task_id, state):
    records = store._db.execute(
        """SELECT obs_id, "values", json_extract(host_run, '$.by')
           FROM observations WHERE task_id=? AND kind=?
           AND json_extract(host_run, '$.module')=? ORDER BY created DESC, rowid DESC LIMIT 2""",
        (task_id, run_pause.KIND, run_pause.__name__),
    ).fetchall()
    persisted_pause = state.get('outcome') == 'paused'
    if not records:
        return persisted_pause, None
    release_id, raw, release_by = records[0]
    latest = json.loads(raw)
    if latest.get('action') == 'pause':
        return True, None
    if not persisted_pause:
        return False, None
    if latest.get('action') != 'resume' or len(records) != 2:
        return True, None

    pause_id, raw, _ = records[1]
    pause = json.loads(raw)
    finished = state.get('finished')
    # A no-run release changes the host receipt. The Controller clears its old
    # session outcome on entry, which recovery must authorize independently.
    if (
        pause.get('action') == 'pause' and latest.get('pause') == pause_id
        and release_by == latest.get('by')
        and all(type(value) in (int, float) for value in (pause.get('at'), finished, latest.get('at')))
        and pause['at'] <= finished <= latest['at']
        and str(state.get('stop_reason') or '').startswith(run_pause.describe(pause) + ' (PAUSE.md;')
    ):
        return False, dict(latest, obs_id=release_id)
    return True, None


def _verifier_evidence_digest(store, task_id):
    from . import final_binding, node_check
    from .scheduler_actions import END_KIND

    # Keep receipt order as well as content. Older requests and verdicts can
    # still determine consecutive retries, and some consumers use row order
    # to select the current reservation. Native results reserve their kind,
    # while requests and dispatch bindings identify their issuer in host_run.
    rows = store._db.execute(
        'SELECT * FROM observations WHERE task_id=? AND kind IN (?, ?, ?, ?, ?) ORDER BY rowid',
        (task_id, node_check.REQUEST_KIND, node_check.KIND, final_binding.FINAL_KIND,
         final_binding.BINDING_KIND, END_KIND),
    )
    evidence = [store._decode('observations', row) for row in rows
                if row['kind'] == node_check.KIND or json.loads(row['host_run'] or '{}')]
    return digest(encoded(evidence).encode())


def inspect_batch(directory, request, home):
    handoff = home / 'planner_handoff'
    metadata = object_file(handoff / 'metadata.json')
    task_id = f"{directory.name}-batch{home.name.removeprefix('factory-')}"
    run_id = scheduler_handoff.compute_run_id(home, task_id)
    require(metadata.get('schema') == scheduler_handoff.HANDOFF and metadata.get('mode') == 'live'
            and metadata.get('task_id') == task_id and metadata.get('run_id') == run_id,
            'Factory handoff belongs to a different store or task')
    plan_id = child_id(metadata.get('source_plan_id'), 'plan')
    plan_dir = directory / plan_id
    graph = object_file(handoff / 'graph.json')
    provenance = scheduler_handoff.validate_verified_graph(graph)
    # The Planner previews its graph under its own ID. The accepted task
    # envelope and the Scheduler receipt bind that graph to the Factory task.
    require(graph.get('task_id') in {plan_id, task_id}
            and graph.get('graph_id') == metadata.get('graph_id') == plan_id
            and metadata.get('tlc_provenance') == provenance, 'Retained graph differs from its verified admission')
    digests = {name: file_digest(plan_dir / name) for name in scheduler_handoff.DELIVERABLE}
    accepted = scheduler_handoff._accepted_provenance(
        plan_dir, provenance, digests, plan_id, metadata['source_intent_id'],
    )
    record = object_file(plan_dir / 'plan-record.json')
    for name in ('ir.json', 'handoff.json'):
        expected = (record.get('aux_outputs') or {}).get(name)
        if expected or (handoff / name).exists():
            require(expected == file_digest(plan_dir / name) == file_digest(handoff / name),
                    'Factory auxiliary input differs from accepted Planner output')
    intent_sha, count, revision, anchor, parent = _check_intent(
        directory, request, task_id, metadata, graph, record,
    )
    require(file_digest(handoff / 'task_input.yaml') == intent_sha,
            'Factory task input differs from the accepted Intent')
    for name in ('graph.json', 'plan.json'):
        require(file_digest(handoff / name) == digests[name], 'Factory files differ from accepted Planner output')
    original = object_file(plan_dir / 'task.json')
    envelope = expand_sources(object_file(handoff / 'task.json'))
    contract = object_file(handoff / 'contract.json')
    contract_sha = file_digest(handoff / 'contract.json')
    require(contract == dict(object_file(plan_dir / 'contract.json'), contract_id=task_id)
            and metadata.get('contract_sha256') == contract_sha, 'Factory contract differs from accepted Planner output')
    require(original.get('task_id') == envelope.get('task_id') == task_id
            and original['source']['pre_integration_commit'] == revision == anchor
            and re.fullmatch(r'[a-f0-9]{40}', revision)
            and original['source']['subpath'] == envelope['source']['subpath']
            and envelope['source']['pre_integration_commit'].startswith(revision),
            'Factory task differs from the admitted source lineage')
    checkout = metadata['checkout']
    source = None
    if envelope['constraints'].get('local_commits') or checkout.get('prepared'):
        from .lab_build import _git
        workspace = home / 'agent-workspace'
        source = retained_path(workspace / envelope['source']['subpath'], directory=True)
        require(source.is_relative_to(workspace) and checkout.get('prepared') is True
                and checkout.get('path') == str(source) and checkout.get('commit') == revision
                and _git(source, 'rev-parse', '--show-toplevel') == str(source)
                and _git(source, 'rev-parse', '--verify', revision + '^{commit}') == revision,
                'Owned source checkout differs from its recorded intake')
    state_path = home / 'sessions' / f'{task_id}.state.json'
    state = object_file(state_path)
    outcome = state.get('outcome')
    require(type(state.get('turns')) is int and state['turns'] >= 0
            and 'outcome' in state and (outcome is None or outcome in TERMINAL | {'partial', 'paused', 'waiting', 'end_run'}),
            'Malformed Factory session checkpoint')

    with readonly_store(home) as store:
        task = store.get_task(task_id)
        require([row[0] for row in store._db.execute('SELECT task_id FROM tasks')] == [task_id],
                'Original Factory store contains other tasks')
        receipt = planner_handoff_receipt(store, task_id)
        require(receipt == dict(accepted, run_id=run_id, receipt=metadata['planner_handoff_receipt'],
                                contract_sha256=contract_sha), 'Missing matching host admission receipt')
        require(task.get('contract_id') == envelope.get('contract_id') == 'planner_handoff/contract.json'
                and task['constraints'].get('contract_sha256') == contract_sha and task['revision'] == 1
                and task['constraints'].get('lab_delivery') == 'custody'
                and profile(task['target']) == profile(original['target']) == BLUEZONE
                and all(task[key] == envelope[key] for key in
                        ('objective', 'constraints', 'allowed_effects', 'target', 'budget', 'source', 'operator_labels'))
                and task['allowed_effects'] == original['allowed_effects'],
                'Stored task input differs from its admission')
        seeded = taskgraph.plan_get(store, task_id, rev=1)
        planned = object_file(handoff / 'plan.json')['nodes']
        def node_edges(nodes):
            return {n['node_id']: (n['node_contract'], sorted(n['depends_on'])) for n in nodes}
        require(node_edges(seeded['nodes']) == node_edges(planned) == node_edges(graph['nodes']),
                'The persisted graph seed differs from the admitted graph')
        current = taskgraph.plan_get(store, task_id)
        require(current['rev'] >= 1, 'Missing persisted graph lineage')
        # Refuse external blob locations before using the Store's digest verification.
        for row in store._db.execute('SELECT location FROM artifacts WHERE task_id=?', (task_id,)):
            artifact = retained_path(home / row[0])
            require(artifact.is_relative_to(home / 'artifacts'), 'Factory artifact escapes the original store')
        records = store.dump(task_id)
        verifier_evidence = _verifier_evidence_digest(store, task_id)
        attempts = sorted(records['attempts'], key=lambda row: row['attempt_id'])
        require(any(row['artifact_id'] == f'release-contract:{contract_sha}' and row['sha256'] == contract_sha
                    for row in records['artifacts']), 'Admitted contract artifact digest differs')
        busy = any(row['state'] in ACTIVE | {'unknown'} for row in records['attempts'])
        from .scheduler_actions import pending_decisions
        busy = busy or bool(pending_decisions(store, task_id))
        done = {node['node_id'] for node in current['nodes']
                if node['kind'] == 'deliver' and node['state'] == 'done'}
        sources = _delivery_sources(SimpleNamespace(store=store), task_id) if done else []
        require({row['node_id'] for row in sources} == done, 'Completed Factory delivery lacks source custody')
        paused, pause_release = _factory_pause_checkpoint(store, task_id, state)
        pause = run_pause.current(store, task_id) if paused else None
        if pause is not None:
            native = store._db.execute('SELECT host_run FROM observations WHERE obs_id=?',
                                       (pause['obs_id'],)).fetchone()
            if (json.loads(native[0]).get('module') != run_pause.__name__
                    or outcome != 'paused' or busy or records['attempts'] or state.get('pending_attempts')
                    or type(state.get('finished')) not in (int, float) or pause['at'] > state['finished']
                    or not str(state.get('stop_reason') or '').startswith(run_pause.describe(pause) + ' (PAUSE.md;')):
                pause = None
        if paused:
            action = 'factory_paused'
        elif busy:
            action = 'factory_work_unresolved'
        elif outcome == 'delivered':
            require(done, 'Delivered Factory state lacks custody')
            action = 'batch_delivered'
        elif outcome in TERMINAL | {'end_run'}:
            action = 'factory_terminal'
        else:
            action = 'resume_batch'

    pipeline = dict(intent_id=metadata['source_intent_id'], plan_id=plan_id, run_id=run_id)
    # The feed cursor moves on every observation, including the native release.
    # Bind the task and relevant durable evidence independently of that counter.
    task_pin = {key: value for key, value in task.items() if key != 'evidence_cursor'}
    signature = dict(pipeline, intent=intent_sha, admission=receipt, task=digest(encoded(task_pin).encode()),
                     envelope=file_digest(handoff / 'task.json'), session=file_digest(state_path),
                     graph=digest(encoded(current).encode()), attempts=digest(encoded(attempts).encode()),
                     verifier_evidence=verifier_evidence)
    if pause_release is not None:
        signature['pause_release'] = pause_release['obs_id']
        signature['pause_release_receipt'] = digest(encoded(pause_release).encode())
    return Batch(home, task_id, pipeline, signature, count, task['allowed_effects'], action, sources,
                 revision, source, parent, pause)


def certify_completion(directory, request):
    wave = directory.name
    pins = {name: file_digest(directory / name)
            for name in ('wave-result.json', 'wave-handoff.json', f'{wave}-leaderboard.json')}
    result = completed_wave(directory, request)
    handoff = object_file(directory / 'wave-handoff.json')
    require(handoff.get('continuous_campaign_id') == request['campaign_id']
            and parse_dimension_shape(handoff['dimension_shape']) == parse_dimension_shape(request['dimension_shape'])
            and handoff.get('parent_winner') == (request.get('parent') or {}).get('id'),
            'Completion belongs to a different campaign request')
    batches = [inspect_batch(directory, request, home) for home in batch_dirs(directory)]
    pipeline = handoff['pipeline']
    require(all(batch.state == 'batch_delivered' for batch in batches)
            and len(pipeline) == len(batches)
            and all(all(record.get(key) == value for key, value in batch.pipeline.items())
                    and record.get('batch_id', batch.task_id) == batch.task_id
                    and record.get('requested_size', batch.count) == batch.count
                    for record, batch in zip(pipeline, batches, strict=True))
            and sum(batch.count for batch in batches) == request['deliveries_per_run']
            and result['intent_id'] == batches[0].pipeline['intent_id'],
            'Incomplete or inconsistent Factory batches in wave completion')
    sources = {(row['package_id'], row['node_id'], encoded(row['source'])): row['bundle_sha256']
               for batch in batches for row in batch.sources}
    deliveries = handoff['deliveries']
    require(deliveries and len({row['combo_id'] for row in deliveries}) == len(deliveries)
            and len({row['source']['head_tree'] for row in deliveries}) == len(deliveries)
            and len(deliveries) <= request['deliveries_per_run']
            and all((row['package_id'], row['node_id'], encoded(row['source'])) in sources for row in deliveries),
            'Wave deliveries differ from the admitted source custody')
    require(all('bundle_sha256' not in row or row['bundle_sha256']
                == sources[row['package_id'], row['node_id'], encoded(row['source'])] for row in deliveries),
            'Wave bundle digest differs from original Factory custody')
    winner = result['winner']
    winning_source = next(row['source'] for row in deliveries if row['combo_id'] == winner['id'])
    require(all(winning_source[key] == winner[key] for key in ('base_commit', 'head_tree')),
            'Winner differs from the admitted source')
    from .lab_build import _git
    repo = retained_path(directory / 'winner-source', directory=True)
    require(_git(repo, 'rev-parse', 'HEAD') == winner['commit']
            and _git(repo, 'rev-parse', 'HEAD^{tree}') == winner['head_tree'],
            'Winning checkout differs from the certified source')
    gpus, inputs_sha = _gpu_pin(directory)
    require(gpus and set(handoff['gpu_ids']) == gpus and len(handoff['gpu_ids']) == 2,
            'Completion lacks matching paired GPU evidence')
    pins['lab/inputs.json'] = inputs_sha
    board = object_file(directory / f'{wave}-leaderboard.json')
    require(len({row['id'] for row in board['results']}) == len(board['results']),
            'Retained leaderboard has duplicate candidate IDs')
    winner_row = next(row for row in board['results'] if row['id'] == winner['id'])
    for tier in ('tier1', 'tier2'):
        receipt = directory / 'lab' / f"{winner['id']}-{tier}.json"
        require(re.fullmatch(re.escape(wave) + r'-[1-9][0-9]*', winner['id'])
                and object_file(receipt)['results'] == winner_row['gpu_results'][tier],
                'Leaderboard winner differs from retained paired measurements')
        pins[f'lab/{receipt.name}'] = file_digest(receipt)
    require(all(file_digest(directory / name) == sha for name, sha in pins.items()),
            'Completion files changed during inspection')
    return result, dict(pins=pins, batches=[batch.signature for batch in batches])


def _gpu_pin(directory):
    path = directory / 'lab' / 'inputs.json'
    if not path.exists() and not path.is_symlink():
        return set(), None
    ids = object_file(path)['gpu_ids']
    require(isinstance(ids, list) and len(ids) == len(set(ids)) == 2
            and all(GPU_UUID.fullmatch(id_) for id_ in ids), 'Invalid retained physical GPU identities')
    return set(ids), file_digest(path)


def _campaign(root, campaign_id, iteration):
    wave = wave_id(campaign_id, iteration)
    path = root / '.campaigns' / f'{campaign_id}.json'
    campaign = object_file(path)
    rows = campaign['iterations']
    size = campaign['iterations_k']
    require(campaign.get('schema') == 'factory.continuous-run/1' and campaign.get('campaign_id') == campaign_id
            and type(size) is int and 1 <= iteration <= size <= 20 and len(rows) == size
            and rows[iteration - 1].get('iteration') == iteration
            and campaign.get('execution_mode') == 'live' and campaign.get('target_profile') == BLUEZONE,
            'Campaign record does not match the requested live iteration')
    return path, campaign, rows[iteration - 1], root / wave


def _active_request(campaign, row, directory, iteration):
    request = object_file(directory / 'wave-request.json')
    count = request.get('deliveries_per_run')
    require(campaign.get('current_iteration') == iteration and campaign.get('completed_iterations') == iteration - 1
            and campaign.get('wave_id') == row.get('wave_id') == request.get('wave_id') == directory.name
            and request.get('campaign_id') == campaign['campaign_id'] and type(request['iteration']) is int
            and request['iteration'] == iteration and row.get('status') == 'running' and not campaign.get('error')
            and type(campaign['stop_after_current']) is bool
            and type(count) is int and 1 <= count <= 128 and row['deliveries_budget'] == count,
            'Campaign does not own an unfinished copy of this wave')
    require(all(request.get(key) == campaign.get(key) for key in
                ('iterations_k', 'deliveries_per_run', 'target_profile', 'prompt', 'dimension_shape',
                 'profile_tier', 'profiling'))
            and all(request.get(key) == row.get(key) for key in ('parent_winner', 'resolved_parent_winner'))
            and (request.get('parent') or {}).get('id') == row.get('resolved_parent_winner')
            and isinstance(request['prompt'], str) and request['prompt'].strip(),
            'Wave request differs from the campaign checkpoint')
    return request


def _preview(root, campaign_id, iteration, batch_index):
    path, campaign, row, directory = _campaign(root, campaign_id, iteration)
    report = dict(campaign_id=campaign_id, iteration=iteration, wave_id=directory.name)
    if row['status'] == 'completed' and campaign['completed_iterations'] >= iteration:
        return dict(report, action='already_consumed'), None
    if campaign.get('status') in {'paused', 'failed', 'completed', 'stopped_gracefully', 'cancelled'}:
        return dict(report, action='campaign_inactive'), None
    require(campaign.get('status') in {'running', 'stopping_after_current'}, 'Unknown campaign lifecycle state')
    request = _active_request(campaign, row, directory, iteration)
    retained_path(root / '.gui-wave.lock')
    pins = dict(campaign=digest(encoded(campaign).encode()), request=file_digest(directory / 'wave-request.json'))
    result_path = directory / 'wave-result.json'
    if result_path.exists() or result_path.is_symlink():
        result = object_file(result_path)
        if result.get('status') == 'failed' and result.get('wave_id') in (None, directory.name):
            return dict(report, action='wave_failed'), None
        result, completion = certify_completion(directory, request)
        return dict(report, action='consume_completion', checkpoint=digest(encoded(dict(pins, **completion)).encode())), result

    homes = batch_dirs(directory)
    require(1 <= batch_index <= len(homes), 'Requested batch has no original admission')
    batch = inspect_batch(directory, request, homes[batch_index - 1])
    previous = [inspect_batch(directory, request, home) for home in homes[:batch_index - 1]]
    require(all(item.state == 'batch_delivered' for item in previous)
            and sum(item.count for item in [*previous, batch]) <= request['deliveries_per_run'],
            'Prior Factory batches are incomplete or exceed the wave delivery budget')
    _, gpu_sha = _gpu_pin(directory)
    pins.update(batches=[item.signature for item in [*previous, batch]], gpu_inputs=gpu_sha)
    if batch.state == 'resume_batch':
        require(batch_index == len(homes), 'A later batch was admitted before the requested batch completed')
        require(not any((directory / file).exists() for file in
                        ('wave-handoff.json', f'{directory.name}-leaderboard.json', 'winner-source', 'builds')),
                'Partial wave finalization requires reconciliation by its originating runner')
    return dict(report, action=batch.state, task_id=batch.task_id, batch=batch_index, run_id=batch.pipeline['run_id'],
                checkpoint=digest(encoded(pins).encode())), batch


def recovery(root, campaign_id, iteration, batch_index, *, expected=None, rollback=False):
    report, detail = _preview(root, campaign_id, iteration, batch_index)
    action = report['action']
    if action == 'resume_batch':
        report['reviewer_configured'] = reviewer_configured()
    if rollback:
        return dict(report, rollback='quiesce_runner_and_preserve_checkpoints', files_changed=0)
    if expected is None or action not in {'resume_batch', 'consume_completion'}:
        return report

    directory = root / report['wave_id']
    with ExitStack() as locks:
        locks.enter_context(file_lease(root / '.gui-wave.lock', WAVE_CONFLICT))
        homes = batch_dirs(directory)
        for home in homes:
            locks.enter_context(file_lease(home / 'controller.lock', 'Another controller owns the retained Factory store'))
        current, detail = _preview(root, campaign_id, iteration, batch_index)
        require(current == {k: v for k, v in report.items() if k != 'reviewer_configured'}
                and current['checkpoint'] == expected, 'Recovery checkpoint changed; repeat the diagnostic')
        if action == 'consume_completion':
            status = consume_completion(root, campaign_id, iteration, detail)
            return dict(current, action='completion_consumed', campaign_status=status)

        try:
            worker_preflight()
        except ValueError as exc:
            raise RecoveryError(str(exc)) from None
        gpus = _gpu_ids()
        pinned, _ = _gpu_pin(directory)
        require(not pinned or set(gpus) == pinned, 'Physical GPUs differ from retained Lab pins')
        locks.enter_context(gpu_locks(gpus))
        result = resume_admitted_batch(detail)
        outcome = result.get('outcome')
        return dict(current, action='batch_released', factory_outcome=outcome
                    if outcome in TERMINAL | {'partial', 'paused', 'waiting'} else 'unconfirmed')


def consume_completion(root, campaign_id, iteration, result):
    from .cockpit_adapters import apply_iteration_completion

    path, campaign, row, directory = _campaign(root, campaign_id, iteration)
    _active_request(campaign, row, directory, iteration)
    apply_iteration_completion(campaign, row, result, time.time())
    campaign.pop('phase', None)
    if campaign['status'] == 'running':
        campaign['phase'] = 'Awaiting next iteration'
    atomic_json(path, campaign)
    return campaign['status']


def resume_admitted_batch(batch, *, dispatch_check=None):
    # The caller holds this store's existing Controller flock.
    controller = Controller(batch.home, grants=batch.grants)

    @contextmanager
    def checked_entry():
        # Native graph edits use the same SQLite writer lock. Serialize the
        # admission check at _run entry, then allow ordinary in-run mutations.
        with controller.store._transaction(inject=False):
            dispatch_check()
        yield

    try:
        entry = checked_entry() if dispatch_check is not None else nullcontext()
        return asyncio.run(controller._run(batch.task_id, entry))
    finally:
        controller.store.close()


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--campaign', required=True)
    parser.add_argument('--iteration', type=int, required=True)
    parser.add_argument('--batch', type=int, default=1)
    parser.add_argument('--continue-campaign', action='store_true',
                        help='Continue the original wave and the remaining campaign schedule')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--apply', metavar='CHECKPOINT')
    mode.add_argument('--rollback-dry-run', action='store_true')
    args = parser.parse_args(argv)
    try:
        root = retained_path(args.root.expanduser().absolute(), directory=True)
        # This CLI owns its process environment. Use the same resolved settings
        # for diagnostics, reviewer preflight and execution as a fresh worker.
        env = worker_environment()
        os.environ.clear()
        os.environ.update(env)
        if args.continue_campaign:
            from .gui_campaign_continuation import continue_campaign
            report = continue_campaign(root, args.campaign, args.iteration, expected=args.apply,
                                       rollback=args.rollback_dry_run)
        else:
            report = recovery(root, args.campaign, args.iteration, args.batch,
                              expected=args.apply, rollback=args.rollback_dry_run)
    except RecoveryError as exc:
        print(json.dumps(dict(action='blocked', reason=str(exc))))
        return 2
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, StopIteration,
            RuntimeError, FactoryError, sqlite3.Error, subprocess.SubprocessError, yaml.YAMLError):
        print(json.dumps(dict(action='blocked', reason='Retained evidence is invalid, unreadable, or already owned')))
        return 2
    print(json.dumps(report, sort_keys=True))
    return 0

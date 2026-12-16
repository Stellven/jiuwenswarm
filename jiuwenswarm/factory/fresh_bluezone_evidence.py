"""Durable source custody and independent certification for fresh Bluezone."""
from collections import deque
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from statistics import mean
from tarfile import TarError

from . import bluezone_runtime, fresh_bluezone as fresh, lab_build
from .store import NotFound, Store


BATCH_FILE = re.compile(r'batch-([1-9][0-9]*)\.json')
RUN_DIRECTORY = r'[0-9]{8}T[0-9]{6}Z-[a-f0-9]{6}'
CUSTODY_KEYS = ('node_id', 'artifact_id', 'custody_id', 'package_id', 'bundle_sha256', 'source', 'cell')


def custody_rows(store, batch, directory, nodes=None):
    from .gui_wave_executor import _delivery_sources

    from .gui_wave_executor import read_object

    shape = read_object(directory / 'wave-request.json')['dimension_shape']
    matrix = fresh.cells_for(shape)
    rows = _delivery_sources(store, batch['task_id'], nodes)
    fresh.bind_deliveries(rows, batch['cells'])
    for row in rows:
        row.update(id=f"{directory.name}-{matrix.index(tuple(row['cell'])) + 1}",
                   batch_id=batch['batch_id'])
    return sorted(rows, key=lambda row: row['node_id'])


def retain_custody(store, batch, path, *, nodes=None):
    from .gui_wave_executor import write_json

    rows = custody_rows(store, batch, path.parent, nodes)
    custody = [{key: row[key] for key in CUSTODY_KEYS} for row in rows]
    if custody != batch.get('source_custody'):
        batch.update(admitted=[row['node_id'] for row in rows], source_custody=custody)
        write_json(path, batch)
    return rows


def recover_custody(directory):
    """Recover any last committed custody when the worker could not publish it."""
    from . import run_record, scheduler_handoff
    from .gui_wave_executor import read_object, write_json

    for path in directory.glob('batch-*.json'):
        match = BATCH_FILE.fullmatch(path.name)
        if not match or path.is_symlink():
            continue
        try:
            batch = read_object(path)
            if 'scheduler_outcome' in batch or not batch.get('graph_sha256'):
                continue
            home = _inside(directory, directory / f'factory-{match[1]}')
            _inside(home, home / 'factory.sqlite')
            with Store.open_readonly(home) as store:
                if not batch.get('task_id'):
                    task_id = read_object(_inside(home, home / 'planner_handoff' / 'task.json'))['task_id']
                    admission = run_record.planner_handoff_receipt(store, task_id)
                    run_id = scheduler_handoff.compute_run_id(home, task_id)
                    if (not admission or admission['run_id'] != run_id
                            or admission['outputs']['graph.json'] != batch['graph_sha256']):
                        continue
                    batch.update(task_id=task_id, run_id=run_id, admitted=[], source_custody=[])
                    write_json(path, batch)
                retain_custody(store, batch, path)
        except (OSError, ValueError, KeyError, TypeError, NotFound, TarError, lab_build.BuildError, sqlite3.Error):
            # Keep the last usable checkpoint if the native store is unavailable.
            continue


def measurement_delivery(batch, row):
    return {**{key: batch[key] for key in ('batch_id', 'task_id', 'plan_id', 'graph_sha256')},
            **{key: row[key] for key in CUSTODY_KEYS if key != 'cell'}}


def _inside(root, path):
    if not path.is_relative_to(root) or path.resolve(strict=True) != path:
        raise ValueError('Bluezone evidence escaped its wave')
    return path


def verify_planned_intent(graph, record, intent_id, digest):
    if (record.get('format') != 'factory.plan-record/1' or record.get('outcome') != 'accepted'
            or any(document.get('contract_digest') != digest or document.get('intent_run_id') != intent_id
                   for document in (graph, record))):
        raise ValueError('Bluezone retained Intent contract differs from the Planner-admitted contract')


def _batch_sources(directory, handoff, expected_inputs):
    from . import run_record, scheduler_handoff
    from .gui_wave_executor import _planner_batch_failure, read_object

    shape = read_object(directory / 'wave-request.json')['dimension_shape']
    if shape != handoff['dimension_shape']:
        raise ValueError('Bluezone handoff changed the admitted shape')
    queue = deque((tuple(cells), None) for cells in fresh.batches(shape))
    paths = {int(match[1]): path for path in directory.glob('batch-*.json')
             if (match := BATCH_FILE.fullmatch(path.name))}
    rows, accepted, failures = {}, [], []
    for index in range(1, len(paths) + 1):
        batch = read_object(_inside(directory, paths[index]))
        cells, retry_of = queue.popleft()
        batch_id = f'{directory.name}-batch{index}'
        if (batch.get('batch_id') != batch_id or batch.get('wave_id') != directory.name
                or batch.get('retry_of') != retry_of or tuple(map(fresh.original_cell, batch['requested_cells'])) != cells
                or batch.get('requested_size') != len(cells)
                or not re.fullmatch('intent-' + RUN_DIRECTORY, batch.get('intent_id', ''))
                or not re.fullmatch('plan-' + RUN_DIRECTORY, batch.get('plan_id', ''))):
            raise ValueError('Bluezone batch changed its original cell partition or run identity')
        plan = _inside(directory, directory / batch['plan_id'])
        if batch.get('planner_failure'):
            status = read_object(_inside(plan, plan / 'status.json'))
            if (len(cells) < 2 or batch['planner_failure'] != 'tlc_timeout'
                    or _planner_batch_failure(status, plan) != 'tlc_timeout' or batch.get('task_id')):
                raise ValueError('Bluezone completion substituted an unadmitted batch')
            failures.append(dict(batch, round=status['round'], phase='planner', reason='tlc_timeout'))
            left, right = fresh.split(cells)
            queue.extendleft(((right, batch_id), (left, batch_id)))
            continue
        graph_path = _inside(plan, plan / 'graph.json')
        graph_bytes = graph_path.read_bytes()
        graph = json.loads(graph_bytes)
        binding = {node: list(cell) for node, cell in fresh.bind_cells(graph, cells).items()}
        if (binding != batch.get('cells') or batch.get('scheduler_outcome') != 'delivered'
                or hashlib.sha256(graph_bytes).hexdigest() != batch.get('graph_sha256')):
            raise ValueError('Bluezone cell mapping differs from its admitted Planner graph')
        intent_contract = _inside(directory, directory / batch['intent_id'] / 'contract.yaml')
        intent_digest = lab_build.sha256_file(intent_contract)
        if intent_digest != batch.get('contract_sha256'):
            raise ValueError('Bluezone retained Intent contract differs from the planned batch')
        home = _inside(directory, directory / f'factory-{index}')
        _inside(home, home / 'factory.sqlite')
        plan_record = _inside(plan, plan / 'plan-record.json').read_bytes()
        verify_planned_intent(graph, json.loads(plan_record), batch['intent_id'], intent_digest)
        admitted_graph = _inside(home, home / 'planner_handoff' / 'graph.json')
        if lab_build.sha256_file(admitted_graph) != batch['graph_sha256']:
            raise ValueError('Bluezone admitted Scheduler graph differs from the Planner graph')
        with Store.open_readonly(home) as store:
            task_id = batch['task_id']
            admission = run_record.planner_handoff_receipt(store, task_id)
            task = store.get_task(task_id)
            if (not admission or any(admission.get('source_' + key) != batch[key]
                                     for key in ('intent_id', 'plan_id'))
                    or admission['outputs']['graph.json'] != batch['graph_sha256']
                    or admission['plan_record_sha256'] != hashlib.sha256(plan_record).hexdigest()
                    or admission['run_id'] != batch.get('run_id')
                    or admission['run_id'] != scheduler_handoff.compute_run_id(home, task_id)
                    or task['source']['pre_integration_commit'] != expected_inputs['seed']['commit']):
                raise ValueError('Bluezone batch lacks matching Scheduler admission')
            sources = custody_rows(store, batch, directory)
        if ([{key: row[key] for key in CUSTODY_KEYS} for row in sources] != batch.get('source_custody')
                or [row['node_id'] for row in sources] != batch.get('admitted')
                or {row['node_id'] for row in sources} != binding.keys()):
            raise ValueError('Bluezone batch lacks complete current source custody')
        for row in sources:
            if row['id'] in rows:
                raise ValueError('Bluezone source custody duplicated an original cell')
            rows[row['id']] = (row, measurement_delivery(batch, row))
        accepted.append(batch)
    if queue or len(rows) != len(fresh.cells_for(shape)) or handoff.get('pipeline') != accepted or handoff.get('batch_failures', []) != failures:
        raise ValueError('Bluezone batch custody does not cover the original wave')
    return rows


def _paired_tier(directory, row, tier, metadata, gpu_ids, budget, stock=None):
    from .gui_wave_executor import read_object
    from .gui_wave_lab import sample_result, validate_fresh_samples

    lab = directory / 'lab'
    receipt = read_object(_inside(directory, lab / f"{row['id']}-tier{tier}.json"))
    if any(receipt.get(key) != value for key, value in metadata.items()):
        raise ValueError('Bluezone paired Lab receipt does not match its native inputs and delivery')
    results = receipt['results']
    samples = receipt['samples']
    traces = receipt['loaded_runtime_libraries']
    if (len(results) != len(gpu_ids) or {result['gpu'] for result in results} != gpu_ids
            or samples.keys() != gpu_ids or traces.keys() != gpu_ids
            or results != row['gpu_results'][f'tier{tier}']):
        raise ValueError('Bluezone paired Lab receipt lacks matching samples and results')
    for result in results:
        gpu, peak = result['gpu'], result['vram_peak_mib']
        validate_fresh_samples(samples[gpu], tier, peak, budget)
        bluezone_runtime.verify_trace(traces[gpu], metadata['runtime_libraries'], metadata['executable_sha256'])
        control = stock[gpu] if stock is not None else samples[gpu]
        if result != sample_result(gpu, samples[gpu], peak, control):
            raise ValueError('Bluezone paired Lab samples do not support the measured result')
    return samples


def _measurement(directory, row, binding, pins, gpu_ids, budget, control=None):
    stock = control is None
    tiers = {}
    for tier in ((1, 2) if row['stage1_ok'] else (1,)):
        tiers[tier] = _paired_tier(
            directory, row, tier, dict(binding, id=row['id'], tier=tier, wave_id=directory.name, input_sha256=pins),
            gpu_ids, budget, control[tier] if control else None,
        )
    observations = row['gpu_results']
    stage1 = all(sample['parity'] for sample in observations['tier1'])
    parity = stage1 and all(sample['parity'] for sample in observations['tier2'])
    if (row['stage1_ok'] != stage1 or row['parity'] != parity
            or observations.keys() != {f'tier{tier}' for tier in tiers}):
        raise ValueError('Bluezone leaderboard parity differs from paired Lab evidence')
    if parity:
        rate = mean(sample['decode_tok_s'] for sample in observations['tier2'])
        if row['decode_tok_s'] != rate:
            raise ValueError('Bluezone leaderboard decode rate differs from paired Lab evidence')
    if not stock and parity:
        pair = observations['tier2']
        if (row.get('ttft_ms_p95') != max(sample['ttft_p95_ms'] for sample in pair)
                or row.get('itl_ms_p95') != max(sample['itl_p95_ms'] for sample in pair)
                or row.get('vram_peak_mib') != max(sample['vram_peak_mib'] for sample in pair)):
            raise ValueError('Bluezone leaderboard latency or memory differs from paired Lab evidence')
    return tiers


def certify(directory, handoff, board, expected_inputs, result):
    from .gui_wave_executor import _winner, read_object
    from .gui_wave_lab import KV

    try:
        fresh.verify_matrix(handoff, board, expected_inputs)
        sources = _batch_sources(directory, handoff, expected_inputs)
        inputs = read_object(_inside(directory, directory / 'lab' / 'inputs.json'))
        stock_pin = expected_inputs['stock']
        pins = {'stock': stock_pin['executable_sha256'], 'model': expected_inputs['model']['sha256']}
        if (inputs['sha256'] != pins or inputs['fresh_inputs'] != expected_inputs or inputs['kv'] != KV
                or inputs['model_size'] != expected_inputs['model']['size'] or inputs['quant'] != fresh.MODEL['quant']
                or inputs['gpu_ids'] != handoff['gpu_ids']):
            raise ValueError('Bluezone Lab input receipt differs from the admitted wave')
        gpus, budget = set(inputs['gpu_ids']), handoff['vram_limit_mib']
        cuda_libraries = expected_inputs['cuda_runtime_libraries']
        stock, = [row for row in board['results'] if row.get('role') == 'baseline']
        if stock.get('id') != 'stock-q4-k-m' or stock.get('cell') is not None:
            raise ValueError('Bluezone reference is not the fixed paired stock control')
        stock_samples = _measurement(directory, stock, {
            'cell': None, 'delivery': None, 'runtime': {}, 'executable_sha256': pins['stock'],
            'runtime_libraries': {**stock_pin['runtime_libraries'], **cuda_libraries},
        }, pins, gpus, budget)
        deliveries = {row['combo_id']: row for row in handoff['deliveries']}
        for row in board['results']:
            if row is stock:
                continue
            delivery = deliveries[row['id']]
            native, binding = sources[row['id']]
            if (row['cell'] != native['cell'] or any(delivery.get(key) != native[key]
                    for key in ('cell', 'node_id', 'batch_id', 'package_id', 'bundle_sha256', 'source'))):
                raise ValueError('Bluezone summary changed an original cell or its admitted source')
            build_path = _inside(directory, directory / 'builds' / f"{row['id']}.json")
            build = read_object(build_path)
            if row.get('status') == 'build_failed':
                if (build.get('status') != 'build_failed' or build.get('cell') != native['cell']
                        or delivery.get('executable_sha256') is not None):
                    raise ValueError('Bluezone failed build receipt differs from the admitted cell')
                continue
            executable = _inside(directory / 'builds' / f".{row['id']}", Path(build['app']) / 'llama-server')
            if (build['schema'] != lab_build.BUILD or build['status'] != 'succeeded' or build['image_built'] is not False
                    or build['recipe'] != 'source-only' or build['cell'] != native['cell'] or build['delivery'] != binding
                    or any(build[key] != native['source'][key] for key in ('base_commit', 'head_tree'))
                    or lab_build.sha256_file(executable) != build['executable_sha256']
                    or build['executable_sha256'] != delivery['executable_sha256']):
                raise ValueError('Bluezone native build differs from the admitted source or executable')
            bluezone_runtime.verify_libraries(executable, build['runtime_libraries'])
            _measurement(directory, row, {
                'cell': native['cell'], 'delivery': dict(binding, build_sha256=lab_build.sha256_file(build_path)),
                'executable_sha256': build['executable_sha256'], 'runtime': build['runtime'],
                'runtime_libraries': {**build['runtime_libraries'], **cuda_libraries},
            }, pins, gpus, budget, stock_samples)
        winner = _winner(handoff, board)
        source = sources[winner['id']][0]['source']
        retained = result['winner']
        checkout = _inside(directory, directory / 'winner-source')
        if (any(retained.get(key) != winner[key] for key in ('id', 'cell', 'quant', 'decode_tok_s'))
                or any(retained.get(key) != source[key] for key in ('base_commit', 'head_tree'))
                or lab_build._git(checkout, 'rev-parse', 'HEAD') != retained['commit']
                or lab_build._git(checkout, 'rev-parse', 'HEAD^{tree}') != source['head_tree']
                or lab_build._git(checkout, 'rev-parse', 'HEAD^') != source['base_commit']):
            raise ValueError('Bluezone retained winner does not match the certified cell and source')
        return winner
    except (KeyError, TypeError, AttributeError, IndexError, NotFound, sqlite3.Error) as exc:
        raise ValueError('Fresh Bluezone native evidence is missing or invalid') from exc

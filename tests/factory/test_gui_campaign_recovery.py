"""CPU-only regression coverage for the managed wave entry point."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import pytest
import yaml

from jiuwenswarm.factory import gui_wave_recovery as recovery
from jiuwenswarm.factory import planner, run_pause, scheduler_handoff, taskgraph
from jiuwenswarm.factory.controller import Controller
from jiuwenswarm.factory.gui_wave_executor import BLUEZONE, WaveExecutor, wave_id
from jiuwenswarm.factory.gui_wave_isolation import file_lease, gpu_locks, measurement_lease
from jiuwenswarm.factory.lab_manager import LabManager
from jiuwenswarm.factory.store import Store

from test_lab_build import git
from test_node_contracts import finalize_planned_node, lab_task, tiny_nodes, write_contract


class CampaignRecoveryTests(unittest.TestCase):
    def test_retained_worker_completion_is_adopted_without_launch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            campaign_id = 'crun-0123456789ab'
            wave = wave_id(campaign_id, 1)
            directory = root / wave
            directory.mkdir()
            campaign = {'campaign_id': campaign_id, 'iterations': []}
            spec = {'iteration': 1, 'target_profile': BLUEZONE}
            (directory / 'wave-request.json').write_text(json.dumps(dict(
                spec, campaign_id=campaign_id, wave_id=wave, parent=None,
            )))
            candidate = f'{wave}-1'
            pair = [{'gpu': gpu, 'parity': True, 'decode_tok_s': 100} for gpu in ('fixture-0', 'fixture-1')]
            (directory / f'{wave}-leaderboard.json').write_text(json.dumps({
                'campaign_id': wave, 'results': [{'id': candidate, 'parity': True, 'stage1_ok': True,
                                                'decode_tok_s': 100, 'gpu_results': {'tier1': pair, 'tier2': pair}}],
            }))
            (directory / 'wave-handoff.json').write_text(json.dumps({
                'schema': 'factory.wave-handoff/1', 'campaign_id': wave, 'target_profile': BLUEZONE,
                'deliveries': [{'combo_id': candidate}],
            }))
            result = directory / 'wave-result.json'
            result.write_text(json.dumps({
                'status': 'completed', 'wave_id': wave, 'winner': {'id': candidate, 'decode_tok_s': 100},
            }))
            before = result.read_bytes()

            actual = WaveExecutor(root).run(campaign, 1, spec, ['must-not-launch'])

            self.assertEqual(actual['best_candidate_id'], candidate)
            self.assertEqual(result.read_bytes(), before)


# The hardware lease is a pair of ordinary provisioned lock files. The tests
# exercise flock and Factory persistence without calling any GPU tooling.
CAMPAIGN = 'crun-0123456789ab'
GPUS = ['GPU-00000000-0000-0000-0000-000000000001', 'GPU-00000000-0000-0000-0000-000000000002']


def put(path, document):
    path.write_text(json.dumps(document), encoding='utf-8')


def snapshot(root):
    return {str(path.relative_to(root)): recovery.file_digest(path) if path.is_file() else None
            for path in root.rglob('*')}


@pytest.fixture
def retained(tmp_path, monkeypatch, request):
    root = tmp_path / 'retained'
    directory = root / wave_id(CAMPAIGN, 1)
    task_id = directory.name + '-batch1'
    intent = directory / 'intent-fixture'
    plan_dir = directory / 'plan-fixture'
    home = directory / 'factory-1'
    continuation = getattr(request, 'param', None) == 'continue'
    for folder in (intent, plan_dir, root / '.campaigns'):
        folder.mkdir(parents=True)
    (root / '.gui-wave.lock').touch()
    prompt = 'Improve fixture decode'
    count = 2 if continuation else 1
    iterations = 5 if continuation else 2
    spec = dict(prompt=prompt, iteration=1, iterations_k=iterations, deliveries_per_run=count,
                campaign_id=CAMPAIGN, target_profile=BLUEZONE, dimension_shape={'C': 1, 'D': 1, 'R': 1},
                wave_id=directory.name, parent=None, parent_winner=None, resolved_parent_winner=None)
    active = dict(iteration=1, status='running', wave_id=directory.name, deliveries_budget=count,
                  best_candidate_id=None, best_decode_tok_s=None, intent_id=None, note='')
    campaign = dict(schema='factory.continuous-run/1', campaign_id=CAMPAIGN, status='running',
                    target_profile=BLUEZONE, execution_mode='live', dimension_shape=spec['dimension_shape'],
                    iterations_k=iterations, current_iteration=1, completed_iterations=0, wave_id=directory.name,
                    deliveries_per_run=count, stop_after_current=False, prompt=prompt, error=None, best_tok_s=None,
                    carry_over_best=True, initial_parent_winner=None,
                    iterations=[active, *(dict(iteration=i, status='pending', deliveries_budget=count,
                                               intent_id=None, best_candidate_id=None, note='')
                                          for i in range(2, iterations + 1))])
    campaign_path = root / '.campaigns' / f'{CAMPAIGN}.json'
    put(campaign_path, campaign)
    put(directory / 'wave-request.json', spec)
    if not continuation:
        (directory / 'lab').mkdir()
        put(directory / 'lab/inputs.json', dict(gpu_ids=GPUS, quant='Q4_K_M', suite='bluezone-varied-decode-v1'))
        put(directory / 'lab/stock-tier1.json', {'results': ['pre-existing synthetic measurement']})

    checkout = tmp_path / 'engine'
    git(tmp_path, 'init', '-q', str(checkout))
    (checkout / 'code').write_text('base')
    git(checkout, 'add', '-A')
    git(checkout, 'commit', '-m', 'base')
    revision = git(checkout, 'rev-parse', 'HEAD')
    tree = git(checkout, 'rev-parse', 'HEAD^{tree}')
    git(checkout, 'clone', '-q', str(checkout), str(directory / 'seed-source'))
    seed = 'fixture-original-seed'
    reference = Path('jiuwenswarm/factory/requirements/muse-q2-ttft-v2.contract.yaml')
    intent_contract = yaml.safe_load(reference.read_text())
    intent_contract['subject']['engine']['revision'] = revision
    intent_contract['subject']['machine'].update(name=BLUEZONE, hardware=BLUEZONE)
    intent_contract['subject']['machine']['platform']['gpu'] = 'RTX 4080 SUPER'
    contract_bytes = yaml.safe_dump(intent_contract).encode()
    (intent / 'contract.yaml').write_bytes(contract_bytes)
    (plan_dir / 'task_input.yaml').write_bytes(contract_bytes)
    contract_sha = recovery.digest(contract_bytes)
    put(intent / 'raw_input.json', {
        'schema': 'intent.task-input/1', 'task_id': task_id, 'intent': {'goal': prompt + ' batch 1'},
        'anchors': {'target_spec': BLUEZONE, 'engine': {'revision': revision}},
        'execution_constraints': {'dimension_shape': spec['dimension_shape']},
    })
    put(intent / 'status.json', dict(state='succeeded', outcome='accepted', contract_sha256=contract_sha,
                                    delivery_mode='source_only', delivery_count=1, parent_run=seed,
                                    parent_commit=revision, parent_tree=tree))
    declaration = tiny_nodes()['nodes'][-1]
    declaration.pop('predecessors')
    declaration.pop('inputs')
    declaration.update(stage='preliminary', verifier={'review': True})
    declaration['ccs'][0]['cc'] = 'factory.lab_manager'
    nodes = dict(format='factory.node-contracts/2', nodes=[declaration])
    write_contract(plan_dir, nodes)
    plan = planner.contract_plan(None, None, nodes)
    graph_task_id = 'plan-unrelated' if getattr(request, 'param', None) == 'plan-unrelated' else plan_dir.name
    graph = dict(schema='factory.taskgraph/1', task_id=graph_task_id, nodes=plan['nodes'], planner_run_id=plan_dir.name,
                 graph_id=plan_dir.name, intent_run_id=intent.name, contract_digest=contract_sha,
                 provenance={'parent': {'run_id': seed, 'commit': revision, 'tree': tree}},
                 delivery_mode='source_only', delivery_routes=[{'node_id': 'deliver'}],
                 verification=dict(static_checks=dict(passed=True), tlc=dict(passed=True)),
                 execution_model=dict(proven=True, max_parallel=1, exclusive={}))
    task = dict(task_id=task_id, objective=prompt, constraints=dict(lab_delivery='custody'),
                allowed_effects=['workspace.read'], target=BLUEZONE, budget=dict(max_turns=4, wall_clock_s=60),
                initial_run_config={}, component_cc='factory.lab_manager',
                source=dict(subpath='engine', pre_integration_commit=revision))
    for name, value in [('graph', graph), ('plan', plan), ('task', task)]:
        put(plan_dir / f'{name}.json', value)
    put(plan_dir / 'plan-record.json', dict(format='factory.plan-record/1', outcome='accepted',
                                            intent_run_id=intent.name, contract_digest=contract_sha,
                                            outputs={name: recovery.file_digest(plan_dir / name)
                                                     for name in scheduler_handoff.DELIVERABLE}))
    monkeypatch.setattr(scheduler_handoff, 'prepare_worker_login', lambda _: {'prepared': False})
    (home / 'agent-workspace').mkdir(parents=True)
    git(checkout, 'clone', '-q', str(checkout), str(home / 'agent-workspace/engine'))
    scheduler_handoff.ingest_graph_for_scheduler(plan_dir / 'graph.json', home, mode='live', prepare_checkout=True)
    (home / 'controller.lock').touch()
    (checkout / 'code').write_text('candidate')
    with Controller(home).store as store:
        finalize_planned_node(store, task_id, 'deliver')
        manager = LabManager(store, route='mailbox')
        shipped = manager.source_bundle(task_id, checkout, revision, include_base=True)
        lab_request = lab_task(dict(stock=shipped['subject'], cache=shipped['subject']))
        lab_request['contract']['id'] = task_id
        package = manager.compose(task_id, lab_request,
                                  contract_id='planner_handoff/contract.json', node_id='deliver')['package_id']
    put(home / 'sessions' / f'{task_id}.state.json', dict(turns=0, started=None, outcome=None, seen_attempts={},
                                                         missing_decision=False))
    monkeypatch.setenv('FACTORY_LAB_MAILBOX', str(tmp_path / 'mailbox'))
    monkeypatch.delenv('FACTORY_REVIEW_CMD', raising=False)
    monkeypatch.setenv('FACTORY_REVIEW_OPENAI_BASE_URL', 'https://reviewer.invalid')
    monkeypatch.delenv('FACTORY_REVIEW_MODEL', raising=False)
    monkeypatch.setenv('FACTORY_AGENT_OPENAI_BASE_URL', 'https://actor.invalid')
    monkeypatch.setattr(recovery, '_gpu_ids', lambda: pytest.fail('unexpected physical GPU access'))
    return root, directory, home, task_id, campaign_path, checkout, package


def cli(root, *args, code=0):
    command = [sys.executable, '-B', '-m', 'jiuwenswarm.factory.gui_wave_executor', 'recover',
               '--root', str(root), '--campaign', CAMPAIGN, '--iteration', '1', *args]
    result = subprocess.run(command, capture_output=True, text=True, timeout=30)
    assert result.returncode == code, (result.stdout, result.stderr)
    return json.loads(result.stdout)


def test_legacy_diagnostic_rollback_and_reviewer_gate(retained):
    root, directory, _, task_id, _, _, _ = retained
    before = snapshot(root)
    report = cli(root)
    assert report['action'] == 'resume_batch' and report['task_id'] == task_id
    assert report['reviewer_configured'] is False
    assert cli(root, '--rollback-dry-run') == dict(
        report, rollback='quiesce_runner_and_preserve_checkpoints', files_changed=0,
    )
    assert cli(root, '--continue-campaign')['lab_checkpoint'] == 'legacy_q4_k_m_varied_decode'
    assert 'reviewer' in cli(root, '--apply', report['checkpoint'], code=2)['reason']
    direct = subprocess.run([sys.executable, '-B', '-m', 'jiuwenswarm.factory.gui_wave_executor',
                             str(directory / 'wave-request.json'), str(directory / 'wave-result.json')],
                            capture_output=True, text=True, timeout=30)
    assert direct.returncode == 1 and 'explicit campaign recovery' in direct.stderr
    assert snapshot(root) == before


@pytest.mark.parametrize('owner', ['runner', 'controller', 'gpu'])
def test_recovery_rejects_existing_owners(retained, monkeypatch, tmp_path, owner):
    root, _, home, _, _, _, _ = retained
    report = cli(root)
    monkeypatch.setattr(recovery, 'worker_preflight', lambda: None)
    directory = tmp_path / 'leases'
    directory.mkdir()
    for gpu in GPUS:
        (directory / f'{gpu}.lock').touch()
    monkeypatch.setenv('FACTORY_GPU_LOCK_DIR', str(directory))
    if owner == 'gpu':
        monkeypatch.setattr(recovery, '_gpu_ids', lambda: dict(zip(GPUS, ('0', '1'))))
        lease = gpu_locks(GPUS[:1])
    else:
        path = root / '.gui-wave.lock' if owner == 'runner' else home / 'controller.lock'
        lease = file_lease(path, 'fixture conflict')
    before = snapshot(root)
    with lease, pytest.raises(RuntimeError, match='owns|reserved'):
        recovery.recovery(root, CAMPAIGN, 1, 1, expected=report['checkpoint'])
    assert snapshot(root) == before


def test_recovery_rejects_stale_admission_and_respects_campaign_pause(retained):
    root, directory, home, _, campaign_path, _, _ = retained
    report = cli(root)
    raw = (directory / 'wave-request.json').read_bytes()
    (directory / 'wave-request.json').write_bytes(raw + b'\n')
    assert cli(root, '--apply', report['checkpoint'], code=2)['reason'].startswith('Recovery checkpoint changed')
    (directory / 'wave-request.json').write_bytes(raw)
    graph = home / 'planner_handoff/graph.json'
    graph.write_bytes(graph.read_bytes() + b'\n')
    assert cli(root, code=2)['action'] == 'blocked'
    campaign = json.loads(campaign_path.read_text())
    put(campaign_path, dict(campaign, status='paused'))
    assert cli(root)['action'] == 'campaign_inactive'


def test_recovery_preserves_factory_pause_and_rejects_corrupt_custody(retained):
    root, _, home, task_id, _, _, _ = retained
    with Store(home) as store:
        run_pause.pause(store, task_id, 'Fixture operator pause')
        location, = store._db.execute(
            'SELECT location FROM artifacts WHERE task_id=? AND artifact_id LIKE ?', (task_id, 'release-contract:%'),
        ).fetchone()
    before = snapshot(root)
    paused = cli(root)
    assert paused['action'] == 'factory_paused'
    assert cli(root, '--apply', paused['checkpoint']) == paused
    assert snapshot(root) == before
    artifact = home / location
    artifact.write_bytes(artifact.read_bytes() + b'\n')
    assert cli(root, code=2)['action'] == 'blocked'


def test_recovery_reattaches_only_after_release_of_the_persisted_factory_pause(retained):
    root, _, home, task_id, _, _, _ = retained
    state_path = home / 'sessions' / f'{task_id}.state.json'
    state = json.loads(state_path.read_text())
    with Store(home) as store:
        pause = run_pause.pause(store, task_id, 'Fixture reviewer service failed', by='scheduler')
        put(state_path, dict(state, outcome='paused', finished=pause['at'],
                             stop_reason=run_pause.describe(pause) + ' (PAUSE.md; retained detail)'))
        assert cli(root)['action'] == 'factory_paused'
        resumed = run_pause.resume(store, task_id, 'Reviewer proof is verified')
        assert resumed['pause'] == pause['obs_id']
        report = cli(root)
        assert report['action'] == 'resume_batch' and report['task_id'] == task_id
        assert json.loads(state_path.read_text())['outcome'] == 'paused'

        replacement = run_pause.pause(store, task_id, 'Unrelated later host pause')
        assert cli(root)['action'] == 'factory_paused'
        assert run_pause.resume(store, task_id, 'Unrelated release')['pause'] == replacement['obs_id']
        assert cli(root)['action'] == 'factory_paused'

        blocked = run_pause.pause(store, task_id, 'Another host pause')
        store.append_observation(task_id, dict(kind=run_pause.KIND, values={
            'action': 'resume', 'by': 'operator', 'at': blocked['at'] + 1, 'pause': blocked['obs_id'],
        }))
        assert cli(root)['action'] == 'factory_paused'


@pytest.mark.parametrize('retained', ['plan-unrelated'], indirect=True)
def test_recovery_rejects_verified_graph_with_unrelated_identity(retained):
    root, *_ = retained
    assert cli(root, code=2)['reason'] == 'Retained graph differs from its verified admission'


@pytest.mark.parametrize('stop', [False, True])
def test_same_store_resume_and_original_campaign_completion(retained, monkeypatch, tmp_path, stop):
    root, directory, home, task_id, campaign_path, checkout, package = retained
    monkeypatch.setattr(recovery, 'worker_preflight', lambda: None)
    monkeypatch.setattr(recovery, '_gpu_ids', lambda: dict(zip(GPUS, ('0', '1'))))
    leases = tmp_path / 'gpu-leases'
    leases.mkdir()
    for gpu in GPUS:
        (leases / f'{gpu}.lock').touch()
    monkeypatch.setenv('FACTORY_GPU_LOCK_DIR', str(leases))
    calls = []

    def offline_controller(owner_home, *, grants):
        assert owner_home == home and grants == ['workspace.read']
        controller = Controller(owner_home, grants=grants, facade=actor)
        return controller

    async def actor(_query):
        calls.append(task_id)
        with pytest.raises(RuntimeError, match='reserved'), gpu_locks(GPUS):
            pass
        manager = LabManager(controller_holder[0].store, route='mailbox')
        manager.send(task_id, package, 'candidate', actor_node='deliver')
        yield {'event': 'chat.final'}

    controller_holder = []

    def same_controller(*args, **kwargs):
        ctrl = offline_controller(*args, **kwargs)
        controller_holder.append(ctrl)
        return ctrl

    monkeypatch.setattr(recovery, 'Controller', same_controller)
    report = cli(root)
    before_lab = snapshot(directory / 'lab')
    assert recovery.recovery(root, CAMPAIGN, 1, 1, expected=report['checkpoint'])['factory_outcome'] == 'delivered'
    assert cli(root, '--apply', report['checkpoint'])['action'] == 'batch_delivered'
    assert calls == [task_id] and snapshot(directory / 'lab') == before_lab
    with Store.open_readonly(home) as store:
        batch = recovery.inspect_batch(directory, json.loads((directory / 'wave-request.json').read_text()), home)
        assert taskgraph.plan_get(store, task_id)['nodes'][0]['state'] == 'done'
    source, = batch.sources
    winner = f'{directory.name}-1'
    git(checkout, 'add', '-A')
    git(checkout, 'commit', '-m', 'retained winner')
    winner_checkout = directory / 'winner-source'
    checkout.rename(winner_checkout)
    pins = dict(base_commit=source['source']['base_commit'], head_tree=source['source']['head_tree'],
                commit=git(winner_checkout, 'rev-parse', 'HEAD'))
    pair = [dict(gpu=gpu, parity=True, decode_tok_s=200, ttft_p95_ms=1, itl_p95_ms=1, vram_peak_mib=100)
            for gpu in GPUS]
    board = {'campaign_id': directory.name, 'results': [dict(
        id=winner, parity=True, stage1_ok=True, decode_tok_s=200, gpu_results={'tier1': pair, 'tier2': pair},
    )]}
    put(directory / f'{directory.name}-leaderboard.json', board)
    for tier in ('tier1', 'tier2'):
        put(directory / 'lab' / f'{winner}-{tier}.json', {'results': pair})
    put(directory / 'wave-handoff.json', dict(
        schema='factory.wave-handoff/1', campaign_id=directory.name, continuous_campaign_id=CAMPAIGN,
        target_profile=BLUEZONE, dimension_shape={'C': 1, 'D': 1, 'R': 1},
        pipeline=[dict(batch.pipeline, requested_size=1, batch_id=task_id)], gpu_ids=GPUS, vram_limit_mib=200,
        deliveries=[dict(combo_id=winner, source=source['source'], package_id=source['package_id'],
                         node_id=source['node_id'])],
    ))
    put(directory / 'wave-result.json', dict(status='completed', wave_id=directory.name,
                                             intent_id=batch.pipeline['intent_id'],
                                             winner=dict(id=winner, decode_tok_s=200, **pins)))
    campaign = json.loads(campaign_path.read_text())
    if stop:
        put(campaign_path, dict(campaign, stop_after_current=True, status='stopping_after_current'))
    before = snapshot(root)
    preview = cli(root)
    assert preview['action'] == 'consume_completion'
    assert cli(root, '--rollback-dry-run')['checkpoint'] == preview['checkpoint']
    assert snapshot(root) == before
    assert cli(root, '--apply', preview['checkpoint'])['action'] == 'completion_consumed'
    completed = json.loads(campaign_path.read_text())
    assert completed['campaign_id'] == CAMPAIGN and completed['iterations'][0]['wave_id'] == directory.name
    assert completed['completed_iterations'] == 1 and completed['best_tok_s'] == 200
    assert completed['status'] == ('stopped_gracefully' if stop else 'running')
    assert completed['iterations'][1]['status'] == ('skipped' if stop else 'pending')
    after = snapshot(root)
    assert {key for key in after if before.get(key) != after[key]} == {str(campaign_path.relative_to(root))}
    assert cli(root, '--apply', preview['checkpoint'])['action'] == 'already_consumed'
    assert cli(root, '--rollback-dry-run')['files_changed'] == 0
    assert snapshot(root) == after and calls == [task_id]


@pytest.mark.parametrize('retained', ['continue'], indirect=True)
def test_continuation_runs_only_remaining_batches_and_iterations(retained, monkeypatch, tmp_path, capsys):
    from jiuwenswarm.factory import ai_planner, controller, gui_campaign_continuation as continuation
    from jiuwenswarm.factory import gui_wave_executor as worker
    from jiuwenswarm.factory import gui_wave_lab, intent_compiler, tla_check

    root, directory, home, task_id, campaign_path, _, original_package = retained
    assert worker.wave_batch_sizes(128 - 4) == [4] * 31
    monkeypatch.setattr(tla_check, 'MAX_PARALLEL', 1)
    monkeypatch.setenv('FACTORY_PLANNER_MAX_PARALLEL', '1')
    monkeypatch.setattr(worker, 'worker_preflight', lambda: None)
    monkeypatch.setattr(worker, 'check_isolation', lambda: None)
    monkeypatch.setattr(worker, '_gpu_ids', lambda: dict(zip(GPUS, ('0', '1'))))
    lease_dir = tmp_path / 'physical-leases'
    lease_dir.mkdir()
    for gpu in GPUS:
        (lease_dir / f'{gpu}.lock').touch()
    monkeypatch.setenv('FACTORY_GPU_LOCK_DIR', str(lease_dir))
    monkeypatch.setenv('FACTORY_SOURCE_MIRROR_DIR', str(tmp_path / 'initial-mirror'))
    profile = tmp_path / 'profile.json'
    put(profile, {'top_ops': [{'op': 'MUL_MAT', 'shape': [32], 'gpu_us_per_token': 1}]})
    monkeypatch.setattr(worker, '_inputs', lambda _: {'profile': profile, 'cuda': tmp_path})
    templates = {name: json.loads((directory / 'plan-fixture' / f'{name}.json').read_text())
                 for name in ('contract', 'plan', 'task', 'graph')}
    original_contract = yaml.safe_load((directory / 'intent-fixture/contract.yaml').read_text())
    submitted, turned, measured = [], [], []

    async def compile_fixture(grounding, output, **options):
        submitted.append((grounding['task_id'], options['delivery_count'], options.get('parent_run')))
        output.mkdir()
        put(output / 'raw_input.json', grounding)
        contract = yaml.safe_load(yaml.safe_dump(original_contract))
        contract['subject']['engine']['revision'] = grounding['anchors']['engine']['revision']
        payload = yaml.safe_dump(contract).encode()
        (output / 'contract.yaml').write_bytes(payload)
        document = dict(state='succeeded', outcome='accepted', delivery_mode='source_only',
                        contract_sha256=recovery.digest(payload), delivery_count=options['delivery_count'],
                        **{name: options.get(name) for name in ('parent_run', 'parent_commit', 'parent_tree')})
        put(output / 'status.json', document)
        return document

    async def plan_fixture(contract, output, *, intent_run_id, raw_contract_yaml, **_):
        output.mkdir()
        intent = output.parent / intent_run_id
        source_task = json.loads((intent / 'raw_input.json').read_text())
        revision = source_task['anchors']['engine']['revision']
        graph = dict(templates['graph'], graph_id=output.name, task_id=output.name, planner_run_id=output.name,
                     intent_run_id=intent_run_id, contract_digest=recovery.digest(raw_contract_yaml))
        task = dict(templates['task'], task_id=source_task['task_id'],
                    source=dict(templates['task']['source'], pre_integration_commit=revision))
        for name, doc in [('contract', templates['contract']), ('plan', templates['plan']), ('graph', graph), ('task', task)]:
            put(output / f'{name}.json', doc)
        (output / 'task_input.yaml').write_bytes(raw_contract_yaml)
        put(output / 'plan-record.json', dict(format='factory.plan-record/1', outcome='accepted',
                                             intent_run_id=intent_run_id, contract_digest=graph['contract_digest'],
                                             outputs={key: recovery.file_digest(output / key)
                                                      for key in scheduler_handoff.DELIVERABLE}))
        return {'state': 'succeeded'}

    monkeypatch.setattr(intent_compiler, 'compile_intent', compile_fixture)
    monkeypatch.setattr(ai_planner, 'synthesize', plan_fixture)
    ingest = scheduler_handoff.ingest_graph_for_scheduler

    def admit_fixture(graph, destination, **kwargs):
        receipt = ingest(graph, destination, **kwargs)
        with Store(destination) as store:
            finalize_planned_node(store, receipt['task_id'], 'deliver')
        return receipt

    monkeypatch.setattr(scheduler_handoff, 'ingest_graph_for_scheduler', admit_fixture)

    def factory(owner, *, grants=None):
        if grants is None:
            return Controller(owner)
        ctrl = Controller(owner, grants=grants)

        async def actor(_query):
            tid, = [row[0] for row in ctrl.store._db.execute('SELECT task_id FROM tasks')]
            turned.append(tid)
            with pytest.raises(RuntimeError, match='reserved'), gpu_locks(GPUS):
                pass
            manager = LabManager(ctrl.store, route='mailbox')
            if owner == home:
                package = original_package
            else:
                task = ctrl.store.get_task(tid)
                checkout = owner / 'agent-workspace' / task['source']['subpath']
                (checkout / 'code').write_text(tid)
                shipped = manager.source_bundle(tid, checkout, task['source']['pre_integration_commit'], include_base=True)
                request = lab_task(dict(stock=shipped['subject'], cache=shipped['subject']))
                request['contract']['id'] = tid
                package = manager.compose(tid, request, contract_id=task['contract_id'], node_id='deliver')['package_id']
            manager.send(tid, package, 'candidate', actor_node='deliver')
            yield {'event': 'chat.final'}

        ctrl.facade = actor
        return ctrl

    monkeypatch.setattr(controller, 'Controller', factory)
    monkeypatch.setattr(recovery, 'Controller', factory)

    def build_fixture(_module, args, **_):
        action, _, cache, _ = args
        assert action == 'build'
        binary = cache / 'llama-server'
        binary.write_text('offline synthetic build')
        return {'app': str(cache), 'executable_sha256': recovery.file_digest(binary)}

    def measure_fixture(folder, _inputs, gpus, contenders, _vram_limit, *, lease):
        assert lease is not None and set(gpus) == set(GPUS)
        with measurement_lease(gpus, lease), pytest.raises(RuntimeError, match='reserved'), gpu_locks(gpus):
            pass
        assert len(contenders) == 2
        measured.append(folder.name)
        lab = folder / 'lab'
        lab.mkdir()
        put(lab / 'inputs.json', {'gpu_ids': GPUS})
        rows = []
        for i, candidate in enumerate(contenders):
            pair = [dict(gpu=gpu, parity=True, decode_tok_s=200 + i, ttft_p95_ms=1, itl_p95_ms=1, vram_peak_mib=100)
                    for gpu in GPUS]
            for tier in ('tier1', 'tier2'):
                put(lab / f"{candidate['id']}-{tier}.json", {'results': pair})
            rows.append(dict(id=candidate['id'], parity=True, stage1_ok=True, decode_tok_s=200 + i,
                             gpu_results={'tier1': pair, 'tier2': pair}))
        return rows

    monkeypatch.setattr(worker, 'lab_python', build_fixture)
    monkeypatch.setattr(gui_wave_lab, 'benchmark', measure_fixture)
    before = snapshot(root)
    initial = cli(root, '--continue-campaign')
    assert initial['action'] == 'resume_batch' and initial['planned_batch_sizes'] == [1]
    assert (initial['iterations_k'], initial['remaining_iterations']) == (5, 4)
    assert cli(root, '--continue-campaign', '--rollback-dry-run')['files_changed'] == 0
    assert snapshot(root) == before

    def interrupt_checkpoint(_stage):
        raise RuntimeError('offline interruption between iterations')

    with monkeypatch.context() as interrupted:
        interrupted.setattr(continuation, '_begin_iteration', interrupt_checkpoint)
        with pytest.raises(RuntimeError, match='offline interruption'):
            continuation.continue_campaign(root, CAMPAIGN, 1, expected=initial['checkpoint'])
    campaign = json.loads(campaign_path.read_text())
    assert campaign['completed_iterations'] == 1 and len(measured) == 1
    assert submitted == [(f'{directory.name}-batch2', 1, 'fixture-original-seed')]
    assert turned == [task_id, f'{directory.name}-batch2']
    assert all(snapshot(directory / folder) == {
        name.removeprefix(f'{directory.name}/{folder}/'): sha for name, sha in before.items()
        if name.startswith(f'{directory.name}/{folder}/')
    } for folder in ('intent-fixture', 'plan-fixture'))
    next_stage = cli(root, '--continue-campaign')
    assert (next_stage['action'], next_stage['iteration'], next_stage['remaining_iterations']) == (
        'start_next_iteration', 2, 3,
    )
    assert recovery.main(['--root', str(root), '--campaign', CAMPAIGN, '--iteration', '1',
                          '--continue-campaign', '--apply', next_stage['checkpoint']]) == 0
    final = json.loads(capsys.readouterr().out.splitlines()[-1])
    wave_ids = [wave_id(CAMPAIGN, iteration) for iteration in range(1, 6)]
    assert final['campaign_status'] == 'completed' and final['completed_iterations'] == 5
    assert measured == wave_ids
    assert submitted[1:] == [(f'{current}-batch{batch}', 1, previous)
                             for previous, current in zip(wave_ids, wave_ids[1:]) for batch in (1, 2)]
    assert turned.count(task_id) == 1 and len(turned) == 10
    assert sorted(p.name for p in root.glob('gui-wave-*')) == wave_ids
    assert list(root.glob('.campaigns/*.json')) == [campaign_path]
    after = snapshot(root)
    assert cli(root, '--continue-campaign', '--apply', next_stage['checkpoint'])['campaign_status'] == 'completed'
    assert snapshot(root) == after


@pytest.mark.parametrize('retained', ['continue'], indirect=True)
def test_continuation_stops_at_an_ambiguous_stage(retained):
    root, directory, *_ = retained
    (directory / 'builds').mkdir()
    report = cli(root, '--continue-campaign')
    assert report['action'] == 'wave_stage_unresolved'
    before = snapshot(root)
    assert cli(root, '--continue-campaign', '--apply', report['checkpoint']) == report
    assert snapshot(root) == before
    (directory / 'intent-unadmitted').mkdir()
    assert cli(root, '--continue-campaign', code=2)['reason'] == (
        'Unadmitted Intent or Planner work requires reconciliation'
    )


@pytest.fixture
def operator_recovery(retained, monkeypatch, tmp_path):
    from dataclasses import replace
    from types import SimpleNamespace
    from threading import Event

    from jiuwenswarm.factory import gui_wave_executor as wave
    from jiuwenswarm.factory.cockpit_recovery import RecoveryScope, RecoveryTarget
    from test_cockpit_tailnet_server import create_cockpit_app

    root, directory, home, task_id, ledger, _, package = retained
    campaign = json.loads(ledger.read_text())
    campaign['iterations'] += [dict(campaign['iterations'][-1], iteration=i) for i in (3, 4, 5)]
    for row in campaign['iterations']:
        row['deliveries_budget'] = 128
    campaign.update(iterations_k=5, deliveries_per_run=128, total_deliveries_budget=640, updated_at=1)
    put(ledger, campaign)
    request_path = directory / 'wave-request.json'
    put(request_path, dict(json.loads(request_path.read_text()), iterations_k=5, deliveries_per_run=128))
    state_path = home / 'sessions' / f'{task_id}.state.json'

    def pause():
        with Store(home) as store:
            record = run_pause.pause(store, task_id, 'Fixture scheduler reviewer transport failure', by='scheduler')
        state = json.loads(state_path.read_text())
        put(state_path, dict(state, outcome='paused', finished=record['at'],
                             stop_reason=run_pause.describe(record) + ' (PAUSE.md; retained detail)'))
        return record['obs_id']

    lock_dir = tmp_path / 'lease'
    lock_dir.mkdir()
    for gpu in GPUS:
        (lock_dir / f'{gpu}.lock').touch()
    monkeypatch.setenv('FACTORY_GPU_LOCK_DIR', str(lock_dir))
    monkeypatch.setenv('FACTORY_CONTINUOUS_RUN_ROOT', str(root))
    monkeypatch.setenv('FACTORY_EXTRA_SCHEDULER_HOMES', '')
    monkeypatch.setenv('FACTORY_INTENT_ROOT', str(tmp_path / 'intents'))
    monkeypatch.setenv('FACTORY_SCHEDULER_ROOT', str(tmp_path / 'schedulers'))
    monkeypatch.setenv('FACTORY_PLANNER_ROOT', str(tmp_path / 'plans'))
    monkeypatch.delenv('COCKPIT_OPERATOR_TOKEN', raising=False)
    monkeypatch.setenv('FACTORY_REVIEW_MODEL', 'synthetic-reviewer')
    for role in ('ACTOR', 'PLANNER', 'SCHEDULER'):
        model = f'FACTORY_{role}_MODEL'
        # Register fixture teardown even when the dedicated app sets a default.
        monkeypatch.setenv(model, wave.ACTOR_MODEL)
        monkeypatch.delenv(model)
    monkeypatch.setattr(wave, '_gpu_ids', lambda: dict(zip(GPUS, ('0', '1'))))
    blocked = Event()
    started = Event()
    calls = []

    async def resume_only(self, actual_task_id, _):
        assert self.home == home and actual_task_id == task_id
        records = run_pause.records(self.store, task_id)
        assert [record['action'] for record in records][-2:] == ['pause', 'resume']
        assert records[-1]['pause'] == records[-2]['obs_id']
        for lock in (root / '.gui-wave.lock', home / 'controller.lock'):
            with pytest.raises(RuntimeError, match='fixture owner'):
                with file_lease(lock, 'fixture owner'):
                    pytest.fail('lost incumbent lease')
        with pytest.raises(RuntimeError, match='already reserved'):
            with gpu_locks(GPUS):
                pytest.fail('lost physical lease')
        calls.append(records[-1])
        started.set()
        blocked.wait(timeout=15)
        return {'outcome': 'waiting'}

    async def no_wave(*args, **kwargs):
        pytest.fail('unsettled native Factory batch must not launch a wave')

    def inspect(stage):
        assert stage.directory == directory
        assert stage.request['deliveries_per_run'] == 128
        assert json.loads((directory / 'lab/inputs.json').read_text())['suite'] == 'bluezone-varied-decode-v1'
        return 'fixture-q4-target'

    native_run = Controller._run
    monkeypatch.setattr(Controller, '_run', resume_only)
    monkeypatch.setattr(wave, 'execute_wave', no_wave)
    origin = 'http://127.0.0.1:5175'
    auth = ('operator', 'synthetic-319')
    route = '/api/factory/cockpit/campaign-recovery'
    scope = RecoveryScope(root, CAMPAIGN, 1, task_id, origin, 'fixture-q4-target',
                          RecoveryTarget(inspect, no_wave), dry_run=False)

    def app(*, read_only=False, dist=tmp_path, **changes):
        return create_cockpit_app(dist_dir=dist, lab_url='', rsi_url='', rsi_ops_dir=tmp_path / 'rsi',
                                  read_only=read_only, recovery_scope=replace(scope, **changes),
                                  recovery_operator_token=auth[1])

    fixture = SimpleNamespace(app=app, root=root, home=home, task_id=task_id, origin=origin, auth=auth,
                              route=route, pause=pause, pause_id=pause(), calls=calls, unblock=blocked.set, started=started,
                              ledger=ledger, state_path=state_path, lock_dir=lock_dir, request_path=request_path,
                              native_run=native_run, package=package, inspect_target=inspect)
    try:
        yield fixture
    finally:
        blocked.set()


def test_operator_recovery_auth_scope_and_conflicts(operator_recovery, monkeypatch):
    from fastapi.testclient import TestClient

    f = operator_recovery
    with TestClient(f.app(read_only=True), base_url=f.origin) as observer:
        assert observer.get('/api/factory/cockpit/continuous-runs').status_code == 200
        assert observer.post(f.route, json={'action': 'preview'}).status_code == 403

    with TestClient(f.app(), base_url=f.origin) as client:
        def post(data, **headers):
            return client.post(f.route, auth=f.auth, headers={'origin': f.origin, **headers}, json=data)

        body = {'action': 'preview'}
        assert client.post(f.route, json=body, headers={'origin': f.origin}).status_code == 401
        assert client.post(f.route, json=body, auth=f.auth).status_code == 403
        assert post(body, origin='http://elsewhere.invalid').status_code == 403
        assert post(dict(body, task_id='another-task')).status_code == 400
        preview = post(body).json()
        assert preview['pause_id'] == f.pause_id
        assert preview['task_id'] == f.task_id
        assert preview['campaign_id'] == CAMPAIGN and preview['iteration'] == 1
        assert preview['iterations'] == 5 and preview['deliveries_per_iteration'] == 128
        apply = {'action': 'resume', 'confirmation': preview['confirmation']}

        for path in (f.root / '.gui-wave.lock', f.home / 'controller.lock', f.lock_dir / f'{GPUS[0]}.lock'):
            with file_lease(path, 'fixture owner'):
                assert post(apply).json()['code'] == 'checkpoint_blocked'
        with monkeypatch.context() as patch:
            patch.setenv('FACTORY_REVIEW_MODEL', 'different-reviewer')
            assert post(apply).json()['code'] == 'worker_changed'
        session = json.loads(f.state_path.read_text())
        put(f.state_path, dict(session, pending_attempts=['unresolved']))
        assert post(apply).json()['code'] == 'checkpoint_blocked'
        put(f.state_path, session)
        f.request_path.write_bytes(f.request_path.read_bytes() + b'\n')
        assert post(apply).json()['code'] == 'stale_checkpoint'
        assert client.post('/api/factory/cockpit/continuous-runs', auth=f.auth, json={}).status_code == 409
        assert not f.calls

    with TestClient(f.app(task_id='foreign-task'), base_url=f.origin) as client:
        assert client.post(f.route, auth=f.auth, headers={'origin': f.origin},
                           json={'action': 'preview'}).json()['code'] == 'pause_unavailable'
    with TestClient(f.app(dry_run=True), base_url=f.origin) as client:
        preview = client.post(f.route, auth=f.auth, headers={'origin': f.origin}, json={'action': 'preview'}).json()
        assert preview['dry_run'] is True
        assert client.post(f.route, auth=f.auth, headers={'origin': f.origin},
                           json={'action': 'resume', 'confirmation': preview['confirmation']}).status_code == 409


def test_operator_recovery_replays_receipt_after_expiry_and_mutation(operator_recovery, monkeypatch):
    import time
    from types import SimpleNamespace

    from fastapi.testclient import TestClient
    from jiuwenswarm.factory import cockpit_recovery

    f = operator_recovery
    with TestClient(f.app(), base_url=f.origin) as client:
        def post(data):
            return client.post(f.route, auth=f.auth, headers={'origin': f.origin}, json=data)

        first = post({'action': 'preview'}).json()
        with monkeypatch.context() as patch:
            patch.setattr(cockpit_recovery, 'time', SimpleNamespace(time=lambda: first['expires_at']))
            assert post({'action': 'resume', 'confirmation': first['confirmation']}).json()['code'] == 'expired'
        with Store(f.home) as store:
            run_pause.resume(store, f.task_id, 'fixture supersession')
        replacement = f.pause()
        assert replacement != f.pause_id
        assert post({'action': 'resume', 'confirmation': first['confirmation']}).json()['code'] == 'stale_checkpoint'
        current = post({'action': 'preview'}).json()
        apply = {'action': 'resume', 'confirmation': current['confirmation']}
        receipt = post(apply).json()
        assert receipt['status'] == 'pause_released', receipt
        assert receipt['pause_id'] == replacement
        assert post(apply).json() == receipt
        for _ in range(2):
            start = client.post('/api/factory/cockpit/continuous-runs', auth=f.auth, json={})
            assert start.status_code == 409
        f.unblock()
        for _ in range(100):
            terminal = client.get(f.route, auth=f.auth).json()
            if terminal['status'] == 'continuation_blocked':
                break
            time.sleep(.03)
        assert terminal['continuation'] == 'factory_batch_unsettled'
        assert len(f.calls) == 1 and f.calls[0]['obs_id'] == receipt['release_id']

    # A new API instance returns the persisted receipt even when the original
    # preview is expired and the native pause and request have since changed.
    f.pause()
    f.request_path.write_bytes(b'{}')
    monkeypatch.setattr(cockpit_recovery, 'time', SimpleNamespace(time=lambda: current['expires_at'] + 1))
    with TestClient(f.app(), base_url=f.origin) as client:
        repeated = client.post(f.route, auth=f.auth, headers={'origin': f.origin}, json=apply)
        assert repeated.json() == terminal
        assert len(f.calls) == 1
        assert json.loads(f.ledger.read_text())['completed_iterations'] == 0
    with TestClient(f.app(read_only=True), base_url=f.origin) as observer:
        assert observer.get(f.route).json() == terminal
        assert observer.post(f.route, json=apply).status_code == 403


@pytest.mark.parametrize('drift', ['native-hold', 'same-id-release-payload'])
def test_operator_recovery_checks_exact_dispatch_after_controller_construction(operator_recovery, monkeypatch, drift):
    from contextlib import closing
    import hashlib
    import sqlite3
    from threading import Event

    from jiuwenswarm.factory.cockpit_recovery import CampaignRecovery, RecoveryScope, RecoveryTarget

    f = operator_recovery
    f.app()

    async def no_wave(*args, **kwargs):
        pytest.fail('a changed checkpoint must not launch a wave')

    owner = CampaignRecovery(RecoveryScope(f.root, CAMPAIGN, 1, f.task_id, f.origin, 'fixture-q4-target',
                                           RecoveryTarget(f.inspect_target, no_wave), dry_run=False), f.auth[1])
    confirmation = owner.preview()['confirmation']
    expires, checkpoint, _ = confirmation.split(':')
    session, campaign, request = (path.read_bytes() for path in (f.state_path, f.ledger, f.request_path))
    constructed, entered, release_reads = [], [], []
    original_checkpoint = recovery._factory_pause_checkpoint

    def load_checkpoint(store, task_id, state):
        paused, release = original_checkpoint(store, task_id, state)
        if constructed and drift == 'same-id-release-payload':
            assert task_id == f.task_id and release is not None
            # The final comparison excludes native graph writers until admission.
            with closing(sqlite3.connect(f.home / 'factory.sqlite', timeout=0)) as writer:
                with pytest.raises(sqlite3.OperationalError, match='locked'):
                    writer.execute('BEGIN IMMEDIATE')
            release_reads.append(release['obs_id'])
            release = dict(release, reason='changed read of the same immutable release')
        return paused, release

    def construct(home, *, grants):
        assert home == f.home
        if drift == 'native-hold':
            with Store(home) as editor:
                Controller(store=editor).operator(f.task_id, 'hold', 'deliver', 'Native hold during construction')
        constructed.append(home)
        return Controller(home, grants=grants)

    def scheduler_entry(self, task_id, state):
        entered.append(task_id)
        return {'outcome': 'waiting'}

    monkeypatch.setattr(recovery, 'Controller', construct)
    monkeypatch.setattr(recovery, '_factory_pause_checkpoint', load_checkpoint)
    monkeypatch.setattr(Controller, '_run', f.native_run)
    monkeypatch.setattr(Controller, '_scheduler_end', scheduler_entry)
    owner._restore(expires, checkpoint, hashlib.sha256(confirmation.encode()).hexdigest(), {}, Event())

    result = owner.status()
    assert (result['status'], result['continuation']) == ('continuation_blocked', 'native_recovery_checkpoint_changed')
    assert constructed == [f.home] and not entered
    with Store(f.home) as store:
        pause, release = run_pause.records(store, f.task_id)
        assert pause['obs_id'] == f.pause_id and release['pause'] == f.pause_id
        assert result['release_id'] == release['obs_id']
        assert release['reason'] == f"Cockpit recovery {result['receipt_id']}"
        if drift == 'native-hold':
            node, = taskgraph.plan_get(store, f.task_id)['nodes']
            assert node['hold'] == 'Native hold during construction'
        else:
            assert release_reads == [release['obs_id']]
    assert (session, campaign, request) == tuple(path.read_bytes() for path in (f.state_path, f.ledger, f.request_path))
    before = snapshot(f.root)
    assert owner.apply(confirmation) == result
    assert snapshot(f.root) == before


def test_operator_recovery_hands_retained_source_to_the_pinned_runtime(operator_recovery, monkeypatch):
    import time

    from fastapi.testclient import TestClient
    from jiuwenswarm.factory.cockpit_recovery import RecoveryTarget

    f = operator_recovery
    monkeypatch.setattr(Controller, '_run', f.native_run)
    calls = []

    def controller(home, *, grants):
        assert home == f.home and grants == ['workspace.read']

        async def actor(_query):
            assert not ctrl.store._db.in_transaction
            assert run_pause.current(ctrl.store, f.task_id) is None
            manager = LabManager(ctrl.store, route='mailbox')
            manager.send(f.task_id, f.package, 'candidate', actor_node='deliver')
            yield {'event': 'chat.final'}

        ctrl = Controller(home, grants=grants, facade=actor)
        return ctrl

    async def q4_boundary(request, directory, *, retained_batches, physical_gpus, gpu_lease):
        batch, = retained_batches
        source, = batch.sources
        assert batch.state == 'batch_delivered' and batch.task_id == f.task_id and batch.home == f.home
        assert batch.count == 1 and source['package_id'] == f.package
        assert request == json.loads(f.request_path.read_text()) and directory == f.home.parent
        assert set(physical_gpus) == set(GPUS)
        with measurement_lease(physical_gpus, gpu_lease):
            for path in (f.root / '.gui-wave.lock', f.home / 'controller.lock'):
                with pytest.raises(RuntimeError, match='fixture owner'), file_lease(path, 'fixture owner'):
                    pytest.fail('recovery lost its incumbent lock before handing off to Q4')
        calls.append(batch.task_id)
        raise RuntimeError('Synthetic runtime stops before admitting another batch or measuring')

    monkeypatch.setattr(recovery, 'Controller', controller)
    with TestClient(f.app(target=RecoveryTarget(f.inspect_target, q4_boundary)), base_url=f.origin) as client:
        options = dict(auth=f.auth, headers={'origin': f.origin})
        preview = client.post(f.route, json={'action': 'preview'}, **options).json()
        receipt = client.post(f.route, json={'action': 'resume', 'confirmation': preview['confirmation']}, **options)
        assert receipt.json()['status'] == 'pause_released'
        for _ in range(100):
            terminal = client.get(f.route, auth=f.auth).json()
            if terminal['status'] == 'continuation_failed':
                break
            time.sleep(.03)
        assert terminal['status'] == 'continuation_failed'
        assert calls == [f.task_id]
        assert json.loads(f.ledger.read_text())['completed_iterations'] == 0


@pytest.mark.parametrize(('legacy_release', 'failure'), [
    pytest.param(False, {}, id='generic'),
    pytest.param(True, {}, id='retained-q4'),
    pytest.param(False, {'error_kind': 'stable_defect'}, id='permanent'),
    pytest.param(False, {'retry_packet_missing': True}, id='missing-review-evidence'),
])
@pytest.mark.asyncio
async def test_operator_repair_continues_the_same_task_after_normal_release_repauses(
        operator_recovery, monkeypatch, legacy_release, failure):
    import asyncio
    from dataclasses import replace
    import time
    from types import SimpleNamespace

    from httpx import ASGITransport, AsyncClient

    import cockpit_tailnet_server
    from jiuwenswarm.factory import node_check, scheduler, scheduler_actions
    from jiuwenswarm.factory import cockpit_recovery
    from jiuwenswarm.factory.cockpit_recovery import RecoveryRepair, RecoveryTarget

    f = operator_recovery
    # The ASGI fixture needs no socket-based event-loop wakeup. Keep the native
    # recovery worker thread and its leases, and run only HTTP offloads inline.
    async def inline(operation, *args):
        return operation(*args)

    monkeypatch.setattr(cockpit_tailnet_server, 'asyncio', SimpleNamespace(to_thread=inline))
    monkeypatch.setattr(Controller, '_run', f.native_run)
    monkeypatch.setattr(node_check, '_spawn', lambda *a, **k: pytest.fail('unexpected automatic retry'))
    output = 'cc:factory.lab_manager'
    with Store(f.home) as store:
        run_pause.resume(store, f.task_id, 'Replace the fixture setup pause')
        graph = taskgraph.plan_get(store, f.task_id)
        node, = graph['nodes']
        binding = scheduler.bind_dispatch(store, f.task_id, node)
        packet = dict(format=node_check.FORMAT, task_id=f.task_id, node_id='deliver', output=output,
                      subjects={}, candidates={}, generation=scheduler.attempt_generation(store, f.task_id, node, graph),
                      binding=binding['digest'], reviewer='synthetic reviewer', step_claim='checked fixture',
                      signoffs={}, catalog_roots=None, key='a' * 64)

        def reviewed_failure(host):
            checks = node_check.NodeChecks(host)
            seq = checks._request(f.task_id, 'deliver', output, packet)
            values = dict(
                packet, request_seq=seq, state='finished', passed=False, outcome='error', error_kind='transient_transport',
                reason='synthetic reviewer failure', issues=[], findings=[], measurements=[])
            return checks._record(f.task_id, 'deliver', dict(values, **failure), [])

        failures = [reviewed_failure(store) for _ in range(scheduler_actions.ERROR_RETRIES + 1)]
        scheduler_actions.retry_check_errors(store, f.task_id)
        first_pause = run_pause.current(store, f.task_id)
        put(f.state_path, dict(json.loads(f.state_path.read_text()), outcome='paused', finished=first_pause['at'],
                              stop_reason=run_pause.describe(first_pause) + ' (PAUSE.md; fixture)'))

    continued = []
    handed_off = []

    def controller(home, *, grants):
        assert home == f.home

        async def actor(_query):
            assert run_pause.current(ctrl.store, f.task_id) is None
            continued.append(f.task_id)
            LabManager(ctrl.store, route='mailbox').send(f.task_id, f.package, 'candidate', actor_node='deliver')
            yield {'event': 'chat.final'}

        ctrl = Controller(home, grants=grants, facade=actor)
        return ctrl

    async def q4_boundary(request, directory, *, retained_batches, physical_gpus, gpu_lease):
        batch, = retained_batches
        assert batch.task_id == f.task_id and batch.sources[0]['package_id'] == f.package
        assert request == json.loads(f.request_path.read_text()) and directory == f.home.parent
        assert set(physical_gpus) == set(GPUS)
        with measurement_lease(physical_gpus, gpu_lease):
            for path in (f.root / '.gui-wave.lock', f.home / 'controller.lock'):
                with pytest.raises(RuntimeError, match='fixture owner'), file_lease(path, 'fixture owner'):
                    pytest.fail('lost ownership before handing off to the original wave')
        handed_off.append(batch.task_id)
        raise RuntimeError('Synthetic boundary before wave execution')

    monkeypatch.setattr(recovery, 'Controller', controller)
    options = dict(auth=f.auth, headers={'origin': f.origin})

    def client_for(app):
        return AsyncClient(transport=ASGITransport(app), base_url=f.origin)

    async def wait_for(client, status):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            found = (await client.get(f.route, auth=f.auth)).json()
            if found['status'] == status:
                return found
            await asyncio.sleep(.02)
        pytest.fail(f'expected {status}, got {found}')

    with monkeypatch.context() as patch:
        if legacy_release:
            native_resume = run_pause.resume

            def q4_resume(store, task_id, reason, **kwargs):
                return native_resume(store, task_id, reason.replace(
                    'Cockpit recovery ', 'Authorized Cockpit checkpoint recovery ', 1), **kwargs)

            patch.setattr(run_pause, 'resume', q4_resume)
        async with client_for(f.app()) as client:
            preview = (await client.post(f.route, json={'action': 'preview'}, **options)).json()
            old_confirmation = {'action': 'resume', 'confirmation': preview['confirmation']}
            response = await client.post(f.route, json=old_confirmation, **options)
            assert response.json()['status'] == 'pause_released', response.json()
            original = await wait_for(client, 'continuation_blocked')
            assert original['continuation'] == 'factory_batch_unsettled'
    assert not continued
    with Store(f.home) as store:
        fresh = run_pause.current(store, f.task_id)
        assert fresh['obs_id'] != first_pause['obs_id'] and fresh['reason'] == first_pause['reason']
        assert run_pause.records(store, f.task_id)[-2]['obs_id'] == original['release_id']

    first_path = f.root / '.campaigns' / f'{CAMPAIGN}.cockpit-recovery.json'
    first_bytes = first_path.read_bytes()
    bound = RecoveryRepair(original['receipt_id'], fresh['obs_id'], failures[-1]['obs_id'])
    followup = f.app(repair=bound, target=RecoveryTarget(f.inspect_target, q4_boundary))
    if failure:
        async with client_for(followup) as client:
            response = await client.post(f.route, json={'action': 'preview'}, **options)
            assert response.json()['code'] == 'repair_ineligible'
        with Store(f.home) as store:
            assert run_pause.current(store, f.task_id) == fresh
        assert first_path.read_bytes() == first_bytes and not continued
        return
    for changed, code in (
        (replace(bound, prior_receipt_id='recovery-' + 'b' * 64), 'repair_anchor_changed'),
        (replace(bound, current_pause_id=first_pause['obs_id']), 'repair_anchor_changed'),
        (replace(bound, exhausted_check_id=failures[0]['obs_id']), 'repair_ineligible'),
        (replace(bound, exhausted_check_id='node-check:foreign:node:1:01234567'), 'repair_ineligible'),
    ):
        async with client_for(f.app(repair=changed)) as client:
            assert (await client.post(f.route, json={'action': 'preview'}, **options)).json()['code'] == code
    changed_target = RecoveryTarget(lambda _: 'different-q4-target', q4_boundary)
    async with client_for(f.app(repair=bound, target=changed_target)) as client:
        response = await client.post(f.route, json={'action': 'preview'}, **options)
        assert response.json()['code'] == 'runtime_changed'
    async with client_for(followup) as client:
        body = {'action': 'preview'}
        assert (await client.post(f.route, json=body, headers=options['headers'])).status_code == 401
        assert (await client.post(f.route, json=dict(body, repair_check_id=bound.exhausted_check_id),
                                  **options)).status_code == 400
        assert (await client.post(f.route, json=old_confirmation, **options)).json()['code'] == 'stale_checkpoint'
        preview = (await client.post(f.route, json=body, **options)).json()
        assert preview['pause_id'] == fresh['obs_id'] and preview['task_id'] == f.task_id
        assert preview['previous_recovery_receipt'] == original['receipt_id']
        apply = {'action': 'resume', 'confirmation': preview['confirmation']}
        with monkeypatch.context() as patch:
            patch.setenv('FACTORY_REVIEW_MODEL', 'different-reviewer')
            assert (await client.post(f.route, json=apply, **options)).json()['code'] == 'worker_changed'
        with monkeypatch.context() as patch:
            patch.setattr(cockpit_recovery, 'time', SimpleNamespace(time=lambda: preview['expires_at']))
            assert (await client.post(f.route, json=apply, **options)).json()['code'] == 'expired'
        for path in (f.root / '.gui-wave.lock', f.home / 'controller.lock', f.lock_dir / f'{GPUS[0]}.lock'):
            with file_lease(path, 'fixture owner'):
                assert (await client.post(f.route, json=apply, **options)).json()['code'] == 'checkpoint_blocked'
        assert first_path.read_bytes() == first_bytes and not continued
        receipt = (await client.post(f.route, json=apply, **options)).json()
        assert receipt['status'] == 'pause_released', receipt
        assert receipt['receipt_id'] != original['receipt_id']
        assert receipt['previous_recovery_receipt'] == original['receipt_id']
        assert receipt['repair_check_id'] == failures[-1]['obs_id']
        terminal = await wait_for(client, 'continuation_failed')

    with monkeypatch.context() as patch:
        patch.setattr(cockpit_recovery, 'time', SimpleNamespace(time=lambda: preview['expires_at'] + 1))
        async with client_for(f.app(repair=bound)) as client:
            assert (await client.post(f.route, json=apply, **options)).json() == terminal
            assert (await client.post(f.route, json=old_confirmation, **options)).json()['code'] == 'stale_checkpoint'
    async with client_for(f.app()) as client:
        assert (await client.get(f.route, auth=f.auth)).json() == original
    with Store(f.home) as store:
        releases = [record for record in run_pause.records(store, f.task_id) if record.get('transport_repair')]
        release, = releases
        assert release['obs_id'] == terminal['release_id']
        assert release['pause'] == fresh['obs_id'] and release['transport_repair']['check_id'] == failures[-1]['obs_id']
    assert continued == handed_off == [f.task_id]
    assert first_path.read_bytes() == first_bytes
    assert json.loads(f.ledger.read_text())['completed_iterations'] == 0
    assert sorted(p.name for p in f.root.glob('gui-wave-*')) == [f.home.parent.name]


@pytest.mark.skipif(os.getenv('COCKPIT_TEST_BUILT_SPA') != '1', reason='Requires built SPA and Chromium')
def test_operator_recovery_from_built_cockpit(operator_recovery):
    from base64 import b64encode

    from fastapi.testclient import TestClient
    from playwright.sync_api import expect, sync_playwright
    from test_cockpit_tailnet_server import default_dist_dir

    f = operator_recovery
    posts = []
    allow_actions = False
    assert (default_dist_dir() / 'index.html').is_file()
    with TestClient(f.app(dist=default_dist_dir()), base_url=f.origin) as client, sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()

        def forward(route):
            request = route.request
            if not request.url.startswith(f.origin + '/'):
                route.abort()
                return
            headers = dict(request.headers)
            if request.method != 'POST' or allow_actions:
                headers['authorization'] = 'Basic ' + b64encode(':'.join(f.auth).encode()).decode()
            if request.method == 'POST':
                posts.append((request.url, request.post_data_json))
            response = client.request(request.method, request.url, headers=headers, content=request.post_data_buffer)
            route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

        page.route('**/*', forward)

        def open_recovery():
            page.get_by_test_id('cockpit-nav-factory').click()
            page.get_by_role('button', name='1. Intent (Contract)', exact=True).click()
            return page.get_by_test_id('factory-runs-campaign-recovery')

        page.goto(f.origin)
        control = open_recovery()
        preview = control.get_by_test_id('factory-runs-campaign-recovery-preview')
        expect(preview).to_be_visible()
        assert posts == []
        preview.click()
        expect(control.get_by_role('alert')).to_contain_text('operator authentication required')
        assert not f.calls

        allow_actions = True
        preview.click()
        expect(control).to_contain_text(f.pause_id)
        expect(control).to_contain_text(f.task_id)
        expect(control).to_contain_text('5 iterations × 128 deliveries')
        f.request_path.write_bytes(f.request_path.read_bytes() + b'\n')
        confirm = control.get_by_test_id('factory-runs-campaign-recovery-confirm')
        confirm.click()
        expect(control.get_by_role('alert')).to_contain_text('checkpoint changed')
        assert not f.calls

        preview.click()
        expect(confirm).to_be_enabled()
        # The browser guard coalesces repeated clicks; an explicit POST replay
        # still has to return the actual server-side receipt.
        confirm.dblclick()
        status = control.get_by_test_id('factory-runs-campaign-recovery-status')
        expect(status).to_contain_text('Host released the exact Factory pause')
        assert f.started.wait(5) and len(f.calls) == 1
        assert len(posts) == 5 and all(url == f.origin + f.route for url, _ in posts)
        successful = posts[-1][1]
        replay = page.evaluate("(body) => fetch('/api/factory/cockpit/campaign-recovery', {"
                               "method: 'POST', headers: {'Content-Type': 'application/json'}, "
                               "body: JSON.stringify(body)}).then(r => r.json())", successful)
        assert replay['release_id'] == f.calls[0]['obs_id']
        page.reload()
        control = open_recovery()
        expect(control).to_contain_text(replay['receipt_id'])
        assert len(posts) == 6 and len(f.calls) == 1
        f.unblock()
        expect(control.get_by_role('status')).to_contain_text('blocked continuation', timeout=7000)
        browser.close()

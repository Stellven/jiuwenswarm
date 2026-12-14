"""CPU-only regression coverage for the managed wave entry point."""
import json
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
from jiuwenswarm.factory.gui_wave_isolation import file_lease, gpu_locks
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
    for folder in (intent, plan_dir, root / '.campaigns', directory / 'lab'):
        folder.mkdir(parents=True)
    (root / '.gui-wave.lock').touch()
    prompt = 'Improve fixture decode'
    spec = dict(prompt=prompt, iteration=1, iterations_k=2, deliveries_per_run=1,
                campaign_id=CAMPAIGN, target_profile=BLUEZONE, dimension_shape={'C': 1, 'D': 1, 'R': 1},
                wave_id=directory.name, parent=None, parent_winner=None, resolved_parent_winner=None)
    active = dict(iteration=1, status='running', wave_id=directory.name, deliveries_budget=1,
                  best_candidate_id=None, best_decode_tok_s=None, intent_id=None, note='')
    campaign = dict(schema='factory.continuous-run/1', campaign_id=CAMPAIGN, status='running',
                    target_profile=BLUEZONE, execution_mode='live', dimension_shape=spec['dimension_shape'],
                    iterations_k=2, current_iteration=1, completed_iterations=0, wave_id=directory.name,
                    deliveries_per_run=1, stop_after_current=False, prompt=prompt, error=None, best_tok_s=None,
                    iterations=[active, dict(iteration=2, status='pending')])
    campaign_path = root / '.campaigns' / f'{CAMPAIGN}.json'
    put(campaign_path, campaign)
    put(directory / 'wave-request.json', spec)
    put(directory / 'lab/inputs.json', {'gpu_ids': GPUS})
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
    graph_task_id = getattr(request, 'param', plan_dir.name)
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
        pipeline=[batch.pipeline], gpu_ids=GPUS, vram_limit_mib=200,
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

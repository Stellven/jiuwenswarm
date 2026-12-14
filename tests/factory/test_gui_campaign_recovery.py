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

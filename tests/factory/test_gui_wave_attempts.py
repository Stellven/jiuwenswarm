"""Exercise managed wave receipts with a local subprocess and no external services."""
import json
import shlex
import subprocess
import sys
import time

import pytest

from jiuwenswarm.factory.cockpit_adapters import LabBridgeAdapter, RsiBridgeAdapter
from jiuwenswarm.factory.gui_wave_executor import WaveExecutor, wave_id
from jiuwenswarm.gateway.channel_manager.web.factory_cockpit_http import FactoryCockpitService


WORKER = """
import json
import subprocess
import sys
import time
from pathlib import Path

mode, private, request, output = sys.argv[1:]
spec = json.loads(Path(request).read_text())
wave = spec['wave_id']
root = Path(output).parent

def write(name, value):
    path = root / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(value))

if mode in ('timeout', 'late_cleanup'):
    if mode == 'late_cleanup':
        identity = {key: spec[key] for key in ('wave_id', 'iteration', 'campaign_id', 'attempt_id')}
        write(output, dict(identity, status='failed', error='Source clone exited 128 ' + private))
    time.sleep(20)

if mode == 'replaced':
    write(request, dict(spec, attempt_id='attempt-' + 'f' * 32))
    write(output, {'status': 'failed', 'error': private})
    sys.exit(1)

if mode == 'foreign':
    write(output, {'status': 'failed', 'error': private, 'iteration': True})
    sys.exit(1)

if mode == 'second_batch':
    (root / 'factory-1').mkdir()
    identity = {key: spec[key] for key in ('wave_id', 'iteration', 'campaign_id', 'attempt_id')}
    write('wave-stage.json', dict(identity, stage='planner'))
    sys.exit(22)

if mode == 'interrupted':
    print(private, file=sys.stderr)
    write('intent-20261214T173900Z-abcdef/status.json', {'state': 'succeeded', 'outcome': 'accepted'})
    write('plan-20261214T174414Z-123456/status.json', {'state': 'running', 'phase': 'model'})
    while not (root / 'release').exists():
        time.sleep(0.02)
    sys.exit(23)

if mode == 'survive_restart':
    identity = {key: spec[key] for key in ('wave_id', 'iteration', 'campaign_id', 'attempt_id')}
    write('wave-stage.json', dict(identity, stage='planner'))
    deadline = time.monotonic() + 15
    while not (root / 'release').exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    write(output, dict(identity, status='failed', error='Planner rejected ' + private))
    sys.exit(1)

if mode == 'parked':
    if not Path(output).exists():
        identity = {key: spec[key] for key in ('wave_id', 'iteration', 'campaign_id', 'attempt_id')}
        write(output, dict(identity, status='awaiting_lifecycle', plan_id='plan-test',
                           lifecycle_blockers=[{'cc': 'test.a', 'state': 'archive'}], note=private))
        sys.exit(0)
    mode = 'success'

if mode == 'held_success':
    (root / 'ready').touch()
    while not (root / 'release').exists():
        time.sleep(0.02)
    mode = 'success'

if mode == 'success':
    winner = {'id': wave + '-1', 'decode_tok_s': 300}
    pair = [dict(gpu=g, parity=True, decode_tok_s=300) for g in ('a', 'b')]
    row = dict(winner, parity=True, stage1_ok=True, gpu_results={'tier1': pair, 'tier2': pair})
    write(wave + '-leaderboard.json', {'campaign_id': wave, 'results': [row]})
    write('wave-handoff.json', {'schema': 'factory.wave-handoff/1', 'campaign_id': wave,
          'target_profile': spec['target_profile'], 'deliveries': [{'combo_id': winner['id']}]})
    write(output, {'status': 'completed', 'wave_id': wave, 'winner': winner})
else:
    try:
        if mode == 'clone':
            raise subprocess.CalledProcessError(128, ['git', 'clone', '--mirror', private])
        if mode == 'bad_path':
            Path([private])
        raise RuntimeError('Unexpected worker error with argument ' + private)
    except Exception as exc:
        print(private, file=sys.stderr)
        write(output, {'status': 'failed', 'error': str(exc)})
        sys.exit(1)
"""


def cockpit(root):
    return FactoryCockpitService(
        wave_executor=WaveExecutor(root),
        lab_adapter=LabBridgeAdapter(manager_url='', token='', rsi_token='', mailbox_dir=root / 'lab'),
        rsi_adapter=RsiBridgeAdapter(cockpit_url='', operator_token='', operations_dir=root / 'rsi'),
    )


@pytest.fixture
def launch(tmp_path, monkeypatch, wave_java):
    script = tmp_path / 'fixture_worker.py'
    script.write_text(WORKER)
    monkeypatch.delenv('FACTORY_CONTINUOUS_RUN_MOCK', raising=False)
    monkeypatch.delenv('FACTORY_EXTRA_SCHEDULER_HOMES', raising=False)
    monkeypatch.setenv('FACTORY_CONTINUOUS_WAVE_TIMEOUT_S', '12')

    def start(mode, iterations=1, **options):
        command = [sys.executable, str(script), mode, 'https://private.example.invalid/secret-argument']
        monkeypatch.setenv('FACTORY_CONTINUOUS_RUN_EXECUTOR', shlex.join(command))
        controller = cockpit(tmp_path).continuous_controller
        campaign = controller.start_campaign({'prompt': 'Optimize Granite', 'iterations_k': iterations, **options})
        assert campaign['execution_mode'] == 'live'
        return controller, campaign['campaign_id']

    return start


@pytest.mark.parametrize('mode', ['clone', 'bad_path', 'unknown'])
def test_early_failure_is_scoped_and_safe_after_restart(launch, tmp_path, mode):
    controller, campaign_id = launch(mode)
    campaign = controller.wait_for_campaign(campaign_id)
    assert campaign['status'] == 'failed' and campaign['completed_iterations'] == 0
    attempt, = campaign['wave_attempts']
    assert attempt['attempt_id'] and attempt['source'] == 'recorded'
    assert attempt['campaign_id'] == campaign_id and attempt['iteration'] == 1
    assert attempt['wave_id'] == wave_id(campaign_id, 1)
    assert attempt['status'] == 'failed' and attempt['terminal'] is True
    assert attempt['finished_at'] >= attempt['started_at'] > 0
    if mode == 'clone':
        assert attempt['stage'] == 'source' and attempt['exit_code'] == 128
        assert 'clone' in attempt['reason'].lower()
    elif mode == 'bad_path':
        assert attempt['stage'] == 'setup'
        assert 'path' in attempt['reason'].lower() and 'list' in attempt['reason'].lower()
    else:
        assert attempt['error_id']

    restarted = cockpit(tmp_path)
    snapshot = restarted.snapshot()
    views = (controller.status(), restarted.continuous_runs_status(), snapshot['continuous_runs'])
    for view in views:
        retained, = view['campaigns']
        assert retained['campaign_id'] == campaign_id
        assert retained['wave_attempts'] == [attempt]
    public = json.dumps([campaign, views, snapshot])
    for private in ('--mirror', 'private.example.invalid', 'secret-argument', 'fixture_worker.py'):
        assert private not in public


def test_parked_plan_resumes_with_the_same_request_and_attempt(launch, tmp_path):
    controller, campaign_id = launch('parked')
    parked = controller.wait_for_campaign(campaign_id)
    assert parked['status'] == 'awaiting_lifecycle' and parked['completed_iterations'] == 0
    attempt, = parked['wave_attempts']
    assert attempt['status'] == 'awaiting_lifecycle' and attempt['stage'] == 'planner'
    assert not attempt['terminal'] and 'finished_at' not in attempt
    assert 'secret-argument' not in json.dumps(parked)
    retained, = cockpit(tmp_path).continuous_runs_status()['campaigns']
    assert retained['wave_attempts'] == [attempt]
    request = tmp_path / attempt['wave_id'] / 'wave-request.json'
    original = request.read_bytes()
    assert json.loads(original)['attempt_id'] == attempt['attempt_id']

    controller.start_campaign({'resume_campaign_id': campaign_id})
    resumed = controller.wait_for_campaign(campaign_id)
    assert request.read_bytes() == original
    assert resumed['status'] == 'completed' and resumed['completed_iterations'] == 1
    result, = resumed['wave_attempts']
    assert result['attempt_id'] == attempt['attempt_id'] and result['started_at'] == attempt['started_at']
    assert result['status'] == 'completed' and result['terminal']
    iteration, = resumed['iterations']
    assert not iteration['note'] and 'lifecycle_blockers' not in iteration and 'plan_id' not in iteration


def test_worker_exits_during_planning_without_a_terminal_result(launch, tmp_path):
    controller, campaign_id = launch('interrupted')
    wave = tmp_path / wave_id(campaign_id, 1)
    try:
        deadline = time.monotonic() + 5
        while not any(wave.glob('plan-*/status.json')):
            assert time.monotonic() < deadline, 'Local worker did not reach Planner'
            time.sleep(0.02)
        current, = controller.status()['campaigns']
        started, = current['wave_attempts']
        assert started['status'] == 'running' and started['terminal'] is False
        assert started['stage'] == 'planner' and started['stage_status'] == 'running'
        persisted, = cockpit(tmp_path).continuous_runs_status()['campaigns']
        assert persisted['wave_attempts'] == [started]
    finally:
        if wave.is_dir():
            (wave / 'release').touch()
        campaign = controller.wait_for_campaign(campaign_id)
    assert not (wave / 'wave-result.json').exists()
    assert campaign['status'] == 'failed'
    ended, = campaign['wave_attempts']
    assert ended['attempt_id'] == started['attempt_id']
    assert ended['stage'] == 'planner' and ended['exit_code'] == 23
    assert ended['status'] == 'abandoned' and ended['terminal'] is False
    restored, = cockpit(tmp_path).continuous_runs_status()['campaigns']
    assert restored['wave_attempts'] == [ended]
    assert 'secret-argument' not in json.dumps([campaign, restored])


def test_certified_iterations_keep_distinct_attempts_and_parent(launch, tmp_path):
    controller, campaign_id = launch('success', iterations=2)
    campaign = controller.wait_for_campaign(campaign_id)
    assert campaign['status'] == 'completed' and campaign['best_tok_s'] == 300
    attempts = campaign['wave_attempts']
    assert len(attempts) == len({row['attempt_id'] for row in attempts}) == 2
    assert {row['iteration'] for row in attempts} == {1, 2}
    for row in attempts:
        assert row['wave_id'] == wave_id(campaign_id, row['iteration'])
        assert row['status'] == 'completed' and row['terminal'] is True
    request = json.loads((tmp_path / wave_id(campaign_id, 2) / 'wave-request.json').read_text())
    assert request['parent']['id'] == campaign['iterations'][0]['best_candidate_id']
    restored, = cockpit(tmp_path).continuous_runs_status()['campaigns']
    assert restored['wave_attempts'] == attempts


@pytest.mark.parametrize('mode,status', [('replaced', 'superseded'), ('foreign', 'incomplete'),
                                         ('second_batch', 'abandoned')])
def test_changed_or_interrupted_worker_cannot_supply_a_terminal_result(launch, tmp_path, mode, status):
    controller, campaign_id = launch(mode)
    campaign = controller.wait_for_campaign(campaign_id)
    attempt, = campaign['wave_attempts']
    assert attempt['status'] == status and not attempt['terminal']
    assert attempt['attempt_id'] != 'attempt-' + 'f' * 32
    assert campaign['completed_iterations'] == 0 and 'secret-argument' not in json.dumps(campaign)
    if mode == 'second_batch':
        assert attempt['stage'] == 'planner' and attempt['exit_code'] == 22
    restored, = cockpit(tmp_path).continuous_runs_status()['campaigns']
    assert restored['wave_attempts'] == [attempt]


def test_setup_failure_without_a_worker_result_is_unverified(launch, tmp_path):
    controller, campaign_id = launch('success', initial_parent_winner='latest')
    campaign = controller.wait_for_campaign(campaign_id)
    attempt, = campaign['wave_attempts']
    assert campaign['status'] == 'failed'
    assert not attempt['terminal'] and attempt['stage'] == 'setup'
    assert not (tmp_path / attempt['wave_id'] / 'wave-result.json').exists()


def test_preexisting_ledger_is_not_overwritten_or_used_to_launch(launch, tmp_path):
    existing = tmp_path / 'other'
    existing.mkdir()
    (tmp_path / '.campaigns').symlink_to(existing, target_is_directory=True)
    controller, campaign_id = launch('success')
    campaign = controller.wait_for_campaign(campaign_id)
    assert campaign['status'] == 'failed' and not list(existing.iterdir())
    assert campaign['wave_attempts'][0]['error_id'] == 'history_unavailable'
    assert not (tmp_path / campaign['wave_id']).exists()


def test_replaced_start_and_stale_finish_preserve_campaign_ownership(tmp_path):
    from jiuwenswarm.factory import gui_wave_attempts as attempts

    campaign_id = 'crun-123456789abc'
    wave = wave_id(campaign_id, 1)
    campaign = dict(schema='factory.continuous-run/1', campaign_id=campaign_id, current_iteration=1,
                    iterations_k=1, updated_at=20, status='running', iterations=[])
    first = attempts.begin(campaign, dict(iteration=1, wave_id=wave, started_at=10))
    second = attempts.begin(campaign, dict(iteration=1, wave_id=wave, started_at=20))
    assert first['status'] == 'superseded' and not first['terminal']
    assert first['attempt_id'] != second['attempt_id'] and second['status'] == 'running'
    history = attempts.CampaignHistory(tmp_path, campaign_id)
    history.save(campaign)
    replaced = json.dumps(dict(campaign, status='paused', updated_at=21, recovery_id='hold'))
    history.path.write_text(replaced)
    with pytest.raises(OSError):
        history.save(campaign)
    restored, = cockpit(tmp_path).continuous_runs_status()['campaigns']
    assert restored['status'] == 'paused'
    assert [a['status'] for a in restored['wave_attempts']] == ['superseded', 'incomplete']
    assert history.path.read_text() == replaced


@pytest.mark.parametrize('mode', ['timeout', 'late_cleanup'])
def test_timeout_preserves_a_failure_written_before_cleanup(launch, monkeypatch, mode):
    monkeypatch.setenv('FACTORY_CONTINUOUS_WAVE_TIMEOUT_S', '1')
    controller, campaign_id = launch(mode)
    attempt, = controller.wait_for_campaign(campaign_id)['wave_attempts']
    if mode == 'late_cleanup':
        assert attempt['terminal'] and attempt['error_id'] == 'source_clone_failed'
        assert attempt['exit_code'] == 128
    else:
        assert not attempt['terminal'] and attempt['status'] == 'abandoned'
        assert attempt['error_id'] == 'worker_timeout'


def test_stop_keeps_worker_ownership_if_the_campaign_file_was_replaced(launch, tmp_path):
    controller, campaign_id = launch('held_success', iterations=2)
    wave = tmp_path / wave_id(campaign_id, 1)
    ledger = tmp_path / '.campaigns' / f'{campaign_id}.json'
    try:
        deadline = time.monotonic() + 5
        while not (wave / 'ready').exists():
            assert time.monotonic() < deadline, 'Local worker did not start'
            time.sleep(0.02)
        ledger.write_text('{"recovery_id":"other"}')
        waiting = controller.stop_after_current(campaign_id)
        assert waiting['status'] == 'stopping_after_current'
        assert waiting['wave_attempts'][0]['status'] == 'running'
        with pytest.raises(ValueError, match='already running'):
            controller.start_campaign({'prompt': 'Another campaign'})
    finally:
        if wave.is_dir():
            (wave / 'release').touch()
        campaign = controller.wait_for_campaign(campaign_id)
    attempt, = campaign['wave_attempts']
    assert attempt['status'] == 'completed' and 'error_id' not in attempt
    assert campaign['status'] == 'failed' and campaign['completed_iterations'] == 1
    assert ledger.read_text() == '{"recovery_id":"other"}'
    assert not (tmp_path / wave_id(campaign_id, 2)).exists()


def test_builtin_failure_receipt_has_safe_stable_identity(tmp_path, monkeypatch):
    from jiuwenswarm.factory import gui_wave_executor as executor

    async def failing_worker(spec, directory, *, on_stage):
        on_stage('planner')
        raise RuntimeError('private unexpected value')

    identity = dict(campaign_id='crun-123456789abc', wave_id=wave_id('crun-123456789abc', 1),
                    iteration=1, attempt_id='attempt-' + 'a' * 32)
    request, output = tmp_path / 'wave-request.json', tmp_path / 'wave-result.json'
    monkeypatch.setattr(executor, 'execute_wave', failing_worker)
    monkeypatch.setattr(sys, 'argv', ['worker', str(request), str(output)])
    request.write_text(json.dumps(identity))
    assert executor.main() == 1
    result = json.loads(output.read_text())
    assert result.items() >= identity.items() and result['status'] == 'failed'
    assert result['stage'] == 'planner' and result['error_id'].startswith('unclassified-')
    assert 'private' not in output.read_text()
    assert result['finished_at'] > 0
    assert executor.main() == 1 and json.loads(output.read_text())['error_id'] == result['error_id']


def test_worker_survives_controller_exit_and_keeps_its_own_lease(tmp_path, monkeypatch, wave_java):
    script = tmp_path / 'worker.py'
    script.write_text(WORKER)
    monkeypatch.delenv('FACTORY_EXTRA_SCHEDULER_HOMES', raising=False)
    monkeypatch.setenv('FACTORY_CONTINUOUS_RUN_EXECUTOR', shlex.join(
        [sys.executable, str(script), 'survive_restart', 'private-value']))
    # Exit the controller process while its real worker is still planning.
    starter = '''
import os, sys, time
from pathlib import Path
from jiuwenswarm.factory.cockpit_adapters import ContinuousRunController
from jiuwenswarm.factory.gui_wave_executor import WaveExecutor, wave_id

controller = ContinuousRunController(wave_executor=WaveExecutor(sys.argv[1]))
campaign = controller.start_campaign({'prompt': 'Optimize Granite', 'iterations_k': 2})
wave = Path(sys.argv[1]) / wave_id(campaign['campaign_id'], 1)
while not (wave / 'wave-stage.json').exists():
    time.sleep(0.02)
os._exit(0)
'''
    subprocess.run([sys.executable, '-c', starter, str(tmp_path)], timeout=10, check=True)
    wave, = tmp_path.glob('gui-wave-*')
    ledger, = (tmp_path / '.campaigns').glob('*.json')
    saved = ledger.read_bytes()
    reader = cockpit(tmp_path)
    try:
        campaign, = reader.continuous_runs_status()['campaigns']
        started, = campaign['wave_attempts']
        assert started['status'] == 'running' and started['stage'] == 'planner'
        with pytest.raises(RuntimeError, match='owns the wave lab'):
            WaveExecutor(tmp_path).run({'campaign_id': 'crun-123456789abc'}, 1, {}, [])
    finally:
        (wave / 'release').touch()

    deadline = time.monotonic() + 5
    while True:
        campaign, = reader.continuous_runs_status()['campaigns']
        current, = campaign['wave_attempts']
        if current['status'] == 'failed':
            break
        assert time.monotonic() < deadline, 'No verified outcome after controller exit'
        time.sleep(0.02)
    assert current['terminal'] and current['error_id'] == 'planner_rejected'
    assert current['attempt_id'] == started['attempt_id']
    assert 'private-value' not in json.dumps(campaign)
    assert ledger.read_bytes() == saved and len(list(tmp_path.glob('gui-wave-*'))) == 1


@pytest.mark.parametrize(
    ('raw_error', 'expected_code'),
    [
        ('openai.BadRequestError: Error code: 400 - context_length_exceeded', 'model_api_bad_request'),
        ('invalid_completion_request: request exceeds the available context size', 'model_api_bad_request'),
        ('openai.AuthenticationError: Error code: 401 - invalid api key', 'model_api_auth_failed'),
        ('Error code: 403 - forbidden', 'model_api_auth_failed'),
        ('openai.APIConnectionError: Connection error.', 'model_api_unreachable'),
        ('Error code: 502 - Bad Gateway', 'model_api_unreachable'),
        ('httpx.ReadTimeout: timed out', 'model_api_unreachable'),
    ],
)
def test_failure_details_classifies_model_api_errors(raw_error, expected_code):
    from jiuwenswarm.factory.gui_wave_attempts import failure_details

    diag = failure_details(raw_error, stage='intent', exit_code=1)
    assert diag['error_id'] == expected_code
    assert diag['stage'] == 'intent'
    assert diag['exit_code'] == 1
    assert raw_error not in diag['reason']

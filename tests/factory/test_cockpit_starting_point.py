"""CPU fixtures for the Cockpit starting-point and managed parent boundary."""
from pathlib import Path
import subprocess

from fastapi import HTTPException
import pytest

from jiuwenswarm.factory import gui_wave_executor as waves
from jiuwenswarm.gateway.channel_manager.web.factory_cockpit_http import FactoryCockpitService
from test_cockpit_joined_completion import PROMPT, _write, _write_joined_wave


CAMPAIGN = 'crun-0123456789ab'
WAVE = f'gui-wave-{CAMPAIGN}-iter1'
CANDIDATE = f'{WAVE}-1'
CHOICE = f'{WAVE}:{CANDIDATE}'


def write_historical_waves(root):
    # Reduced copies of the independently observed receipt shape. Peaks are raw leaderboard rows.
    for number, rate, peak in [(20, 471.0818988442241, 484.12), (39, 471.24067689630755, 481.92)]:
        wave = root / f'run5-{number}-weekend'
        best = dict(arm='carryover', runtime='cuda_graph', parity=True, tier2_tok_s=rate)
        _write(wave / 'wave-handoff.json', {'target_profile': waves.BLUEZONE})
        _write(wave / f'{wave.name}-leaderboard.json', {'results': [dict(
            id='carryover', gpu=0, quant='Q2_K', decode_tok_s=peak, stage1_ok=True, parity=True,
        )]})
        _write(wave / 'results.json', {'evaluation': {
            'best': best, 'certified': [best], 'chosen': None,
            'tier2': [dict(arm='carryover', runtime='cuda_graph', gpu=gpu, tier=2, parity=True) for gpu in (0, 1)],
        }})


def test_measured_history_stays_visible_without_parent_authority(tmp_path):
    write_historical_waves(tmp_path)
    service = FactoryCockpitService(wave_executor=waves.WaveExecutor(tmp_path))
    projection = service.factory_adapter._scan_cdr_waves()
    points = {point['wave_id']: point for point in projection.get('starting_points', [])}
    assert {wave: (point['kind'], round(point['paired_decode_tok_s'], 2)) for wave, point in points.items()} == {
        'run5-20-weekend': ('historical_carryover', 471.08),
        'run5-39-weekend': ('historical_carryover', 471.24),
    }
    assert all('parent_ref' not in point for point in points.values())
    assert {row['best_decode_tok_s'] for row in projection['carryover_progression']} == {484.12, 481.92}

    receipt = tmp_path / 'run5-39-weekend' / 'results.json'
    raw = waves.read_object(receipt)
    raw['evaluation']['tier2'].pop()
    _write(receipt, raw)
    points = {point['wave_id']: point for point in service.factory_adapter._scan_cdr_waves()['starting_points']}
    assert points['run5-39-weekend']['paired_decode_tok_s'] is None
    with pytest.raises(HTTPException, match='managed wave'):
        service.start_continuous_run({'prompt': PROMPT, 'initial_parent_winner': 'run5-39-weekend:carryover'})
    with pytest.raises(HTTPException, match='managed wave executor'):
        FactoryCockpitService().start_continuous_run({'prompt': PROMPT, 'initial_parent_winner': CHOICE})


@pytest.fixture
def joined_parent(tmp_path, monkeypatch):
    directory = tmp_path / WAVE
    spec = dict(prompt=PROMPT, campaign_id=CAMPAIGN, wave_id=WAVE, iteration=1, target_profile=waves.BLUEZONE)
    _write(directory / 'wave-request.json', spec)
    _write_joined_wave(directory, spec, monkeypatch)
    return directory


def test_dropdown_and_legacy_candidate_use_join_and_owning_iteration(joined_parent, monkeypatch):
    # The mirror check is exercised with an actual Git repository in the next test.
    from jiuwenswarm.factory import lab_build

    git = lab_build._git
    monkeypatch.setattr(lab_build, '_git', lambda mirror, *args, **kwargs: (
        f"{mirror}\n{'c' * 40}\n{'b' * 40}\n{'a' * 40}" if mirror.name == 'winner-source'
        else git(mirror, *args, **kwargs)
    ))
    mirror = joined_parent / 'winner-source'
    (mirror / '.git').mkdir(parents=True)
    executor = waves.WaveExecutor(joined_parent.parent)
    service = FactoryCockpitService(wave_executor=executor)
    external = {'campaign_id': 'crun-abcdef123456', 'iterations': []}
    own = {'campaign_id': CAMPAIGN, 'iterations': [{'wave_id': WAVE, 'best_candidate_id': CANDIDATE}]}
    explicit = dict(iteration=1, target_profile=waves.BLUEZONE, resolved_parent_winner=CHOICE)
    inherited = dict(explicit, iteration=2, parent_winner='latest', resolved_parent_winner=CANDIDATE)
    assert executor._parent(external, explicit)['commit'] == 'c' * 40
    assert executor._parent(external, dict(explicit, resolved_parent_winner=CANDIDATE))['wave_id'] == WAVE
    assert executor._parent(own, inherited)['id'] == CANDIDATE
    point, = service.factory_adapter._scan_cdr_waves()['starting_points']
    assert (point['parent_ref'], point['paired_decode_tok_s']) == (CHOICE, 471.24)
    with pytest.raises(ValueError, match='different wave'):
        executor._parent(external, dict(explicit, resolved_parent_winner=f'{WAVE[:-1]}2:{CANDIDATE}'))
    with pytest.raises(ValueError, match='target'):
        executor._parent(external, dict(explicit, target_profile='spark-gb10'))
    with pytest.raises(ValueError, match='previous iteration'):
        executor._parent(external, inherited)
    with pytest.raises(ValueError, match='earlier iteration'):
        executor._parent(own, explicit)

    def inspect_worker(argv, **_kwargs):
        request = waves.read_object(Path(argv[-2]))
        assert request['resolved_parent_winner'] == CHOICE
        assert request['parent']['id'] == CANDIDATE
        assert request['parent']['commit'] == 'c' * 40
        raise ValueError('CPU fixture stopped at dispatch')

    with monkeypatch.context() as cpu:
        cpu.setattr(waves.subprocess, 'Popen', inspect_worker)
        started = service.start_continuous_run({'prompt': PROMPT, 'initial_parent_winner': CHOICE, 'iterations_k': 1})
        service.continuous_controller.wait_for_campaign(started['campaign_id'])
        campaign, = service.continuous_runs_status()['campaigns']
        assert campaign['error'] == 'CPU fixture stopped at dispatch'

    (joined_parent / 'factory-1' / 'planner_handoff' / 'metadata.json').unlink()
    monkeypatch.setattr(waves.subprocess, 'Popen', lambda *_args, **_kwargs: pytest.fail('worker dispatched'))
    with pytest.raises(HTTPException, match='metadata.json'):
        service.start_continuous_run({'prompt': PROMPT, 'initial_parent_winner': CHOICE})
    with pytest.raises(HTTPException, match='metadata.json'):
        service.start_continuous_run({'prompt': PROMPT, 'initial_parent_winner': CANDIDATE})
    with pytest.raises(ValueError, match='metadata.json'):
        executor.run(own, 2, inherited, ['fixture-worker'])
    assert not (joined_parent.parent / f'{WAVE[:-1]}2').exists()
    assert service.factory_adapter._scan_cdr_waves()['starting_points'] == []


def test_exact_git_lineage_required_before_parent_can_seed_work(tmp_path, monkeypatch):
    monkeypatch.setenv('FACTORY_SOURCE_MIRROR_DIR', str(tmp_path / 'stock-fixture'))
    mirror = tmp_path / WAVE / 'winner-source'
    mirror.mkdir(parents=True)

    def git(*args):
        return subprocess.check_output(['git', '-C', str(mirror), *args], text=True).strip()

    git('init', '-q')
    git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '--allow-empty', '-qm', 'base')
    (mirror / 'candidate.txt').write_text('CPU source fixture')
    git('add', 'candidate.txt')
    git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'candidate')
    lineage = dict(id=CANDIDATE, commit=git('rev-parse', 'HEAD'), head_tree=git('rev-parse', 'HEAD^{tree}'),
                   base_commit=git('rev-parse', 'HEAD^'))
    monkeypatch.setattr(waves, 'verified_completion', lambda *_: {
        'best_candidate_id': CANDIDATE, 'best_decode_tok_s': 471.24, 'winner': lineage,
    })
    spec = dict(iteration=1, target_profile=waves.BLUEZONE, resolved_parent_winner=CHOICE)
    executor = waves.WaveExecutor(tmp_path)
    campaign = {'campaign_id': 'crun-abcdef123456', 'iterations': []}
    parent = executor._parent(campaign, spec)
    assert waves._source_revision({'parent': parent}, tmp_path / 'new-wave') == lineage['commit']
    git('checkout', '-q', '--detach', lineage['base_commit'])
    with pytest.raises(ValueError, match='certified commit and tree'):
        executor._parent(campaign, spec)
    with pytest.raises(ValueError, match='certified commit and tree'):
        waves._source_revision({'parent': parent}, tmp_path / 'new-wave')

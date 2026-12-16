"""Reconstruct archived and interrupted attempts from local, synthetic receipts."""
import fcntl
import json
import subprocess

import pytest

from jiuwenswarm.factory.cockpit_adapters import ContinuousRunController, FactoryLoopAdapter
from jiuwenswarm.factory.gui_wave_archives import archived_attempts, stage_evidence
from jiuwenswarm.factory.gui_wave_attempts import begin, with_history


CAMPAIGN = dict(campaign_id='crun-d010ed02d399', current_iteration=1, iterations_k=5)
WAVE = 'gui-wave-crun-d010ed02d399-iter1'
REQUEST = dict(campaign_id=CAMPAIGN['campaign_id'], iteration=1, wave_id=WAVE, prompt='private input')
CLONE = dict(status='failed', error=str(subprocess.CalledProcessError(128, ['git', 'clone', 'private URL'])))
PLAN = 'plan-20261214T174414Z-1e5641/status.json'
INTENT = 'intent-20261214T173900Z-abcded/status.json'


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding='utf-8')


def test_seven_attempts_keep_wave_and_stage_verdicts_separate(tmp_path, monkeypatch):
    monkeypatch.delenv('FACTORY_EXTRA_SCHEDULER_HOMES', raising=False)
    ledger = tmp_path / '.campaigns' / (CAMPAIGN['campaign_id'] + '.json')
    original = dict(CAMPAIGN, schema='factory.continuous-run/1', status='running', updated_at=123)
    write(ledger, original)
    root = tmp_path / '.wave-archives' / WAVE
    receipts = {
        'attempt-e_pmdchx': ('wave-result.json', CLONE),
        'attempt-ov2fn133': ('wave-result.json', dict(
            status='failed', error='expected str, bytes or os.PathLike object, not list')),
        'attempt-129blfnp': (PLAN, dict(state='failed', error='TLC unavailable: set FACTORY_JAVA or check private path')),
        'attempt-po_dvdal': ('plan-20261214T175618Z-888bef/status.json',
                             dict(state='rejected', error='unrealizable_requirement: private input')),
        'attempt-00000005': (INTENT, dict(state='running', phase='private phase')),
        'attempt-00000006': (INTENT, dict(state='succeeded', outcome='accepted')),
        'attempt-00000007': (PLAN, dict(state='running', phase='model')),
    }
    for name, (file, receipt) in receipts.items():
        write(root / name / 'wave-request.json', REQUEST)
        write(root / name / file, receipt)
    # Neither the active wave nor new ledger entries are archived attempts.
    for other in (tmp_path / WAVE, tmp_path / '.campaigns' / 'attempt-00000008'):
        write(other / 'wave-request.json', REQUEST)
        write(other / 'wave-result.json', CLONE)

    rows = archived_attempts(tmp_path, CAMPAIGN)
    controller = ContinuousRunController(factory_adapter=FactoryLoopAdapter(extra_store_dirs=[tmp_path]))
    retained, = controller.status()['campaigns']
    assert retained['wave_attempts'] == rows and retained['status'] == 'running'
    assert json.loads(ledger.read_bytes()) == original
    assert len(rows) == 7 and {row['attempt_id'] for row in rows} == receipts.keys()
    for row in rows:
        assert row['campaign_id'] == CAMPAIGN['campaign_id'] and row['iteration'] == 1
        assert row['wave_id'] == WAVE and row['source'] == 'archive'
        assert row['status'] == ('failed' if row['terminal'] else 'incomplete')
    by_id = {row['attempt_id']: row for row in rows}
    assert {row['attempt_id'] for row in rows if row['terminal']} == {'attempt-e_pmdchx', 'attempt-ov2fn133'}
    assert by_id['attempt-e_pmdchx']['error_id'] == 'source_clone_failed'
    assert by_id['attempt-e_pmdchx']['exit_code'] == 128
    assert by_id['attempt-ov2fn133']['error_id'] == 'invalid_path_input'
    assert by_id['attempt-129blfnp']['error_id'] == 'planner_java_unavailable'
    assert 'FACTORY_JAVA' in by_id['attempt-129blfnp']['reason']
    assert by_id['attempt-po_dvdal']['error_id'] == 'planner_rejected'
    assert by_id['attempt-00000005']['stage'] == by_id['attempt-00000006']['stage'] == 'intent'
    assert by_id['attempt-00000005']['stage_status'] == 'running'
    assert by_id['attempt-00000006']['stage_status'] == 'succeeded'
    assert by_id['attempt-129blfnp']['stage_status'] == 'failed'
    assert by_id['attempt-po_dvdal']['stage_status'] == 'rejected'
    assert by_id['attempt-00000007']['stage'] == 'planner'
    assert 'private' not in json.dumps(rows) and 'git' not in json.dumps(rows)


@pytest.mark.parametrize('folder', [WAVE, f'.{WAVE}-attempts', f'{WAVE}/.attempts', '.wave-attempts', f'.archives/{WAVE}'])
def test_request_and_result_must_agree_with_the_campaign_and_path(tmp_path, folder):
    attempt = tmp_path / folder / 'attempt-12345678'
    completed = dict(status='completed', wave_id=WAVE, finished_at=11, private='discard')
    write(attempt / 'wave-result.json', completed)
    assert archived_attempts(tmp_path, CAMPAIGN) == []
    for bad in (dict(campaign_id='crun-123456789abc'), dict(iteration=True), dict(wave_id=WAVE + '0'),
                dict(attempt_id='attempt-foreign1')):
        write(attempt / 'wave-request.json', dict(REQUEST, **bad))
        assert archived_attempts(tmp_path, CAMPAIGN) == []
    write(attempt / 'wave-request.json', dict(REQUEST, started_at=10))
    result, = archived_attempts(tmp_path, CAMPAIGN)
    assert result['terminal'] and result['status'] == 'completed'
    assert result['started_at'] == 10 and result['finished_at'] == 11
    assert 'private' not in result
    write(attempt / 'wave-result.json', dict(CLONE, wave_id=WAVE + '0'))
    assert archived_attempts(tmp_path, CAMPAIGN) == []


def test_ignore_links_and_invalid_receipts_without_losing_siblings(tmp_path):
    attempts = tmp_path / WAVE / '.attempts'
    outside = tmp_path / 'other'
    write(outside / 'wave-request.json', REQUEST)
    write(outside / 'wave-result.json', CLONE)
    for i in range(5):
        write(attempts / f'attempt-{i:08d}' / 'wave-request.json', REQUEST)
    (attempts / 'attempt-00000001' / 'wave-result.json').symlink_to(outside / 'wave-result.json')
    (attempts / 'attempt-00000002' / 'wave-result.json').write_text('{')
    (attempts / 'attempt-00000003' / 'wave-result.json').write_bytes(b'x' * 100000)
    write(attempts / 'attempt-00000004' / PLAN, dict(state='failed', campaign_id='crun-123456789abc'))
    (attempts / 'attempt-00000005').symlink_to(outside, target_is_directory=True)
    (tmp_path / '.archives').symlink_to(tmp_path / WAVE, target_is_directory=True)
    row, = archived_attempts(tmp_path, CAMPAIGN)
    assert row['attempt_id'] == 'attempt-00000000' and not row['terminal']


def test_worker_stage_ignores_linked_directories_and_private_diagnostics(tmp_path):
    write(tmp_path / 'elsewhere' / 'status.json', dict(state='rejected'))
    (tmp_path / 'wave').mkdir()
    (tmp_path / 'wave' / PLAN.split('/')[0]).symlink_to(tmp_path / 'elsewhere', target_is_directory=True)
    write(tmp_path / 'wave' / INTENT, dict(state='failed', error='private error details'))
    stage = stage_evidence(tmp_path / 'wave')
    assert stage['stage'] == 'intent' and stage['error_id'] == 'intent_failed'
    assert 'private' not in json.dumps(stage)
    write(tmp_path / 'wave' / INTENT, dict(state='private value'))
    assert stage_evidence(tmp_path / 'wave') == {'stage': 'intent'}


def test_archive_scan_is_bounded_and_conflicting_copies_are_ambiguous(tmp_path):
    root = tmp_path / WAVE / '.archives'
    for folder in (root, tmp_path / '.attempts'):
        write(folder / 'attempt-00000000' / 'wave-request.json', REQUEST)
    write(root / 'attempt-00000000' / 'wave-result.json', CLONE)
    assert archived_attempts(tmp_path, CAMPAIGN) == []
    many = tmp_path / 'many'
    for index in range(100):
        write(many / WAVE / f'attempt-{index:08d}' / 'wave-request.json', REQUEST)
    assert len(archived_attempts(many, CAMPAIGN)) == 64


@pytest.fixture
def pending(tmp_path):
    campaign = CAMPAIGN.copy()
    attempt = begin(campaign, dict(iteration=1, wave_id=WAVE, started_at=10))
    request = dict(REQUEST, attempt_id=attempt['attempt_id'])
    write(tmp_path / WAVE / 'wave-request.json', request)

    def read():
        row, = with_history(tmp_path, campaign)['wave_attempts']
        return row

    return request, read


def test_only_a_worker_holding_this_request_can_keep_a_retained_start_active(tmp_path, pending):
    request, read = pending
    other = tmp_path / (WAVE + '0') / 'wave-request.json'
    write(other, dict(request, wave_id=other.parent.name, iteration=10))
    with (tmp_path / '.gui-wave.lock').open('a') as global_lock, other.open() as other_request:
        fcntl.flock(global_lock, fcntl.LOCK_EX)
        fcntl.flock(other_request, fcntl.LOCK_EX)
        assert read()['status'] == 'incomplete'
        path = tmp_path / WAVE / 'wave-request.json'
        with path.open() as owner:
            fcntl.flock(owner, fcntl.LOCK_EX)
            assert read()['status'] == 'running'
            # A lease on an old inode does not cover a newly published request.
            write(path.with_suffix('.new'), request)
            path.with_suffix('.new').replace(path)
            assert read()['status'] == 'incomplete'


def test_supersession_requires_an_explicit_new_owner_of_the_same_wave(tmp_path, pending):
    request, read = pending
    path = tmp_path / WAVE / 'wave-request.json'
    replacement = dict(request, attempt_id='attempt-' + 'b' * 32)
    for invalid in (REQUEST, dict(request, attempt_id='bad'), dict(replacement, iteration=True),
                    dict(replacement, wave_id=WAVE + '0'), dict(replacement, campaign_id='crun-123456789abc')):
        write(path, invalid)
        assert read()['status'] == 'incomplete'
    path.write_text('{')
    assert read()['status'] == 'incomplete'
    write(path, replacement)
    row = read()
    assert row['status'] == 'superseded' and not row['terminal']


def test_pending_stage_and_failure_require_exact_typed_identity(tmp_path, pending):
    request, read = pending
    wave = tmp_path / WAVE
    write(wave / 'wave-stage.json', dict(request, iteration=True, stage='planner'))
    assert read()['stage'] == 'worker'
    write(wave / 'wave-stage.json', dict(request, stage='planner'))
    assert read()['stage'] == 'planner'
    result = dict(request, **CLONE)
    for invalid in (CLONE, dict(REQUEST, **CLONE), dict(result, iteration=True),
                    dict(result, attempt_id='attempt-' + 'a' * 32), dict(result, terminal=False)):
        write(wave / 'wave-result.json', invalid)
        row = read()
        assert row['status'] == 'incomplete' and not row['terminal']
    write(wave / 'wave-result.json', result)
    row = read()
    assert row['status'] == 'failed' and row['terminal'] and row['error_id'] == 'source_clone_failed'
    assert 'private' not in json.dumps(row)


def test_legacy_ledger_errors_are_filtered_without_rewriting_retry_state(tmp_path):
    ledger = dict(CAMPAIGN, error=CLONE['error'], resume_token='hold',
                  iterations=[dict(iteration=1, status='failed', note=CLONE['error'])])
    folder = tmp_path / '.archives' / WAVE / 'attempt-12345678'
    write(folder / 'wave-request.json', REQUEST)
    write(folder / 'wave-result.json', CLONE)
    original = json.dumps(ledger)
    public = with_history(tmp_path, ledger)
    assert 'private' not in json.dumps(public) and 'git' not in json.dumps(public)
    assert public['error'] == public['iterations'][0]['note'] == public['wave_attempts'][0]['reason']
    assert public['resume_token'] == 'hold' and json.dumps(ledger) == original


def test_marker_selects_its_own_planner_verdict_in_a_later_batch(tmp_path, pending):
    request, read = pending
    wave = tmp_path / WAVE
    (wave / 'factory-1').mkdir()
    write(wave / PLAN, dict(state='rejected', error='private value'))
    write(wave / 'plan-20261214T174414Z-ffffff/status.json', dict(state='succeeded'))
    write(wave / 'wave-stage.json', dict(request, stage='planner', run_id=PLAN.split('/')[0]))
    row = read()
    assert row['stage_status'] == 'rejected' and row['error_id'] == 'planner_rejected'
    assert not row['terminal'] and 'private' not in json.dumps(row)


def test_restart_recovers_only_a_scoped_fresh_worker_failure(tmp_path, pending):
    from jiuwenswarm.factory.fresh_bluezone import MODE

    request, read = pending
    directory = tmp_path / WAVE
    result = dict(request, **CLONE, finished_at=20)
    write(directory / 'worker-result.json', result)
    assert not read()['terminal']
    write(directory / 'wave-request.json', dict(request, **{MODE: {}}))
    row = read()
    assert row['terminal'] and row['error_id'] == 'source_clone_failed' and row['exit_code'] == 128
    assert row['started_at'] == 10 and row['finished_at'] == 20
    write(directory / 'worker-result.json', dict(result, attempt_id='attempt-' + 'c' * 32))
    assert not read()['terminal']
    write(directory / 'worker-result.json', dict(request, status='completed'))
    assert not read()['terminal']
    # Only the controller can publish the final Fresh Bluezone verdict.
    assert not (directory / 'wave-result.json').exists()


def test_archive_limit_applies_to_the_requested_campaign(tmp_path):
    other_id = 'crun-0123456789ab'
    other = dict(REQUEST, campaign_id=other_id, wave_id=f'gui-wave-{other_id}-iter1')
    root = tmp_path / '.archives'
    for index in range(64):
        write(root / f'attempt-{index:08d}' / 'wave-request.json', other)
    write(root / 'attempt-00000064' / 'wave-request.json', REQUEST)
    attempt, = archived_attempts(tmp_path, CAMPAIGN)
    assert attempt['attempt_id'] == 'attempt-00000064'


def test_retained_errors_are_safe_even_if_the_archive_is_missing(tmp_path):
    ledger = dict(CAMPAIGN, error=CLONE['error'],
                  iterations=[dict(iteration=1, status='failed', note=CLONE['error'])])
    public = with_history(tmp_path, ledger)
    assert 'wave_attempts' not in public and 'private' not in json.dumps(public)
    assert 'Source clone failed' in public['error'] == public['iterations'][0]['note']
    assert ledger['error'] == CLONE['error']


def test_bluezone_campaigns_nested_wave_archives_recover_all_seven_attempts(tmp_path, monkeypatch):
    """Issue #329: recover real Bluezone .campaigns/<wave>-attempt-*/wave/ archives without pre-admission lab/ masking Planner."""
    monkeypatch.delenv('FACTORY_EXTRA_SCHEDULER_HOMES', raising=False)
    ledger = tmp_path / '.campaigns' / (CAMPAIGN['campaign_id'] + '.json')
    write(ledger, dict(CAMPAIGN, schema='factory.continuous-run/1', status='stopped', updated_at=500))

    cases = {
        'attempt-e_pmdchx': ('wave-result.json', CLONE),
        'attempt-ov2fn133': ('wave-result.json', dict(
            status='failed', error="argument should be a str or an os.PathLike object where __fspath__ returns a str, not 'list'")),
        'attempt-129blfnp': (PLAN, dict(state='failed', error='TLC unavailable: Java 11+ is required to run TLC (set FACTORY_JAVA or put java on PATH)')),
        'attempt-chxsn8ic': ('plan-20261214T180648Z-407073/status.json', dict(state='awaiting_cc', cc_request_id='ccreq-a983b92a1acc')),
        'attempt-hoemk4d_': ('plan-20261214T180029Z-2f3598/status.json', dict(state='awaiting_cc', cc_request_id='ccreq-83eef0b16d09')),
        'attempt-po_dvdal': ('plan-20261214T175618Z-888bef/status.json', dict(state='rejected', error='unrealizable_requirement: private input')),
        'attempt-kqtx9hju': (INTENT, dict(state='running', phase='private phase')),
    }
    for attempt_id, (rel_file, receipt) in cases.items():
        wave_dir = tmp_path / '.campaigns' / f'{WAVE}-{attempt_id}' / 'wave'
        write(wave_dir / 'wave-request.json', REQUEST)
        write(wave_dir / rel_file, receipt)
        # Pre-admission baseline seed files inside lab/ must NOT hide Planner/Intent stage verdicts
        write(wave_dir / 'lab' / 'stock-q4-k-m-tier1.json', {'decode_tok_s': 298.6})

    # Bare .campaigns/attempt-* without <wave_id>- prefix must still be ignored
    write(tmp_path / '.campaigns' / 'attempt-00000099' / 'wave-request.json', REQUEST)
    write(tmp_path / '.campaigns' / 'attempt-00000099' / 'wave-result.json', CLONE)

    rows = archived_attempts(tmp_path, CAMPAIGN)
    assert len(rows) == 7
    by_id = {row['attempt_id']: row for row in rows}
    assert {row['attempt_id'] for row in rows if row['terminal']} == {'attempt-e_pmdchx', 'attempt-ov2fn133'}
    assert by_id['attempt-e_pmdchx']['error_id'] == 'source_clone_failed'
    assert by_id['attempt-e_pmdchx']['exit_code'] == 128
    assert by_id['attempt-ov2fn133']['error_id'] == 'invalid_path_input'
    assert by_id['attempt-129blfnp']['stage'] == 'planner'
    assert by_id['attempt-129blfnp']['error_id'] == 'planner_java_unavailable'
    assert by_id['attempt-chxsn8ic']['stage'] == 'planner'
    assert by_id['attempt-chxsn8ic']['stage_status'] == 'awaiting_cc'
    assert by_id['attempt-chxsn8ic']['error_id'] == 'planner_awaiting_cc'
    assert by_id['attempt-hoemk4d_']['stage'] == 'planner'
    assert by_id['attempt-po_dvdal']['stage'] == 'planner'
    assert by_id['attempt-po_dvdal']['error_id'] == 'planner_rejected'
    assert by_id['attempt-kqtx9hju']['stage'] == 'intent'
    assert by_id['attempt-kqtx9hju']['stage_status'] == 'running'
    serialized = json.dumps(rows)
    assert 'private' not in serialized and 'git' not in serialized and '/home/' not in serialized

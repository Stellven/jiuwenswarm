"""Terminal Lab recovery uses retained ownership and never rewrites failed evidence."""
import subprocess

import pytest

from jiuwenswarm.factory import bridge, lab_lifecycle, resident_worker
from jiuwenswarm.factory.contract import atomic_json
from test_lab_lifecycle import fake_docker, intent, owned_info
from test_resident_admission import resident_job  # noqa: F401


def _interrupted(resident_job, *, sealed=True, report=True, state='cancelled'):
    manager, inputs, _, _ = resident_job
    attempt = manager.ab_submit('resident', **inputs)
    run = attempt['attempt_id']
    root = manager.spool_root / run
    root.mkdir()
    directory = root / 'process-0'
    ownership = dict(intent(directory), image=inputs['candidate_image']['id'])
    atomic_json(directory / 'intent.json', ownership)
    info = owned_info(ownership)
    atomic_json(directory / 'container.json', {'container_id': info['Id']})
    (directory / 'stdout.log').write_bytes(b'partial\n')
    if report:
        atomic_json(directory / 'report.json', dict(reason='timeout', evidence_completeness='partial',
                                                   container_removed=False, quiescent=False))
        atomic_json(directory / 'inspect-final.json', dict(info, State={'Running': False}))
        atomic_json(directory / 'recovery.json', dict(container_id=info['Id'], removed=False))
        lab_lifecycle.seal_manifest(directory, 'partial')
    if sealed:
        resident_worker._seal(root, 'resident', run, attempt['request'],
                              dict(execution_outcome='measurement_failed', reason='cleanup failed'))
    if state == 'succeeded':
        manager.store.transition_attempt('resident', run, 'running')
    manager.store.transition_attempt('resident', run, state)
    return manager, root, info


@pytest.mark.parametrize(('sealed', 'report', 'state'), [
    (True, True, 'succeeded'), (True, False, 'failed'), (False, True, 'failed'), (False, False, 'cancelled'),
])
def test_terminal_cleanup_preserves_sealed_evidence(resident_job, monkeypatch, sealed, report, state):
    manager, root, info = _interrupted(resident_job, sealed=sealed, report=report, state=state)
    original = {path: path.read_bytes() for path in root.rglob('*') if path.is_file()}
    calls = fake_docker(monkeypatch, info)
    result = manager.ab_result(root.name)
    assert result['ab_result']['gate'] == 'inconclusive'
    assert result['execution_outcome'] == ('cancelled' if state == 'cancelled' else 'measurement_failed')
    assert result['evaluation']['evidence_completeness'] == 'partial'
    assert [call for call in calls if call[0] == 'rm'] == [('rm', '-f', info['Id'])]
    count = len(calls)
    assert manager.ab_result(root.name)['ab_result'] == result['ab_result']
    assert len(calls) == count
    assert all(path.read_bytes() == data for path, data in original.items())


def test_bridge_rechecks_ownership_before_retrying_cleanup(resident_job, monkeypatch, tmp_path):
    manager, root, info = _interrupted(resident_job)
    monkeypatch.setenv('FACTORY_BRIDGE_DIR', str(tmp_path))
    monkeypatch.setenv('FACTORY_BRIDGE_HOME', str(manager.store.home))
    calls = []

    def on_host(operation, **args):
        assert operation == 'recover_lab' and args == {'attempt_id': root.name}
        calls.append(operation)
        return subprocess.CompletedProcess(**bridge.handle(dict(operation=operation, **args), tmp_path, None, None))

    monkeypatch.setattr(bridge, 'call', on_host)
    wrong = fake_docker(monkeypatch, dict(info, Id='0' * 64))
    with pytest.raises(ValueError, match='Container ID'):
        manager.status(root.name)
    assert not any(call[0] == 'rm' for call in wrong)
    correct = fake_docker(monkeypatch, info)
    assert manager.ab_result(root.name)['ab_result']['gate'] == 'inconclusive'
    manager.status(root.name)
    assert calls == ['recover_lab', 'recover_lab']
    assert ('rm', '-f', info['Id']) in correct


def test_terminal_cleanup_cannot_follow_another_attempt(resident_job, monkeypatch, tmp_path):
    manager, root, info = _interrupted(resident_job)
    process = root / 'process-0'
    other = process.rename(tmp_path / 'unrelated')
    process.symlink_to(other, target_is_directory=True)
    calls = fake_docker(monkeypatch, info)
    with pytest.raises(ValueError, match='redirected'):
        manager.status(root.name)
    assert not calls

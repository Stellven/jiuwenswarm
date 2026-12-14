from contextlib import nullcontext
import fcntl

import pytest

from jiuwenswarm.factory import cli, run_pause
from jiuwenswarm.factory.operator_preflight import LAUNCH_ENVIRONMENT
from jiuwenswarm.factory.store import Store


@pytest.mark.parametrize('governed', [False, True], ids=['native', 'governed'])
@pytest.mark.parametrize('blocker', ['missing-grant', 'locked', 'pause-only'])
def test_cli_resume_pause_with_blocked_controller(tmp_path, monkeypatch, capsys, governed, blocker):
    if governed:
        monkeypatch.setenv(LAUNCH_ENVIRONMENT, 'bluezone-worker')
    else:
        monkeypatch.delenv(LAUNCH_ENVIRONMENT, raising=False)

    home = tmp_path / 'factory'
    with Store(home) as store:
        store.create_task(dict(task_id='task', objective='Offline fixture', allowed_effects=['process.exec']))
        run_pause.pause(store, 'task', 'Inspect run')

    command = ['--home', str(home), 'resume', 'task', 'Continue']
    if blocker == 'locked':
        command += ['--grant', 'process.exec']
    if blocker == 'pause-only':
        command.append('--no-run')

    lock = nullcontext() if blocker == 'missing-grant' else (home / 'controller.lock').open('a')
    with lock as handle:
        if handle is not None:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if blocker == 'pause-only':
            cli.main(command)
        else:
            with pytest.raises(SystemExit) as error:
                cli.main(command)
            assert error.value.code == 2
            message = ('Task allows effects with no operator grant' if blocker == 'missing-grant'
                       else 'A controller is already running in FACTORY_HOME')
            assert message in capsys.readouterr().err

    with Store(home) as store:
        if governed and blocker != 'pause-only':
            assert run_pause.current(store, 'task')['reason'] == 'Inspect run'
            assert [record['action'] for record in run_pause.records(store, 'task')] == ['pause']
        else:
            assert run_pause.current(store, 'task') is None
            assert [record['action'] for record in run_pause.records(store, 'task')] == ['pause', 'resume']

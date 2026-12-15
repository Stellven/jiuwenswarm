"""Factory tests never use the campaign queue or real Docker/GPU tools."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest

from test_node_kit_fixtures import contract_capsules  # noqa: F401 - shared pytest fixture

from jiuwenswarm.factory.jobs import Jobs, TERMINAL
from jiuwenswarm.factory.store import Store

from jiuwenswarm.factory.config import JOBQ_BIN
JOBQ = JOBQ_BIN


@pytest.fixture(autouse=True)
def isolated_jobq(tmp_path, monkeypatch):
    monkeypatch.delenv('FACTORY_BRIDGE_DIR', raising=False)
    monkeypatch.delenv('FACTORY_HOST_PYTHON', raising=False)
    directory = tmp_path / 'jobq'
    monkeypatch.setenv('JOBQ_DIR', str(directory))
    assert Path(os.environ['JOBQ_DIR']).is_relative_to(tmp_path)
    monkeypatch.setenv('FACTORY_LAB_STATE', str(tmp_path / 'lab-state'))
    fake = tmp_path / 'run_op'
    fake.write_text('#!' + sys.executable + '\nimport subprocess,sys\np=subprocess.Popen(sys.argv[sys.argv.index("--")+1:],start_new_session=True)\nsys.exit(p.wait())\n')
    fake.chmod(0o755)
    monkeypatch.setenv('JOBQ_RUN_OP', str(fake))
    yield directory
    # Kill only groups whose ownership is in this test's private job records.
    for path in directory.glob('job-*.json'):
        job = json.loads(path.read_text())
        for key in ('pgid', 'wrapper_pgid', 'runner_pid'):
            if job.get(key):
                try:
                    os.killpg(job[key], signal.SIGKILL)
                except ProcessLookupError:
                    pass


@pytest.fixture
def store(tmp_path):
    with Store(tmp_path / 'factory') as result:
        result.create_task(dict(task_id='t', objective='offline build'))
        yield result


@pytest.fixture
def jobs(store):
    return Jobs(store)


@pytest.fixture
def worker(isolated_jobq):
    processes = []
    def start():
        process = subprocess.Popen([sys.executable, str(JOBQ), 'worker'],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        processes.append(process)
        return process
    yield start
    for process in processes:
        process.terminate()
        process.communicate(timeout=5)


def until(jobs, attempt_id, predicate=None, timeout=12):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = jobs.status(attempt_id)
        if (predicate(result) if predicate else result['state'] in TERMINAL):
            return result
        time.sleep(.03)
    pytest.fail('Attempt did not reach expected state: ' + str(result))


@pytest.fixture(autouse=True)
def builder_disk(request, tmp_path, monkeypatch):
    if request.path.name != 'test_builder.py':
        return
    import shutil
    usage = shutil._ntuple_diskusage(32 * 1024**3, 0, 32 * 1024**3)
    monkeypatch.setattr(shutil, 'disk_usage', lambda path: usage)
    # The durable worker is a fresh Python process; install the same fixture there.
    site = tmp_path / 'python-fixture'
    site.mkdir()
    (site / 'sitecustomize.py').write_text(
        'import shutil\nshutil.disk_usage = lambda path: shutil._ntuple_diskusage(34359738368, 0, 34359738368)\n')
    monkeypatch.setenv('PYTHONPATH', str(site) + os.pathsep + str(Path.cwd()))


@pytest.fixture
def wave_reviewer(monkeypatch):
    """Configure the offline managed-wave fixtures for reviewer admission."""
    monkeypatch.setenv('FACTORY_REVIEW_MODEL', 'gpt-6.2-sol')
    monkeypatch.setenv('FACTORY_REVIEW_OPENAI_BASE_URL', 'http://127.0.0.1:5175/v1')
    monkeypatch.delenv('FACTORY_REVIEW_CMD', raising=False)


@pytest.fixture
def wave_java(tmp_path, monkeypatch, wave_reviewer):
    """An explicit worker toolchain fixture. No system Java, JAR or model endpoint needed."""
    java = tmp_path / 'java'
    jar = tmp_path / 'tla2tools.jar'
    jar.touch()
    java.write_text('#!' + sys.executable + r'''
import os, sys, time
from pathlib import Path

assert 'COCKPIT_OPERATOR_TOKEN' not in os.environ
assert 'COCKPIT_OPERATOR_TOKEN_FILE' not in os.environ
assert os.environ['FACTORY_ACTOR_MODEL']
mode = os.environ.get('TEST_JAVA_MODE')
if '-version' in sys.argv:
    print('    java.specification.version = ' + ('1.8' if mode == 'old' else '17'), file=sys.stderr)
else:
    assert sys.argv[sys.argv.index('-cp') + 1] == os.environ['FACTORY_TLA2TOOLS']
    assert 'tlc2.TLC' in sys.argv and Path(sys.argv[-1]).is_file()
    assert Path(sys.argv[sys.argv.index('-config') + 1]).is_file()
    print('private JVM diagnostics', file=sys.stderr)
    if mode == 'stall':
        time.sleep(30)
    if mode != 'silent':
        print('Model checking completed. No error has been found.')
    if mode == 'failed':
        sys.exit(1)
''')
    java.chmod(0o755)
    monkeypatch.delenv('COCKPIT_OPERATOR_TOKEN', raising=False)
    monkeypatch.delenv('COCKPIT_OPERATOR_TOKEN_FILE', raising=False)
    monkeypatch.delenv('TEST_JAVA_MODE', raising=False)
    monkeypatch.setenv('FACTORY_JAVA', str(java))
    monkeypatch.setenv('FACTORY_TLA2TOOLS', str(jar))
    monkeypatch.setenv('FACTORY_CONTINUOUS_RUN_EXECUTOR', 'builtin')
    monkeypatch.delenv('FACTORY_CONTINUOUS_RUN_MOCK', raising=False)
    return java

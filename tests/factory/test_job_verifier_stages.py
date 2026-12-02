"""Job verification receipts through the sealed native entrypoint, judged as node checks."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys

import pytest

from jiuwenswarm.ccv2.ccv2 import Host
from jiuwenswarm.factory.node_check import ExecutionError, assess

ROOT = Path(__file__).resolve().parents[2]
CCS = ROOT / 'jiuwenswarm/factory/ccs'
JOBS = ('expert_streaming', 'integration_skill', 'strata_prefill_workbench',
        'strata_throughput_workbench', 'inference_lab')


@pytest.fixture
def verify(tmp_path, monkeypatch):
    monkeypatch.setenv('PYTHONPATH', str(ROOT))
    monkeypatch.setenv('FACTORY_HOME', str(tmp_path / 'factory'))
    host = Host(tmp_path / 'store', session_grants=['process.exec'], python=sys.executable)

    def call(name):
        return host.call(host.prepare(CCS / name), 'verify', {}, timeout=300)

    return call


def units(name):
    filename = 'VERIFICATION-UNITS.json' if name == 'inference_lab' else 'JOB-VERIFICATION.json'
    return json.loads((CCS / name / filename).read_text())['units']


@pytest.mark.parametrize('name', JOBS)
def test_declared_job_suites_pass_at_fixture_only(name, verify, monkeypatch):
    # Ambient pytest selections cannot reduce the sealed suite to one test.
    monkeypatch.setenv('PYTEST_ADDOPTS', '-k no_test_has_this_name')
    receipt = verify(name)
    assert receipt['state'] == 'succeeded', receipt
    outputs = receipt['outputs']
    assert outputs['done'] is True, outputs['checks']
    assert [row['name'] for row in outputs['checks']] == [unit['id'] for unit in units(name)]
    for row, unit in zip(outputs['checks'], units(name), strict=True):
        assert row['stage'] == 'fixture' and row['status'] == 'pass'
        assert unit['target'] in row['detail']
        assert unit['files_sha256'][unit['target']] in row['detail']
    assert assess(receipt, 'fixture')[:2] == (True, 'fixture')
    assert assess(receipt, 'native CC execution')[:2] == (False, 'fixture')


@pytest.mark.parametrize('name', JOBS)
def test_failed_declared_job_unit_blocks_node(name, verify, tmp_path, monkeypatch):
    # Exercise the failure path with real pytest and a planted assertion.
    real = shutil.which('pytest')
    fault = tmp_path / 'test_fault.py'
    fault.write_text('def test_job_fault():\n    assert False, "planted job fault"\n')
    runner = tmp_path / 'pytest'
    runner.write_text(f'#!{sys.executable}\nimport os, sys\n'
                      f'os.execv({real!r}, [{real!r}, *sys.argv[1:-1], {str(fault)!r}])\n')
    runner.chmod(0o755)
    monkeypatch.setenv('PATH', str(tmp_path) + os.pathsep + os.environ['PATH'])
    receipt = verify(name)
    assert receipt['state'] == 'succeeded', receipt
    assert receipt['outputs']['done'] is False
    checks = receipt['outputs']['checks']
    assert [row['name'] for row in checks] == [unit['id'] for unit in units(name)]
    for row in checks:
        assert row['stage'] == 'fixture' and row['status'] == 'fail'
        assert 'planted job fault' in row['detail']
        assert 'missing_tool' not in row
    assert assess(receipt, 'fixture')[:2] == (False, None)


@pytest.mark.parametrize('name', JOBS)
def test_missing_pytest_is_retryable_for_each_declared_unit(name, verify, monkeypatch, tmp_path):
    monkeypatch.setenv('PATH', str(tmp_path))
    receipt = verify(name)
    assert receipt['state'] == 'succeeded', receipt
    assert receipt['outputs']['done'] is False
    checks = receipt['outputs']['checks']
    assert [row['name'] for row in checks] == [unit['id'] for unit in units(name)]
    for row in checks:
        assert (row['stage'], row['status'], row['missing_tool']) == ('fixture', 'skipped', 'pytest')
        assert 'pytest' in row['detail']
    with pytest.raises(ExecutionError, match='Verifier tool unavailable: pytest'):
        assess(receipt, 'fixture')


def test_development_fixtures_must_exercise_the_invoked_release(verify, tmp_path):
    package = tmp_path / 'integration_skill'
    shutil.copytree(CCS / 'integration_skill', package)
    (package / 'JOB.md').write_text('Different capsule under test\n')
    receipt = verify(package)
    assert receipt['reason'] == 'VERIFICATION_ERROR'
    assert 'do not match the invoked capsule release' in receipt['diagnostics'][0]['message']
    assert assess(receipt, 'fixture')[:2] == (False, None)


@pytest.mark.parametrize(('body', 'status', 'reason'), [
    ('', 'fail', 'pytest exited 5'),
    ("import pytest\ndef test_wait(): pytest.skip('fixture unavailable')\n", 'skipped', 'fixture unavailable'),
])
def test_unrun_development_checks_cannot_pass(tmp_path, body, status, reason):
    from jiuwenswarm.factory.job_packages import _run_job_unit
    target = 'tests/test_declared.py'
    (tmp_path / 'tests').mkdir()
    (tmp_path / target).write_text(body)
    row = _run_job_unit(tmp_path, dict(id='bounded-job', runner='pytest', target=target,
                                      files_sha256={target: hashlib.sha256(body.encode()).hexdigest()},
                                      auto_execute_on_import=False))
    assert row['status'] == status and reason in row['detail']
    assert 'missing_tool' not in row

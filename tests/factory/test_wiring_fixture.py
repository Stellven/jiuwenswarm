import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from jiuwenswarm.factory import wiring_fixture as fixture
from jiuwenswarm.factory.ccs.expert_scale_wiring.helpers import fixture_scope
from jiuwenswarm.factory.node_check import CheckError

TASK, NODE = 'wiring-task', 'wire_scales'


@pytest.fixture
def prepared(tmp_path):
    fixture_dir = tmp_path / 'inputs'
    fixture_dir.mkdir()
    for name in fixture.FILES:
        (fixture_dir / name).touch()
    pins = {name: hashlib.sha256(b'').hexdigest() for name in fixture.FILES}
    policy = tmp_path / fixture.POLICY_FILE
    policy.write_text(json.dumps(dict(
        task_id=TASK, node_id=NODE, loads=7, files=pins)))
    policy.chmod(0o600)
    task = dict(allowed_effects=['process.exec'], constraints={'model_runs': True},
                resources={'verifier_inputs': {'wiring_tiny_dir': str(fixture_dir)}},
                source={'subpath': 'llama.cpp-muse'})
    checkout = tmp_path / 'agent-workspace' / task['source']['subpath']
    work = tmp_path / 'node-checks'
    work.mkdir()
    patch = b'mock diff'
    (work / 'patch.diff').write_bytes(patch)
    request = dict(task_id=TASK, node_id=NODE, output='change', kind='diff',
                   entry={'stage': 'runtime acceptance'}, verifier={'cc': fixture.CC, 'capability': 'verify'},
                   head='a' * 40, checkout=str(checkout), working=False, verifier_inputs={},
                   diff_sha256=hashlib.sha256(patch).hexdigest())
    return SimpleNamespace(home=tmp_path, get_task=lambda _: task), request, work, pins


def test_only_owner_pins_and_checkout_are_allowed(prepared):
    store, request, work, pins = prepared
    payload = fixture._approved_request(store, request, work)
    assert payload['files'] == pins
    assert payload['inputs'] == dict(tiny_dir=str(store.home / 'inputs'), require_stage='runtime acceptance', jobs=4)
    for field, value in [('stock_bin', '/tmp/arbitrary'), ('mem_cap', 'none'), ('ref_pack', 'full-model.gguf')]:
        request['verifier_inputs'] = {field: value}
        with pytest.raises(CheckError, match=f'Leave {field} to the host'):
            fixture._approved_request(store, request, work)
    request['verifier_inputs'] = {}
    request['checkout'] = str(store.home / 'other')
    with pytest.raises(CheckError, match='task-owned checkout'):
        fixture._approved_request(store, request, work)


def test_only_a_pinned_model_free_check_uses_the_ordinary_runner(prepared):
    from jiuwenswarm.factory.node_check import _scoped_runner

    _, request, _, _ = prepared
    inputs = dict(build=False, require_stage='native CC execution', require_nvfp4_guard=True)
    entry = dict(stage='native CC execution', inputs=inputs)
    source = dict(request, entry=entry, verifier_inputs=inputs)
    assert _scoped_runner(source) is None
    # Retained measurements do not include the runtime input paths.
    assert _scoped_runner({key: value for key, value in source.items() if key != 'verifier_inputs'}) is None
    assert _scoped_runner(request) is fixture
    assert _scoped_runner(dict(source, entry=dict(stage='native CC execution'))) is fixture
    assert _scoped_runner(dict(source, entry=dict(entry, stage='runtime acceptance'))) is fixture
    for override in (dict(build=True), dict(tiny_dir='/some-model'), dict(runtime_even_if_static_fails=True),
                     dict(require_stage='runtime acceptance')):
        assert _scoped_runner(dict(source, verifier_inputs=inputs | override)) is fixture


def test_the_approval_names_the_task_and_node_not_the_module(prepared):
    store, request, work, _ = prepared
    assert fixture.approved(store.home, request)
    assert not fixture.approved(store.home, dict(request, node_id='other'))
    assert not fixture.approved(store.home, dict(request, task_id='other'))
    assert not fixture.approved(store.home, dict(request, entry={'stage': 'compile'}))
    assert not fixture.approved(store.home, dict(request, verifier={'cc': 'other.cc', 'capability': 'verify'}))
    with pytest.raises(CheckError, match='one task node'):  # an approval of another node cannot be used here
        fixture._approved_request(store, dict(request, node_id='other'), work)
    (store.home / fixture.POLICY_FILE).unlink()
    assert not fixture.approved(store.home, request)  # no approval: the ordinary verifier path


def test_missing_or_mutable_approval_closes_gate(prepared):
    store, request, work, _ = prepared
    policy = store.home / fixture.POLICY_FILE
    policy.chmod(0o666)
    with pytest.raises(CheckError, match='writable only by the operator'):
        fixture._approved_request(store, request, work)
    policy.unlink()
    with pytest.raises(CheckError, match='Cannot read operator fixture approval'):
        fixture._approved_request(store, request, work)


def test_submit_uses_one_host_slot_and_a_separate_attempt_kind(prepared, monkeypatch):
    store, request, work, _ = prepared
    run = store.home / 'runs' / 'mock-id'
    run.mkdir(parents=True)
    (run / 'result.json').write_text(json.dumps({'outcome': 'ok', 'result': {'receipt': {'state': 'succeeded'}}}))
    calls = []

    class Queue:
        def __init__(self, store):
            self.store = store

        def submit(self, *args):
            calls.append(args)
            return dict(attempt_id='mock-id', state='succeeded')

    monkeypatch.setattr(fixture, 'Jobs', Queue)
    result = fixture.submit(store, request, work)
    assert result['capped_attempt_id'] == 'mock-id'
    task, kind, payload, key, queue_class, command, _, _ = calls[0]
    assert (task, kind, key, queue_class) == (TASK, 'wire_fixture', fixture.ONCE_KEY, 'gpu')
    assert payload['recipe'] not in fixture.capped_run.RECIPES
    assert command[-2:] == [TASK, '{attempt_id}']


def test_job_gates_once_and_forces_the_scope(prepared, monkeypatch):
    store, request, work, _ = prepared
    payload = fixture._approved_request(store, request, work)
    calls = []
    attempt = dict(kind=fixture.ATTEMPT_KIND, idem_key=fixture.ONCE_KEY, attempt_id='abcdef1234')
    run = SimpleNamespace(store=store, task_id=TASK, attempt=attempt, task=store.get_task(TASK),
                          req=payload, dir=work, gate=lambda: calls.append('gate'))
    monkeypatch.setattr(fixture.capped_run, '_gpu_apps', lambda *, strict: [] if strict else ['test requires strict probe'])

    def mock_runner(command, log, *, env, unit):
        assert calls == ['gate']
        assert run.cap == '96G'
        assert run.task['resources']['need_available_gib'] == 100
        assert run.task['resources']['floor_gib'] == 6
        assert command[-3:] == ['jiuwenswarm.factory.wiring_fixture', TASK, attempt['attempt_id']]
        assert env['FACTORY_HOME'] == str(store.home)
        assert env['FACTORY_TASK_ID'] == TASK
        assert env['CUDA_VISIBLE_DEVICES'] == ''
        assert env['FACTORY_WIRING_FIXTURE_SCOPE'] == 'factory-wire-fixture-abcdef12-'
        assert unit == 'wire-fixture'
        calls.append('run')
        (work / 'verifier.json').write_text('{"state":"succeeded"}')
        return 0, 1

    run.run = mock_runner
    assert fixture.run_job(run)['approved_loads'] == 7
    with pytest.raises(CheckError, match='already been used'):
        fixture.run_job(run)
    assert calls == ['gate', 'run']


def test_fixture_runner_rejects_a_failed_machine_probe(monkeypatch):
    failed = SimpleNamespace(returncode=1, stdout='')
    monkeypatch.setattr(fixture.capped_run.subprocess, 'run', lambda *args, **kwargs: failed)
    with pytest.raises(fixture.capped_run.RunError, match='GPU process check exited unsuccessfully'):
        fixture.capped_run._gpu_apps(strict=True)


def test_inherited_scope_checks_the_actual_memory_and_swap_caps(tmp_path, monkeypatch):
    group = 'user.slice/factory-wire-fixture-abcdef12-1.scope'
    proc = tmp_path / 'cgroup'
    proc.write_text(f'0::/{group}\n')
    cgroups = tmp_path / 'groups'
    limits = cgroups / group
    limits.mkdir(parents=True)
    (limits / 'memory.max').write_text(str(96 << 30))
    (limits / 'memory.swap.max').write_text('0')
    monkeypatch.setattr(fixture_scope, 'Path', lambda path: {
        '/proc/self/cgroup': proc, '/sys/fs/cgroup': cgroups}.get(path, Path(path)))
    monkeypatch.setenv(fixture_scope.SCOPE_ENV, 'factory-wire-fixture-abcdef12-')
    assert fixture_scope.inherited_cap(['mock'], '16G')[0] == ['mock']
    (limits / 'memory.swap.max').write_text('max')
    with pytest.raises(ValueError, match='zero swap'):
        fixture_scope.inherited_cap(['mock'], '16G')

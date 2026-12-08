import json
from pathlib import Path
import sqlite3
import sys

import pytest
from fastapi import FastAPI
from fastapi import HTTPException

from jiuwenswarm.factory import planner_versions
from jiuwenswarm.gateway.channel_manager.web import production_studio as studio


@pytest.mark.skipif(sys.platform != 'linux', reason='systemd production Studio')
def test_production_start_requires_service_and_exclusive_process_lock(tmp_path, monkeypatch):
    config = dict(registry=str(tmp_path / 'registry'), socket=str(tmp_path / 'production.sock'))
    monkeypatch.setattr(studio, 'settings', lambda: config)
    monkeypatch.setenv('XDG_RUNTIME_DIR', str(tmp_path))
    monkeypatch.setattr(studio, '_in_service', lambda: False)
    with pytest.raises(RuntimeError, match='Use the production Studio'):
        studio.attach(FastAPI())
    monkeypatch.setattr(studio, '_in_service', lambda: True)
    planner_versions.initialize(Path(config['registry']))
    monkeypatch.setenv('FACTORY_PLANNER_RELEASES', config['registry'])
    first = FastAPI()
    studio.attach(first)
    try:
        studio.attach(first)
        with pytest.raises(RuntimeError, match='Use the production Studio'):
            studio.attach(FastAPI())
    finally:
        first.state.production_studio_lock.close()
    replacement = FastAPI()
    studio.attach(replacement)
    replacement.state.production_studio_lock.close()


def test_production_refuses_misconfigured_missing_or_corrupt_registry(tmp_path, monkeypatch):
    root = tmp_path / 'registry'
    config = dict(registry=str(root))
    monkeypatch.delenv('FACTORY_PLANNER_RELEASES', raising=False)
    with pytest.raises(ValueError, match='configured RSI planner registry'):
        studio.active_version(config)
    monkeypatch.setenv('FACTORY_PLANNER_RELEASES', str(root))
    with pytest.raises(sqlite3.OperationalError):
        studio.active_version(config)
    planner_versions.initialize(root)
    planner_versions.activate(root, (0, 'builtin'), b'test compiler', 'test admission')
    with sqlite3.connect(root / 'versions.sqlite') as db:
        db.execute('DELETE FROM versions')
    with pytest.raises(ValueError, match='missing or corrupt'):
        studio.active_version(config)


def test_managed_plans_and_handoffs_follow_admission_then_rollback(tmp_path, monkeypatch):
    from jiuwenswarm.gateway.channel_manager.web.factory_scheduler_http import FactorySchedulerService
    from test_rsi_planner_admission import make_plan

    registry = tmp_path / 'registry'
    planner_versions.initialize(registry)
    monkeypatch.setenv('FACTORY_PLANNER_RELEASES', str(registry))
    monkeypatch.setattr(studio, 'settings', lambda: {'registry': str(registry)})
    plans = tmp_path / 'plans'
    scheduler = FactorySchedulerService(tmp_path / 'scheduler', planner_root=plans)

    def plan_and_handoff(label, expected):
        folder = make_plan(plans, label, conflicting_limits=False)
        for name in ('graph.json', 'plan-record.json'):
            assert json.loads((folder / name).read_text())['compiler_version'] == expected
        result = scheduler.init_from_payload({'plan_id': folder.name, 'mode': 'rehearse'})
        meta = Path(result['factory_home']) / 'planner_handoff/metadata.json'
        assert json.loads(meta.read_text())['compiler_version'] == expected
        return folder

    plan_and_handoff('initial', planner_versions.BUILTIN)
    source = planner_versions.COMPILER.read_bytes() + b'\n# Test admission.\n'
    admitted = planner_versions.activate(registry, (0, planner_versions.BUILTIN), source, 'test admission')
    previous = plan_and_handoff('admitted', admitted[1])
    planner_versions.activate(registry, admitted, None, 'test rollback', rollback=True)
    plan_and_handoff('restored', planner_versions.BUILTIN)
    assert json.loads((previous / 'graph.json').read_text())['compiler_version'] == admitted[1]


@pytest.mark.parametrize('version', ['builtin', 'a' * 64, ''])
def test_campaign_client_validates_pin_before_handoff(monkeypatch, version):
    from deploy.factory import submit_campaign

    handoffs = []
    def request(socket, path, payload=None):
        if path == 'planner/runs':
            return {'id': 'plan-1', 'compiler_version': version}
        if path == 'planner/runs/plan-1':
            return {'status': {'state': 'succeeded'}}
        assert path == 'scheduler/init'
        handoffs.append(payload)
        return {'run_id': 'run-1'}

    monkeypatch.setattr(sys, 'argv', ['submit_campaign.py', '--intent-run-id', 'intent-1'])
    monkeypatch.setattr(submit_campaign, 'settings', lambda: {'socket': '/test.sock'})
    monkeypatch.setattr(submit_campaign, 'request', request)
    if version:
        submit_campaign.main()
        assert handoffs == [{'plan_id': 'plan-1', 'mode': 'live'}]
    else:
        with pytest.raises(RuntimeError, match='invalid compiler pin'):
            submit_campaign.main()
        assert not handoffs


def test_handoff_rejects_uploaded_missing_and_stale_plans_before_allocating(tmp_path, monkeypatch):
    from jiuwenswarm.gateway.channel_manager.web.factory_scheduler_http import FactorySchedulerService
    from jiuwenswarm.gateway.channel_manager.web.factory_http import FactoryHttpService
    scheduler = FactorySchedulerService(tmp_path / 'scheduler', planner_root=tmp_path / 'planner')
    monkeypatch.setattr(studio, 'settings', lambda: {'registry': 'configured'})
    monkeypatch.setattr(studio, 'active_version', lambda policy: 'a' * 64)
    plan_id = 'plan-20261208T120000Z-123abc'
    folder = scheduler.planner_root / plan_id
    folder.mkdir(parents=True)
    (folder / 'graph.json').write_text(json.dumps({'compiler_version': 'b' * 64}))
    for payload in ({'graph_json': {}}, {'plan_id': plan_id}):
        with pytest.raises(HTTPException) as rejected:
            scheduler.init_from_payload(payload)
        assert rejected.value.status_code == 409
    (folder / 'plan-record.json').write_text(json.dumps({'compiler_version': 'a' * 64}))
    with pytest.raises(HTTPException) as stale:
        scheduler.init_from_payload({'plan_id': plan_id})
    assert stale.value.status_code == 409
    assert list(scheduler.root.iterdir()) == []
    with pytest.raises(HTTPException) as template:
        FactoryHttpService().launch('prepared-template')
    assert template.value.status_code == 409

import sys
import json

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
    monkeypatch.setattr(studio, 'admitted_version', lambda config: 'a' * 64)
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


def test_production_reads_current_admission_and_refuses_fallback(tmp_path, monkeypatch):
    root = tmp_path / 'registry'
    config = dict(registry=str(root))
    planner_versions.initialize(root)
    monkeypatch.delenv('FACTORY_PLANNER_RELEASES', raising=False)
    with pytest.raises(ValueError, match='configured RSI planner registry'):
        studio.admitted_version(config)
    monkeypatch.setenv('FACTORY_PLANNER_RELEASES', str(root))
    with pytest.raises(ValueError, match='active RSI-admitted planner'):
        studio.admitted_version(config)
    first = planner_versions.activate(root, (0, 'builtin'), b'first', 'first')
    assert studio.admitted_version(config) == first[1]
    second = planner_versions.activate(root, first, b'second', 'second')
    assert studio.admitted_version(config) == second[1]


def test_handoff_rejects_uploaded_missing_and_stale_plans_before_allocating(tmp_path, monkeypatch):
    from jiuwenswarm.gateway.channel_manager.web.factory_scheduler_http import FactorySchedulerService
    from jiuwenswarm.gateway.channel_manager.web.factory_http import FactoryHttpService
    scheduler = FactorySchedulerService(tmp_path / 'scheduler', planner_root=tmp_path / 'planner')
    monkeypatch.setattr(studio, 'settings', lambda: {'registry': 'configured'})
    monkeypatch.setattr(studio, 'admitted_version', lambda policy: 'a' * 64)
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

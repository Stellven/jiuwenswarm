import json
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import threading
import time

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


async def test_scheduler_environment_identifies_the_loaded_studio_service(monkeypatch):
    import asyncio
    import httpx
    from types import SimpleNamespace

    from jiuwenswarm.factory import operator_provenance
    from jiuwenswarm.gateway.channel_manager.web.factory_scheduler_http import attach_scheduler_routes

    async def inline(function, *args):
        return function(*args)

    monkeypatch.setattr(asyncio, 'to_thread', inline)
    monkeypatch.setattr(studio, 'attach', lambda app: None)
    monkeypatch.setattr(operator_provenance, 'source_revision',
                        lambda: {'sha': 'a' * 40, 'source': 'build_metadata'})
    app = FastAPI()
    attach_scheduler_routes(app, SimpleNamespace(environment=lambda: {'ready_for_live': True}))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1:5175') as client:
        response = await client.get('/api/factory/scheduler/environment')
    assert response.status_code == 200
    assert response.headers['x-factory-service'] == 'studio.scheduler'
    assert response.headers['x-factory-revision'] == 'a' * 40
    assert response.headers['x-factory-revision-source'] == 'build_metadata'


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


def test_managed_studio_disables_legacy_launch_even_with_configured_templates(tmp_path, monkeypatch):
    from jiuwenswarm.gateway.channel_manager.web.factory_http import FactoryHttpService

    templates = tmp_path / 'templates'
    templates.mkdir()
    (templates / 'prepared-template.json').write_text('{}')
    monkeypatch.setenv('FACTORY_LAUNCH_ENABLED', '1')
    monkeypatch.setattr(studio, 'settings', lambda: None)
    factory = FactoryHttpService(roots=[tmp_path], launch_root=templates,
                                 launch_home_root=tmp_path / 'launches', historical_roots=[])
    assert factory.listing()['launch_enabled'] is True
    assert [template['id'] for template in factory.listing()['launch_templates']] == ['prepared-template']

    monkeypatch.setattr(studio, 'settings', lambda: {'registry': 'configured'})
    listing = factory.listing()
    assert listing['launch_enabled'] is False
    assert listing['launch_templates'] == []
    with pytest.raises(HTTPException) as rejected:
        factory.launch('prepared-template')
    assert rejected.value.status_code == 409


@pytest.mark.skipif(sys.platform != 'linux', reason='Linux managed Studio')
def test_cli_handoff_over_socket_rejects_stale_plan_and_resumes_original_pin(tmp_path, monkeypatch, capsys):
    import uvicorn
    from jiuwenswarm.factory import cli, node_worker, scheduler_handoff, tla_check
    from jiuwenswarm.factory.store import Store
    from jiuwenswarm.gateway.channel_manager.web.factory_scheduler_http import (
        FactorySchedulerService, attach_scheduler_routes,
    )
    from test_rsi_planner_admission import make_plan

    if not shutil.which('bwrap') or not shutil.which('curl'):
        pytest.skip('requires bubblewrap and curl')
    try:
        tla_check.tools()
    except tla_check.TlaUnavailable as exc:
        pytest.skip(str(exc))

    registry = tmp_path / 'registry'
    planner_versions.initialize(registry)
    monkeypatch.setenv('FACTORY_PLANNER_RELEASES', str(registry))
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('XDG_RUNTIME_DIR', str(tmp_path))
    monkeypatch.setattr(studio, '_in_service', lambda: True)
    # Keep this live-mode handoff offline at its external checkout and login boundaries.
    monkeypatch.setattr(scheduler_handoff, 'prepare_owned_checkout', lambda *a, **kw: {'prepared': False})
    monkeypatch.setattr(scheduler_handoff, 'prepare_worker_login', lambda home: {'prepared': False})
    source = planner_versions.COMPILER.read_bytes() + b'\n# CLI handoff test.\n'
    admitted = planner_versions.activate(registry, (0, 'builtin'), source, 'admit')
    plans = tmp_path / 'planner'
    homes = tmp_path / 'scheduler'
    local_home = tmp_path / 'cli-home'
    init = ['--home', str(local_home), 'init']
    with tempfile.TemporaryDirectory(dir='/tmp') as socket_dir:
        socket = str(Path(socket_dir) / 'studio.sock')
        config = tmp_path / '.config/jiuwenswarm/production-studio.json'
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({'socket': socket, 'registry': str(registry)}))
        plan = make_plan(plans, 'cli', conflicting_limits=False)
        app = FastAPI()
        attach_scheduler_routes(app, FactorySchedulerService(homes, planner_root=plans))
        server = uvicorn.Server(uvicorn.Config(app, uds=socket, log_level='error'))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert server.started
            cli.main([*init, '--planner-run', str(plan / 'graph.json')])
            home, = homes.iterdir()
            meta_file = home / 'planner_handoff/metadata.json'
            original = meta_file.read_bytes()
            meta = json.loads(original)
            task = meta['task_id']
            output = capsys.readouterr()
            assert output.out.strip().endswith(task)
            assert meta['run_id'] in output.err and str(home) in output.err
            assert meta['compiler_version'] == admitted[1]
            planner_versions.activate(registry, admitted, None, 'rollback', rollback=True)
            for args in (['--planner-run', str(plan / 'graph.json')], [str(plan / 'task.json')]):
                with pytest.raises(SystemExit) as rejected:
                    cli.main(init + args)
                assert rejected.value.code == 2
                assert 'active production planner' in capsys.readouterr().err
            assert list(homes.iterdir()) == [home]
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            app.state.production_studio_lock.close()
        with pytest.raises(SystemExit) as unavailable:
            cli.main([*init, '--planner-run', str(plan / 'graph.json')])
        assert unavailable.value.code == 2
        assert not local_home.exists()

    cli.main(['--home', str(home), 'pause', task, 'test pause'])
    with Store(home) as store:
        grants = store.get_task(task)['allowed_effects']
    # Stop at the worker boundary after the real controller resumes the stored run.
    resumed = []
    def worker_boundary(run_home, work):
        resumed.append(run_home)
        return 'offline worker boundary'
    monkeypatch.setattr(node_worker, 'worker_start_problem', worker_boundary)
    cli.main(['--home', str(home), 'resume', task, *(arg for grant in grants for arg in ('--grant', grant))])
    assert resumed == [home]
    assert meta_file.read_bytes() == original

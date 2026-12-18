from __future__ import annotations

import asyncio
import importlib
import sys
import types
from pathlib import Path

from fastapi import FastAPI


def _stub_http_route_modules(monkeypatch, captured: dict) -> None:
    def _noop(*_args, **_kwargs):
        return None

    class _DummyFactoryService:
        pass

    def _fake_attach_cockpit(app, **kwargs):
        captured.clear()
        captured.update(kwargs)
        service = types.SimpleNamespace(kwargs=kwargs)
        app.state.factory_cockpit_service = service
        return service

    stubs = {
        'jiuwenswarm.gateway.channel_manager.web.container_file_http': {
            'attach_container_file_routes': _noop,
        },
        'jiuwenswarm.gateway.channel_manager.web.trajectory_http': {
            'attach_trajectory_routes': _noop,
        },
        'jiuwenswarm.gateway.channel_manager.web.web_http_auth': {
            'register_auth_routes': _noop,
        },
        'jiuwenswarm.gateway.channel_manager.web.research_http': {
            'mount_research_routes': _noop,
        },
        'jiuwenswarm.gateway.channel_manager.web.factory_http': {
            'FactoryHttpService': _DummyFactoryService,
            'attach_factory_routes': _noop,
        },
        'jiuwenswarm.gateway.channel_manager.web.factory_intent_http': {
            'attach_intent_routes': lambda _app: 'intent_svc',
        },
        'jiuwenswarm.gateway.channel_manager.web.factory_planner_http': {
            'attach_planner_routes': lambda _app: 'planner_svc',
        },
        'jiuwenswarm.gateway.channel_manager.web.factory_scheduler_http': {
            'attach_scheduler_routes': lambda _app, **_kw: 'scheduler_svc',
        },
        'jiuwenswarm.gateway.channel_manager.web.factory_cockpit_http': {
            'attach_cockpit_routes': _fake_attach_cockpit,
        },
    }
    for name, attrs in stubs.items():
        mod = types.ModuleType(name)
        for key, value in attrs.items():
            setattr(mod, key, value)
        monkeypatch.setitem(sys.modules, name, mod)


class _DummyChannel:
    container_file_client = None
    application_plugin_registry = None
    config = types.SimpleNamespace(path='/ws')


class _FakeWaveExecutor:
    def __init__(self, root=None):
        self.root = Path(root).expanduser().resolve() if root else Path('default-root').resolve()
        self.closed = False
        self.blocker_checked = False

    def reviewer_blocker(self):
        self.blocker_checked = True
        return None

    def close(self):
        self.closed = True


def _import_web_channel_app():
    return importlib.import_module('jiuwenswarm.gateway.channel_manager.web.web_channel_app')


def test_web_channel_app_imports_without_optional_posix_or_plugin_deps():
    mod = _import_web_channel_app()
    assert hasattr(mod, 'resolve_cockpit_wave_executor')


def test_resolve_wave_executor_not_configured_by_default(monkeypatch):
    mod = _import_web_channel_app()
    monkeypatch.delenv('FACTORY_CONTINUOUS_RUN_ROOT', raising=False)
    monkeypatch.delenv('FACTORY_CONTINUOUS_RUN_EXECUTOR', raising=False)

    executor, status = mod.resolve_cockpit_wave_executor()
    assert executor is None
    assert status['enabled'] is False
    assert status['status'] == 'not_configured'


def test_resolve_wave_executor_disabled_by_env(monkeypatch, tmp_path):
    mod = _import_web_channel_app()
    monkeypatch.setenv('FACTORY_CONTINUOUS_RUN_ROOT', str(tmp_path))
    monkeypatch.setenv('FACTORY_CONTINUOUS_RUN_EXECUTOR', 'off')

    executor, status = mod.resolve_cockpit_wave_executor()
    assert executor is None
    assert status['enabled'] is False
    assert status['status'] == 'disabled_by_env'


def test_resolve_wave_executor_instantiates_when_root_configured(monkeypatch, tmp_path):
    mod = _import_web_channel_app()
    monkeypatch.setenv('FACTORY_CONTINUOUS_RUN_ROOT', str(tmp_path))
    monkeypatch.delenv('FACTORY_CONTINUOUS_RUN_EXECUTOR', raising=False)
    monkeypatch.setattr(mod, '_load_wave_executor_class', lambda: _FakeWaveExecutor)

    executor, status = mod.resolve_cockpit_wave_executor()
    assert isinstance(executor, _FakeWaveExecutor)
    assert executor.root == tmp_path.resolve()
    assert status['enabled'] is True
    assert status['status'] == 'configured_env'
    assert status['root'] == str(tmp_path.resolve())


def test_resolve_wave_executor_stays_safe_when_fcntl_missing(monkeypatch, tmp_path, caplog):
    mod = _import_web_channel_app()
    monkeypatch.setenv('FACTORY_CONTINUOUS_RUN_ROOT', str(tmp_path))
    monkeypatch.delenv('FACTORY_CONTINUOUS_RUN_EXECUTOR', raising=False)
    if sys.platform != 'win32':
        def _raise_fcntl():
            raise ModuleNotFoundError("No module named 'fcntl'", name='fcntl')
        monkeypatch.setattr(mod, '_load_wave_executor_class', _raise_fcntl)

    with caplog.at_level('WARNING'):
        executor, status = mod.resolve_cockpit_wave_executor()

    assert executor is None
    assert status['enabled'] is False
    assert status['status'] == 'unavailable'
    assert 'fcntl' in (status['reason'] or '')
    assert any('wave executor unavailable' in record.message.lower() for record in caplog.records)


def test_register_http_routes_wires_wave_executor_from_env_and_explicit(monkeypatch, tmp_path):
    mod = _import_web_channel_app()
    captured: dict = {}
    _stub_http_route_modules(monkeypatch, captured)
    monkeypatch.setattr(mod, '_load_wave_executor_class', lambda: _FakeWaveExecutor)
    monkeypatch.setenv('FACTORY_CONTINUOUS_RUN_ROOT', str(tmp_path))
    monkeypatch.delenv('FACTORY_CONTINUOUS_RUN_EXECUTOR', raising=False)

    app_env = FastAPI()
    mod.register_http_routes(app_env, _DummyChannel())
    assert isinstance(captured.get('wave_executor'), _FakeWaveExecutor)
    assert captured['wave_executor'].root == tmp_path.resolve()
    assert app_env.state.factory_wave_executor is captured['wave_executor']
    assert app_env.state.factory_wave_executor_status['enabled'] is True

    explicit = _FakeWaveExecutor(tmp_path / 'explicit')
    app_explicit = FastAPI()
    mod.register_http_routes(app_explicit, _DummyChannel(), wave_executor=explicit)
    assert captured.get('wave_executor') is explicit
    assert app_explicit.state.factory_wave_executor is explicit
    assert app_explicit.state.factory_wave_executor_status['status'] == 'configured_explicit'


def test_build_web_channel_app_lifespan_closes_wave_executor(monkeypatch, tmp_path):
    mod = _import_web_channel_app()
    captured: dict = {}
    _stub_http_route_modules(monkeypatch, captured)
    app_host_stub = types.ModuleType('jiuwenswarm.extensions.application_host')
    app_host_stub.iter_websocket_routes = lambda _reg: ()
    app_host_stub.mount_application_plugin_http_routes = lambda _app, _reg: None
    monkeypatch.setitem(sys.modules, 'jiuwenswarm.extensions.application_host', app_host_stub)

    explicit = _FakeWaveExecutor(tmp_path / 'lifespan')
    app = mod.build_web_channel_app(_DummyChannel(), wave_executor=explicit)
    assert captured.get('wave_executor') is explicit

    async def _run_lifespan():
        async with app.router.lifespan_context(app):
            assert explicit.blocker_checked is True
            assert explicit.closed is False

    asyncio.run(_run_lifespan())
    assert explicit.closed is True

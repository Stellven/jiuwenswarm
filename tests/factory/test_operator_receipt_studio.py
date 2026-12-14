import asyncio
import importlib.util
import json
from pathlib import Path

import anyio.to_thread
import httpx
import pytest
from fastapi import FastAPI

from jiuwenswarm.factory import operator_entrypoint as operator, operator_http, operator_provenance, scheduler_agent
from jiuwenswarm.gateway.channel_manager.web import factory_scheduler_http, production_studio


URL = 'http://127.0.0.1:5175'
REVISION = 'a' * 40


async def _probe_through_asgi(app, monkeypatch):
    # Both ASGI routes use thread offloading, whose event-loop wakeups are sandbox-dependent.
    async def inline(function, *args):
        return function(*args)

    monkeypatch.setattr(asyncio, 'to_thread', inline)
    monkeypatch.setattr(anyio.to_thread, 'run_sync', inline)
    monkeypatch.setattr(operator_http.httpx, 'AsyncHTTPTransport', lambda **_: httpx.ASGITransport(app=app))
    response = await operator_http._request_async(
        URL + '/api/factory/scheduler/environment', deadline=operator_http.ACCESS_DEADLINE,
    )
    monkeypatch.setattr(operator, '_request', lambda *args, **kwargs: response)
    return response


@pytest.fixture
def scheduler_root(tmp_path, monkeypatch):
    monkeypatch.setenv('FACTORY_SCHEDULER_ROOT', str(tmp_path))
    monkeypatch.setenv('FACTORY_PLANNER_ROOT', str(tmp_path / 'planner'))
    monkeypatch.setattr(scheduler_agent, 'unavailable', lambda _home: [])
    return tmp_path


async def test_actual_retired_studio_history_only_establishes_reachability(scheduler_root, monkeypatch, capsys):
    script = Path(__file__).resolve().parents[2] / 'deploy/factory/history_endpoint.py'
    spec = importlib.util.spec_from_file_location('receipt_history_endpoint', script)
    history = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(history)
    response = await _probe_through_asgi(history.app, monkeypatch)
    assert response.status == 200
    assert response.body['ready_for_live'] is True
    assert response.body['custom_runner_injected'] is False

    args = ['smoke', 'studio', 'access', '--url', URL]
    for options, exit_code in [([], 0), (['--expect-revision', REVISION], 69)]:
        assert operator.main(args + options) == exit_code
        receipt = json.loads(capsys.readouterr().out)
        assert receipt['verification'] == 'reachability'
        assert receipt['http_status'] == 200
        assert receipt['server_identity'] == receipt['server_revision_status'] == 'unavailable'
        assert 'scheduler_configured' not in receipt
        assert str(scheduler_root) not in json.dumps(receipt)
        assert [problem['code'] for problem in receipt['problems']] == (['revision_unavailable'] if options else [])


async def test_current_studio_route_reports_scheduler_configuration_and_exact_revision(scheduler_root, monkeypatch, capsys):
    monkeypatch.setattr(production_studio, 'attach', lambda _app: None)
    monkeypatch.setattr(operator_provenance, 'source_revision', lambda: {'sha': REVISION, 'source': 'build_metadata'})
    app = FastAPI()
    factory_scheduler_http.attach_scheduler_routes(app, factory_scheduler_http.FactorySchedulerService(scheduler_root))
    await _probe_through_asgi(app, monkeypatch)

    args = ['smoke', 'studio', 'access', '--url', URL, '--expect-revision']
    assert operator.main(args + [REVISION]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt['verification'] == 'service_read'
    assert receipt['scheduler_configured'] is True
    assert receipt['server_identity'] == 'studio.scheduler'
    assert receipt['server_revision_status'] == 'matched'
    assert receipt['server_revision'] == REVISION

    assert operator.main(args + ['b' * 40]) == 69
    receipt = json.loads(capsys.readouterr().out)
    assert receipt['problems'][0]['code'] == 'revision_mismatch'
    assert 'scheduler_configured' not in receipt


@pytest.mark.parametrize('service, exit_code', [(None, 0), ('studio.scheduler', 69)])
def test_studio_status_only_response_proves_reachability(capsys, monkeypatch, service, exit_code):
    monkeypatch.setattr(operator, '_request', lambda *args, **kwargs: operator_http.ProbeResponse(
        200, {'status': 'ok'}, service=service,
    ))
    assert operator.main(['smoke', 'studio', 'access', '--url', URL]) == exit_code
    receipt = json.loads(capsys.readouterr().out)
    assert receipt['verification'] == 'reachability'
    assert 'scheduler_configured' not in receipt
    assert [problem['code'] for problem in receipt['problems']] == (['unexpected_service_response'] if service else [])

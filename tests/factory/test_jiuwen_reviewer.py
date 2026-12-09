import asyncio
from http.server import BaseHTTPRequestHandler
import json
from socketserver import ThreadingUnixStreamServer
from threading import Thread

import pytest

from jiuwenswarm.factory.node_check import ExecutionError, JiuwenReviewer, _role_decision


@pytest.mark.parametrize('failure', [ConnectionError, RuntimeError])
def test_reviewer_reports_transport_failure_as_retryable_execution_error(monkeypatch, failure):
    from jiuwenswarm.factory import deep_agent_runtime

    async def unavailable(**settings):
        raise failure(f'Connection failed with {settings["api_key"]}')

    monkeypatch.setenv('FACTORY_REVIEW_API_KEY', 'fixture-private-key')
    monkeypatch.setattr(deep_agent_runtime, 'invoke_factory_deep_agent', unavailable)
    reviewer = JiuwenReviewer('http://localhost/v1', 'fixture')

    with pytest.raises(ExecutionError, match='Connection failed with <redacted>'):
        reviewer('Check the evidence.')


def test_reviewer_retry_uses_http_client_owned_by_its_event_loop(tmp_path, monkeypatch):
    pytest.importorskip('openjiuwen')
    from openjiuwen.core.foundation.llm.model_clients import openai_model_client

    httpx = openai_model_client.httpx
    socket_path = tmp_path / 'api.sock'
    requests, transports = [], []
    valid = dict(verdict='pass', rules=[dict(rule='image identity', status='pass', evidence='build receipt')],
                 findings=[])
    inconclusive = dict(valid, verdict='cant_tell')

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def do_POST(self):
            requests.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
            content = json.dumps(inconclusive if len(requests) == 1 else valid)
            payload = json.dumps(dict(id='completion', object='chat.completion', created=1, model='fixture',
                                      choices=[dict(index=0, message=dict(role='assistant', content=content),
                                                    finish_reason='stop')])).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    class RecordingTransport(httpx.AsyncHTTPTransport):
        def __init__(self):
            super().__init__(uds=str(socket_path))
            self.loop = asyncio.get_running_loop()
            self.closed_on = None
            transports.append(self)

        async def handle_async_request(self, request):
            # Reproduce a transport scheduling I/O on the loop that owns it.
            self.loop.call_soon(lambda: None)
            return await super().handle_async_request(request)

        async def aclose(self):
            await super().aclose()
            self.closed_on = asyncio.get_running_loop()

    class LocalClient(httpx.AsyncClient):
        def __init__(self, **kwargs):
            super().__init__(**dict(kwargs, proxy=None, trust_env=False, transport=RecordingTransport()))

    monkeypatch.setattr(httpx, 'AsyncClient', LocalClient)
    monkeypatch.setenv('FACTORY_REVIEW_API_KEY', 'fixture')
    with ThreadingUnixStreamServer(str(socket_path), Handler) as server:
        server.daemon_threads = True
        listener = Thread(target=server.serve_forever, daemon=True)
        listener.start()
        try:
            review = JiuwenReviewer('http://localhost/v1', 'fixture', timeout=10)
            reply, passed = _role_decision(review, 'checker', {'outputs': {}}, tmp_path)
        finally:
            server.shutdown()
            listener.join(timeout=3)

    assert passed and reply == valid
    assert len(requests) == len(transports) == 2
    first, second = transports
    assert first.loop is not second.loop
    assert all(client.closed_on is client.loop and client.loop.is_closed() for client in transports)

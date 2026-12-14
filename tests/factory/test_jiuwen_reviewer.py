import asyncio
from http.server import BaseHTTPRequestHandler
import json
from socketserver import ThreadingUnixStreamServer
from threading import Thread

import pytest

from jiuwenswarm.factory.node_check import ExecutionError, JiuwenReviewer, _role_decision


@pytest.mark.parametrize('failure', [ConnectionError, RuntimeError])
def test_reviewer_redacts_unclassified_transport_failure(monkeypatch, failure):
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
            content = 'not json' if len(requests) == 1 else json.dumps(valid)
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


@pytest.mark.parametrize(('mode', 'attempts'), [
    ('success', 1), ('transient', 2), ('connect_failure', 2), ('auth', 1),
    ('uncertain', 1), ('refusal', 1), ('lost_response', 1), ('gateway_uncertain', 1), ('retry_veto', 1),
])
def test_reviewer_sdk_with_codex_bridge(monkeypatch, mode, attempts):
    import httpx
    import openai
    from platform import system
    from jiuwenswarm.factory.node_check import PermanentReviewError, _checked_role_reply, _classify_error_kind
    from jiuwenswarm.factory.review_instructions import review_instruction
    from jiuwenswarm.server.runtime.codex_subscription.factory_api import create_app
    from jiuwenswarm.server.runtime.codex_subscription.transport import CodexError

    if mode == 'success':
        prompt = ('"\n' * 39_342 + '雪' + 'fixture evidence and receipt ' * 40_000)[:991_830]
    else:
        prompt = 'test evidence'
    verdict = {'verdict': 'pass', 'rules': [{'rule': 'fixture', 'status': 'pass', 'evidence': 'fixture receipt'}],
               'findings': []}
    dispatched, requests = [], []

    async def invoke(items, **options):
        dispatched.append(1)
        assert options['deny_native_tools'] and review_instruction('checker') in options['system']
        assert prompt in items[0] and review_instruction('checker') not in items[0]
        if mode == 'transient' and len(dispatched) == 1:
            exc = CodexError('RUNTIME_DISCONNECTED')
            exc.turn_submission_started = False
            raise exc
        if mode == 'uncertain':
            raise CodexError('DELIVERY_UNKNOWN')
        if mode == 'refusal':
            text = '{"refusal":"Unable to judge"}'
        else:
            text = json.dumps(verdict)
        return {'text': text, 'identity': {'effective': 'fixture'},
                'usage': {'input_tokens': 250_000, 'output_tokens': 30}}

    app = create_app(invoke, model='fixture', token='fixture-token')
    native = httpx.ASGITransport(app=app)

    async def send(request):
        requests.append(1)
        assert str(request.url) == 'http://127.0.0.1:5175/v1/chat/completions'
        if mode == 'lost_response':
            raise httpx.ReadTimeout('Response lost after request submission', request=request)
        if mode == 'connect_failure' and len(requests) == 1:
            raise httpx.ConnectError('Connection unavailable before HTTP submission', request=request)
        if mode == 'gateway_uncertain':
            return httpx.Response(502, json={'error': {'message': 'Fixture gateway failure'}})
        if mode == 'retry_veto':
            return httpx.Response(503, headers={'x-should-retry': 'false'},
                                  json={'error': {'code': 'model_unavailable_before_submission'}})
        return await native.handle_async_request(request)

    class LocalClient(httpx.AsyncClient):
        def __init__(self, **options):
            super().__init__(**dict(options, proxy=None, trust_env=False, transport=httpx.MockTransport(send)))

    sdk_init = openai.AsyncOpenAI.__init__

    def initialize_sdk(client, *args, **options):
        sdk_init(client, *args, **options)
        # Set the diagnostic OS header without the SDK's worker-thread wakeup.
        # The managed test sandbox denies socketpair writes by asyncio.
        client._platform = system()

    monkeypatch.setattr(openai.AsyncOpenAI, '__init__', initialize_sdk)
    monkeypatch.setattr(httpx, 'AsyncClient', LocalClient)
    monkeypatch.setenv('FACTORY_REVIEW_API_KEY', 'wrong-token' if mode == 'auth' else 'fixture-token')
    monkeypatch.setenv('FACTORY_TRANSPORT_RETRY_BASE_SEC', '0')
    reviewer = JiuwenReviewer('http://127.0.0.1:5175/v1', 'fixture', timeout=10)
    if mode in ('success', 'transient', 'connect_failure'):
        reply = reviewer(prompt, role='checker')
        assert _checked_role_reply(reply, 'checker', {}) == (verdict, True)
    else:
        with pytest.raises(PermanentReviewError) as caught:
            reviewer(prompt, role='checker')
        assert _classify_error_kind(caught.value) == 'stable_defect'
    assert len(requests) == attempts
    if mode in ('auth', 'lost_response', 'gateway_uncertain', 'retry_veto'):
        assert not dispatched
    else:
        assert len(dispatched) == (1 if mode == 'connect_failure' else attempts)

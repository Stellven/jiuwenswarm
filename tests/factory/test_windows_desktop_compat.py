"""Desktop Cockpit platform and endpoint compatibility."""
import argparse
import asyncio
from io import BytesIO
import os
import subprocess
import sys
from types import SimpleNamespace
from urllib.parse import unquote

import httpx
import pytest

from deploy.factory import cockpit_desktop
from jiuwenswarm.factory.file_lock import exclusive_file_lock


def test_exclusive_file_lock(tmp_path):
    path = tmp_path / 'cache.lock'
    attempt = """
import sys
from jiuwenswarm.factory.file_lock import exclusive_file_lock
try:
    with exclusive_file_lock(sys.argv[1], blocking=False):
        pass
except BlockingIOError:
    raise SystemExit(23)
"""
    with exclusive_file_lock(path):
        result = subprocess.run([sys.executable, '-c', attempt, str(path)], check=False, timeout=15)
        assert result.returncode == 23
    subprocess.run([sys.executable, '-c', attempt, str(path)], check=True, timeout=15)

    with pytest.raises(RuntimeError, match='failed build'):
        with exclusive_file_lock(path):
            raise RuntimeError('failed build')
    with exclusive_file_lock(path, blocking=False):
        pass


def test_cockpit_import_and_app_startup_without_fcntl(tmp_path):
    (tmp_path / 'index.html').write_text('<html><head></head></html>', encoding='utf-8')
    script = """
import subprocess  # Load the host stdlib's POSIX subprocess support before masking fcntl.
import sys
sys.modules['fcntl'] = None

from pathlib import Path
import asyncio
import httpx
from jiuwenswarm.factory import cdr_fast_build, gui_wave_isolation
from deploy.factory import cockpit_desktop

app = cockpit_desktop.create_desktop_app(dist_dir=Path(sys.argv[1]), lab_url='http://example.test')
async def check():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1') as client:
        health = (await client.get('/healthz')).json()
        assert health['studio_socket_available'] is False
        assert health['dist_available'] is True
        await client.get('/', params={'launch_token': app.state.desktop_launch_token})
        assert (await client.get('/api/factory/runs')).status_code == 404

asyncio.run(check())
"""
    subprocess.run(
        [sys.executable, '-c', script, str(tmp_path)], check=True, timeout=30,
        env={**os.environ, 'JIUWENSWARM_HOME': str(tmp_path / 'home')},
    )


def test_config_load_and_url_precedence(tmp_path):
    path = tmp_path / 'config.json'
    assert cockpit_desktop.load_config(path) == {}
    path.write_text(
        '{"lab_url":"https://old-lab.test","studio_url":" https://studio.test/factory/ "}',
        encoding='utf-8-sig',
    )
    args = argparse.Namespace(lab_url='http://lab.test:19220/', studio_url=None, model_url=None)
    env = {'FACTORY_AGENT_OPENAI_BASE_URL': 'http://model.test:8000/v1',
           'COCKPIT_STUDIO_URL': 'http://old-studio.test'}
    assert cockpit_desktop.resolve_urls(args, cockpit_desktop.load_config(path), env) == {
        'lab_url': 'http://lab.test:19220',
        'studio_url': 'https://studio.test/factory',
        'model_url': 'http://model.test:8000/v1',
    }
    assert cockpit_desktop.resolve_urls(argparse.Namespace(), {}, {}) == dict.fromkeys(
        ('lab_url', 'studio_url', 'model_url')
    )


@pytest.mark.parametrize('value', ['[]', '{invalid'])
def test_malformed_config(tmp_path, value):
    path = tmp_path / 'config.json'
    path.write_text(value, encoding='utf-8')
    with pytest.raises(ValueError, match='config.json'):
        cockpit_desktop.load_config(path)


@pytest.mark.parametrize('url', ['ftp://lab.test', 'http://lab.test:bad', 'https://user:pass@lab.test'])
def test_invalid_url(url):
    with pytest.raises(ValueError, match='lab_url'):
        cockpit_desktop.resolve_urls(argparse.Namespace(lab_url=url), {}, {})


def test_windows_uses_studio_http_without_probing_socket(tmp_path, monkeypatch):
    monkeypatch.setenv('JIUWENSWARM_HOME', str(tmp_path / 'home'))
    from deploy.factory import cockpit_tailnet_server

    class StudioConnection:
        def __init__(self, host, port, timeout):
            assert (host, port) == ('studio.test', 19210)

        def request(self, method, path, headers):
            assert method == 'GET'
            assert path == '/studio/api/factory/runs?home=a%20b'
            assert 'host' not in headers

        def getresponse(self):
            response = BytesIO(b'{"runs":[]}')
            response.status = 200
            response.getheaders = lambda: [('content-type', 'application/json')]
            return response

        def close(self):
            pass

    class UnusableSocketPath:
        def expanduser(self):
            pytest.fail('Windows must not probe Studio sockets')

    async def call_inline(fn, *args):
        return fn(*args)

    monkeypatch.setattr(cockpit_tailnet_server.http.client, 'HTTPConnection', StudioConnection)
    monkeypatch.setattr(cockpit_tailnet_server, 'asyncio', SimpleNamespace(to_thread=call_inline))
    monkeypatch.setattr(cockpit_tailnet_server, 'os', SimpleNamespace(
        name='nt', environ=os.environ, pathsep=os.pathsep,
    ))
    app = cockpit_tailnet_server.create_cockpit_app(
        dist_dir=tmp_path, studio_socket=UnusableSocketPath(),
        studio_url='http://studio.test:19210/studio', lab_url='', rsi_url='',
    )

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1') as client:
            assert (await client.get('/healthz')).json()['studio_socket_available'] is False
            response = await client.get('/api/factory//runs?home=a%20b')
            assert response.status_code == 200
            assert response.json() == {'runs': []}

    asyncio.run(check())


@pytest.mark.parametrize('suffix', [b'../runs', b'\\/runs', b'%2E/runs', b'%2f/runs', b'%5C/runs', b'%252e/runs', b'.'])
def test_studio_rejects_unsafe_paths(tmp_path, monkeypatch, suffix):
    monkeypatch.setenv('JIUWENSWARM_HOME', str(tmp_path / 'home'))
    from deploy.factory import cockpit_tailnet_server

    def unexpected_connection(*args, **kwargs):
        pytest.fail('Studio connection opened for an unsafe path')

    monkeypatch.setattr(cockpit_tailnet_server.http.client, 'HTTPSConnection', unexpected_connection)
    app = cockpit_tailnet_server.create_cockpit_app(
        dist_dir=tmp_path, studio_url='https://studio.test/studio', lab_url='', rsi_url='',
    )

    async def raw_request(scope, receive, send):
        # Supply the exact incoming path because HTTP clients may normalize it first.
        path = b'/api/factory/' + suffix
        await app({**scope, 'raw_path': path, 'path': unquote(path.decode())}, receive, send)

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=raw_request), base_url='http://127.0.0.1') as client:
            assert (await client.get('/api/factory/runs')).status_code == 400

    asyncio.run(check())


def test_desktop_requires_launch_session_for_lab_reads(tmp_path, monkeypatch):
    monkeypatch.setenv('JIUWENSWARM_HOME', str(tmp_path / 'home'))
    monkeypatch.setenv('FACTORY_LAB_TOKEN', 'fixture-lab-token')
    from deploy.factory import cockpit_tailnet_server
    from jiuwenswarm.factory.cockpit_adapters import FactoryLoopAdapter, LabBridgeAdapter

    (tmp_path / 'index.html').write_text('<html><head></head></html>', encoding='utf-8')
    reads = []

    def collect(adapter, *, stored_lab_requests):
        assert adapter._resolved_url() == 'https://lab.test'
        assert adapter._resolved_token() == 'fixture-lab-token'
        reads.append(True)
        return {'requests': [{'id': 'fixture-request'}]}

    def proxy_get(conn, path, headers):
        assert path == '/api/factory/runs'
        assert 'cookie' not in headers
        return 200, [], b''

    async def call_inline(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(asyncio, 'to_thread', call_inline)
    monkeypatch.setattr(FactoryLoopAdapter, 'collect', lambda self: {})
    monkeypatch.setattr(LabBridgeAdapter, 'collect', collect)
    monkeypatch.setattr(cockpit_tailnet_server, '_proxy_get', proxy_get)
    app = cockpit_desktop.create_desktop_app(
        dist_dir=tmp_path, lab_url='https://lab.test', studio_url='https://studio.test',
    )
    next_app = cockpit_desktop.create_desktop_app(dist_dir=tmp_path, lab_url='https://lab.test')
    token = app.state.desktop_launch_token
    assert token and next_app.state.desktop_launch_token != token
    lab_route = '/api/factory/cockpit/lab/requests'

    async def check():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url='http://127.0.0.1', follow_redirects=True) as client:
            assert (await client.get(lab_route)).status_code == 401
            assert (await client.get('/', params={'launch_token': 'invalid'})).status_code == 401
            assert (await client.get(lab_route, params={'launch_token': token})).status_code == 401
            assert not reads
            response = await client.get('/', params={'launch_token': token})
            assert response.status_code == 200
            assert response.url.query == b''
            assert response.history[0].status_code == 303
            cookie = response.history[0].headers['set-cookie'].lower()
            assert 'httponly' in cookie and 'samesite=strict' in cookie
            response = await client.get(lab_route)
            assert response.status_code == 200
            assert response.json() == {'requests': [{'id': 'fixture-request'}]}
            assert (await client.get('/api/factory/runs')).status_code == 200
            assert (await client.post(lab_route)).status_code == 403

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=next_app), base_url='http://127.0.0.1', cookies=client.cookies,
            ) as relaunched:
                assert (await relaunched.get(lab_route)).status_code == 401
                assert (await relaunched.get('/', params={'launch_token': token})).status_code == 401
        assert reads == [True]

    asyncio.run(check())


def test_thin_desktop_proxies_cockpit_get_and_post_to_studio(tmp_path, monkeypatch):
    monkeypatch.setenv('JIUWENSWARM_HOME', str(tmp_path / 'home'))
    from deploy.factory import cockpit_tailnet_server

    (tmp_path / 'index.html').write_text('<html><head></head></html>', encoding='utf-8')
    seen: list[tuple[str, str, bytes | None]] = []

    class UpstreamConnection:
        def __init__(self, host, port, timeout):
            assert (host, port) == ('bluezone.test', 19210)

        def request(self, method, path, body=None, headers=None):
            seen.append((method, path, body))
            assert 'host' not in (headers or {})
            assert 'cookie' not in (headers or {})
            assert (headers or {}).get('origin') == 'http://bluezone.test:19210'

        def getresponse(self):
            resp = BytesIO(b'{"ok":true,"source":"remote-linux"}')
            resp.status = 200
            resp.getheaders = lambda: [('content-type', 'application/json')]
            return resp

        def close(self):
            pass

    async def call_inline(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(cockpit_tailnet_server.http.client, 'HTTPConnection', UpstreamConnection)
    monkeypatch.setattr(cockpit_tailnet_server, 'asyncio', SimpleNamespace(to_thread=call_inline))
    app = cockpit_desktop.create_desktop_app(
        dist_dir=tmp_path, studio_url='http://bluezone.test:19210', allow_writes=True,
    )
    token = app.state.desktop_launch_token
    assert token

    async def check():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1', follow_redirects=True,
        ) as client:
            health = (await client.get('/healthz')).json()
            assert health['remote_cockpit_proxy'] is True
            assert (await client.get('/', params={'launch_token': token})).status_code == 200
            r_get = await client.get('/api/factory/cockpit/overview')
            assert r_get.status_code == 200
            assert r_get.json() == {'ok': True, 'source': 'remote-linux'}
            r_post = await client.post(
                '/api/factory/cockpit/waves/launch',
                content=b'{"model_id":"lfm2.5-24b-a2b"}',
                headers={'content-type': 'application/json', 'origin': 'http://127.0.0.1'},
            )
            assert r_post.status_code == 200
            assert r_post.json() == {'ok': True, 'source': 'remote-linux'}

    asyncio.run(check())
    assert seen == [
        ('GET', '/api/factory/cockpit/overview', None),
        ('POST', '/api/factory/cockpit/waves/launch', b'{"model_id":"lfm2.5-24b-a2b"}'),
    ]


def test_thin_desktop_returns_502_when_remote_studio_unreachable(tmp_path, monkeypatch):
    monkeypatch.setenv('JIUWENSWARM_HOME', str(tmp_path / 'home'))
    from deploy.factory import cockpit_tailnet_server

    (tmp_path / 'index.html').write_text('<html><head></head></html>', encoding='utf-8')

    class BrokenConnection:
        def __init__(self, host, port, timeout):
            pass

        def request(self, method, path, body=None, headers=None):
            raise ConnectionRefusedError('refused')

        def close(self):
            pass

    async def call_inline(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(cockpit_tailnet_server.http.client, 'HTTPConnection', BrokenConnection)
    monkeypatch.setattr(cockpit_tailnet_server, 'asyncio', SimpleNamespace(to_thread=call_inline))
    app = cockpit_desktop.create_desktop_app(
        dist_dir=tmp_path, studio_url='http://bluezone.test:19210',
    )

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1') as client:
            resp = await client.get('/api/factory/cockpit/overview')
            assert resp.status_code == 502
            assert 'ConnectionRefusedError' in resp.json()['detail']

    asyncio.run(check())

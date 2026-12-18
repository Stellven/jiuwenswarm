"""Launch the Software Factory Cockpit in a local desktop window."""
from __future__ import annotations

import argparse
from collections.abc import Mapping
from hashlib import sha256
import json
import os
from pathlib import Path
import secrets
import socket
import threading
import time
from urllib.parse import urlencode, urlsplit
import webbrowser


_URL_ENV = {
    'lab_url': 'FACTORY_LAB_MANAGER_URL',
    'studio_url': 'COCKPIT_STUDIO_URL',
    'model_url': 'FACTORY_AGENT_OPENAI_BASE_URL',
}
_LAUNCH_TOKEN_PARAM = 'launch_token'
_SESSION_COOKIE_PREFIX = 'factory_cockpit_session_'


def load_config(path: Path | None = None) -> dict:
    path = path or (Path.home() / '.factory-cockpit' / 'config.json')
    try:
        config = json.loads(path.read_text(encoding='utf-8-sig'))
    except FileNotFoundError:
        return {}
    except (UnicodeError, ValueError) as exc:
        raise ValueError(f'Invalid JSON in {path}') from exc
    if not isinstance(config, dict):
        raise ValueError(f'{path} must contain a JSON object')
    return config


def resolve_urls(
    args: argparse.Namespace, config: Mapping, environ: Mapping[str, str] | None = None,
) -> dict[str, str | None]:
    environ = os.environ if environ is None else environ
    urls = {}
    for name, env in _URL_ENV.items():
        value = getattr(args, name, None)
        if value is None:
            value = config.get(name, environ.get(env))
        if value is None:
            urls[name] = None
            continue
        try:
            if isinstance(value, str):
                url = value.strip().rstrip('/')
                parsed = urlsplit(url)
                if (parsed.scheme in {'http', 'https'} and parsed.hostname and parsed.port != 0
                        and parsed.username is None and parsed.password is None
                        and not parsed.query and not parsed.fragment
                        and not any(char.isspace() for char in url)):
                    urls[name] = url
                    continue
        except ValueError:
            pass
        raise ValueError(f'{name} must be an HTTP(S) base URL without credentials, query, or fragment')
    return urls


def create_desktop_app(*, dist_dir: Path | None = None, lab_url: str | None = None,
                       studio_url: str | None = None, model_url: str | None = None,
                       allow_writes: bool = False):
    from starlette.datastructures import MutableHeaders
    from starlette.middleware.trustedhost import TrustedHostMiddleware
    from starlette.requests import Request
    from starlette.responses import JSONResponse, RedirectResponse

    if model_url is not None:
        os.environ[_URL_ENV['model_url']] = model_url

    from deploy.factory.cockpit_tailnet_server import create_cockpit_app, default_dist_dir

    dist = (dist_dir or default_dist_dir()).expanduser().resolve()
    if not (dist / 'index.html').is_file():
        raise ValueError(f'Frontend build missing at {dist}. Run npm run build in the frontend directory.')
    app = create_cockpit_app(
        dist_dir=dist, studio_url=studio_url, lab_url=lab_url or '',
        use_lab_credentials=bool(lab_url), rsi_url='', read_only=not allow_writes,
        session_operator=allow_writes,
        remote_cockpit_proxy=bool(studio_url and not lab_url),
    )
    launch_token = secrets.token_urlsafe(24) if lab_url or allow_writes else None
    app.state.desktop_launch_token = launch_token
    if launch_token is not None:
        expected = launch_token.encode()
        cookie_name = _SESSION_COOKIE_PREFIX + sha256(expected).hexdigest()[:16]

        def _desktop_session(app):
            async def authenticate(scope, receive, send):
                if scope['type'] != 'http' or scope['path'] == '/healthz':
                    await app(scope, receive, send)
                    return

                request = Request(scope)
                private_headers = {'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'}
                if request.method == 'GET' and scope['path'] == '/' and _LAUNCH_TOKEN_PARAM in request.query_params:
                    presented = request.query_params[_LAUNCH_TOKEN_PARAM].encode()
                    if secrets.compare_digest(presented, expected):
                        response = RedirectResponse('/', status_code=303, headers=private_headers)
                        response.set_cookie(cookie_name, launch_token, httponly=True, samesite='strict')
                        await response(scope, receive, send)
                        return
                elif secrets.compare_digest(request.cookies.get(cookie_name, '').encode(), expected):
                    if allow_writes and request.method not in {'GET', 'HEAD', 'OPTIONS'}:
                        origin = request.headers.get('origin')
                        expected_origin = f'{request.url.scheme}://{request.url.netloc}'
                        if (origin is not None and origin != expected_origin
                                or request.headers.get('sec-fetch-site') not in {None, 'same-origin', 'none'}):
                            response = JSONResponse({'detail': 'Writes require the Cockpit origin.'},
                                                    status_code=403, headers=private_headers)
                            await response(scope, receive, send)
                            return
                    if allow_writes:
                        request.state.cockpit_operator_authenticated = True
                    # Keep desktop session credentials out of Studio proxy requests.
                    cookies = [part.strip() for header in request.headers.getlist('cookie') for part in header.split(';')
                               if not part.strip().startswith(_SESSION_COOKIE_PREFIX)]
                    headers = MutableHeaders(scope=scope)
                    del headers['cookie']
                    if cookies:
                        headers['cookie'] = '; '.join(cookies)

                    async def send_private(message):
                        if message['type'] == 'http.response.start':
                            MutableHeaders(scope=message).update(private_headers)
                        await send(message)

                    await app(scope, receive, send_private)
                    return

                response = JSONResponse({'detail': 'Cockpit desktop session required.'}, status_code=401,
                                        headers=private_headers)
                await response(scope, receive, send)

            return authenticate

        app.add_middleware(_desktop_session)

    app.add_middleware(TrustedHostMiddleware, allowed_hosts=['127.0.0.1'])
    return app


def _show_window(url: str, thread: threading.Thread) -> None:
    try:
        import webview
        from webview.errors import WebViewException
    except ImportError as exc:
        print(f'Native window unavailable ({exc}). Opening the default browser.')
    else:
        try:
            webview.create_window('Software Factory Cockpit', url)
            webview.start(gui='edgechromium' if os.name == 'nt' else None)
            return
        except (ImportError, RuntimeError, WebViewException) as exc:
            print(f'Native window unavailable ({exc}). Opening the default browser.')

    if not webbrowser.open(url):
        if urlsplit(url).query:
            raise SystemExit('Could not open the authenticated Cockpit window or default browser.')
        print(f'Open {url} in your browser.')
    print('Press Ctrl+C to stop the Cockpit server.')
    while thread.is_alive():
        thread.join(timeout=0.5)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dist', type=Path, help='Path to the built frontend dist directory.')
    for name in _URL_ENV:
        parser.add_argument('--' + name.replace('_', '-'))
    parser.add_argument('--allow-writes', action='store_true', help='Enable writes for this desktop session.')
    args = parser.parse_args(argv)
    try:
        urls = resolve_urls(args, load_config())
        if urls['lab_url']:
            os.environ[_URL_ENV['lab_url']] = urls['lab_url']
        app = create_desktop_app(dist_dir=args.dist, allow_writes=args.allow_writes, **urls)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    import uvicorn

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        if os.name != 'nt':
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind(('127.0.0.1', 5175))
        except OSError as exc:
            parser.error(f'Cannot listen on 127.0.0.1:5175 ({exc})')
        listener.listen()
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(
            app, host='127.0.0.1', port=port, http='h11', ws='none', loop='asyncio',
            proxy_headers=False, timeout_graceful_shutdown=5,
            access_log=app.state.desktop_launch_token is None,
        ))
        thread = threading.Thread(target=server.run, kwargs={'sockets': [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 15
            while not server.started:
                if not thread.is_alive() or time.monotonic() >= deadline:
                    raise SystemExit('Cockpit server failed to start.')
                time.sleep(0.05)
            url = f'http://127.0.0.1:{port}/'
            print(f'Software Factory Cockpit is listening at {url}')
            if launch_token := app.state.desktop_launch_token:
                url += '?' + urlencode({_LAUNCH_TOKEN_PARAM: launch_token})
            _show_window(url, thread)
        except KeyboardInterrupt:
            pass
        finally:
            server.should_exit = True
            thread.join(timeout=7)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

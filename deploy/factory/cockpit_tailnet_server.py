"""Standalone non-invasive OpenJiuwenSwarm Web + 3-Loop Cockpit server for a dedicated port.

Designed for hosting the Software Factory Cockpit at ``http://<tailscale-ip>:<port>/``
on a shared Linux Factory PC (such as
``tpcbluezone2``) WITHOUT touching, restarting, or conflicting with an active
``factory-production-studio.service`` process or its single-writer lock.

Architecture:
- Serves the built OpenJiuwenSwarm React SPA (``jiuwenswarm/channels/web/frontend/dist``) in
  standalone Cockpit mode, with SPA fallback for Factory deep links.
- Mounts ``/api/factory/cockpit/*`` directly via ``attach_cockpit_routes`` reading live Loop 1
  Factory roots, Loop 2 Lab Manager (``:19220``), and Loop 3 RSI Cockpit (``:19207``).
- Proxies other ``/api/factory/*`` reads to Studio over HTTP or a local Unix socket so embedded
  Intent / Planner / Scheduler views also show live production state.
- Enforces read-only mode by default (blocking mutating ``POST``/``PUT``/``PATCH``/``DELETE``
  requests to ``/api/*``) so team viewers on Tailscale cannot trigger unintended mutations.
"""
from __future__ import annotations

import argparse
import asyncio
from base64 import b64encode
from contextlib import asynccontextmanager
import http.client
import hmac
import logging
import mimetypes
import os
import posixpath
import re
import socket
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from jiuwenswarm.factory.agent_runtime import read_api_key
from jiuwenswarm.factory.cockpit_adapters import LabBridgeAdapter, RsiBridgeAdapter
try:
    from jiuwenswarm.factory.gui_wave_executor import WaveExecutor
except ImportError:  # Windows host without POSIX fcntl (read-only / preflight mode still works)
    WaveExecutor = None  # type: ignore[assignment,misc]
from jiuwenswarm.gateway.channel_manager.web.factory_cockpit_http import attach_cockpit_routes
from jiuwenswarm.gateway.channel_manager.web.factory_http import FactoryHttpService
from jiuwenswarm.gateway.channel_manager.web.factory_intent_http import FactoryIntentService
from jiuwenswarm.gateway.channel_manager.web.factory_planner_http import FactoryPlannerService
from jiuwenswarm.gateway.channel_manager.web.factory_scheduler_http import FactorySchedulerService

_HOP_BY_HOP_HEADERS = {
    'connection',
    'keep-alive',
    'proxy-authenticate',
    'proxy-authorization',
    'te',
    'trailers',
    'transfer-encoding',
    'upgrade',
}
_FRESH_BLUEZONE_META = '<meta name="jiuwen-cockpit-fresh-bluezone" content="enabled">'
_COCKPIT_MODE_META = '<meta name="jiuwen-app-mode" content="tailnet-cockpit">'
_FRONTEND_MEDIA_TYPES = {'.css': 'text/css', '.js': 'text/javascript', '.mjs': 'text/javascript'}
# Reject encoded percent signs as well, so a downstream decode cannot reveal another escape.
_UNSAFE_STUDIO_PATH = re.compile(rb'\.\.|[\\?#\x00-\x20\x7f-\xff]|%(?:2e|2f|5c|25)', re.IGNORECASE)


class _UnixHTTPConnection(http.client.HTTPConnection):
    """Minimal stdlib HTTP-over-Unix-domain-socket client (no extra dependencies)."""

    def __init__(self, socket_path: str, timeout: float = 15.0) -> None:
        super().__init__('localhost', timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._socket_path)
        self.sock = sock


def _proxy_request(
    conn: http.client.HTTPConnection,
    method: str,
    path_with_query: str,
    headers: dict[str, str],
    body: bytes | None = None,
) -> tuple[int, list[tuple[str, str]], bytes]:
    try:
        fwd = {
            k: v for k, v in headers.items()
            if k.lower() not in _HOP_BY_HOP_HEADERS and k.lower() not in {'host', 'content-length'}
        }
        if body is not None:
            fwd['content-length'] = str(len(body))
            conn.request(method, path_with_query, body=body, headers=fwd)
        else:
            conn.request(method, path_with_query, headers=fwd)
        resp = conn.getresponse()
        resp_body = resp.read()
        resp_headers = [
            (k, v) for k, v in resp.getheaders()
            if k.lower() not in _HOP_BY_HOP_HEADERS and k.lower() != 'content-length'
        ]
        return resp.status, resp_headers, resp_body
    finally:
        conn.close()


def _proxy_get(conn: http.client.HTTPConnection, path_with_query: str, headers: dict[str, str]) -> tuple[int, list[tuple[str, str]], bytes]:
    return _proxy_request(conn, 'GET', path_with_query, headers)


def default_dist_dir() -> Path:
    repo_root = Path(__file__).resolve().parents[2]
    return repo_root / 'jiuwenswarm' / 'channels' / 'web' / 'frontend' / 'dist'


def _collect_extra_store_dirs(
    explicit_stores: list[Path] | None,
    rsi_ops_dir: Path | None,
) -> list[str]:
    roots: list[str] = []
    seen: set[str] = set()

    def _add(raw: str | Path) -> None:
        text = str(raw).strip()
        if text and text not in seen:
            seen.add(text)
            roots.append(text)

    for seg in (os.environ.get('FACTORY_EXTRA_SCHEDULER_HOMES') or '').split(os.pathsep):
        _add(seg)
    for item in explicit_stores or []:
        _add(item.expanduser())
    if rsi_ops_dir is not None:
        sources_file = rsi_ops_dir.expanduser() / 'view' / 'report-sources.json'
        if sources_file.is_file():
            try:
                import json as _json
                data = _json.loads(sources_file.read_text(encoding='utf-8'))
                for src in (data.get('sources') or []) if isinstance(data, dict) else []:
                    if isinstance(src, dict) and src.get('root'):
                        _add(str(src['root']))
            except (OSError, ValueError):
                pass
    return roots


def create_cockpit_app(
    *,
    dist_dir: Path | None = None,
    studio_socket: Path | None = None,
    studio_url: str | None = None,
    lab_url: str | None = None,
    use_lab_credentials: bool = False,
    rsi_url: str | None = None,
    rsi_ops_dir: Path | None = None,
    extra_stores: list[Path] | None = None,
    read_only: bool = True,
    release_gate: bool = False,
    session_operator: bool = False,
    remote_cockpit_proxy: bool = False,
) -> FastAPI:
    """Build the isolated OpenJiuwenSwarm Web + 3-Loop Cockpit ASGI application."""
    resolved_dist = (dist_dir or default_dist_dir()).resolve()
    index_html = resolved_dist / 'index.html'
    resolved_socket = studio_socket.expanduser() if os.name != 'nt' and studio_socket else None
    studio = urlsplit(studio_url) if studio_url else None
    if studio and (studio.scheme not in {'http', 'https'} or not studio.hostname
                   or studio.port == 0 or studio.username is not None or studio.password is not None
                   or studio.query or studio.fragment or any(char.isspace() for char in studio_url)
                   or _UNSAFE_STUDIO_PATH.search(studio.path.encode())):
        raise ValueError('Studio URL must be an HTTP(S) base URL with a safe path and no credentials, query, or fragment')
    studio_prefix = posixpath.normpath('/' + studio.path.lstrip('/')).rstrip('/') if studio else ''
    if release_gate and (read_only or not os.environ.get('FACTORY_CONTINUOUS_RUN_ROOT')):
        raise ValueError('Release Cockpit needs --allow-writes and an explicit campaign root')

    operator_token = ''
    if not read_only and not session_operator and (
        os.environ.get('COCKPIT_OPERATOR_TOKEN_FILE') or os.environ.get('COCKPIT_OPERATOR_TOKEN')
    ):
        operator_token = read_api_key('COCKPIT_OPERATOR_TOKEN').strip()
    expected_auth = b64encode(f'operator:{operator_token}'.encode()) if operator_token else None
    thin_remote_proxy = bool(remote_cockpit_proxy and studio)
    if read_only or thin_remote_proxy:
        wave_executor = None
    else:
        if WaveExecutor is None:
            raise RuntimeError(
                'WaveExecutor requires POSIX fcntl support; run in read-only mode on Windows '
                'or deploy writable Cockpit on Linux.'
            )
        wave_executor = WaveExecutor()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if wave_executor is not None and (blocker := wave_executor.reviewer_blocker()):
            logging.getLogger(__name__).error("Factory launch blocked: %s", blocker['message'])
        try:
            yield
        finally:
            if wave_executor is not None:
                wave_executor.close()

    app = FastAPI(title='OpenJiuwenSwarm Software Factory Cockpit', lifespan=lifespan)

    if read_only:
        @app.middleware('http')
        async def _enforce_read_only(request: Request, call_next: Any) -> Response:
            if request.url.path.startswith('/api/') and request.method.upper() not in {'GET', 'HEAD', 'OPTIONS'}:
                return JSONResponse(
                    status_code=403,
                    content={'detail': 'This live Cockpit preview port is running in read-only mode.'},
                )
            return await call_next(request)

    elif (expected_auth is not None or session_operator) and not release_gate:
        @app.middleware('http')
        async def _authenticate_operator(request: Request, call_next: Any) -> Response:
            if request.url.path == '/healthz':
                return await call_next(request)
            if session_operator:
                if getattr(request.state, 'cockpit_operator_authenticated', False):
                    return await call_next(request)
                return JSONResponse(status_code=401, content={'detail': 'Cockpit desktop session required.'})
            scheme, _, credential = request.headers.get('authorization', '').partition(' ')
            if scheme.lower() != 'basic' or not hmac.compare_digest(credential.encode(), expected_auth):
                return JSONResponse(status_code=401, content={'detail': 'Cockpit operator authentication required.'},
                                    headers={'WWW-Authenticate': 'Basic realm="Cockpit"'})
            request.state.cockpit_operator_authenticated = True
            return await call_next(request)

    extra_roots = _collect_extra_store_dirs(extra_stores, rsi_ops_dir)
    if extra_roots:
        os.environ['FACTORY_EXTRA_SCHEDULER_HOMES'] = os.pathsep.join(extra_roots)

    if not thin_remote_proxy:
        live_root_env = (os.environ.get('FACTORY_CONTINUOUS_RUN_ROOT') or '').strip()
        live_run_root: Path | None = (
            Path(live_root_env).expanduser().resolve()
            if live_root_env
            else (wave_executor.root if wave_executor is not None else None)
        )
        # Issue #454: Anchor active live Intent/Planner views on FACTORY_CONTINUOUS_RUN_ROOT when
        # explicit FACTORY_INTENT_ROOT / FACTORY_PLANNER_ROOT overrides are absent, so stale
        # historical ~/.jiuwenswarm smoke runs never crowd out live waves.
        intent_root: Path | None = None
        planner_root: Path | None = None
        if live_run_root is not None:
            if not (os.environ.get('FACTORY_INTENT_ROOT') or '').strip():
                intent_root = live_run_root / 'factory-intent'
            if not (os.environ.get('FACTORY_PLANNER_ROOT') or '').strip():
                planner_root = live_run_root / 'factory-planner'

        # Pure service instances read configured FACTORY_*_ROOT directories without invoking
        # production_studio.attach(app), so they never conflict with factory-production-studio.service.
        factory_service = FactoryHttpService()
        intent_service = FactoryIntentService(root=intent_root)
        planner_service = FactoryPlannerService(root=planner_root, intent_root=intent_root)
        scheduler_service = FactorySchedulerService(factory_service=factory_service)
        scheduler_service.bind_factory_service(factory_service)

        lab_adapter = LabBridgeAdapter(
            manager_url=lab_url if lab_url is not None else (os.environ.get('FACTORY_LAB_MANAGER_URL') or None),
            token='' if read_only and not use_lab_credentials else None,
        )
        rsi_adapter = RsiBridgeAdapter(
            cockpit_url=rsi_url if rsi_url is not None else (os.environ.get('RSI_COCKPIT_URL') or 'http://127.0.0.1:19207'),
            operations_dir=rsi_ops_dir,
            operator_token='' if read_only else None,
        )

        cockpit_service = attach_cockpit_routes(
            app,
            intent_service=intent_service,
            planner_service=planner_service,
            scheduler_service=scheduler_service,
            factory_service=factory_service,
            lab_adapter=lab_adapter,
            rsi_adapter=rsi_adapter,
            wave_executor=wave_executor,
            live_run_root=live_run_root,
        )
        if release_gate:
            from jiuwenswarm.factory.release_gate.http import attach_release

            attach_release(
                app, controller=cockpit_service.continuous_controller, wave_root=wave_executor.root,
                dist=resolved_dist, token=os.environ.get('COCKPIT_RELEASE_TOKEN', '').encode(),
                rsi_ops_dir=rsi_ops_dir,
            )

    @app.get('/healthz')
    async def healthz() -> dict[str, Any]:
        return {
            'status': 'ok',
            'read_only': read_only,
            'remote_cockpit_proxy': thin_remote_proxy,
            'dist_available': index_html.is_file(),
            'studio_socket_available': bool(resolved_socket and resolved_socket.exists()),
        }

    if not thin_remote_proxy:
        # The target catalog is local to this checkout and does not require Studio's socket.
        app.get('/api/factory/intent/targets')(intent_service.targets)

    # Embedded Intent / Planner / Scheduler / Runs / Capsules use Studio reads,
    # and thin-client desktop mode proxies all /api/factory/* (including /cockpit/*) to studio_url.
    proxy_methods = ['GET', 'POST', 'PUT', 'PATCH', 'DELETE'] if thin_remote_proxy else ['GET']

    @app.api_route('/api/factory/{subpath:path}', methods=proxy_methods)
    async def proxy_factory_read(subpath: str, request: Request) -> Response:
        path = request.scope.get('raw_path') or request.url.path.encode()
        if _UNSAFE_STUDIO_PATH.search(path):
            raise HTTPException(400, 'Invalid Studio request path')
        try:
            decoded_path = path.decode('ascii')
        except UnicodeDecodeError as exc:
            raise HTTPException(400, 'Invalid Studio request path') from exc
        normalized = posixpath.normpath(decoded_path)
        if path.endswith(b'/') and normalized != '/':
            normalized += '/'
        if not normalized.startswith('/api/factory/'):
            raise HTTPException(400, 'Invalid Studio request path')
        if studio:
            raw_path = studio_prefix + normalized
            connection = http.client.HTTPSConnection if studio.scheme == 'https' else http.client.HTTPConnection
            conn = connection(studio.hostname, studio.port, timeout=30 if thin_remote_proxy else 15)
        elif resolved_socket is not None and resolved_socket.exists():
            raw_path = normalized
            conn = _UnixHTTPConnection(str(resolved_socket))
        else:
            raise HTTPException(404, 'Production Studio is not configured for non-cockpit factory routes')
        if request.url.query:
            raw_path = f'{raw_path}?{request.url.query}'
        fwd_headers = {
            key: value for key, value in request.headers.items()
            if read_only or key.lower() != 'authorization'
        }
        if thin_remote_proxy and studio:
            upstream_origin = f'{studio.scheme}://{studio.netloc}'
            fwd_headers = {
                key: value for key, value in fwd_headers.items()
                if key.lower() not in {'origin', 'referer'}
            }
            fwd_headers['origin'] = upstream_origin
        try:
            if request.method.upper() == 'GET':
                status_code, resp_headers, body = await asyncio.to_thread(
                    _proxy_get,
                    conn,
                    raw_path,
                    fwd_headers,
                )
            else:
                req_body = await request.body()
                status_code, resp_headers, body = await asyncio.to_thread(
                    _proxy_request,
                    conn,
                    request.method.upper(),
                    raw_path,
                    fwd_headers,
                    req_body,
                )
        except (OSError, http.client.HTTPException) as exc:
            raise HTTPException(502, f'Production Studio unreachable: {type(exc).__name__}') from None
        response = Response(content=body, status_code=status_code)
        for key, value in resp_headers:
            response.headers.append(key, value)
        return response

    @app.get('/{full_path:path}')
    async def serve_spa(full_path: str) -> Response:
        if full_path.startswith('api/'):
            raise HTTPException(404, 'API route not found')
        if not index_html.is_file():
            raise HTTPException(
                503,
                f'OpenJiuwenSwarm frontend build not found at {resolved_dist}. Run npm run build first.',
            )
        rel = full_path.lstrip('/')
        if rel:
            candidate = (resolved_dist / rel).resolve()
            try:
                candidate.relative_to(resolved_dist)
            except ValueError:
                raise HTTPException(404, 'Not found') from None
            if candidate != index_html and candidate.is_file():
                media_type = _FRONTEND_MEDIA_TYPES.get(candidate.suffix) or mimetypes.guess_type(str(candidate))[0]
                cache_control = 'public, max-age=31536000, immutable' if rel.startswith('assets/') else 'no-cache'
                return FileResponse(candidate, media_type=media_type, headers={'Cache-Control': cache_control})
        html = await asyncio.to_thread(index_html.read_text, encoding='utf-8')
        meta = _COCKPIT_MODE_META + (_FRESH_BLUEZONE_META if (
            expected_auth or session_operator
        ) and not release_gate else '')
        html = html.replace('<head>', f'<head>{meta}', 1)
        return HTMLResponse(html, headers={'Cache-Control': 'no-cache'})

    return app


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description='Serve OpenJiuwenSwarm Web + 3-Loop Software Factory Cockpit on a dedicated port.',
    )
    parser.add_argument('--host', default=os.environ.get('COCKPIT_HOST', '127.0.0.1'), help='Bind IP (use Tailscale IPv4 on Bluezone).')
    parser.add_argument('--port', type=int, default=int(os.environ.get('COCKPIT_PORT', '19210')), help='Dedicated TCP port.')
    parser.add_argument('--dist', default=os.environ.get('COCKPIT_DIST_DIR', ''), help='Path to built frontend dist directory.')
    parser.add_argument(
        '--studio-url',
        default=os.environ.get('COCKPIT_STUDIO_URL', ''),
        help='Optional Studio HTTP(S) base URL for read-only /api/factory/* forwarding.',
    )
    parser.add_argument(
        '--studio-socket',
        default=os.environ.get('COCKPIT_STUDIO_SOCKET', ''),
        help='Optional path to production Studio Unix socket for read-only /api/factory/* forwarding.',
    )
    parser.add_argument(
        '--lab-url',
        default=os.environ.get('FACTORY_LAB_MANAGER_URL', 'http://127.0.0.1:19220'),
        help='Loop 2 Lab Manager base URL.',
    )
    parser.add_argument(
        '--rsi-url',
        default=os.environ.get('RSI_COCKPIT_URL', 'http://127.0.0.1:19207'),
        help='Loop 3 RSI Cockpit base URL.',
    )
    parser.add_argument(
        '--rsi-ops-dir',
        default=os.environ.get('RSI_OPERATIONS_DIR', str(Path.home() / '.local/share/rsidemo/operations')),
        help='Optional RSI operations directory for file fallback.',
    )
    parser.add_argument(
        '--extra-stores',
        default=os.environ.get('FACTORY_EXTRA_SCHEDULER_HOMES', ''),
        help='Optional colon-separated directories of additional active CLI Factory stores to observe read-only.',
    )
    parser.add_argument(
        '--allow-writes',
        action='store_true',
        help='Disable the default read-only guard and allow POST/PUT/DELETE requests to /api/*.',
    )
    parser.add_argument('--release-gate', action='store_true', help='Scope this listener to Bluezone release campaigns.')
    return parser.parse_args()


def main() -> None:
    import uvicorn

    args = _parse_args()
    if args.release_gate:
        from jiuwenswarm.factory.release_gate.contract import RELEASE_PORT

        if (args.host, args.port) != ('127.0.0.1', RELEASE_PORT):
            raise SystemExit(f'Release Cockpit requires loopback 127.0.0.1:{RELEASE_PORT}')
    extra_store_list = [Path(p) for p in args.extra_stores.split(os.pathsep) if p.strip()] if args.extra_stores else []
    app = create_cockpit_app(
        dist_dir=Path(args.dist) if args.dist else None,
        studio_socket=Path(args.studio_socket) if args.studio_socket else None,
        studio_url=args.studio_url or None,
        lab_url=args.lab_url or None,
        rsi_url=args.rsi_url or None,
        rsi_ops_dir=Path(args.rsi_ops_dir) if args.rsi_ops_dir else None,
        extra_stores=extra_store_list,
        read_only=not args.allow_writes,
        release_gate=args.release_gate,
    )
    uvicorn.run(app, host=args.host, port=args.port, access_log=True)


if __name__ == '__main__':
    main()

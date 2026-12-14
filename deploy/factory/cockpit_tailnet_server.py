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
- Proxies other ``/api/factory/*`` reads to the existing production Studio Unix socket (when
  configured via ``--studio-socket``) so embedded Intent / Planner / Scheduler views also show
  live production state.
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
import mimetypes
import os
import socket
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from jiuwenswarm.factory.cockpit_adapters import LabBridgeAdapter, RsiBridgeAdapter
from jiuwenswarm.factory.cockpit_recovery import CampaignRecovery, RecoveryScope, Refused
from jiuwenswarm.factory.gui_wave_executor import WaveExecutor, worker_environment
from jiuwenswarm.gateway.channel_manager.web.factory_cockpit_http import (
    PREFIX, _read_optional_json, attach_cockpit_routes,
)
from jiuwenswarm.gateway.channel_manager.web.factory_http import FactoryHttpService
from jiuwenswarm.gateway.channel_manager.web.factory_intent_http import FactoryIntentService
from jiuwenswarm.gateway.channel_manager.web.factory_planner_http import FactoryPlannerService
from jiuwenswarm.gateway.channel_manager.web.factory_scheduler_http import FactorySchedulerService

RECOVERY_ROUTE = PREFIX + '/campaign-recovery'
RECOVERY_ORIGINS = {'http://127.0.0.1:5175', 'http://localhost:5175', 'http://[::1]:5175'}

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
_COCKPIT_MODE_META = '<meta name="jiuwen-app-mode" content="tailnet-cockpit">'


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


def _proxy_unix_get(socket_path: Path, path_with_query: str, headers: dict[str, str], *, timeout: float = 15.0) -> tuple[int, list[tuple[str, str]], bytes]:
    conn = _UnixHTTPConnection(str(socket_path), timeout=timeout)
    try:
        fwd = {
            k: v for k, v in headers.items()
            if k.lower() not in _HOP_BY_HOP_HEADERS and k.lower() != 'host'
        }
        fwd['Host'] = 'localhost'
        conn.request('GET', path_with_query, headers=fwd)
        resp = conn.getresponse()
        body = resp.read()
        resp_headers = [
            (k, v) for k, v in resp.getheaders()
            if k.lower() not in _HOP_BY_HOP_HEADERS and k.lower() != 'content-length'
        ]
        return resp.status, resp_headers, body
    finally:
        conn.close()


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
    lab_url: str | None = None,
    rsi_url: str | None = None,
    rsi_ops_dir: Path | None = None,
    extra_stores: list[Path] | None = None,
    read_only: bool = True,
    recovery_scope: RecoveryScope | None = None,
    recovery_operator_token: str | None = None,
) -> FastAPI:
    """Build an isolated Cockpit.

    A dedicated loopback launcher may supply a recovery scope and in-memory
    authenticator. Its scope defaults to preview-only and requires an explicitly
    qualified Q4 runtime. The general Cockpit CLI uses neither capability.
    """
    resolved_dist = (dist_dir or default_dist_dir()).resolve()
    index_html = resolved_dist / 'index.html'
    resolved_socket = studio_socket.expanduser() if studio_socket else None

    operator_token = ''
    if not read_only:
        # A dedicated recovery launcher supplies the authenticator in memory,
        # outside the environment inherited by Factory/target subprocesses.
        operator_token = ((recovery_operator_token or '') if recovery_scope else
                          os.environ.get('COCKPIT_OPERATOR_TOKEN', '')).strip()
    expected_auth = b64encode(f'operator:{operator_token}'.encode()) if operator_token else None
    if recovery_scope is not None and not read_only and (
        expected_auth is None or recovery_scope.origin not in RECOVERY_ORIGINS or os.environ.get('COCKPIT_OPERATOR_TOKEN')
    ):
        raise ValueError('Cockpit recovery requires an in-memory authenticator and a supported local origin')
    recovery_enabled = recovery_scope is not None and not read_only
    wave_executor = None if read_only or recovery_enabled else WaveExecutor()
    if recovery_enabled:
        worker_env = worker_environment()
        for key in ('FACTORY_ACTOR_MODEL', 'FACTORY_PLANNER_MODEL', 'FACTORY_SCHEDULER_MODEL'):
            os.environ[key] = worker_env[key]

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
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

    elif expected_auth is not None:
        @app.middleware('http')
        async def _authenticate_operator(request: Request, call_next: Any) -> Response:
            if request.url.path == '/healthz':
                return await call_next(request)
            scheme, _, credential = request.headers.get('authorization', '').partition(' ')
            if scheme.lower() != 'basic' or not hmac.compare_digest(credential.encode(), expected_auth):
                return JSONResponse(status_code=401, content={'detail': 'Cockpit operator authentication required.'},
                                    headers={'WWW-Authenticate': 'Basic realm="Cockpit"'})
            if (recovery_enabled and request.url.path.startswith('/api/')
                    and request.method not in {'GET', 'HEAD', 'OPTIONS'}
                    and (request.method != 'POST' or request.url.path != RECOVERY_ROUTE)):
                return JSONResponse(status_code=409, content={'detail': 'This Cockpit owns scoped recovery only.'})
            return await call_next(request)

    roots = [*(extra_stores or []), recovery_scope.root] if recovery_scope else extra_stores
    extra_roots = _collect_extra_store_dirs(roots, rsi_ops_dir)
    if extra_roots:
        os.environ['FACTORY_EXTRA_SCHEDULER_HOMES'] = os.pathsep.join(extra_roots)
    recovery = CampaignRecovery(recovery_scope, operator_token) if recovery_scope else None

    # Pure service instances read configured FACTORY_*_ROOT directories without invoking
    # production_studio.attach(app), so they never conflict with factory-production-studio.service.
    factory_service = FactoryHttpService()
    intent_service = FactoryIntentService()
    planner_service = FactoryPlannerService()
    scheduler_service = FactorySchedulerService(factory_service=factory_service)
    scheduler_service.bind_factory_service(factory_service)

    lab_adapter = LabBridgeAdapter(
        manager_url=lab_url if lab_url is not None else (os.environ.get('FACTORY_LAB_MANAGER_URL') or None),
        token='' if read_only else None,
    )
    rsi_adapter = RsiBridgeAdapter(
        cockpit_url=rsi_url if rsi_url is not None else (os.environ.get('RSI_COCKPIT_URL') or 'http://127.0.0.1:19207'),
        operations_dir=rsi_ops_dir,
        operator_token='' if read_only else None,
    )

    attach_cockpit_routes(
        app,
        intent_service=intent_service,
        planner_service=planner_service,
        scheduler_service=scheduler_service,
        factory_service=factory_service,
        lab_adapter=lab_adapter,
        rsi_adapter=rsi_adapter,
        wave_executor=wave_executor,
    )

    async def recovery_response(operation, *args):
        try:
            payload = await asyncio.to_thread(operation, *args)
            return JSONResponse(payload, headers={'Cache-Control': 'no-store'})
        except Refused as exc:
            return JSONResponse({'status': 'refused', 'code': exc.code, 'detail': str(exc)}, status_code=409,
                                headers={'Cache-Control': 'no-store'})

    @app.get(RECOVERY_ROUTE)
    async def campaign_recovery_status():
        if recovery is None:
            return JSONResponse({'status': 'unavailable'}, headers={'Cache-Control': 'no-store'})
        return await recovery_response(recovery.status)

    @app.post(RECOVERY_ROUTE)
    async def campaign_recovery_action(request: Request):
        if not recovery_enabled:
            raise HTTPException(403, 'Campaign recovery is disabled.')
        origin = request.headers.get('origin')
        if origin != recovery_scope.origin or request.headers.get('host') != recovery_scope.origin.split('://')[1]:
            raise HTTPException(403, 'Campaign recovery requires the authorized browser origin.')
        if request.headers.get('content-type', '').split(';', 1)[0] != 'application/json':
            raise HTTPException(415, 'Campaign recovery requires JSON.')
        payload = await _read_optional_json(request, max_bytes=1024)
        if payload == {'action': 'preview'}:
            return await recovery_response(recovery.preview)
        if (payload.keys() == {'action', 'confirmation'} and payload['action'] == 'resume'
                and isinstance(payload['confirmation'], str)):
            return await recovery_response(recovery.apply, payload['confirmation'])
        raise HTTPException(400, 'Invalid campaign recovery request.')

    @app.get('/healthz')
    async def healthz() -> dict[str, Any]:
        return {
            'status': 'ok',
            'read_only': read_only,
            'dist_available': index_html.is_file(),
            'studio_socket_available': bool(resolved_socket and resolved_socket.exists()),
        }

    # Proxy other read-only /api/factory/* routes (Intent / Planner / Scheduler / Runs / Capsules)
    # to the live production Studio Unix socket so switching tabs inside OpenJiuwenSwarm works seamlessly.
    @app.get('/api/factory/{subpath:path}')
    async def proxy_factory_read(subpath: str, request: Request) -> Response:
        if resolved_socket is None or not resolved_socket.exists():
            raise HTTPException(404, 'Production Studio socket is not configured for non-cockpit factory routes')
        raw_path = request.url.path
        if request.url.query:
            raw_path = f'{raw_path}?{request.url.query}'
        try:
            status_code, resp_headers, body = await asyncio.to_thread(
                _proxy_unix_get,
                resolved_socket,
                raw_path,
                {key: value for key, value in request.headers.items()
                 if read_only or key != 'authorization'},
            )
        except OSError as exc:
            raise HTTPException(502, f'Production Studio socket unreachable: {type(exc).__name__}') from None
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
                media_type, _ = mimetypes.guess_type(str(candidate))
                cache_control = 'public, max-age=31536000, immutable' if rel.startswith('assets/') else 'no-cache'
                return FileResponse(candidate, media_type=media_type, headers={'Cache-Control': cache_control})
        html = await asyncio.to_thread(index_html.read_text, encoding='utf-8')
        html = html.replace('<head>', f'<head>{_COCKPIT_MODE_META}', 1)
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
    return parser.parse_args()


def main() -> None:
    import uvicorn

    args = _parse_args()
    extra_store_list = [Path(p) for p in args.extra_stores.split(os.pathsep) if p.strip()] if args.extra_stores else []
    app = create_cockpit_app(
        dist_dir=Path(args.dist) if args.dist else None,
        studio_socket=Path(args.studio_socket) if args.studio_socket else None,
        lab_url=args.lab_url or None,
        rsi_url=args.rsi_url or None,
        rsi_ops_dir=Path(args.rsi_ops_dir) if args.rsi_ops_dir else None,
        extra_stores=extra_store_list,
        read_only=not args.allow_writes,
    )
    uvicorn.run(app, host=args.host, port=args.port, access_log=True)


if __name__ == '__main__':
    main()

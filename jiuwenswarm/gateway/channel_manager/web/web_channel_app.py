# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""FastAPI app for WebChannel: WebSocket and HTTP on the same port."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import asynccontextmanager
import logging
import os
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI, WebSocket
from fastapi.responses import PlainTextResponse

from jiuwenswarm.common.security.ws_origin import (
    get_header_value,
    is_allowed_browser_origin,
    is_origin_check_enabled,
)
from jiuwenswarm.gateway.channel_manager.web.ws_connection_adapter import StarletteWsAdapter

if TYPE_CHECKING:
    from jiuwenswarm.gateway.channel_manager.web.web_connect import WebChannel

logger = logging.getLogger(__name__)

_FORBIDDEN_ORIGIN_BODY = "Forbidden: Origin not allowed\n"
_UNAUTHORIZED_BODY = "Unauthorized\n"
_GIT_WS_PATH = "/ws/git"
_DISABLED_EXECUTOR_VALUES = frozenset({"off", "0", "false", "disabled", "none"})


def _load_wave_executor_class() -> type[Any]:
    from jiuwenswarm.factory.gui_wave_executor import WaveExecutor

    return WaveExecutor


def resolve_cockpit_wave_executor(
    *,
    wave_executor: Any = None,
    env: Mapping[str, str] | None = None,
) -> tuple[Any | None, dict[str, Any]]:
    """Resolve an optional managed WaveExecutor without breaking hosts lacking POSIX fcntl."""
    if wave_executor is not None:
        root = getattr(wave_executor, "root", None)
        return wave_executor, {
            "enabled": True,
            "status": "configured_explicit",
            "root": str(root) if root is not None else None,
            "reason": None,
        }

    environ = os.environ if env is None else env
    configured_root = str(environ.get("FACTORY_CONTINUOUS_RUN_ROOT", "") or "").strip()
    configured_executor = str(environ.get("FACTORY_CONTINUOUS_RUN_EXECUTOR", "") or "").strip()

    if configured_executor.lower() in _DISABLED_EXECUTOR_VALUES:
        return None, {
            "enabled": False,
            "status": "disabled_by_env",
            "root": configured_root or None,
            "reason": f"FACTORY_CONTINUOUS_RUN_EXECUTOR={configured_executor}",
        }

    if not configured_root and not configured_executor:
        return None, {
            "enabled": False,
            "status": "not_configured",
            "root": None,
            "reason": None,
        }

    try:
        executor_cls = _load_wave_executor_class()
        instance = executor_cls(root=configured_root or None)
    except (ImportError, OSError, ValueError) as exc:
        reason = f"{type(exc).__name__}: {exc}"
        logger.warning(
            "Cockpit wave executor unavailable (%s); continuing without managed wave execution",
            reason,
        )
        return None, {
            "enabled": False,
            "status": "unavailable",
            "root": configured_root or None,
            "reason": reason,
        }

    resolved_root = getattr(instance, "root", None)
    logger.info("Cockpit wave executor enabled on WebChannel root=%s", resolved_root)
    return instance, {
        "enabled": True,
        "status": "configured_env",
        "root": str(resolved_root) if resolved_root is not None else (configured_root or None),
        "reason": None,
    }


def normalize_web_ws_path(path: str | None) -> str:
    """Normalize WebChannelConfig.path for FastAPI websocket registration."""
    text = str(path or "").strip() or "/ws"
    if not text.startswith("/"):
        text = f"/{text}"
    # Strip trailing slashes except root; keep "/ws" style paths stable.
    if len(text) > 1:
        text = text.rstrip("/")
    return text


def build_web_channel_app(
    channel: WebChannel,
    *,
    factory_service=None,
    wave_executor=None,
) -> FastAPI:
    """Build the same-port HTTP+WS app bound to one WebChannel instance.

    WebSocket endpoints for ``channel.config.path`` (default ``/ws``) and
    hard-coded ``/ws/git``. HTTP routes (e.g. ``/file-api``) register on the
    same ``app`` without changing existing WS JSON-RPC methods.
    """
    from jiuwenswarm.extensions.application_host import (
        iter_websocket_routes,
        mount_application_plugin_http_routes,
    )

    @asynccontextmanager
    async def _lifespan(app_instance: FastAPI):
        executor = getattr(app_instance.state, "factory_wave_executor", None)
        if executor is not None and callable(getattr(executor, "reviewer_blocker", None)):
            blocker = executor.reviewer_blocker()
            if blocker:
                message = blocker.get("message", blocker) if isinstance(blocker, dict) else blocker
                logger.error("Factory launch blocked: %s", message)
        try:
            yield
        finally:
            executor = getattr(app_instance.state, "factory_wave_executor", None)
            if executor is not None and callable(getattr(executor, "close", None)):
                executor.close()

    app = FastAPI(
        title="JiuwenSwarm WebChannel",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=_lifespan,
    )
    app.state.web_channel = channel
    plugin_registry = getattr(channel, "application_plugin_registry", None)

    register_http_routes(
        app,
        channel,
        factory_service=factory_service,
        wave_executor=wave_executor,
    )
    mount_application_plugin_http_routes(app, plugin_registry)

    main_path = normalize_web_ws_path(channel.config.path)

    async def websocket_endpoint(websocket: WebSocket) -> None:
        await _serve_channel_websocket(channel, websocket)

    # Honor WEB_PATH / --web-path (same as handle_connection path check).
    app.add_api_websocket_route(main_path, websocket_endpoint)
    reserved_paths = {main_path, _GIT_WS_PATH}
    for plugin_id, route in iter_websocket_routes(plugin_registry):
        path = normalize_web_ws_path(route.path)
        if path in reserved_paths:
            raise ValueError(
                f"application plugin {plugin_id} websocket route conflicts with {path}"
            )
        reserved_paths.add(path)

        def _plugin_endpoint_factory(plugin_identifier, route_contribution):
            async def _plugin_endpoint(websocket: WebSocket) -> None:
                if route_contribution.check_origin and await _reject_disallowed_origin(websocket):
                    return
                plugin = (
                    plugin_registry.get_application_plugin(plugin_identifier)
                    if plugin_registry is not None
                    else None
                )
                if plugin is None or (
                    not route_contribution.available_when_disabled
                    and not plugin.is_enabled()
                ):
                    await websocket.close(code=1008, reason="application plugin is disabled")
                    return
                await route_contribution.endpoint(websocket)

            return _plugin_endpoint

        app.add_api_websocket_route(path, _plugin_endpoint_factory(plugin_id, route))
    if main_path != _GIT_WS_PATH:
        app.add_api_websocket_route(_GIT_WS_PATH, websocket_endpoint)
    else:
        logger.warning(
            "WebChannel config.path=%s conflicts with git WS path; "
            "only registering once (git handler wins in handle_connection)",
            main_path,
        )

    return app


def register_http_routes(
    app: FastAPI,
    channel: WebChannel,
    *,
    factory_service=None,
    wave_executor=None,
) -> None:
    """Register optional HTTP routes on the WebChannel port.

    Container file APIs are mounted when ``channel.container_file_client`` is an
    ``AgentOSRouterClient`` (wired during web handler registration).
    """
    from jiuwenswarm.gateway.channel_manager.web.container_file_http import (
        attach_container_file_routes,
    )
    from jiuwenswarm.gateway.channel_manager.web.trajectory_http import (
        attach_trajectory_routes,
    )
    from jiuwenswarm.gateway.channel_manager.web.web_http_auth import register_auth_routes

    attach_container_file_routes(app, channel)
    attach_trajectory_routes(app, channel)
    # register auth http routes for huawei account login
    register_auth_routes(app)
    from jiuwenswarm.gateway.channel_manager.web.research_http import mount_research_routes
    from jiuwenswarm.gateway.channel_manager.web.factory_http import FactoryHttpService, attach_factory_routes
    from jiuwenswarm.gateway.channel_manager.web.factory_intent_http import attach_intent_routes
    from jiuwenswarm.gateway.channel_manager.web.factory_planner_http import attach_planner_routes
    from jiuwenswarm.gateway.channel_manager.web.factory_scheduler_http import attach_scheduler_routes
    from jiuwenswarm.gateway.channel_manager.web.factory_cockpit_http import attach_cockpit_routes

    mount_research_routes(app, channel)
    resolved_factory = factory_service or FactoryHttpService()
    app.state.factory_service = resolved_factory
    attach_factory_routes(app, channel, service=resolved_factory)
    intent_service = attach_intent_routes(app)
    app.state.factory_intent_service = intent_service
    planner_service = attach_planner_routes(app)
    app.state.factory_planner_service = planner_service
    scheduler_service = attach_scheduler_routes(app, factory_service=resolved_factory)
    resolved_wave_executor, wave_executor_status = resolve_cockpit_wave_executor(
        wave_executor=wave_executor,
    )
    app.state.factory_wave_executor = resolved_wave_executor
    app.state.factory_wave_executor_status = wave_executor_status
    attach_cockpit_routes(
        app,
        intent_service=intent_service,
        planner_service=planner_service,
        scheduler_service=scheduler_service,
        factory_service=resolved_factory,
        wave_executor=resolved_wave_executor,
    )


async def _serve_channel_websocket(channel: WebChannel, websocket: WebSocket) -> None:
    # Protected research uses its required exact Origin/Host grant hook. The
    # ordinary native allowlist remains unchanged for other installations.
    if not bool(getattr(channel, "research_profile", False)) and await _reject_disallowed_origin(websocket):
        return
    denied, authenticated_user_id = await _reject_unauthorized_handshake(channel, websocket)
    if denied:
        return

    adapter = StarletteWsAdapter(websocket, authenticated_user_id=authenticated_user_id)
    await adapter.accept()
    try:
        await channel.handle_connection(adapter, path=adapter.path)
    except Exception:  # noqa: BLE001 — connection-level isolation
        logger.exception(
            "WebChannel WS handler crashed path=%s remote=%s",
            adapter.path,
            adapter.remote_address,
        )
        if not adapter.closed:
            await adapter.close(code=1011, reason="internal error")


async def _reject_disallowed_origin(websocket: WebSocket) -> bool:
    """Return True when the handshake was rejected (HTTP 403)."""
    enable_origin_check = is_origin_check_enabled()
    origin = get_header_value(websocket.headers, "Origin")
    if not enable_origin_check:
        logger.info(
            "WebChannel 握手检查 path=%s origin=%s enable_origin_check=%s allowed=%s",
            websocket.url.path,
            origin,
            enable_origin_check,
            True,
        )
        return False

    allowed = is_allowed_browser_origin(origin)
    logger.info(
        "WebChannel 握手检查 path=%s origin=%s enable_origin_check=%s allowed=%s",
        websocket.url.path,
        origin,
        enable_origin_check,
        allowed,
    )
    if allowed:
        return False

    logger.warning(
        "WebChannel 握手拒绝 path=%s origin=%s reason=origin_not_allowed",
        websocket.url.path,
        origin,
    )
    await websocket.send_denial_response(
        PlainTextResponse(_FORBIDDEN_ORIGIN_BODY, status_code=403),
    )
    return True


def _websocket_handshake_path(websocket: WebSocket) -> str:
    path = str(websocket.url.path or "")
    query = str(websocket.url.query or "")
    return f"{path}?{query}" if query else path


async def _reject_unauthorized_handshake(
    channel: WebChannel, websocket: WebSocket
) -> tuple[bool, str | None]:
    """Reject unauthorized Upgrades and retain the authenticated user identity."""
    remote = ""
    client = getattr(websocket, "client", None)
    if client is not None:
        host = getattr(client, "host", "") or ""
        port = getattr(client, "port", "")
        remote = f"{host}:{port}" if host else ""
    result = await channel.authenticate_handshake(
        path=_websocket_handshake_path(websocket),
        headers=websocket.headers,
        remote=remote,
        channel="web",
    )
    if result is None:
        if bool(getattr(channel, "research_profile", False)):
            await websocket.send_denial_response(
                PlainTextResponse(_UNAUTHORIZED_BODY, status_code=401),
            )
            return True, None
        return False, None
    if bool(getattr(result, "success", True)):
        return False, str(getattr(result, "user_id", "") or "").strip()
    logger.warning(
        "WebChannel 握手拒绝 path=%s reason=unauthorized",
        websocket.url.path,
    )
    await websocket.send_denial_response(
        PlainTextResponse(_UNAUTHORIZED_BODY, status_code=401),
    )
    return True, None


def mount_future_http_router(app: FastAPI, router: Any) -> None:
    """Helper for later phases: ``app.include_router(router, prefix=...)``."""
    app.include_router(router)

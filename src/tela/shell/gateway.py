"""HTTP routing and lifecycle for the grant-bound MCP gateway."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import TypeVar
from uuid import uuid4

import anyio
from anyio.abc import TaskStatus
from mcp import types
from mcp.server.streamable_http import LAST_EVENT_ID_HEADER, MCP_SESSION_ID_HEADER
from mcp.server.streamable_http_manager import (
    DEFAULT_MAX_REQUEST_BODY_SIZE,
    DEFAULT_MAX_SESSIONS,
    RequestBodyLimitMiddleware,
)
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import TypeAdapter
from starlette.applications import Starlette
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.types import Message, Receive, Scope, Send

from tela.core.bearer import bind_connection, session_matches_grant
from tela.core.config import validate_config
from tela.core.errors import error_to_http_status
from tela.core.models import TelaConfig
from tela.shell import (
    audit,
    downstream,
    gateway_runtime as runtime,
    http_routes,
    reload,
)
from tela.shell.connection_lifecycle import cleanup_connection_by_id
from tela.shell.connection_reaper import ConnectionReaper
from tela.shell.http_auth import (
    GrantVerifier,
    get_verified_grant,
    send_mcp_terminal_refusal,
)
from tela.shell.result import Result
from tela.shell.upstream import GatewaySession


@dataclass(frozen=True)
class GatewayStartupConfig:
    """HTTP listener and explicit documentation grants from the trusted launcher."""

    host: str = "127.0.0.1"
    port: int = 0
    documentation_grants: frozenset[str] = frozenset()


def apply_reaper_overrides(
    config: TelaConfig,
    *,
    sweep_interval_seconds: float | None = None,
    native_idle_ttl_seconds: float | None = None,
) -> TelaConfig:
    policy = config.reaper.model_dump()
    if sweep_interval_seconds is not None:
        policy["sweep_interval_seconds"] = sweep_interval_seconds
    if native_idle_ttl_seconds is not None:
        policy["native_idle_ttl_seconds"] = native_idle_ttl_seconds
    return TelaConfig.model_validate({**config.model_dump(), "reaper": policy})


_T = TypeVar("_T")


def _json(result: Result[_T, str], encode: Callable[[_T], object]) -> JSONResponse:
    if result.value is None:
        error = result.error or "Operator query failed"
        return JSONResponse({"error": error}, status_code=error_to_http_status(error))
    return JSONResponse(encode(result.value))


async def _health(request: Request) -> JSONResponse:
    return JSONResponse(http_routes.handle_health().model_dump())


async def _status(request: Request) -> JSONResponse:
    return _json(
        http_routes.handle_status(grant=get_verified_grant(request.scope)),
        lambda s: s.model_dump(mode="json"),
    )


async def _probe(request: Request) -> JSONResponse:
    try:
        timeout = float(request.query_params.get("timeout_seconds", "5"))
    except ValueError:
        return JSONResponse(
            {"error": "INVALID_PARAMETER: invalid timeout"}, status_code=400
        )
    return _json(
        http_routes.handle_operator_probe(
            grant=get_verified_grant(request.scope), timeout_seconds=timeout
        ),
        http_routes.operator_probe_payload,
    )


async def _clients(request: Request) -> JSONResponse:
    return _json(
        await http_routes.handle_operator_clients(
            grant=get_verified_grant(request.scope)
        ),
        lambda items: [http_routes.client_attachment_payload(item) for item in items],
    )


async def _audit(request: Request) -> JSONResponse:
    query = request.query_params
    try:
        limit = int(query["limit"]) if "limit" in query else None
    except ValueError:
        return JSONResponse(
            {"error": "INVALID_PARAMETER: invalid limit"}, status_code=400
        )
    return _json(
        await http_routes.handle_operator_audit(
            grant=get_verified_grant(request.scope),
            cursor=query.get("cursor"),
            limit=limit,
            since=query.get("since"),
            window=query.get("window"),
        ),
        http_routes.operator_audit_payload,
    )


async def _authorization_explain(request: Request) -> JSONResponse:
    return _json(
        http_routes.handle_operator_authorization_explain(
            grant=get_verified_grant(request.scope),
            profile_id=request.query_params.get("profile_id"),
        ),
        lambda payload: payload,
    )


async def _projection(request: Request) -> JSONResponse:
    query = request.query_params
    try:
        group_by: http_routes.ProjectionGroup = TypeAdapter(
            http_routes.ProjectionGroup
        ).validate_python(query.get("group_by", "profile"))
        limit = int(query.get("limit", "50"))
    except ValueError:
        return JSONResponse(
            {"error": "INVALID_PARAMETER: invalid grouping or limit"}, status_code=400
        )
    return _json(
        http_routes.handle_operator_projection(
            grant=get_verified_grant(request.scope),
            group_by=group_by,
            profile_id=query.get("profile_id"),
            provider_id=query.get("provider_id"),
            family=query.get("family"),
            tool_name=query.get("tool_name"),
            cursor=query.get("cursor"),
            limit=limit,
        ),
        asdict,
    )


async def _opening_request(scope: Scope, receive: Receive) -> Receive:
    # HTTP 200 on a POST stream does not imply a successful handshake. Validate
    # the opening envelope with SDK models before allocating a durable session.
    # RequestBodyLimitMiddleware already bounded this body. Pass it on unchanged.
    body = await Request(scope, receive).body()
    envelope = types.JSONRPCRequest.model_validate_json(body)
    types.InitializeRequest.model_validate(envelope.model_dump())
    pending = True

    async def replay() -> Message:
        nonlocal pending
        if pending:
            pending = False
            return {"type": "http.request", "body": body}
        return await receive()

    return replay


def create_gateway_app(
    config: GatewayStartupConfig, verifier: GrantVerifier
) -> Starlette:
    """Mount the SDK transport behind the launcher's Bearer middleware."""

    host = f"[{config.host}]" if ":" in config.host else config.host
    security = TransportSecuritySettings(
        allowed_hosts=[host, f"{host}:*", "localhost", "localhost:*"],
        allowed_origins=[f"http://{host}:*", "http://localhost:*"],
    )

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        async with anyio.create_task_group() as owners:
            app.state.owners = owners
            try:
                yield
            finally:
                close_sessions()

    async def mcp(scope: Scope, receive: Receive, send: Send) -> None:
        grant = get_verified_grant(scope)
        request = Request(scope)
        ids = request.headers.getlist(MCP_SESSION_ID_HEADER)
        if grant is None:
            await Response(status_code=401)(scope, receive, send)
            return
        if (
            len(ids) > 1
            or (not ids and request.method != "POST")
            or (request.method == "GET" and LAST_EVENT_ID_HEADER in request.headers)
        ):
            await Response(status_code=400)(scope, receive, send)
            return
        if ids:
            session = runtime.get_captured_session(ids[0]).value
            if (
                not isinstance(session, GatewaySession)
                or not session_matches_grant(session.connection, grant)
                or not session.live()
            ):
                await Response(status_code=404)(scope, receive, send)
                return
        else:
            try:
                receive = await _opening_request(scope, receive)
            except (ClientDisconnect, ValueError):
                await Response(status_code=400)(scope, receive, send)
                return
            if runtime.is_runtime_terminal():
                await send_mcp_terminal_refusal(send)
                return
            connection = bind_connection(
                grant, connection_id=uuid4().hex, now=datetime.now(UTC)
            )
            current = runtime.get_runtime_config()
            if (
                connection is None
                or current is None
                or connection.profile_id not in current.profiles
                or verifier.revalidate_session(connection) is None
            ):
                await Response(status_code=403)(scope, receive, send)
                return
            if len(runtime.get_session_registry_snapshot()) >= DEFAULT_MAX_SESSIONS:
                await Response(status_code=503)(scope, receive, send)
                return
            session = GatewaySession(
                connection,
                verifier,
                grant.grant_id in config.documentation_grants,
                security,
            )

            async def start_session(*, task_status: TaskStatus[None]) -> None:
                # start() schedules a new task; shutdown may have fenced while
                # the owner was queued, before it could register this session.
                if runtime.is_runtime_terminal():
                    raise RuntimeError("Gateway is shutting down")
                await session.run(task_status=task_status)

            try:
                await request.app.state.owners.start(start_session)
            except RuntimeError:
                await Response(status_code=503)(scope, receive, send)
                return
            if runtime.is_runtime_terminal():
                session.close()
                await send_mcp_terminal_refusal(send)
                return
        await session.handle(scope, receive, send, opening=not ids)

    return Starlette(
        lifespan=lifespan,
        routes=[
            Route(
                "/mcp", RequestBodyLimitMiddleware(mcp, DEFAULT_MAX_REQUEST_BODY_SIZE)
            ),
            Route("/health", _health),
            Route("/status", _status),
            Route("/operator/probe", _probe),
            Route("/operator/clients", _clients),
            Route("/operator/audit", _audit),
            Route("/operator/authorization/explain", _authorization_explain),
            Route("/operator/projection", _projection),
        ],
    )


def close_sessions() -> None:
    for session in runtime.get_session_registry_snapshot().values():
        if isinstance(session, GatewaySession):
            session.close()


async def gateway_prepare_startup(tela_config: TelaConfig) -> Result[None, str]:
    """Validate before publishing even a warming listener."""
    if runtime.is_runtime_running():
        return Result(error="Gateway already running")
    errors = validate_config(tela_config)
    if errors:
        return Result(error=str(errors[0]))
    initialized = await audit.audit_init(tela_config.audit)
    if initialized.is_err:
        return initialized
    downstream.begin_downstream_startup_tracking(set(tela_config.servers))
    runtime.publish_runtime_startup(tela_config, time.monotonic())
    return Result()


async def gateway_converge_startup() -> Result[None, str]:
    config = runtime.get_runtime_config()
    if (
        config is None
        or not runtime.is_runtime_running()
        or runtime.get_runtime_reaper() is not None
    ):
        return Result(error="STARTUP_NOT_PREPARED: no pending gateway startup")
    try:
        result = await reload.on_config_changed(config)
        if result.is_err:
            await gateway_shutdown()
            return result
        reaper = ConnectionReaper(use_runtime_config=True)
        runtime.set_runtime_reaper(reaper)
        await reaper.start()
        runtime.finish_runtime_startup()
        return result
    except (Exception, asyncio.CancelledError):
        runtime.fence_runtime_admission()
        raise


async def gateway_shutdown() -> None:
    runtime.fence_runtime_admission()
    close_sessions()
    if (reaper := runtime.get_runtime_reaper()) is not None:
        await reaper.stop()
        runtime.set_runtime_reaper(None)
    for connection in runtime.get_runtime_connections_snapshot():
        cleanup_connection_by_id(connection.connection_id)
    downstream.set_change_callback(None)
    await downstream.disconnect_all()
    await audit.audit_close()
    runtime.set_runtime_config(None)
    runtime.set_runtime_total_tool_calls(0)
    with runtime._runtime_lock:
        runtime._runtime.start_time = None

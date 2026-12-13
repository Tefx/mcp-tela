"""One grant-bound epoch of the public SDK's low-level Streamable HTTP server."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

import anyio
from anyio.abc import TaskStatus
from anyio.streams.memory import MemoryObjectSendStream
from mcp import McpError, types
from mcp.server.lowlevel import NotificationOptions, Server
from mcp.server.lowlevel.helper_types import ReadResourceContents
from mcp.server.streamable_http import StreamableHTTPServerTransport
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.message import SessionMessage
from pydantic import AnyUrl
from starlette.types import Message, Receive, Scope, Send

from tela import __version__
from tela.core.catalog import CatalogTool, verify_tool_binding
from tela.core.models import ConnectionContext, EnforcementResult, EnforcementVerdict
from tela.shell import downstream, gateway_runtime as runtime
from tela.shell.audit import AuditOutcome
from tela.shell.connection_lifecycle import cleanup_connection_by_id, dispatch_work
from tela.shell.downstream_clients import CancelledBeforeSend
from tela.shell.http_auth import GrantVerifier
from tela.shell.idle_shutdown import refresh_process_idle
from tela.shell.upstream_utils import (
    CallRecord,
    instruction_uri,
    invalid_params,
    resource_page,
    tool_page,
)


class GatewaySession:
    """The runtime registry owns lookup; the task entering connect() owns exit."""

    def __init__(
        self,
        connection: ConnectionContext,
        verifier: GrantVerifier,
        documentation: bool,
        security: TransportSecuritySettings,
    ) -> None:
        self.connection = connection
        self.verifier = verifier
        self.documentation = documentation
        self.transport = StreamableHTTPServerTransport(
            connection.connection_id, security_settings=security
        )
        self.closed = asyncio.Event()
        self.events_open = False
        self.outgoing: MemoryObjectSendStream[SessionMessage]
        self.discovered: dict[str, CatalogTool] = {}
        self.server = Server("tela-gateway", version=__version__)
        # Use typed public handlers directly. The SDK convenience call decorator
        # can implicitly list on a cache miss, which is not client discovery.
        self.server.request_handlers[types.ListToolsRequest] = self.list_tools
        self.server.request_handlers[types.CallToolRequest] = self.call_tool
        self.server.list_resources()(self.list_resources)
        self.server.read_resource()(self.read_resource)

    def close(self) -> None:
        if not self.closed.is_set():
            self.closed.set()
            cleanup_connection_by_id(self.connection.connection_id)

    def live(self) -> bool:
        if (
            self.closed.is_set()
            or self.transport.is_terminated
            or runtime.get_captured_session(self.connection.connection_id).value
            is not self
            or self.verifier.revalidate_session(self.connection) is None
        ):
            self.close()
            return False
        return True

    async def _watch(self) -> None:
        # Revocation is a live lookup, independent of config reload and session
        # idle. Also fence every send and dispatch, not just the periodic check.
        deadline = self.connection.grant_expires_at
        while deadline is not None and self.live():
            remaining = (deadline - datetime.now(UTC)).total_seconds()
            if remaining <= 0:
                break
            try:
                async with asyncio.timeout(min(0.1, remaining)):
                    await self.closed.wait()
            except TimeoutError:
                continue
        self.close()
        await self.transport.terminate()

    async def run(self, *, task_status: TaskStatus[None]) -> None:
        try:
            async with self.transport.connect() as (incoming, self.outgoing):
                cid = self.connection.connection_id
                runtime.add_runtime_connection(self.connection)
                captured = runtime.capture_session(
                    cid,
                    self,
                    verifier=self.verifier,
                    documentation=self.documentation,
                    on_gap=self.close,
                )
                if captured.is_err:
                    raise PermissionError("Session admission failed")
                refresh_process_idle()
                options = self.server.create_initialization_options(
                    NotificationOptions(tools_changed=True, resources_changed=True)
                )
                async with anyio.create_task_group() as tasks:
                    tasks.start_soon(self._watch)
                    task_status.started()
                    try:
                        await self.server.run(incoming, self.outgoing, options)
                    finally:
                        self.close()
        except Exception:
            logging.warning("MCP session ended unexpectedly")
        finally:
            self.close()
            with anyio.CancelScope(shield=True):
                await self.transport.terminate()

    async def handle(
        self, scope: Scope, receive: Receive, send: Send, *, opening: bool
    ) -> None:
        success = False
        complete = False

        async def protected(message: Message) -> None:
            nonlocal success, complete
            if message["type"] == "http.response.start":
                success = message["status"] == 200
                if success and scope["method"] == "GET":
                    self.events_open = True
            elif success and message.get("body") and not self.live():
                # Never flush queued SSE data after revocation. The transport
                # emits the terminal empty body when terminate closes streams.
                if message.get("more_body"):
                    return
                message = {**message, "body": b""}
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body"):
                complete = True

        try:
            await self.transport.handle_request(scope, receive, protected)
        finally:
            if success and scope["method"] == "GET":
                self.events_open = False
                self.discovered.clear()
            if self.transport.is_terminated or (opening and not (success and complete)):
                self.close()

    async def _notify(
        self,
        notification: types.ToolListChangedNotification
        | types.ResourceListChangedNotification,
    ) -> None:
        if not self.live():
            raise PermissionError
        if not self.events_open:
            # No replay is promised. The SDK silently drops standalone messages
            # without a GET stream; invalidate discovery rather than claiming delivery.
            if isinstance(notification, types.ToolListChangedNotification):
                self.discovered.clear()
            return
        await self.outgoing.send(
            SessionMessage(
                types.JSONRPCMessage(
                    types.JSONRPCNotification(jsonrpc="2.0", method=notification.method)
                )
            )
        )

    async def send_tool_list_changed(self) -> None:
        await self._notify(types.ToolListChangedNotification())

    async def send_resource_list_changed(self) -> None:
        await self._notify(types.ResourceListChangedNotification())

    def _view(self, *, documents: bool = False) -> runtime.AuthorizedView:
        if not self.live():
            raise invalid_params("Session expired")
        view = runtime.get_authorized_view(
            self.connection.profile_id, documentation=documents and self.documentation
        )
        if view is None:
            raise invalid_params("Profile unavailable")
        runtime.touch_connection_activity(
            self.connection.connection_id, datetime.now(UTC).isoformat()
        )
        return view

    async def list_tools(self, request: types.ListToolsRequest) -> types.ServerResult:
        tools = self._view().tools
        page = tool_page(tools, request.params.cursor if request.params else None)
        self.discovered = {
            name: fact for name, fact in self.discovered.items() if name in tools
        }
        self.discovered.update((tool.name, tools[tool.name]) for tool in page.tools)
        return types.ServerResult(page)

    async def list_resources(
        self, request: types.ListResourcesRequest
    ) -> types.ListResourcesResult:
        return resource_page(
            self._view(documents=True).resources,
            request.params.cursor if request.params else None,
        )

    async def read_resource(self, uri: AnyUrl) -> list[ReadResourceContents]:
        for provider, text in self._view(documents=True).resources.items():
            if instruction_uri(provider, text) == uri:
                return [ReadResourceContents(content=text, mime_type="text/plain")]
        raise McpError(types.ErrorData(code=-32002, message="Resource not found"))

    async def call_tool(self, request: types.CallToolRequest) -> types.ServerResult:
        params = request.params
        context = self.server.request_context
        token = params.meta.progressToken if params.meta else None
        meta = (
            params.meta.model_dump(by_alias=True, exclude_unset=True)
            if params.meta
            else {}
        )
        arguments = params.arguments if params.arguments is not None else {}
        config = runtime.get_runtime_config()
        if config is None:
            raise invalid_params("Gateway unavailable")
        discovered = self.discovered.get(params.name)
        record = CallRecord(
            self.connection,
            config.audit.level,
            discovered or downstream.get_registry().get_tool(params.name),
            arguments,
            meta,
        )

        async def report_progress(
            progress: float, total: float | None, message: str | None
        ) -> None:
            if token is not None and self.live():
                await context.session.send_progress_notification(
                    token,
                    progress,
                    total,
                    message,
                    related_request_id=str(context.request_id),
                )

        view = runtime.get_authorized_view(self.connection.profile_id)
        tool = view.tools.get(params.name) if view else None
        if not self.live():
            await record.settle(
                EnforcementResult(
                    verdict=EnforcementVerdict.DENY, error_code="AUTH_INVALID_TOKEN"
                ),
                AuditOutcome.NOT_SENT,
            )
            raise invalid_params("Session expired")
        with dispatch_work(self.connection.connection_id):
            if tool is None:
                denial = EnforcementResult(
                    verdict=EnforcementVerdict.DENY,
                    denied_by="profile_lookup" if view is None else "tool_identity",
                    error_code="PROFILE_NOT_FOUND" if view is None else "AUTHZ_DENY",
                )
                await record.settle(denial, AuditOutcome.NOT_SENT)
                raise invalid_params("Tool unavailable; rediscover authorized tools")
            decision = EnforcementResult(verdict=EnforcementVerdict.ALLOW)
            if discovered is None or not verify_tool_binding(discovered, tool):
                await record.settle(decision, AuditOutcome.NOT_SENT)
                raise invalid_params("Tool unavailable; rediscover authorized tools")
            runtime.increment_tool_calls(self.connection.connection_id)
            outcome = AuditOutcome.SENT_UNKNOWN
            response = None
            try:
                result = await downstream.call_tool(
                    tool.server_name,
                    tool.raw_name,
                    arguments,
                    meta=meta,
                    discovered=discovered,
                    progress_callback=report_progress if token is not None else None,
                )
                if result.error is not None:
                    decision.error_code = result.error.code
                    dispatch = (result.error.details or {}).get("dispatch")
                    if dispatch == "not_sent":
                        outcome = AuditOutcome.NOT_SENT
                    elif dispatch == "returned":
                        outcome = AuditOutcome.RETURNED_PROTOCOL_ERROR
                    raise McpError(
                        types.ErrorData(
                            code=types.INTERNAL_ERROR,
                            message="Downstream request failed",
                            data={
                                "code": result.error.code,
                                "details": result.error.details,
                            },
                        )
                    )
                response = result.value
                reply = types.CallToolResult.model_validate(response)
                outcome = (
                    AuditOutcome.RETURNED_BUSINESS_ERROR
                    if reply.isError
                    else AuditOutcome.RETURNED_SUCCESS
                )
                return types.ServerResult(reply)
            except CancelledBeforeSend:
                outcome = AuditOutcome.NOT_SENT
                raise
            finally:
                await record.settle(decision, outcome, response)

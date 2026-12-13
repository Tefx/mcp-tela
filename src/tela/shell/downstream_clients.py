"""One task owns each SDK transport, session, and their cancel scopes."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from importlib.util import find_spec
from typing import Literal, TypeVar
from uuid import uuid4

import anyio
import httpx
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from mcp import ClientSession, McpError, types
from mcp.client.sse import sse_client
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.message import ClientMessageMetadata, SessionMessage
from mcp.shared.session import ProgressFnT, RequestResponder
from pydantic import BaseModel

from tela.core.models import ServerConfig
from tela.shell.startup_coordinator import resolve_stable_runtime_cwd


_Response = TypeVar("_Response", bound=BaseModel)


@contextmanager
def transport_log_boundary() -> Iterator[None]:
    """Reject raw SDK validation, URL and wire diagnostics before formatting.

    Parent logger filters don't see propagated child records. Filter the
    application's output handlers instead, leaving Tela operational logs intact.
    """
    packages = ("mcp", "httpx", "httpcore")
    sources = tuple(logging.Filter(name) for name in packages)
    # SDK session validation also logs directly to root. Match directories
    # including the separator so sibling packages keep their own diagnostics.
    directories = tuple(
        os.path.join(path, "")
        for name in packages
        if (spec := find_spec(name)) is not None
        for path in spec.submodule_search_locations or ()
    )

    def safe(record: logging.LogRecord) -> bool:
        return not record.pathname.startswith(directories) and not any(
            source.filter(record) for source in sources
        )

    root = logging.getLogger()
    fallback = logging.StreamHandler() if not root.handlers else None
    if fallback is not None:
        root.addHandler(fallback)
    handlers = tuple(root.handlers)
    for handler in handlers:
        handler.addFilter(safe)
    try:
        yield
    finally:
        for handler in handlers:
            handler.removeFilter(safe)
        if fallback is not None:
            root.removeHandler(fallback)
            fallback.close()


@dataclass
class _Attempt(ClientMessageMetadata):
    """Local SDK transport metadata, never added to protocol or tool arguments."""

    request_id: types.RequestId | None = None
    failed: asyncio.Future[None] = field(default_factory=asyncio.Future)
    reply: types.JSONRPCResponse | types.JSONRPCError | None = None

    @property
    def dispatch(self) -> Literal["not_sent", "unknown", "returned"]:
        if self.reply is not None:
            return "returned"
        return "not_sent" if self.request_id is None else "unknown"


class CancelledBeforeSend(asyncio.CancelledError):
    """The transport pump never dispatched this call."""


@asynccontextmanager
async def _progress_sink(
    callback: ProgressFnT | None,
) -> AsyncIterator[ProgressFnT | None]:
    """Never run an upstream observer on the shared SDK receive loop.

    Only the latest progress snapshot is useful when a consumer is stalled.
    The worker and any pending snapshot belong to this invocation alone.
    """
    if callback is None:
        yield None
        return
    updates: asyncio.Queue[tuple[float, float | None, str | None]] = asyncio.Queue(
        maxsize=1
    )

    async def enqueue(
        progress: float, total: float | None, message: str | None
    ) -> None:
        if updates.full():
            updates.get_nowait()
            updates.task_done()
        updates.put_nowait((progress, total, message))

    async def deliver(sink: ProgressFnT) -> None:
        while True:
            update = await updates.get()
            try:
                await sink(*update)
            except Exception:
                logging.warning("Downstream progress observer failed")
            finally:
                updates.task_done()

    worker = asyncio.create_task(deliver(callback))
    try:
        yield enqueue
        with anyio.move_on_after(1):
            await updates.join()
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


async def _forward_requests(
    requests: MemoryObjectReceiveStream[SessionMessage],
    transport: MemoryObjectSendStream[SessionMessage],
    attempts: dict[types.RequestId, _Attempt],
) -> None:
    # ClientSession allocates the ID internally. Observe it on the public SDK
    # stream rather than guessing it from a token or touching session internals.
    async with requests:
        async for message in requests:
            frame = message.message.root
            attempt = message.metadata
            if isinstance(frame, types.JSONRPCRequest) and isinstance(
                attempt, _Attempt
            ):
                if attempt.failed.done():
                    continue
                attempt.request_id = frame.id
                attempts[frame.id] = attempt
            try:
                await transport.send(message)
            except (
                anyio.ClosedResourceError,
                anyio.BrokenResourceError,
                asyncio.CancelledError,
            ) as exc:
                # A closed writer (or SDK shutdown during the handoff) does not
                # imply EOF on the independent SSE reader. Fence before waking.
                if isinstance(frame, types.JSONRPCRequest):
                    if not isinstance(attempt, _Attempt):
                        raise  # initialize runs on the owner, without metadata
                    if attempts.pop(frame.id, None) is not None:
                        attempt.request_id = None
                        attempt.failed.set_result(None)
                if isinstance(exc, asyncio.CancelledError):
                    raise


def _sdk_request_id(value: types.RequestId | None) -> int | None:
    """Match the SDK's integer IDs even when echoed as strings."""
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None


async def _transport(
    stack: AsyncExitStack,
    config: ServerConfig,
    http_404_ids: set[int],
    on_redirect: Callable[[int | None], None],
) -> tuple[
    MemoryObjectReceiveStream[SessionMessage | Exception],
    MemoryObjectSendStream[SessionMessage],
]:
    if config.command is not None:
        cwd = None
        try:
            os.getcwd()
        except OSError:
            stable = resolve_stable_runtime_cwd()
            if stable.value is None:
                raise OSError("No usable working directory")
            cwd = str(stable.value)
        params = StdioServerParameters(
            command=config.command, args=config.args, env=config.env, cwd=cwd
        )
        return await stack.enter_async_context(stdio_client(params))
    if config.url is None:
        raise ValueError("Missing transport URL")

    async def observe_response(response: httpx.Response) -> None:
        request = response.request
        if request.method != "POST":
            return
        if not response.is_redirect and (
            config.transport == "sse" or response.status_code != 404
        ):
            return
        # Only correlate outgoing requests, never a reply to a server request
        # with the same ID. Redirect rejection itself applies to every POST.
        request_id = None
        try:
            payload = json.loads(await request.aread())
            if isinstance(payload, dict) and "method" in payload:
                request_id = _sdk_request_id(payload.get("id"))
        except (ValueError, RecursionError):
            # An uncorrelatable body never authorizes following a redirect.
            pass
        if response.is_redirect:
            try:
                await response.aclose()
            finally:
                on_redirect(request_id)
            # Neither the request URL nor Location belongs in SDK logs.
            raise ConnectionError("Downstream POST redirect rejected")
        if request_id is not None:
            http_404_ids.add(request_id)

    def http_client(
        headers: dict[str, str] | None = None,
        timeout: httpx.Timeout | None = None,
        auth: httpx.Auth | None = None,
    ) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            headers=headers,
            timeout=timeout or httpx.Timeout(30.0, read=300.0),
            auth=auth,
            follow_redirects=True,
            event_hooks={"response": [observe_response]},
        )

    headers = config.headers or None
    if config.transport == "sse":
        return await stack.enter_async_context(
            sse_client(
                config.url,
                headers=headers,
                timeout=30.0,
                httpx_client_factory=http_client,
            )
        )
    client = await stack.enter_async_context(http_client(headers))
    read, write, _ = await stack.enter_async_context(
        streamable_http_client(config.url, http_client=client)
    )
    return read, write


class _ClientHandle:
    def __init__(
        self, config: ServerConfig, on_event: Callable[[_ClientHandle], None]
    ) -> None:
        self.name = config.name
        self._http_404_ids: set[int] = set()
        self._attempts: dict[types.RequestId, _Attempt] = {}
        self.target_revision = uuid4().hex
        self.instructions: str | None = None
        # None means unpublished or invalidated, not a confirmed empty inventory.
        self.inventory: list[dict] | None = None
        self.request_revision = 0
        self.lost = False
        self._on_event = on_event
        self._ready: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self._ended: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._calls = 0
        self._retiring = False
        self._drained = asyncio.Event()
        self.owner = asyncio.create_task(
            self._run(config), name=f"downstream:{config.name}"
        )

    async def initialize(self) -> None:
        if not await asyncio.shield(self._ready):
            raise ConnectionError("Provider initialization failed")

    def retire(self) -> None:
        if self._retiring:
            return
        self._retiring = True
        if not self._ready.done():
            self._ready.set_result(False)
            self.owner.cancel()
        if not self._calls:
            self._drained.set()

    @contextmanager
    def lease(self) -> Iterator[None]:
        if self._retiring or self.lost:
            raise ConnectionError("Provider is not available")
        self._calls += 1
        try:
            yield
        finally:
            self._calls -= 1
            if self._retiring and not self._calls:
                self._drained.set()

    def _lost(self) -> None:
        if not self.lost and not self._retiring:
            self.lost = True
            self._on_event(self)

    def _redirected(self, request_id: int | None) -> None:
        if not self._ready.done():
            self.owner.cancel()  # Only initialize runs on the owner itself.
        elif request_id is not None:
            attempt = self._attempts.pop(request_id, None)
            if attempt is not None:
                attempt.failed.set_result(None)
        self._lost()

    async def _receive(
        self,
        transport: MemoryObjectReceiveStream[SessionMessage | Exception],
        responses: MemoryObjectSendStream[SessionMessage | Exception],
    ) -> None:
        # The SDK reports EOF only to pending calls. Observe idle losses too.
        async with responses:
            async for message in transport:
                if isinstance(message, Exception):
                    break
                frame = message.message.root
                if (
                    isinstance(frame, (types.JSONRPCResponse, types.JSONRPCError))
                    and (request_id := _sdk_request_id(frame.id)) is not None
                ):
                    attempt = self._attempts.pop(request_id, None)
                    if (
                        isinstance(frame, types.JSONRPCError)
                        and request_id in self._http_404_ids
                    ):
                        self._http_404_ids.discard(request_id)
                        self._lost()
                    elif attempt is not None:
                        # Record receipt before the SDK validates the result.
                        attempt.reply = frame
                await responses.send(message)
        self._lost()

    async def _message_handler(
        self,
        message: RequestResponder[types.ServerRequest, types.ClientResult]
        | types.ServerNotification
        | Exception,
    ) -> None:
        # A late response to a cancelled request is not a transport loss.
        if isinstance(message, types.ServerNotification) and isinstance(
            message.root, types.ToolListChangedNotification
        ):
            self.request_revision += 1
            self.inventory = None
            self._on_event(self)

    async def _run(self, config: ServerConfig) -> None:
        try:
            async with AsyncExitStack() as stack:
                read, write = await _transport(
                    stack, config, self._http_404_ids, self._redirected
                )
                outgoing, requests = anyio.create_memory_object_stream[SessionMessage]()
                responses, incoming = anyio.create_memory_object_stream[
                    SessionMessage | Exception
                ]()
                async with anyio.create_task_group() as pumps:
                    pumps.start_soon(_forward_requests, requests, write, self._attempts)
                    pumps.start_soon(self._receive, read, responses)
                    async with ClientSession(
                        incoming, outgoing, message_handler=self._message_handler
                    ) as session:
                        self.session = session
                        self.instructions = (await session.initialize()).instructions
                        self._ready.set_result(True)
                        await self._drained.wait()
                    pumps.cancel_scope.cancel()
        except (Exception, asyncio.CancelledError):
            # Transport errors may contain credentials, arguments, or raw payloads.
            logging.debug("Downstream transport ended for %s", self.name)
        finally:
            if not self._ready.done():
                self._ready.set_result(False)
            self._lost()
            # A native SDK task-group failure can end the transport first.
            # Wake its waiters before allowing pool drain to join this owner.
            self._ended.set_result(None)
            if self._calls:
                await self._drained.wait()

    async def _request(
        self,
        request: types.ClientRequest,
        response: type[_Response],
        *,
        metadata: _Attempt,
        progress_callback: ProgressFnT | None = None,
    ) -> _Response:
        # A failing transport task group can cancel the SDK receive loop before
        # it signals pending requests. Never strand a waiter on a dead owner.
        pending = asyncio.create_task(
            self.session.send_request(
                request,
                response,
                metadata=metadata,
                progress_callback=progress_callback,
            )
        )
        try:
            await asyncio.wait(
                (pending, metadata.failed, self._ended),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if metadata.failed.done():
                raise ConnectionError("Downstream write failed")
            if pending.done():
                return pending.result()
            # The SDK may have cancelled its receive loop between the public
            # transport stream and the session waiter. Keep the matched frame.
            if isinstance(metadata.reply, types.JSONRPCResponse):
                return response.model_validate(metadata.reply.result)
            if isinstance(metadata.reply, types.JSONRPCError):
                raise McpError(metadata.reply.error)
            raise ConnectionError("Transport ended during request")
        except (ConnectionError, anyio.ClosedResourceError, anyio.BrokenResourceError):
            self._lost()
            raise
        finally:
            # Fence queued requests before yielding to SDK cancellation.
            metadata.failed.cancel()
            if metadata.request_id is not None:
                self._attempts.pop(metadata.request_id, None)
            if not pending.done():
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)

    async def enumerate_tools(self) -> list[dict]:
        tools: list[dict] = []
        seen: set[str] = set()
        params = None
        while True:
            with self.lease():
                page = await self._request(
                    types.ClientRequest(types.ListToolsRequest(params=params)),
                    types.ListToolsResult,
                    metadata=_Attempt(),
                )
            tools.extend(
                tool.model_dump(mode="json", by_alias=True, exclude_unset=True)
                for tool in page.tools
            )
            cursor = page.nextCursor
            if cursor is None:
                return tools
            if cursor in seen:
                raise ValueError("Repeated downstream tools/list cursor")
            seen.add(cursor)
            params = types.PaginatedRequestParams(cursor=cursor)

    async def call(
        self,
        request: types.ClientRequest,
        progress_callback: ProgressFnT | None,
        attempt: _Attempt,
    ) -> types.CallToolResult:
        try:
            # send_request assigns a session-local progress token and forgets
            # the callback on settlement. Never consult a mutable schema cache.
            async with _progress_sink(progress_callback) as sink:
                return await self._request(
                    request,
                    types.CallToolResult,
                    metadata=attempt,
                    progress_callback=sink,
                )
        except asyncio.CancelledError:
            if attempt.request_id is None:
                raise CancelledBeforeSend from None
            notification = types.CancelledNotification(
                params=types.CancelledNotificationParams(requestId=attempt.request_id)
            )
            try:
                with anyio.move_on_after(1, shield=True):
                    await self.session.send_notification(
                        types.ClientNotification(notification)
                    )
            except Exception:
                logging.warning("Cancellation delivery failed for %s", self.name)
            raise

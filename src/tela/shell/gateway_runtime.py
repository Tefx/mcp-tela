"""Gateway state and the session boundary for committed catalog changes.

Runtime reads and writes detach data under the lock. Catalog queries, session
capture and publication run on the pool's event loop: no suspension separates
reading the accepted configuration from reading the live provider inventory.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import TYPE_CHECKING, Protocol

from tela.core.catalog import CatalogTool
from tela.core.enforcement import decide_tool
from tela.core.models import ConnectionContext, EnforcementVerdict, TelaConfig
from tela.shell import downstream
from tela.shell.result import Result

if TYPE_CHECKING:
    from tela.shell.connection_reaper import ConnectionReaper
    from tela.shell.http_auth import GrantVerifier


class UpstreamSession(Protocol):
    async def send_tool_list_changed(self) -> None: ...
    async def send_resource_list_changed(self) -> None: ...


@dataclass(frozen=True)
class AuthorizedView:
    """Detached callable facts by exposed name, and document text by provider."""

    tools: dict[str, CatalogTool]
    resources: dict[str, str]


@dataclass(frozen=True)
class _Revision:
    # The binding covers the handle and complete downstream definition. Prefix
    # and description rewriting are applied *after* that definition is hashed.
    tools: frozenset[tuple[str, str, str]]
    resources: dict[str, str]


@dataclass(eq=False)
class _Subscription:
    connection: ConnectionContext
    session: UpstreamSession
    verifier: GrantVerifier
    documentation: bool
    on_gap: Callable[[], None]
    revision: _Revision


class RuntimePhase(Enum):
    NOT_RUNNING = auto()
    STARTING = auto()
    RUNNING = auto()
    TERMINAL = auto()

    @property
    def running(self) -> bool:
        return self in (RuntimePhase.STARTING, RuntimePhase.RUNNING)


@dataclass
class GatewayRuntime:
    config: TelaConfig | None = None
    startup_config: object | None = None
    start_time: float | None = None
    connections: list[ConnectionContext] = field(default_factory=list)
    total_tool_calls: int = 0
    phase: RuntimePhase = RuntimePhase.NOT_RUNNING
    session_registry: dict[str, _Subscription] = field(default_factory=dict)
    reaper: ConnectionReaper | None = None
    converge_event: asyncio.Event | None = None


_runtime = GatewayRuntime()
_runtime_lock = threading.RLock()


def get_runtime_config() -> TelaConfig | None:
    with _runtime_lock:
        return _runtime.config.model_copy(deep=True) if _runtime.config else None


def set_runtime_config(config: TelaConfig | None) -> None:
    """Publication hook for reload; never publish a candidate during staging."""
    with _runtime_lock:
        _runtime.config = config.model_copy(deep=True) if config else None


def is_runtime_running() -> bool:
    with _runtime_lock:
        return _runtime.phase.running


def is_runtime_terminal() -> bool:
    with _runtime_lock:
        return _runtime.phase is RuntimePhase.TERMINAL


def get_runtime_lifecycle_inputs() -> tuple[RuntimePhase, set[str]]:
    """Read admission phase and configured provider names under the same lock."""
    with _runtime_lock:
        config = _runtime.config
        return _runtime.phase, set(config.servers) if config is not None else set()


def publish_runtime_startup(config: TelaConfig, started_at: float) -> None:
    with _runtime_lock:
        set_runtime_config(config)
        _runtime.start_time = started_at
        _runtime.phase = RuntimePhase.STARTING


def finish_runtime_startup() -> None:
    with _runtime_lock:
        if _runtime.phase is RuntimePhase.STARTING:
            _runtime.phase = RuntimePhase.RUNNING


def fence_runtime_admission() -> None:
    """Refuse new MCP traffic before releasing control to asynchronous teardown."""
    with _runtime_lock:
        _runtime.phase = RuntimePhase.TERMINAL


def get_runtime_connections_snapshot() -> list[ConnectionContext]:
    with _runtime_lock:
        return [c.model_copy(deep=True) for c in _runtime.connections]


def add_runtime_connection(ctx: ConnectionContext) -> None:
    with _runtime_lock:
        if not ctx.connection_id or any(
            c.connection_id == ctx.connection_id for c in _runtime.connections
        ):
            raise ValueError("Empty or duplicate connection ID")
        _runtime.connections.append(ctx.model_copy(deep=True))


def remove_runtime_connection(connection_id: str) -> bool:
    with _runtime_lock:
        release_session(connection_id)
        for index, connection in enumerate(_runtime.connections):
            if connection.connection_id == connection_id:
                del _runtime.connections[index]
                return True
        return False


def touch_connection_activity(connection_id: str, timestamp: str) -> bool:
    with _runtime_lock:
        for connection in _runtime.connections:
            if connection.connection_id == connection_id:
                connection.last_activity = timestamp
                return True
        return False


def clear_runtime_connections() -> None:
    with _runtime_lock:
        _runtime.connections.clear()
        _runtime.session_registry.clear()


def increment_tool_calls(connection_id: str) -> None:
    """Count one admitted dispatch in the same snapshot as its session."""
    with _runtime_lock:
        for connection in _runtime.connections:
            if connection.connection_id == connection_id:
                connection.tool_call_count += 1
                _runtime.total_tool_calls += 1
                return
        raise PermissionError("connection no longer admits work")


def set_runtime_total_tool_calls(count: int) -> None:
    with _runtime_lock:
        _runtime.total_tool_calls = count


@dataclass(frozen=True)
class RuntimeStatusSnapshot:
    config: TelaConfig | None
    running: bool
    start_time: float | None
    total_tool_calls: int
    connections: tuple[ConnectionContext, ...]


def get_runtime_status_snapshot() -> RuntimeStatusSnapshot:
    with _runtime_lock:
        return RuntimeStatusSnapshot(
            config=get_runtime_config(),
            running=is_runtime_running(),
            start_time=_runtime.start_time,
            total_tool_calls=_runtime.total_tool_calls,
            connections=tuple(get_runtime_connections_snapshot()),
        )


def _project(profile_id: str, documentation: bool) -> AuthorizedView | None:
    config = _runtime.config
    if config is None or (profile := config.profiles.get(profile_id)) is None:
        return None
    tools: dict[str, CatalogTool] = {}
    resources: dict[str, str] = {}
    instructions = downstream.get_server_instructions() if documentation else {}
    for name, inventory in downstream.get_all_tools().items():
        server = config.servers[name]
        visible = False
        for tool in inventory:
            if not isinstance(tool, CatalogTool):
                raise ValueError("Missing downstream catalog fact")
            decision = decide_tool(tool, profile, server.default_posture)
            if decision.verdict is EnforcementVerdict.ALLOW:
                tools[tool.name] = tool
                visible = True
        if visible and documentation and server.instructions is not False:
            text = (
                server.instructions
                if isinstance(server.instructions, str)
                else instructions.get(name)
            )
            if text:
                resources[name] = text
    return AuthorizedView(tools, resources)


def get_authorized_view(
    profile_id: str, *, documentation: bool = False
) -> AuthorizedView | None:
    """Project using the current profile. Missing authority is not an empty list.

    Callers authenticate the grant separately and supply its explicit document
    permission. Direct reads must repeat this query, not trust a prior listing.
    """
    with _runtime_lock:
        view = _project(profile_id, documentation)
        if view is None:
            return None
        return AuthorizedView(
            {name: tool.model_copy(deep=True) for name, tool in view.tools.items()},
            view.resources,
        )


def _revision(connection: ConnectionContext, documentation: bool) -> _Revision:
    view = _project(connection.profile_id, documentation)
    if view is None:
        return _Revision(frozenset(), {})
    return _Revision(
        frozenset(
            (t.name, t.binding_digest, t.description) for t in view.tools.values()
        ),
        view.resources,
    )


def capture_session(
    connection_id: str,
    session: UpstreamSession,
    *,
    verifier: GrantVerifier,
    on_gap: Callable[[], None],
    documentation: bool = False,
) -> Result[None, str]:
    """Bind once to a verified connection; on_gap invalidates this session epoch.

    The transport owner must end the affected session or invalidate discovery
    and require relisting on a gap. A successful SDK send is not a client ACK.
    """
    if not connection_id:
        return Result(error="SESSION_CAPTURE_FAILED: connection_id must not be empty")
    with _runtime_lock:
        existing = _runtime.session_registry.get(connection_id)
        if existing is not None and existing.session is session:
            if existing.verifier.revalidate_session(existing.connection) is None:
                return Result(error="SESSION_CAPTURE_FAILED: invalid grant binding")
            return Result()
        if existing or any(
            s.session is session for s in _runtime.session_registry.values()
        ):
            return Result(
                error="SESSION_ALREADY_BOUND: session or connection already bound"
            )
        connection = next(
            (c for c in _runtime.connections if c.connection_id == connection_id), None
        )
        if connection is None or verifier.revalidate_session(connection) is None:
            return Result(error="SESSION_CAPTURE_FAILED: invalid grant binding")
        _runtime.session_registry[connection_id] = _Subscription(
            connection,
            session,
            verifier,
            documentation,
            on_gap,
            _revision(connection, documentation),
        )
        return Result()


def release_session(connection_id: str) -> None:
    with _runtime_lock:
        _runtime.session_registry.pop(connection_id, None)


def get_captured_session(connection_id: str) -> Result[UpstreamSession, str]:
    with _runtime_lock:
        binding = _runtime.session_registry.get(connection_id)
        if binding is None:
            return Result(
                error=f"SESSION_NOT_FOUND: session for '{connection_id}' not found"
            )
        return Result(value=binding.session)


def get_connection_id_for_session(session: UpstreamSession) -> Result[str, str]:
    with _runtime_lock:
        for connection_id, binding in _runtime.session_registry.items():
            if binding.session is session:
                return Result(value=connection_id)
        return Result(error="SESSION_NOT_REGISTERED: session has no binding")


def get_session_registry_snapshot() -> dict[str, UpstreamSession]:
    with _runtime_lock:
        return {
            key: binding.session for key, binding in _runtime.session_registry.items()
        }


def clear_session_registry() -> None:
    with _runtime_lock:
        _runtime.session_registry.clear()


def _current(binding: _Subscription) -> bool:
    with _runtime_lock:
        return (
            _runtime.session_registry.get(binding.connection.connection_id) is binding
        )


async def _notify(
    binding: _Subscription, old: _Revision, new: _Revision | None
) -> None:
    try:
        if new is None:
            raise ValueError("Cannot project committed view")
        async with asyncio.timeout(2):
            for changed, send in (
                (old.tools != new.tools, binding.session.send_tool_list_changed),
                (
                    old.resources != new.resources,
                    binding.session.send_resource_list_changed,
                ),
            ):
                if not changed:
                    continue
                if not _current(binding):
                    return
                if binding.verifier.revalidate_session(binding.connection) is None:
                    raise PermissionError
                await send()
    except (Exception, asyncio.CancelledError):
        with _runtime_lock:
            if not _current(binding):
                return
            release_session(binding.connection.connection_id)
        logging.warning("Notification gap; invalidating upstream session")
        try:
            binding.on_gap()
        except Exception:
            logging.warning("Upstream session invalidation callback failed")


def notify_sessions() -> asyncio.Future[None]:
    """Capture the committed revision before the next publication can intervene.

    Share the projection across equivalent sessions. Never await a peer under
    a publication lock, or tie delivery to the lifetime of a refresh request.
    """
    revisions: dict[tuple[str, bool], _Revision | None] = {}
    deliveries: list[Awaitable[None]] = []
    with _runtime_lock:
        for binding in _runtime.session_registry.values():
            key = (binding.connection.profile_id, binding.documentation)
            if key not in revisions:
                try:
                    revisions[key] = _revision(
                        binding.connection, binding.documentation
                    )
                except Exception:
                    # A broken observer cannot turn a committed swap into failure.
                    revisions[key] = None
            new = revisions[key]
            if binding.revision != new:
                deliveries.append(_notify(binding, binding.revision, new))
                if new is not None:
                    binding.revision = new

    async def deliver() -> None:
        await asyncio.gather(*deliveries)

    return asyncio.shield(asyncio.create_task(deliver()))


def get_runtime_reaper() -> ConnectionReaper | None:
    with _runtime_lock:
        return _runtime.reaper


def set_runtime_reaper(reaper: ConnectionReaper | None) -> None:
    with _runtime_lock:
        _runtime.reaper = reaper


def get_runtime_converge_event() -> asyncio.Event | None:
    with _runtime_lock:
        return _runtime.converge_event


def set_runtime_converge_event(event: asyncio.Event | None) -> None:
    with _runtime_lock:
        _runtime.converge_event = event

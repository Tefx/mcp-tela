"""Downstream pool: prepare off-lock, then publish tools and handles together."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass

from tela.core.config import validate_config
from tela.core.downstream_startup import (
    DownstreamStartupSnapshot,
    ProviderStartupFailure,
    degraded_reason_from_failures,
)
from tela.core.errors import DOWNSTREAM_CONNECT_FAILED, DOWNSTREAM_UNAVAILABLE
from tela.core.family import resolve_tools
from tela.core.models import ResolvedTool, ServerConfig, TelaConfig
from tela.shell import downstream_startup
from tela.shell._downstream_recovery import (
    call_tool as call_tool,
    cancel_retired_recoveries,
    start_recovery,
)
from tela.shell.downstream_clients import _ClientHandle
from tela.shell.downstream_registry import DownstreamRegistry
from tela.shell.result import Result


@dataclass(eq=False)
class _Provider:
    config: ServerConfig
    connection: _ClientHandle | ProviderStartupFailure

    @property
    def handle(self) -> _ClientHandle | None:
        return self.connection if isinstance(self.connection, _ClientHandle) else None


_registry = DownstreamRegistry()
_registry_lock = asyncio.Lock()
_providers: dict[str, _Provider] = {}
_starting: set[str] = set()
_publication = 0
_committed = False
_owners: set[_ClientHandle] = set()
_refreshes: dict[_ClientHandle, asyncio.Task[None]] = {}
_change_callback: Callable[[], Awaitable[None]] | None = None
_OBSERVER_TIMEOUT_SECONDS = 5.0


def set_change_callback(callback: Callable[[], Awaitable[None]] | None) -> None:
    """Register the upstream observer of committed changes, including losses."""
    global _change_callback
    _change_callback = callback


async def _notify() -> None:
    if _change_callback is not None:
        try:
            async with asyncio.timeout(_OBSERVER_TIMEOUT_SECONDS):
                await _change_callback()
        except Exception:
            logging.warning("Downstream change observer failed")


def get_registry() -> DownstreamRegistry:
    return _registry


def get_all_tools() -> dict[str, list[ResolvedTool]]:
    return _registry.get_all_tools()


def get_published_server_names() -> set[str]:
    """Report published inventories, not handles whose inventory was revoked."""
    return _registry.get_published_server_names()


def get_tool_server(tool_name: str) -> str | None:
    return _registry.get_tool_server(tool_name)


def get_server_instructions() -> dict[str, str]:
    return {
        name: handle.instructions
        for name, provider in _providers.items()
        if (handle := provider.handle)
        and handle.inventory is not None
        and handle.instructions is not None
    }


def get_connected_server_names() -> set[str]:
    return {
        name for name, provider in _providers.items() if provider.handle is not None
    }


def get_attempted_servers() -> set[str]:
    return set(_providers) | _starting


def begin_downstream_startup_tracking(server_names: set[str]) -> None:
    global _starting
    _starting = set(server_names)


def get_downstream_startup_snapshot() -> DownstreamStartupSnapshot:
    failures = {
        name: p.connection
        for name, p in _providers.items()
        if isinstance(p.connection, ProviderStartupFailure)
    }
    return DownstreamStartupSnapshot(
        attempted_servers=tuple(sorted(get_attempted_servers())),
        successful_servers=tuple(sorted(get_connected_server_names())),
        failed_servers=failures,
        in_progress_servers=tuple(sorted(_starting)),
        complete=not _starting,
        degraded_reason=degraded_reason_from_failures(failures),
    )


def _handle_event(handle: _ClientHandle) -> None:
    """Bind the event to its source at ingress; never wait on the receive task."""
    provider = _providers.get(handle.name)
    if provider is None or provider.handle is not handle:
        return
    if handle.lost:
        start_recovery(provider)
        return
    # Revoke both lookup indexes before yielding. Existing leases keep their
    # pinned facts; only a matching revision can register the provider again.
    _registry.unregister(handle.name)
    previous = _refreshes.get(handle)
    if previous:
        previous.cancel()
    task = asyncio.create_task(_changed(handle, handle.request_revision))
    _refreshes[handle] = task


async def _changed(handle: _ClientHandle, revision: int) -> None:
    try:
        outcome = await _refresh(handle, revision)
        if outcome.is_err and _current(handle, revision):
            # The provider invalidated the old view. Do not advertise a stale
            # contract after losing the replacement inventory.
            start_recovery(_providers[handle.name])
    finally:
        if _refreshes.get(handle) is asyncio.current_task():
            del _refreshes[handle]


def _current(handle: _ClientHandle, revision: int) -> bool:
    provider = _providers.get(handle.name)
    return (
        provider is not None
        and provider.handle is handle
        and not handle.lost
        and handle.request_revision == revision
    )


def _resolve(
    handle: _ClientHandle, config: ServerConfig, raw: list[dict]
) -> list[ResolvedTool]:
    try:
        return resolve_tools(
            handle.name, config, raw, target_revision=handle.target_revision
        )
    except (ValueError, TypeError, RecursionError):
        raise ValueError(f"Invalid tool inventory for '{handle.name}'") from None


async def _refresh(
    handle: _ClientHandle, revision: int
) -> Result[list[ResolvedTool], str]:
    if not _current(handle, revision):
        return Result(error=f"{DOWNSTREAM_UNAVAILABLE}: stale refresh")
    try:
        async with asyncio.timeout(
            downstream_startup.PROVIDER_TOOLS_LIST_TIMEOUT_SECONDS
        ):
            raw = await handle.enumerate_tools()
    except Exception:
        return Result(
            error=f"{DOWNSTREAM_UNAVAILABLE}: re-enumeration failed for '{handle.name}'"
        )
    async with _registry_lock:
        if not _current(handle, revision):
            return Result(error=f"{DOWNSTREAM_UNAVAILABLE}: stale refresh")
        try:
            resolved = _resolve(handle, _providers[handle.name].config, raw)
            _registry.register(handle.name, resolved)
        except ValueError as exc:
            return Result(error=str(exc))
        handle.inventory = raw
    await _notify()
    return Result(value=resolved)


async def re_enumerate(server_name: str) -> Result[list[ResolvedTool], str]:
    """Supported public surface for manually refreshing one live provider."""
    provider = _providers.get(server_name)
    handle = provider.handle if provider else None
    if handle is None:
        return Result(
            error=f"{DOWNSTREAM_UNAVAILABLE}: '{server_name}' is not connected"
        )
    if handle.inventory is None:
        return Result(error=f"{DOWNSTREAM_UNAVAILABLE}: catalog refresh pending")
    handle.request_revision += 1
    return await _refresh(handle, handle.request_revision)


def _open(config: ServerConfig) -> _ClientHandle:
    handle = _ClientHandle(config, _handle_event)
    _owners.add(handle)
    handle.owner.add_done_callback(lambda _: _owners.discard(handle))
    return handle


def _retire(handle: _ClientHandle) -> asyncio.Task[None]:
    # Fence new leases, but let an admitted tools/list page settle. _current
    # rejects its stale result and _changed removes its own tracking entry.
    handle.retire()
    return handle.owner


async def _drain(handles: Iterable[_ClientHandle]) -> None:
    tasks = [_retire(handle) for handle in handles]
    if tasks:
        await asyncio.shield(asyncio.gather(*tasks, return_exceptions=True))


def _same_transport(old: ServerConfig, new: ServerConfig) -> bool:
    return (old.command, old.args, old.env, old.url, old.transport, old.headers) == (
        new.command,
        new.args,
        new.env,
        new.url,
        new.transport,
        new.headers,
    )


async def connect_all(
    servers: dict[str, ServerConfig],
    *,
    on_commit: Callable[[], None] | None = None,
) -> Result[None, str]:
    """Stage a complete candidate; only initial startup permits new failures.

    Reload supplies a synchronous, infallible config publication callback. No
    await separates the registry, provider and config swaps. Reused transports
    project their latest accepted raw inventory, not a pre-staging snapshot.
    """
    global _providers, _publication, _committed
    _publication += 1
    ticket = _publication
    _starting.clear()
    try:
        candidate = TelaConfig(servers=servers).model_copy(deep=True)
    except ValueError:
        return Result(error="Invalid provider configuration")
    errors = validate_config(candidate)
    if errors:
        return Result(error=str(errors[0]))
    servers = candidate.servers
    if not _committed:
        begin_downstream_startup_tracking(set(servers))
    staged: dict[str, _ClientHandle] = {}
    retired: set[_ClientHandle] = set()
    try:
        for name, config in servers.items():
            old = _providers.get(name)
            if old is None or (
                config != old.config
                and (old.handle is None or not _same_transport(old.config, config))
            ):
                staged[name] = _open(config)
        results = await asyncio.gather(
            *(downstream_startup.initialize_inventory(h) for h in staged.values())
        )
        prepared = dict(zip(staged, results, strict=True))
        async with _registry_lock:
            if ticket != _publication:
                return Result(error="Superseded downstream publication")
            providers: dict[str, _Provider] = {}
            inventory: dict[str, list[ResolvedTool]] = {}
            for name, config in servers.items():
                if name in staged:
                    result = prepared[name]
                    handle = staged[name]
                    if isinstance(result, ProviderStartupFailure):
                        if _committed:
                            return Result(
                                error=f"{DOWNSTREAM_CONNECT_FAILED}: {result.reason}"
                            )
                        providers[name] = _Provider(config, result)
                        continue
                    revision, raw = result
                    if handle.lost or revision != handle.request_revision:
                        if _committed:
                            return Result(
                                error=f"{DOWNSTREAM_UNAVAILABLE}: stale candidate '{name}'"
                            )
                        providers[name] = _Provider(
                            config,
                            ProviderStartupFailure(
                                name, "tools_list", "inventory_invalidated"
                            ),
                        )
                        continue
                    handle.inventory = raw
                    providers[name] = _Provider(config, handle)
                else:
                    old = _providers[name]
                    if old.config == config:
                        providers[name] = old
                    elif old.handle is not None:
                        providers[name] = _Provider(config, old.handle)
                    else:
                        return Result(
                            error=f"{DOWNSTREAM_UNAVAILABLE}: lost provider '{name}'"
                        )
                active = providers[name].handle
                if active is not None and active.inventory is not None:
                    try:
                        inventory[name] = _resolve(active, config, active.inventory)
                    except ValueError as exc:
                        return Result(error=str(exc))
            try:
                _registry.replace(inventory)
            except ValueError as exc:
                return Result(error=str(exc))
            retired = {h for p in _providers.values() if (h := p.handle) is not None}
            _providers = providers
            _committed = True
            recoveries = cancel_retired_recoveries()
            if on_commit is not None:
                on_commit()
    finally:
        if ticket == _publication:
            _starting.clear()
        live = {p.handle for p in _providers.values()}
        await _drain(h for h in retired.union(staged.values()) if h not in live)
    if recoveries:
        await asyncio.gather(*recoveries, return_exceptions=True)
    return Result()


async def disconnect_all() -> None:
    """Unpublish before draining. A late candidate can never undo a shutdown."""
    global _publication, _committed
    async with _registry_lock:
        _publication += 1
        _committed = False
        _registry.clear()
        _providers.clear()
        _starting.clear()
        tasks = [
            *cancel_retired_recoveries(),
            *(
                task
                for task in _refreshes.values()
                if task is not asyncio.current_task()
            ),
        ]
        handles = list(_owners)
    await _drain(handles)
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)

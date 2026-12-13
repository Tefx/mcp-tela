"""Single-flight reconnect is for future traffic, never a replay decision."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Literal

from jsonschema import validate  # type: ignore[import-untyped]
from mcp import McpError, types
from mcp.shared.session import ProgressFnT
from referencing import Registry

from tela.core.catalog import verify_tool_binding
from tela.core.downstream_startup import ProviderStartupFailure
from tela.core.models import ResolvedTool, TelaError
from tela.core.recovery_helpers import build_recovery_error
from tela.shell.downstream_clients import _Attempt
from tela.shell.downstream_startup import initialize_inventory
from tela.shell.result import Result

if TYPE_CHECKING:
    from tela.shell.downstream import _Provider

_RECOVERY_TIMEOUT_SECONDS = 15.0
_Stage = Literal[
    "not_attempted",
    "reconnect_started",
    "reconnect_succeeded",
    "recovery_timeout",
    "convergence_rejected",
]
_recoveries: dict[_Provider, asyncio.Task[_Stage]] = {}


def _error(
    name: str,
    reason: str,
    stage: _Stage = "not_attempted",
    *,
    dispatch: Literal["not_sent", "unknown", "returned"] = "not_sent",
    missing: bool = False,
) -> Result[dict, TelaError]:
    attempted = stage != "not_attempted"
    error = build_recovery_error(
        name,
        recovery_attempted=attempted,
        recovery_eligible=attempted,
        recovery_stage=stage,
        underlying_error=reason,
        config_missing=missing,
    )
    error.message = f"Downstream call to '{name}' failed: {reason}"
    error.details = {**(error.details or {}), "dispatch": dispatch}
    return Result(error=error)


def _diagnostic(provider: _Provider, event: str, stage: _Stage, started: float) -> None:
    logging.log(
        logging.INFO if event in {"started", "succeeded"} else logging.WARNING,
        "%s",
        {
            "event": f"downstream_recovery_{event}",
            "server_name": provider.config.name,
            "elapsed_ms": (time.monotonic() - started) * 1000,
            "recovery_stage": stage,
        },
    )


def start_recovery(provider: _Provider) -> asyncio.Task[_Stage]:
    """Detach the dead target immediately. Join only this provider generation."""
    from tela.shell import downstream as pool

    pending = _recoveries.get(provider)
    handle = provider.handle
    if pending is not None and handle is None:
        return pending
    if handle is not None:
        pool._registry.unregister(handle.name)
        provider.connection = ProviderStartupFailure(
            handle.name, "transport", "connection_lost"
        )
        pool._retire(handle)
    task = asyncio.create_task(
        _reconnect(provider), name=f"recover:{provider.config.name}"
    )
    _recoveries[provider] = task

    def finished(done: asyncio.Task[_Stage]) -> None:
        if _recoveries.get(provider) is done:
            del _recoveries[provider]

    task.add_done_callback(finished)
    return task


def cancel_retired_recoveries() -> list[asyncio.Task[_Stage]]:
    from tela.shell import downstream as pool

    tasks = [
        task
        for provider, task in _recoveries.items()
        if pool._providers.get(provider.config.name) is not provider
        and task is not asyncio.current_task()
    ]
    for task in tasks:
        task.cancel()
    return tasks


async def _reconnect(provider: _Provider) -> _Stage:
    from tela.shell import downstream as pool

    config = provider.config
    name = config.name
    started = time.monotonic()
    _diagnostic(provider, "started", "reconnect_started", started)
    stage: _Stage = "reconnect_started"
    candidate = None
    try:
        async with asyncio.timeout(_RECOVERY_TIMEOUT_SECONDS):
            await pool._notify()
            if pool._providers.get(name) is not provider:
                return stage
            candidate = pool._open(config)
            result = await initialize_inventory(candidate)
            async with pool._registry_lock:
                if pool._providers.get(name) is not provider:
                    return stage
                if isinstance(result, ProviderStartupFailure):
                    provider.connection = result
                    return stage
                revision, raw = result
                if candidate.lost or revision != candidate.request_revision:
                    return stage
                try:
                    resolved = pool._resolve(candidate, config, raw)
                    pool._registry.register(name, resolved)
                except ValueError:
                    stage = "convergence_rejected"
                    provider.connection = ProviderStartupFailure(
                        name, "tools_list", stage
                    )
                    return stage
                candidate.inventory = raw
                provider.connection = candidate
                stage = "reconnect_succeeded"
    except TimeoutError:
        stage = "recovery_timeout"
        provider.connection = ProviderStartupFailure(
            name, "reconnect", stage, timeout=True
        )
    finally:
        if candidate and provider.handle is not candidate:
            await pool._drain([candidate])
        if stage != "reconnect_succeeded":
            event = "rejected" if stage == "convergence_rejected" else "exhausted"
            _diagnostic(provider, event, stage, started)
    if stage == "reconnect_succeeded":
        _diagnostic(provider, "succeeded", stage, started)
        await pool._notify()
    return stage


async def _wait_for_recovery(provider: _Provider) -> _Stage:
    task = start_recovery(provider)
    try:
        async with asyncio.timeout(_RECOVERY_TIMEOUT_SECONDS):
            return await asyncio.shield(task)
    except TimeoutError:
        return "recovery_timeout"
    except asyncio.CancelledError:
        current = asyncio.current_task()
        if current and current.cancelling():
            raise
        return "reconnect_started"


async def call_tool(
    server_name: str,
    tool_name: str,
    arguments: dict,
    meta: dict[str, object] | None = None,
    *,
    discovered: ResolvedTool | None = None,
    progress_callback: ProgressFnT | None = None,
) -> Result[dict, TelaError]:
    """Dispatch once by structured identity, never by stripping an exposed name.

    A session caller supplies its discovery fact and a progress sink bound to
    that request's session epoch. Cancelling this coroutine cancels only that
    request on its original session. A replacement always has a new revision:
    even local non-dispatch cannot justify sending a stale call there.
    """
    from tela.shell import downstream as pool

    provider = pool._providers.get(server_name)
    if provider is None:
        return _error(
            server_name, "provider unavailable", "reconnect_started", missing=True
        )
    handle = provider.handle
    if handle is None:
        recovered = await _wait_for_recovery(provider)
        return _error(
            server_name,
            "rediscovery required",
            recovered,
            missing=server_name not in pool._providers,
        )
    tool = pool._registry.get_raw_tool(server_name, tool_name)
    if (
        tool is None
        or tool.target_revision != handle.target_revision
        or (
            discovered is not None
            and (
                discovered.name != tool.name
                or not verify_tool_binding(discovered, tool)
            )
        )
    ):
        return _error(server_name, "stale or missing tool binding")

    # An upstream token must never address another caller's SDK callback, even
    # when this request has no progress listener. SDK assigns a fresh local one.
    metadata = dict(meta or {})
    metadata.pop("progressToken", None)
    request = types.ClientRequest(
        types.CallToolRequest(
            params=types.CallToolRequestParams(
                name=tool_name,
                arguments=arguments,
                _meta=types.RequestParams.Meta.model_validate(metadata)
                if metadata
                else None,
            )
        )
    )
    attempt = _Attempt()
    try:
        with handle.lease():
            result = await handle.call(request, progress_callback, attempt)
    except Exception as exc:
        stage: _Stage = "not_attempted"
        if attempt.dispatch != "returned":
            if (
                handle.lost
                and pool._providers.get(server_name) is provider
                and provider.handle is None
            ):
                stage = await _wait_for_recovery(provider)
            elif not isinstance(exc, (TimeoutError, McpError)):
                _diagnostic(provider, "classifier_unknown", stage, time.monotonic())
        return _error(
            server_name,
            "downstream request failed",
            stage,
            dispatch=attempt.dispatch,
            missing=server_name not in pool._providers,
        )

    # ClientSession.call_tool consults its latest list_tools cache on return.
    # Validate instead against the exact fact pinned before dispatch. As in the
    # SDK, an empty registry forbids fetching remote schema references.
    if not result.isError and tool.output_schema is not None:
        if result.structuredContent is None:
            return _error(server_name, "missing structured output", dispatch="returned")
        try:
            await asyncio.to_thread(
                validate,
                result.structuredContent,
                tool.output_schema,
                registry=Registry(),
            )
        except Exception:
            return _error(server_name, "invalid structured output", dispatch="returned")
    return Result(
        value=result.model_dump(mode="json", by_alias=True, exclude_unset=True)
    )

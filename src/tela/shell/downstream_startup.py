"""Bounded provider startup with phase-aware, payload-free diagnostics."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime

from tela.core.classification import RuntimeEvent, RuntimeEventKind
from tela.core.downstream_startup import ProviderStartupFailure
from tela.shell.adr008_registry_events import append_runtime_event_best_effort
from tela.shell.downstream_clients import _ClientHandle

PROVIDER_INITIALIZE_TIMEOUT_SECONDS = 30.0
PROVIDER_TOOLS_LIST_TIMEOUT_SECONDS = 30.0


async def _event(
    kind: RuntimeEventKind, name: str, phase: str, **details: object
) -> None:
    event = RuntimeEvent(
        kind=kind,
        client_id=f"provider:{name}",
        client_kind="downstream_provider",
        timestamp=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        details={"provider_name": name, "phase": phase, **details},
    )
    await asyncio.to_thread(append_runtime_event_best_effort, event)


async def initialize_inventory(
    handle: _ClientHandle,
) -> tuple[int, list[dict]] | ProviderStartupFailure:
    name = handle.name
    phase = "initialize"
    timeout = PROVIDER_INITIALIZE_TIMEOUT_SECONDS
    await _event(RuntimeEventKind.PROVIDER_STARTING, name, phase)
    start = time.monotonic()
    try:
        async with asyncio.timeout(timeout):
            await handle.initialize()
        await _event(
            RuntimeEventKind.PROVIDER_INITIALIZED,
            name,
            phase,
            elapsed_ms=1000 * (time.monotonic() - start),
        )
        phase = "tools_list"
        timeout = PROVIDER_TOOLS_LIST_TIMEOUT_SECONDS
        await _event(RuntimeEventKind.PROVIDER_TOOLS_LIST_STARTED, name, phase)
        start = time.monotonic()
        async with asyncio.timeout(timeout):
            while True:
                revision = handle.request_revision
                raw = await handle.enumerate_tools()
                if revision == handle.request_revision:
                    break
    except (Exception, asyncio.CancelledError) as exc:
        current = asyncio.current_task()
        if isinstance(exc, asyncio.CancelledError) and current and current.cancelling():
            raise
        elapsed = 1000 * (time.monotonic() - start)
        timed_out = isinstance(exc, TimeoutError)
        reason = f"provider_{phase}_{'timeout' if timed_out else 'failed'}:{name}"
        kind = (
            RuntimeEventKind.PROVIDER_TIMEOUT
            if timed_out
            else RuntimeEventKind.PROVIDER_FAILED
        )
        await _event(
            kind, name, phase, error=reason, elapsed_ms=elapsed, timeout_seconds=timeout
        )
        return ProviderStartupFailure(name, phase, reason, timed_out, elapsed)
    await _event(
        RuntimeEventKind.PROVIDER_TOOLS_LIST_COMPLETED,
        name,
        phase,
        tool_count=len(raw),
        elapsed_ms=1000 * (time.monotonic() - start),
    )
    return revision, raw

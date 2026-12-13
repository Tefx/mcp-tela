"""HTTP listener, signals, watcher and shutdown for ``tela serve``."""

from __future__ import annotations

import asyncio
import signal
import socket
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from ipaddress import ip_address
from pathlib import Path

import uvicorn

from tela.shell.gateway import (
    GatewayStartupConfig,
    apply_reaper_overrides,
    close_sessions,
    create_gateway_app,
    gateway_shutdown,
)
from tela.shell.http_auth import BearerAuthMiddleware, GrantVerifier
from tela.shell.idle_shutdown import init_idle_manager, shutdown_idle_manager
from tela.shell.lockfile import delete_lockfile_if_owned
from tela.shell.reload import ConfigWatcher
from tela.shell.result import Result

HTTP_SERVER_BIND_TIMEOUT_SECONDS = 5.0
HTTP_SERVER_SHUTDOWN_TIMEOUT_SECONDS = 2
CONFIG_WATCH_POLL_SECONDS = 0.5


@dataclass(frozen=True)
class HttpServerHandle:
    task: asyncio.Task[None]
    bound_port: int
    request_shutdown: Callable[[], None]


async def launch_streamable_http_server(
    *, config: GatewayStartupConfig, verifier: GrantVerifier
) -> Result[HttpServerHandle, str]:
    """Bind locally; remote deployments must terminate HTTPS at a trusted proxy."""
    try:
        address = ip_address("127.0.0.1" if config.host == "localhost" else config.host)
        if not address.is_loopback:
            return Result(error="HTTP_BIND_FAILED: plaintext listener must be loopback")
        listener = socket.socket(
            socket.AF_INET6 if address.version == 6 else socket.AF_INET
        )
        try:
            listener.bind((str(address), config.port))
        except BaseException:
            listener.close()
            raise
    except (OSError, ValueError, OverflowError):
        return Result(
            error="HTTP_BIND_FAILED: invalid or unavailable loopback listener"
        )
    app = BearerAuthMiddleware(create_gateway_app(config, verifier), verifier=verifier)
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            ws="none",
            access_log=False,
            proxy_headers=False,
            timeout_graceful_shutdown=HTTP_SERVER_SHUTDOWN_TIMEOUT_SECONDS,
        )
    )
    task = asyncio.create_task(server.serve(sockets=[listener]))
    task.add_done_callback(lambda _: listener.close())

    def shutdown() -> None:
        server.should_exit = True
        close_sessions()

    handle = HttpServerHandle(task, listener.getsockname()[1], shutdown)
    try:
        async with asyncio.timeout(HTTP_SERVER_BIND_TIMEOUT_SECONDS):
            while not server.started:
                if task.done():
                    if not task.cancelled():
                        task.exception()
                    return Result(error="HTTP_RUN_FAILED: HTTP server exited early")
                await asyncio.sleep(0.01)
        return Result(value=handle)
    except TimeoutError:
        await stop_http_server(handle)
        return Result(error="HTTP_BIND_TIMEOUT: timed out waiting for HTTP listener")
    except asyncio.CancelledError:
        await stop_http_server(handle)
        raise


async def stop_http_server(server: HttpServerHandle) -> None:
    server.request_shutdown()
    await server.task


def install_signal_handlers(stop_event: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            continue


def remove_signal_handlers() -> None:
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.remove_signal_handler(sig)
        except NotImplementedError:
            continue


async def watch_config_changes(
    *,
    config_path: Path,
    stop_event: asyncio.Event,
    reaper_sweep_interval: float | None = None,
    reaper_native_ttl: float | None = None,
) -> None:
    watcher = ConfigWatcher(
        config_path,
        prepare=partial(
            apply_reaper_overrides,
            sweep_interval_seconds=reaper_sweep_interval,
            native_idle_ttl_seconds=reaper_native_ttl,
        ),
    )
    while not stop_event.is_set():
        result = await watcher.poll()
        if result.is_err:
            print(f"warning: config reload failed: {result.error}", file=sys.stderr)
        try:
            async with asyncio.timeout(CONFIG_WATCH_POLL_SECONDS):
                await stop_event.wait()
        except TimeoutError:
            continue


async def idle_shutdown_watch(
    *, idle_timeout_seconds: float, stop_event: asyncio.Event
) -> None:
    async def on_idle_expiry() -> None:
        stop_event.set()
        print("tela: idle timeout reached, shutting down", file=sys.stderr)

    await init_idle_manager(idle_timeout_seconds, on_idle_expiry)
    try:
        await stop_event.wait()
    finally:
        await shutdown_idle_manager()


async def rollback_after_post_bind_convergence_failure(
    *, http_server: HttpServerHandle, convergence_error: str | None, owner_pid: int
) -> Result[None, str]:
    deletion = await asyncio.to_thread(delete_lockfile_if_owned, owner_pid)
    try:
        await stop_http_server(http_server)
    finally:
        await gateway_shutdown()
    error = convergence_error or "STARTUP_CONVERGENCE_FAILED"
    if deletion.error:
        error += f"; discovery cleanup failed: {deletion.error}"
    return Result(error=error)


async def await_task(task: asyncio.Task[object]) -> None:
    if not task.done():
        task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        if not task.cancelled():
            raise


def utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")

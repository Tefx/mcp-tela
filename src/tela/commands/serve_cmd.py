"""Run the grant-bound HTTP gateway and publish secret-free local discovery."""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import stat
import sys
from ipaddress import ip_address
from pathlib import Path

from pydantic import BaseModel, ConfigDict, ValidationError

from tela import __version__
from tela.core.models import Identifier, LockfileData, TelaConfig, VerifiedGrant
from tela.shell.config_loader import load_config
from tela.shell.downstream_clients import transport_log_boundary
from tela.shell.gateway import (
    GatewayStartupConfig,
    apply_reaper_overrides,
    gateway_converge_startup,
    gateway_prepare_startup,
    gateway_shutdown,
)
from tela.shell.gateway_runtime import fence_runtime_admission
from tela.shell.http_auth import GrantVerifier
from tela.shell.lockfile import delete_lockfile_if_owned, write_lockfile
from tela.shell.result import Result
from tela.shell.serve_runtime import (
    HttpServerHandle,
    idle_shutdown_watch,
    install_signal_handlers,
    launch_streamable_http_server,
    remove_signal_handlers,
    stop_http_server,
    utc_now_iso,
    watch_config_changes,
)
from tela.shell.startup_coordinator import resolve_config_path

_GRANT_POLL_SECONDS = 0.25
_MAX_GRANT_FILE_BYTES = 1024 * 1024
_GRANT_FILE_ERROR = "GRANT_SOURCE_INVALID: cannot read a valid private grant file"


class _GrantFile(BaseModel):
    """Operator-provisioned grant facts, never raw credentials."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    audience: Identifier
    grants: list[VerifiedGrant]


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate grant field")
    return fields


def _read_grants(path: Path) -> _GrantFile:
    # Atomic replacement is supported; symlinks, special files and other
    # principals' files are not grant authority.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
        ):
            raise ValueError(_GRANT_FILE_ERROR)
        raw = stream.read(_MAX_GRANT_FILE_BYTES + 1)
    if len(raw) > _MAX_GRANT_FILE_BYTES:
        raise ValueError(_GRANT_FILE_ERROR)
    data = _GrantFile.model_validate(json.loads(raw, object_pairs_hook=_unique_fields))
    ids: set[str] = set()
    digests: set[str] = set()
    for grant in data.grants:
        if (
            grant.audience != data.audience
            or re.fullmatch(r"[0-9a-f]{64}", grant.grant_digest) is None
            or grant.grant_digest in digests
            or grant.grant_id in ids
        ):
            raise ValueError(_GRANT_FILE_ERROR)
        ids.add(grant.grant_id)
        digests.add(grant.grant_digest)
    return data


class _GrantSource:
    """Publish complete grant snapshots on the server loop, outside the catalog."""

    def __init__(self, path: Path) -> None:
        try:
            # Anchor the spelling without following the credential file's symlink.
            self.path = path.expanduser().absolute()
            initial = _read_grants(self.path)
        except (OSError, RuntimeError, ValueError) as exc:
            raise ValueError(_GRANT_FILE_ERROR) from exc
        self.audience = initial.audience
        self._publish(initial)
        self.verifier = GrantVerifier(
            audience=self.audience,
            lookup=self._lookup,
            is_revoked=self._is_revoked,
        )

    def _publish(self, data: _GrantFile | None) -> None:
        grants = (
            data.grants if data is not None and data.audience == self.audience else []
        )
        self._by_digest = {grant.grant_digest: grant for grant in grants}
        self._by_id = {grant.grant_id: grant for grant in grants}

    def _lookup(self, digest: str) -> VerifiedGrant | None:
        return self._by_digest.get(digest)

    def _is_revoked(self, grant_id: str) -> bool | None:
        grant = self._by_id.get(grant_id)
        return None if grant is None else grant.revoked

    async def watch(self) -> None:
        while True:
            try:
                self._publish(await asyncio.to_thread(_read_grants, self.path))
            except (OSError, ValueError, RecursionError):
                self._publish(None)
            await asyncio.sleep(_GRANT_POLL_SECONDS)


@transport_log_boundary()
def serve_command(
    config_path: str = "tela.yaml",
    port: int = 0,
    host: str = "127.0.0.1",
    idle_timeout: int = 300,
    reaper_sweep_interval: float | None = None,
    reaper_native_ttl: float | None = None,
    *,
    grant_file: Path | None = None,
    documentation_grants: frozenset[str] = frozenset(),
) -> Result[int, str]:
    """Serve with a private JSON grant file; no Bearer is issued by the CLI."""
    if idle_timeout < 0:
        return Result(error="INVALID_IDLE_TIMEOUT: --idle-timeout must be >= 0")
    for flag, value in (
        ("reaper-sweep-interval", reaper_sweep_interval),
        ("reaper-native-ttl", reaper_native_ttl),
    ):
        if value is not None and (not math.isfinite(value) or value < 0):
            return Result(
                error=f"INVALID_REAPER_OVERRIDE: --{flag} must be finite and >= 0"
            )
    if not 0 <= port <= 65535:
        return Result(error="INVALID_PORT: --port must be in range 0..65535")
    try:
        address = ip_address("127.0.0.1" if host == "localhost" else host)
    except ValueError:
        return Result(error="HTTP_BIND_FAILED: plaintext listener must be loopback")
    if not address.is_loopback or getattr(address, "scope_id", None) is not None:
        return Result(error="HTTP_BIND_FAILED: plaintext listener must be loopback")

    resolved = resolve_config_path(config_path)
    if resolved.value is None:
        return Result(error=resolved.error)
    loaded = load_config(path=resolved.value)
    if loaded.value is None:
        return Result(error=loaded.error)
    try:
        config = apply_reaper_overrides(
            loaded.value,
            sweep_interval_seconds=reaper_sweep_interval,
            native_idle_ttl_seconds=reaper_native_ttl,
        )
    except ValidationError:
        return Result(error="INVALID_REAPER_OVERRIDE: invalid reaper policy")
    if grant_file is None:
        return Result(error="GRANT_SOURCE_REQUIRED: specify a private grant file")
    try:
        source = _GrantSource(grant_file)
    except ValueError:
        return Result(error=_GRANT_FILE_ERROR)

    result = asyncio.run(
        _run_serve_gateway(
            startup_config=GatewayStartupConfig(
                host=str(address), port=port, documentation_grants=documentation_grants
            ),
            tela_config=config,
            config_path=resolved.value,
            idle_timeout=idle_timeout,
            reaper_sweep_interval=reaper_sweep_interval,
            reaper_native_ttl=reaper_native_ttl,
            source=source,
        )
    )
    return Result(error=result.error) if result.is_err else Result(value=0)


async def _run_serve_gateway(
    *,
    startup_config: GatewayStartupConfig,
    tela_config: TelaConfig,
    config_path: Path,
    idle_timeout: int,
    reaper_sweep_interval: float | None,
    reaper_native_ttl: float | None,
    source: _GrantSource,
) -> Result[None, str]:
    prepared = await gateway_prepare_startup(tela_config)
    if prepared.is_err:
        return prepared

    stop_event = asyncio.Event()
    server: HttpServerHandle | None = None
    owner_pid = os.getpid()
    publication: asyncio.Task[Result[None, str]] | None = None
    lifetime: list[asyncio.Task[object]] = []

    async def launch() -> Result[HttpServerHandle, str]:
        # Keep ownership even if serve is cancelled after the socket starts
        # accepting but before the launcher returns its handle.
        nonlocal server
        result = await launch_streamable_http_server(
            config=startup_config, verifier=source.verifier
        )
        server = result.value
        return result

    try:
        grants = asyncio.create_task(source.watch())
        listener = asyncio.create_task(launch())
        lifetime.extend((grants, listener))
        launched = await asyncio.shield(listener)
        if (handle := launched.value) is None:
            return Result(error=launched.error)
        install_signal_handlers(stop_event)
        stopped = asyncio.create_task(stop_event.wait())
        lifetime.append(stopped)
        publication = asyncio.create_task(
            asyncio.to_thread(
                write_lockfile,
                LockfileData(
                    pid=owner_pid,
                    host=startup_config.host,
                    port=handle.bound_port,
                    started_at=utc_now_iso(),
                    config_path=str(config_path),
                    version=__version__,
                ),
            )
        )
        published = await asyncio.shield(publication)
        if published.is_err:
            return published

        converging = asyncio.create_task(gateway_converge_startup())
        lifetime.append(converging)
        done, _ = await asyncio.wait(
            {converging, stopped, handle.task, grants},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if stopped in done:
            return Result()
        if handle.task in done or grants in done:
            return Result(
                error="STARTUP_FAILED: gateway service exited during convergence"
            )
        if (converged := converging.result()).is_err:
            return converged

        watcher = asyncio.create_task(
            watch_config_changes(
                config_path=config_path,
                reaper_sweep_interval=reaper_sweep_interval,
                reaper_native_ttl=reaper_native_ttl,
                stop_event=stop_event,
            )
        )
        idle = asyncio.create_task(
            idle_shutdown_watch(
                idle_timeout_seconds=idle_timeout, stop_event=stop_event
            )
        )
        lifetime.extend((watcher, idle))
        done, _ = await asyncio.wait(
            {handle.task, stopped, watcher, idle, grants},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if stop_event.is_set():
            return Result()
        if handle.task in done:
            return Result(
                error="HTTP_RUN_FAILED: streamable HTTP server exited unexpectedly"
            )
        return Result(
            error="GATEWAY_BACKGROUND_FAILED: gateway watcher exited unexpectedly"
        )
    finally:
        fence_runtime_admission()
        stop_event.set()
        for task in lifetime:
            task.cancel()
        await asyncio.gather(*lifetime, return_exceptions=True)
        try:
            if server is not None:
                # The primary failure above must not be masked by a failed HTTP task.
                await asyncio.gather(stop_http_server(server), return_exceptions=True)
            await gateway_shutdown()
        finally:
            if publication is not None:
                published = await publication
                if published.is_ok:
                    cleanup = await asyncio.to_thread(
                        delete_lockfile_if_owned, owner_pid
                    )
                    if cleanup.is_err:
                        print("tela: gateway discovery cleanup failed", file=sys.stderr)
            if server is not None:
                remove_signal_handlers()

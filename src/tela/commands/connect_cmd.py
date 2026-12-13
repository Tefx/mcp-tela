"""Resolve data credentials and local launch authority before starting a stdio bridge."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from types import FrameType
from urllib.parse import urlsplit
from uuid import uuid4

from tela import __version__
from tela.commands.connect_bridge import BridgeEndpoint, run_bridge
from tela.commands.serve_cmd import _GrantSource
from tela.commands.stop_cmd import (
    local_gateway_url,
    probe_local_health,
    terminate_owned_gateway,
)
from tela.core.models import CredentialRole, LockfileData
from tela.shell.config_loader import load_config
from tela.shell.credential_store import (
    CredentialResolutionError,
    resolve_local_credential,
    resolve_remote_credential,
)
from tela.shell.downstream_clients import transport_log_boundary
from tela.shell.lockfile import LOCKFILE_MISSING, LOCKFILE_STALE, read_lockfile
from tela.shell.result import Result
from tela.shell.startup_coordinator import (
    discover_or_autostart,
    resolve_config_path,
    resolve_stable_runtime_cwd,
)

LOCKFILE_WAIT_TIMEOUT_SECONDS = 5.0


class _LaunchInterrupted(Exception):
    pass


@transport_log_boundary()
def connect_command(
    config_path: str = "tela.yaml",
    server: str | None = None,
    max_recovery_attempts: int = 3,
    client_kind: str | None = None,
    *,
    credential_file: Path | None = None,
    allow_local_launch: bool = False,
    grant_file: Path | None = None,
) -> Result[int, str]:
    """Bridge to an explicit HTTPS endpoint or the coordinated local gateway."""
    if max_recovery_attempts < 0:
        return Result(error="INVALID_MAX_RECOVERY_ATTEMPTS: must be >= 0")
    if credential_file is None:
        return Result(error="DATA_CREDENTIAL_REQUIRED: specify a private Bearer file")
    try:
        credential_file = credential_file.expanduser().absolute()
    except (OSError, RuntimeError):
        return Result(error="DATA_CREDENTIAL_INVALID: cannot resolve credential file")

    recover_endpoint = None
    if server is not None:
        endpoint = _remote_endpoint(server, credential_file)
    else:
        # Keep wildcard discovery for absent relative paths, but pin an
        # existing configuration before any later session-epoch recovery.
        requested = resolve_config_path(config_path, missing="wildcard")
        if requested.is_err:
            return Result(error=requested.error)
        if requested.value is not None:
            config_path = str(requested.value)

        def resolve_local(*, recovering: bool) -> Result[BridgeEndpoint, str]:
            return _local_endpoint(
                config_path=config_path,
                credential_file=credential_file,
                allow_local_launch=allow_local_launch,
                grant_file=grant_file,
                recovering=recovering,
            )

        endpoint = resolve_local(recovering=False)

        def recover_endpoint() -> Result[BridgeEndpoint, str]:
            return resolve_local(recovering=True)

    if endpoint.value is None:
        return Result(error=endpoint.error)
    bridge = run_bridge(
        endpoint=endpoint.value,
        max_recovery_attempts=max_recovery_attempts,
        recover_endpoint=recover_endpoint,
        client_id=f"client_{uuid4().hex}",
        client_kind=_resolve_client_kind(cli_client_kind=client_kind),
    )
    return Result(error=bridge.error) if bridge.is_err else Result(value=0)


def _remote_endpoint(server: str, credential_file: Path) -> Result[BridgeEndpoint, str]:
    try:
        # Preserve explicit host:port spelling as HTTPS, never plaintext.
        if "://" not in server:
            server = f"https://{server}"
            if urlsplit(server).port is None:
                return Result(
                    error="INVALID_SERVER: expected an HTTPS URL or host:port"
                )
        url, secret = resolve_remote_credential(server, credential_file)
        if url.path not in {"/", "/mcp"}:
            return Result(
                error="INVALID_SERVER: expected an HTTPS origin or its /mcp endpoint"
            )
    except ValueError:
        return Result(
            error="REMOTE_CREDENTIAL_INVALID: expected an HTTPS endpoint and private Bearer file"
        )
    return Result(
        value=BridgeEndpoint(str(url.copy_with(path="/mcp")), secret.get_secret_value())
    )


def _resolve_client_kind(*, cli_client_kind: str | None) -> str:
    for candidate in (cli_client_kind, os.environ.get("TELA_CLIENT_KIND")):
        if candidate is not None and candidate.strip():
            return candidate
    return "unknown"


def _local_endpoint(
    *,
    config_path: str,
    credential_file: Path,
    allow_local_launch: bool,
    grant_file: Path | None,
    recovering: bool,
) -> Result[BridgeEndpoint, str]:
    child: subprocess.Popen[bytes] | None = None
    launch_published = False
    interrupted = False
    previous_handlers: dict[
        int, Callable[[int, FrameType | None], object] | signal.Handlers | int | None
    ] = {}

    def handle_signal(signum: int, frame: FrameType | None) -> None:
        nonlocal interrupted
        interrupted = True
        if recovering and callable(previous := previous_handlers.get(signum)):
            previous(signum, frame)

    def check_interrupt() -> None:
        if interrupted:
            raise _LaunchInterrupted

    def observe() -> Result[LockfileData, str]:
        check_interrupt()
        if child is not None and child.poll() is not None:
            return Result(
                error="AUTOSTART_FAILED: gateway process exited before discovery"
            )
        return read_lockfile()

    def launch(canonical_config: str) -> Result[int, str]:
        nonlocal child
        check_interrupt()
        if grant_file is None:
            return Result(error="GRANT_SOURCE_REQUIRED")
        launched = _autostart_serve(config_path=canonical_config, grant_file=grant_file)
        child = launched.value
        return (
            Result(value=child.pid)
            if child is not None
            else Result(error=launched.error)
        )

    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous_handlers[sig] = signal.signal(sig, handle_signal)

        # First use read-only coordination. No health failure is passed to the
        # coordinator as filesystem absence, and reuse needs no launch authority.
        discovery = discover_or_autostart(
            config_path=config_path,
            autostart_serve=launch,
            read=observe,
            lockfile_wait_timeout_seconds=LOCKFILE_WAIT_TIMEOUT_SECONDS,
        )
        current = discovery.value
        if (
            current is None
            and discovery.error
            != "LOCAL_LAUNCH_DENIED: explicit local launch authority is required"
        ):
            return Result(error=discovery.error)
        origin = local_gateway_url(current) if current is not None else None
        if current is not None and origin is None:
            return Result(
                error="LOCAL_ENDPOINT_INVALID: expected a loopback discovery endpoint"
            )
        try:
            secret = resolve_local_credential(credential_file, endpoint=origin)
        except CredentialResolutionError:
            return Result(
                error="LOCAL_DATA_CREDENTIAL_INVALID: cannot read a valid private Bearer credential"
            )

        health = None
        if current is not None:
            probed = probe_local_health(current)
            if probed.value is None:
                return Result(error=probed.error)
            health = probed.value
            check_interrupt()
            if health.version == __version__:
                return Result(
                    value=BridgeEndpoint(
                        f"{origin}/mcp", secret.get_secret_value(), True
                    )
                )

        if not allow_local_launch:
            return Result(
                error=(
                    discovery.error
                    if current is None
                    else "GATEWAY_VERSION_MISMATCH: explicit local launch authority is required for handover"
                )
            )
        if grant_file is None:
            return Result(
                error="GRANT_SOURCE_REQUIRED: specify a private grant file for local launch"
            )
        try:
            source = _GrantSource(grant_file)
        except ValueError:
            return Result(
                error="GRANT_SOURCE_INVALID: cannot read a valid private grant file"
            )
        grant_file = source.path
        grant = source.verifier.verify(secret.get_secret_value(), CredentialRole.DATA)
        if grant is None:
            return Result(
                error="LOCAL_DATA_CREDENTIAL_DENIED: credential is not an active data grant"
            )
        replacement_path = resolve_config_path(config_path)
        if replacement_path.value is None:
            return Result(error=replacement_path.error)
        loaded = load_config(path=replacement_path.value)
        if loaded.value is None:
            return Result(error=loaded.error)
        if grant.profile_id not in loaded.value.profiles:
            return Result(
                error="LOCAL_DATA_CREDENTIAL_DENIED: data grant profile is not configured"
            )

        check_interrupt()
        if current is not None and health is not None:
            stopped = terminate_owned_gateway(current, health)
            if stopped.is_err:
                return Result(error=stopped.error)

        discovery = discover_or_autostart(
            config_path=str(replacement_path.value),
            autostart_serve=launch,
            read=observe,
            lockfile_wait_timeout_seconds=LOCKFILE_WAIT_TIMEOUT_SECONDS,
            allow_local_launch=True,
            data_credential_file=credential_file,
        )
        if discovery.value is None:
            return Result(error=discovery.error)
        launch_published = child is not None and discovery.value.pid == child.pid
        probed = probe_local_health(discovery.value)
        if probed.value is None:
            return Result(error=probed.error)
        check_interrupt()
        if probed.value.version != __version__:
            return Result(
                error="GATEWAY_VERSION_MISMATCH: replacement did not report the expected version"
            )
        origin = local_gateway_url(discovery.value)
        return Result(
            value=BridgeEndpoint(f"{origin}/mcp", secret.get_secret_value(), True)
        )
    except (KeyboardInterrupt, _LaunchInterrupted):
        return Result(error="ATTACH_INTERRUPTED: local gateway discovery interrupted")
    finally:
        try:
            if not launch_published and child is not None and child.poll() is None:
                observed = read_lockfile()
                absent = observed.error == LOCKFILE_MISSING or (
                    observed.error or ""
                ).startswith(LOCKFILE_STALE)
                other_owner = (
                    observed.value is not None and observed.value.pid != child.pid
                )
                if absent or other_owner:
                    # This exact child never became the shared gateway. Settle
                    # it rather than leaving an unpublished startup behind.
                    try:
                        child.terminate()
                        try:
                            child.wait(timeout=0.5)
                        except subprocess.TimeoutExpired:
                            child.kill()
                            child.wait(timeout=0.5)
                    except (OSError, subprocess.TimeoutExpired):
                        print(
                            "tela: unpublished gateway could not be settled",
                            file=sys.stderr,
                        )
        finally:
            for sig_num, handler in previous_handlers.items():
                signal.signal(sig_num, handler)


def _autostart_serve(
    *, config_path: str, grant_file: Path
) -> Result[subprocess.Popen[bytes], str]:
    """Launch the selected config from a stable cwd, without transferring Bearers."""
    cwd = resolve_stable_runtime_cwd()
    if cwd.value is None:
        return Result(error=f"AUTOSTART_FAILED: {cwd.error}")
    env = {
        key: value for key, value in os.environ.items() if key != "TELA_BEARER_TOKEN"
    }
    try:
        child = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "tela",
                "serve",
                "--config",
                config_path,
                "--grant-file",
                str(grant_file),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd=cwd.value,
            env=env,
            start_new_session=True,
        )
    except OSError:
        return Result(error="AUTOSTART_FAILED: could not launch gateway process")
    return Result(value=child)


def _wait_for_live_lockfile(
    timeout_seconds: float,
    expected_pid: int | None = None,
) -> Result[LockfileData, str]:
    """Read-only wait for the existing doctor caller until it adopts coordination."""
    deadline = time.monotonic() + timeout_seconds
    while True:
        result = read_lockfile()
        if result.value is not None and expected_pid in {None, result.value.pid}:
            return result
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return Result(
                error="LOCKFILE_WAIT_TIMEOUT: timed out waiting for gateway.lock"
            )
        time.sleep(min(0.1, remaining))

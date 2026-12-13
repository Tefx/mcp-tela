"""Graceful teardown shared by explicit stop and local version handover."""

from __future__ import annotations

import os
import re
import signal
import subprocess
import time
from ipaddress import ip_address

import httpx

from tela.core.models import HealthResponse, LockfileData
from tela.shell.lockfile import (
    delete_lockfile_if_owned,
    local_pid_is_stale,
    read_lockfile,
)
from tela.shell.result import Result

STOP_WAIT_TIMEOUT_SECONDS = 5.0
STOP_POLL_INTERVAL_SECONDS = 0.05
_HEALTH_TIMEOUT_SECONDS = 0.5
_MAX_HEALTH_BYTES = 4096
_VERSION = re.compile(
    r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?"
)


def local_gateway_url(discovery: LockfileData) -> str | None:
    """Convert a discovery record to a literal loopback origin, never DNS."""
    try:
        address = ip_address(
            "127.0.0.1" if discovery.host == "localhost" else discovery.host
        )
    except ValueError:
        return None
    if not address.is_loopback or not 1 <= discovery.port <= 65535:
        return None
    host = f"[{address}]" if address.version == 6 else str(address)
    return f"http://{host}:{discovery.port}"


def probe_local_health(discovery: LockfileData) -> Result[HealthResponse, str]:
    """Check process identity and reported version, not data-plane readiness."""
    origin = local_gateway_url(discovery)
    if origin is None:
        return Result(
            error="LOCAL_ENDPOINT_INVALID: expected a loopback discovery endpoint"
        )
    deadline = time.monotonic() + _HEALTH_TIMEOUT_SECONDS
    try:
        with httpx.stream(
            "GET",
            f"{origin}/health",
            timeout=_HEALTH_TIMEOUT_SECONDS,
            trust_env=False,
            follow_redirects=False,
        ) as response:
            if response.status_code in {401, 403}:
                return Result(
                    error="HEALTH_UNAUTHORIZED: gateway health probe was denied"
                )
            if response.status_code != 200:
                return Result(error="HEALTH_UNAVAILABLE: gateway health probe failed")
            body = bytearray()
            for chunk in response.iter_raw():
                body.extend(chunk)
                if len(body) > _MAX_HEALTH_BYTES or time.monotonic() >= deadline:
                    return Result(
                        error="HEALTH_INVALID: incomplete or oversized gateway health response"
                    )
            health = HealthResponse.model_validate_json(bytes(body), strict=True)
    except (httpx.HTTPError, ValueError):
        return Result(error="HEALTH_UNAVAILABLE: cannot verify gateway health")
    if (
        health.pid <= 0
        or health.pid != discovery.pid
        or _VERSION.fullmatch(health.version) is None
        or "ok" not in health.model_fields_set
    ):
        return Result(
            error="HEALTH_OWNER_MISMATCH: health does not identify the discovered gateway"
        )
    return Result(value=health)


def _owned_by_current_user(pid: int) -> bool:
    try:
        owner = subprocess.run(
            ["ps", "-p", str(pid), "-o", "uid="],
            cwd="/",
            env={"PATH": os.defpath, "LC_ALL": "C"},
            capture_output=True,
            text=True,
            timeout=_HEALTH_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return owner.returncode == 0 and owner.stdout.strip() == str(os.getuid())


def terminate_owned_gateway(
    discovery: LockfileData,
    health: HealthResponse,
) -> Result[None, str]:
    """Signal only the probed process after rechecking the discovery snapshot."""
    current = read_lockfile()
    if (
        discovery.pid in {1, os.getpid()}
        or health.pid != discovery.pid
        or current.value != discovery
        or not _owned_by_current_user(discovery.pid)
    ):
        return Result(
            error="STOP_OWNER_MISMATCH: current gateway ownership could not be confirmed"
        )
    try:
        os.kill(discovery.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    except PermissionError:
        return Result(
            error=f"STOP_PERMISSION_DENIED: cannot signal gateway pid {discovery.pid}"
        )
    except OSError:
        return Result(
            error=f"STOP_SIGNAL_ERROR: cannot signal gateway pid {discovery.pid}"
        )

    deadline = time.monotonic() + STOP_WAIT_TIMEOUT_SECONDS
    while not local_pid_is_stale(discovery.pid):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return Result(
                error=f"STOP_TIMEOUT: gateway pid {discovery.pid} did not exit"
            )
        time.sleep(min(STOP_POLL_INTERVAL_SECONDS, remaining))

    cleaned = delete_lockfile_if_owned(discovery.pid)
    return Result(error=cleaned.error)


def stop_command() -> Result[int, str]:
    """Stop the discovered gateway without trusting a lockfile PID alone."""
    discovery = read_lockfile()
    if discovery.value is None:
        return Result(
            error=f"NO_RUNNING_SERVER: {discovery.error or 'discovery unavailable'}"
        )
    health = probe_local_health(discovery.value)
    if health.value is None:
        return Result(error=health.error)
    stopped = terminate_owned_gateway(discovery.value, health.value)
    if stopped.is_err:
        return Result(error=stopped.error)
    print(f"stop confirmed: tela server pid {discovery.value.pid} exited")
    return Result(value=0)

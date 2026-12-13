"""Display cached local diagnostics, or explicitly observe the operator status."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Literal

from tela.commands.remote_state import (
    HTTP_TIMEOUT_SECONDS,
    OperatorQueryError,
    attachment_display,
    query_remote_state,
    read_local_discovery,
)
from tela.core.adr008_status import (
    classify_shared_runtime_state,
    classify_status_recoverability,
    make_status_recommendation,
)
from tela.core.classification import ClientAttachment
from tela.shell.adr008_registry_events import read_attachment_registry
from tela.shell.http_routes import OperatorStatusResponse
from tela.shell.result import Result


def status_command(
    json_output: bool = False,
    probe: bool = False,
    clients: bool = False,
    probe_timeout: float | None = None,
    *,
    credential_file: Path | None = None,
    server: str | None = None,
) -> Result[int, str]:
    """Only explicit probe performs I/O beyond local discovery/history reads."""
    if probe and clients:
        return Result(
            error="MUTUALLY_EXCLUSIVE: --probe and --clients cannot be used together"
        )
    if not probe and (
        probe_timeout is not None or server is not None or credential_file is not None
    ):
        return Result(
            error="INVALID_ARGUMENT: --probe-timeout, --server and --credential-file require --probe"
        )
    timeout = HTTP_TIMEOUT_SECONDS if probe_timeout is None else probe_timeout
    if not math.isfinite(timeout) or timeout <= 0:
        return Result(error=OperatorQueryError.INVALID_TIMEOUT)

    discovery = read_local_discovery() if server is None else None
    remote: OperatorStatusResponse | None = None
    error: OperatorQueryError | None = None
    observation: Literal["not_probed", "available", "unauthorized", "unavailable"] = (
        "not_probed"
    )
    if probe:
        queried = query_remote_state(
            credential_file=credential_file,
            server=server,
            discovery=discovery,
            timeout=timeout,
        )
        remote, error = queried.value, queried.error
        observation = error.observation if error is not None else "available"

    rows: list[ClientAttachment] | None = None
    registry_error = None
    attachment_state = "not_probed"
    if discovery is not None:
        registry = read_attachment_registry()
        registry_error = registry.error
        if registry.value is None:
            attachment_state = "unavailable"
        elif clients:
            rows = [attachment_display(att) for att in registry.value.attachments]
            attachment_state = "available" if rows else "empty"

    lockfile_status = discovery.status if discovery is not None else "not_applicable"
    owner = discovery.data if discovery is not None else None
    state = classify_shared_runtime_state(
        lockfile_present=lockfile_status != "missing",
        lockfile_stale=lockfile_status == "stale",
        probed_state=remote.state if remote is not None else None,
    )
    last_error = error or registry_error or (discovery.error if discovery else None)
    recoverability = classify_status_recoverability(state, last_error, server is None)
    if observation == "unauthorized":
        recommendation = (
            "Provide an authorized operator credential; no recovery was attempted."
        )
    elif server is not None:
        recommendation = "Inspect the remote gateway and operator access; local recovery does not apply."
    else:
        recommendation = make_status_recommendation(state, recoverability)
    runtime = {
        "state": state,
        "pid": owner.pid if owner is not None else None,
        "endpoint": discovery.endpoint if discovery is not None else None,
        "lockfile": lockfile_status,
        "degraded_reason": remote.degraded_reason if remote is not None else None,
    }
    recovery = {
        "state": recoverability,
        "last_event": "runtime_probe_succeeded"
        if remote
        else "runtime_probe_failed"
        if probe
        else None,
        "last_error": last_error,
        "recommendation": recommendation,
    }
    if json_output:
        output = remote.model_dump(mode="json") if remote is not None else {}
        output.update(
            {
                "schema_version": 1,
                "probe_performed": probe,
                "observation": observation,
                "client_attachments_state": attachment_state,
                "client_attachments": [
                    row.model_dump(mode="json") for row in rows or []
                ],
                "registry_parse_error": registry_error,
                "shared_runtime": runtime,
                "recoverability": recovery,
            }
        )
        print(json.dumps(output, indent=2))
    else:
        if not probe:
            print(
                "Status source: cached runtime state only. No active probe was performed."
            )
            print(
                "Run `tela status --probe` to verify reachability or `tela doctor --recover` for local recovery."
            )
        print(f"Observation: {observation.replace('_', ' ')}")
        print("\nShared Runtime:")
        for key, value in runtime.items():
            if value is not None:
                print(f"  {key}: {value}")
        print("\nRecoverability:")
        for key, value in recovery.items():
            if value is not None:
                print(f"  {key}: {value}")
        if clients:
            _print_attachments(rows, attachment_state)
        if remote is not None:
            print(f"\nuptime: {remote.uptime_seconds}s")
            print(f"servers: {remote.server_count}")
            print(f"active connections: {remote.active_connections}")
            print(f"profiles: {remote.profile_count}")
            print(f"in-flight work: {remote.in_flight}")
            print(
                "inventory: "
                + ", ".join(
                    f"{name}={status}" for name, status in remote.inventory.items()
                )
            )
    return Result(value=0)


def _print_attachments(rows: list[ClientAttachment] | None, state: str) -> None:
    print(f"\nClient Attachments (cached history, not live sessions): {state}")
    if not rows:
        return
    print(
        f"  {'CLIENT_ID':<12} {'KIND':<10} {'RUNTIME':<15} {'RECOVERABILITY':<15} {'DISPLAY':<15} LAST_HEARTBEAT"
    )
    for att in rows:
        print(
            f"  {att.client_id:<12} {att.client_kind:<10} {att.runtime_state.value:<15} "
            f"{att.recoverability.value:<15} {att.display_state.value:<15} {att.last_heartbeat}"
        )

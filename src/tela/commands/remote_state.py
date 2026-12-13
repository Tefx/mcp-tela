"""Passive local discovery and explicitly authorized online operator queries."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Literal, TypeVar

import httpx
from pydantic import TypeAdapter, ValidationError

from tela.commands.stop_cmd import local_gateway_url
from tela.core.classification import (
    ClientAttachment,
    Recoverability,
    classify_attachment_display_state,
)
from tela.core.models import LockfileData
from tela.shell import lockfile
from tela.shell.audit import CallAuditEntry
from tela.shell.credential_store import (
    CredentialResolutionError,
    resolve_local_credential,
    resolve_remote_credential,
)
from tela.shell.http_routes import (
    OperatorProbeSnapshot,
    OperatorStatusResponse,
    ProjectionGroup,
    ProjectionPage,
)
from tela.shell.result import Result

HTTP_TIMEOUT_SECONDS = 5.0
_MAX_OPERATOR_RESPONSE_BYTES = 64 * 1024 * 1024
_T = TypeVar("_T")


@dataclass(frozen=True)
class LocalDiscovery:
    status: Literal["present", "missing", "stale", "unavailable"]
    data: LockfileData | None
    endpoint: str | None
    error: str | None = None


def read_local_discovery() -> LocalDiscovery:
    """Read discovery and local PID facts, not network readiness or admission."""
    observed = lockfile.read_lockfile()
    if observed.value is not None:
        endpoint = local_gateway_url(observed.value)
        if endpoint is not None:
            return LocalDiscovery("present", observed.value, endpoint)
        return LocalDiscovery(
            "unavailable", observed.value, None, OperatorQueryError.INVALID_ENDPOINT
        )
    if observed.error == lockfile.LOCKFILE_MISSING:
        return LocalDiscovery("missing", None, None, observed.error)
    if (observed.error or "").startswith(lockfile.LOCKFILE_STALE):
        return LocalDiscovery("stale", None, None, observed.error)
    return LocalDiscovery("unavailable", None, None, observed.error)


def attachment_display(attachment: ClientAttachment) -> ClientAttachment:
    """Project cached history with the same display rules as the operator route."""
    stale = (
        attachment.stale_candidate or attachment.recoverability == Recoverability.STALE
    )
    display = classify_attachment_display_state(
        attachment.runtime_state,
        attachment.recoverability,
        stale,
        attachment.unknown_state,
    )
    return attachment.model_copy(
        update={"display_state": display, "stale_candidate": stale}
    )


class OperatorQueryError(StrEnum):
    NO_DISCOVERY = (
        "NO_RUNNING_SERVER: no usable local discovery; gateway status is unverified"
    )
    INVALID_ENDPOINT = (
        "OPERATOR_ENDPOINT_INVALID: expected local loopback or an explicit HTTPS origin"
    )
    CREDENTIAL_REQUIRED = (
        "OPERATOR_CREDENTIAL_REQUIRED: specify a private operator Bearer file"
    )
    CREDENTIAL_INVALID = (
        "OPERATOR_CREDENTIAL_INVALID: cannot resolve the operator Bearer or endpoint"
    )
    DENIED = "OPERATOR_UNAUTHORIZED: gateway denied operator access"
    UNAVAILABLE = (
        "OPERATOR_UNAVAILABLE: gateway did not provide the requested observation"
    )
    INVALID_RESPONSE = (
        "OPERATOR_INVALID_RESPONSE: invalid or oversized diagnostic response"
    )
    INVALID_TIMEOUT = "INVALID_ARGUMENT: probe timeout must be positive and finite"
    QUERY_REJECTED = "OPERATOR_QUERY_REJECTED: gateway rejected the query parameters"

    @property
    def observation(self) -> Literal["unauthorized", "unavailable"]:
        if self in {self.CREDENTIAL_REQUIRED, self.CREDENTIAL_INVALID, self.DENIED}:
            return "unauthorized"
        return "unavailable"


def _query_operator(
    path: str,
    schema: TypeAdapter[_T],
    *,
    credential_file: Path | None,
    server: str | None = None,
    discovery: LocalDiscovery | None = None,
    timeout: float = HTTP_TIMEOUT_SECONDS,
    params: dict[str, str] | None = None,
) -> Result[_T, OperatorQueryError]:
    if not math.isfinite(timeout) or timeout <= 0:
        return Result(error=OperatorQueryError.INVALID_TIMEOUT)
    if server is None:
        if discovery is None:
            discovery = read_local_discovery()
        if discovery.endpoint is None:
            return Result(
                error=(
                    OperatorQueryError.INVALID_ENDPOINT
                    if discovery.data is not None
                    else OperatorQueryError.NO_DISCOVERY
                )
            )
    if credential_file is None:
        return Result(error=OperatorQueryError.CREDENTIAL_REQUIRED)
    try:
        credential_file = credential_file.expanduser()
        if server is not None:
            url, secret = resolve_remote_credential(server, credential_file)
            if url.path != "/":
                return Result(error=OperatorQueryError.INVALID_ENDPOINT)
        else:
            if discovery is None or discovery.endpoint is None:
                return Result(error=OperatorQueryError.NO_DISCOVERY)
            url = httpx.URL(discovery.endpoint)
            secret = resolve_local_credential(
                credential_file, endpoint=discovery.endpoint
            )
    except (CredentialResolutionError, OSError, RuntimeError):
        return Result(error=OperatorQueryError.CREDENTIAL_INVALID)

    deadline = time.monotonic() + timeout
    try:
        with httpx.stream(
            "GET",
            url.copy_with(path=path),
            params=params,
            headers={
                "Authorization": f"Bearer {secret.get_secret_value()}",
                "Accept": "application/json",
                "Accept-Encoding": "identity",
            },
            timeout=timeout,
            trust_env=False,
            follow_redirects=False,
        ) as response:
            if response.status_code in {401, 403}:
                return Result(error=OperatorQueryError.DENIED)
            if response.status_code == 400:
                return Result(error=OperatorQueryError.QUERY_REJECTED)
            if response.status_code != 200:
                return Result(error=OperatorQueryError.UNAVAILABLE)
            if (
                response.headers.get("Content-Encoding", "identity").lower()
                != "identity"
            ):
                return Result(error=OperatorQueryError.INVALID_RESPONSE)
            body = bytearray()
            for chunk in response.iter_raw():
                if time.monotonic() >= deadline:
                    return Result(error=OperatorQueryError.UNAVAILABLE)
                if len(body) + len(chunk) > _MAX_OPERATOR_RESPONSE_BYTES:
                    return Result(error=OperatorQueryError.INVALID_RESPONSE)
                body.extend(chunk)
            if time.monotonic() >= deadline:
                return Result(error=OperatorQueryError.UNAVAILABLE)
        return Result(value=schema.validate_json(body, strict=True))
    except httpx.HTTPError:
        return Result(error=OperatorQueryError.UNAVAILABLE)
    except ValidationError:
        return Result(error=OperatorQueryError.INVALID_RESPONSE)


@dataclass(frozen=True)
class OperatorAuditPage:
    """Audit wire page; unlike `/status`, the audit route emits full call facts."""

    entries: list[CallAuditEntry]
    next_cursor: str | None
    has_more: bool


_STATUS = TypeAdapter(OperatorStatusResponse)
_PROBE = TypeAdapter(OperatorProbeSnapshot)
_CLIENTS = TypeAdapter(list[ClientAttachment])
_AUDIT = TypeAdapter(OperatorAuditPage)
_PROJECTION = TypeAdapter(ProjectionPage)


def query_remote_state(
    *,
    credential_file: Path | None = None,
    server: str | None = None,
    discovery: LocalDiscovery | None = None,
    timeout: float = HTTP_TIMEOUT_SECONDS,
) -> Result[OperatorStatusResponse, OperatorQueryError]:
    """Read `/status` with an operator credential, never a data-plane session."""
    return _query_operator(
        "/status",
        _STATUS,
        credential_file=credential_file,
        server=server,
        discovery=discovery,
        timeout=timeout,
    )


def query_operator_probe(
    *,
    credential_file: Path,
    server: str | None = None,
    discovery: LocalDiscovery | None = None,
    timeout: float = HTTP_TIMEOUT_SECONDS,
) -> Result[OperatorProbeSnapshot, OperatorQueryError]:
    """Observe lifecycle without depending on audit storage or data grants."""
    return _query_operator(
        "/operator/probe",
        _PROBE,
        credential_file=credential_file,
        server=server,
        discovery=discovery,
        timeout=timeout,
        params={"timeout_seconds": str(timeout)},
    )


def query_operator_clients(
    *,
    credential_file: Path,
    server: str | None = None,
) -> Result[list[ClientAttachment], OperatorQueryError]:
    """Read gateway-host attachment history, separate from live sessions."""
    return _query_operator(
        "/operator/clients", _CLIENTS, credential_file=credential_file, server=server
    )


def query_operator_audit(
    *,
    credential_file: Path,
    server: str | None = None,
    cursor: str | None = None,
    limit: int | None = None,
    since: str | None = None,
    window: Literal["recent"] | None = None,
) -> Result[OperatorAuditPage, OperatorQueryError]:
    """Read a forward page by default, or the explicit recent window."""
    params = {
        key: str(value)
        for key, value in {
            "cursor": cursor,
            "limit": limit,
            "since": since,
            "window": window,
        }.items()
        if value is not None
    }
    return _query_operator(
        "/operator/audit",
        _AUDIT,
        credential_file=credential_file,
        server=server,
        params=params,
    )


def query_operator_projection(
    *,
    credential_file: Path,
    server: str | None = None,
    group_by: ProjectionGroup = "profile",
    profile_id: str | None = None,
    provider_id: str | None = None,
    family: str | None = None,
    tool_name: str | None = None,
    cursor: str | None = None,
    limit: int = 50,
) -> Result[ProjectionPage, OperatorQueryError]:
    """Read final projection measurements (UTF-8 bytes, not tokens)."""
    params = {
        key: str(value)
        for key, value in {
            "group_by": group_by,
            "profile_id": profile_id,
            "provider_id": provider_id,
            "family": family,
            "tool_name": tool_name,
            "cursor": cursor,
            "limit": limit,
        }.items()
        if value is not None
    }
    return _query_operator(
        "/operator/projection",
        _PROJECTION,
        credential_file=credential_file,
        server=server,
        params=params,
    )

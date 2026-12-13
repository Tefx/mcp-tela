"""Trusted grant verification and pre-SDK HTTP admission."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from hashlib import sha256
import hmac
import json

from starlette.types import ASGIApp, Receive, Scope, Send

from tela.core.bearer import (
    extract_bearer_from_header_value,
    grant_is_active,
    is_bearer_token,
    session_matches_grant,
)
from tela.core.errors import ADMISSION_REJECTED_WARMING, AUTH_INVALID_TOKEN
from tela.core.models import ConnectionContext, CredentialRole, VerifiedGrant
from tela.shell.gateway_lifecycle import get_lifecycle_status_facts
from tela.shell.mcp_admission_contract import McpAdmissionTransient503
from tela.shell.result import Result

AUTH_ERROR = f"{AUTH_INVALID_TOKEN}: bearer token validation failed"
_AUTH_ERROR_BODY = json.dumps({"error": AUTH_ERROR}).encode("utf-8")
_GRANT_SCOPE_KEY = "tela.verified_grant"

_MCP_WARMING_ERROR_PAYLOAD: McpAdmissionTransient503 = {
    "error": f"{ADMISSION_REJECTED_WARMING}: gateway not ready for MCP admission",
    "code": ADMISSION_REJECTED_WARMING,
    "transient": True,
    "retry": {
        "authorized": True,
        "basis": "gateway_signal",
        "expectation": "bounded",
    },
    "gateway_state": "warming",
}
_MCP_WARMING_ERROR_BODY = json.dumps(_MCP_WARMING_ERROR_PAYLOAD).encode("utf-8")


def validate_bearer_token(request_token: str, expected_token: str) -> Result[None, str]:
    """Legacy primitive for the not-yet-migrated gateway and route callers."""
    if (
        is_bearer_token(request_token)
        and is_bearer_token(expected_token)
        and hmac.compare_digest(request_token, expected_token)
    ):
        return Result(value=None)
    return Result(error=AUTH_ERROR)


def _is_authorization_header(name: bytes) -> bool:
    return name.lower() == b"authorization"


def _without_authorization(headers: Iterable[tuple[bytes, bytes]]) -> list[tuple[bytes, bytes]]:
    return [(name, value) for name, value in headers if not _is_authorization_header(name)]


def extract_unique_bearer(headers: Iterable[tuple[bytes, bytes]]) -> str | None:
    """Reject repeated fields even if identical or one is malformed."""
    value: bytes | None = None
    for name, candidate in headers:
        if _is_authorization_header(name):
            if value is not None:
                return None
            value = candidate
    return None if value is None else extract_bearer_from_header_value(value.decode("latin-1"))


def _utc_now() -> datetime:
    return datetime.now(UTC)


class GrantVerifier:
    """Resolve an opaque credential against external, trusted grant authority.

    ``lookup`` receives the hex SHA-256 digest, never the Bearer. The source
    owns unique, non-recycled grant IDs and one record per digest. ``is_revoked``
    receives that ID and must consult the live revocation authority, not a
    catalog snapshot. Both callbacks must be non-blocking (e.g. in-memory views
    maintained by the operator); errors or unknown revocation status deny.
    """

    def __init__(
        self,
        *,
        audience: str,
        lookup: Callable[[str], VerifiedGrant | None],
        is_revoked: Callable[[str], bool | None],
        now: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._audience = audience
        self._lookup = lookup
        self._is_revoked = is_revoked
        self._now = now

    def verify(
        self,
        token: str,
        role: CredentialRole,
        *,
        connection: ConnectionContext | None = None,
    ) -> VerifiedGrant | None:
        """Verify ingress, optionally requiring an existing session's full binding."""
        if not is_bearer_token(token):
            return None
        digest = sha256(token.encode("ascii")).hexdigest()
        grant = self._resolve(digest, role)
        if grant is not None and (connection is None or session_matches_grant(connection, grant)):
            return grant
        return None

    def revalidate_session(self, connection: ConnectionContext) -> VerifiedGrant | None:
        """Recheck a data session at dispatch or on an already-open stream.

        This takes only the stored binding, so runtime need not retain the raw
        Bearer. The runtime owns dispatch, expiry timers, and stream teardown.
        """
        if connection.grant_digest is None:
            return None
        grant = self._resolve(connection.grant_digest, CredentialRole.DATA)
        if grant is not None and session_matches_grant(connection, grant):
            return grant
        return None

    def _resolve(self, digest: str, role: CredentialRole) -> VerifiedGrant | None:
        try:
            grant = self._lookup(digest)
            if (
                grant is not None
                and grant.grant_digest == digest
                and grant.audience == self._audience
                and grant.role is role
                and self._is_revoked(grant.grant_id) is False
                and grant_is_active(grant, now=self._now(), revoked=False)
            ):
                # Do not let a caller mutate the trusted resolver's record.
                return grant.model_copy()
        except Exception:
            # Resolver failures are auth failures; never expose backend diagnostics.
            return None
        return None


def get_verified_grant(scope: Scope) -> VerifiedGrant | None:
    """Read the verified facts attached by the grant middleware, not client data."""
    grant = scope.get(_GRANT_SCOPE_KEY)
    return grant if isinstance(grant, VerifiedGrant) else None


def _route_role(path: str) -> CredentialRole | None:
    if path == "/mcp":
        return CredentialRole.DATA
    if path == "/status" or path.startswith("/operator/"):
        return CredentialRole.OPERATOR
    return None


async def _send_json(send: Send, status: int, body: bytes) -> None:
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode("ascii")),
        ],
    })
    await send({"type": "http.response.body", "body": body})


class BearerAuthMiddleware:
    """Admit verified grants before SDK handling; preserve the warming signal.

    ``get_expected_token`` is only for the existing Phase 2 launcher call site.
    It cannot be configured with, or used as a fallback for, a grant verifier.
    """

    def __init__(
        self,
        app: ASGIApp,
        get_expected_token: Callable[[], str | None] | None = None,
        *,
        verifier: GrantVerifier | None = None,
    ) -> None:
        if (get_expected_token is None) == (verifier is None):
            raise ValueError("configure exactly one HTTP authentication source")
        self.app = app
        self._get_expected_token = get_expected_token
        self._verifier = verifier

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope["path"]
        root_path = scope.get("root_path", "")
        if root_path and (path == root_path or path.startswith(root_path + "/")):
            path = path[len(root_path):]
        method = scope["method"]
        headers: list[tuple[bytes, bytes]] = scope.get("headers", [])
        if method == "GET" and path == "/health":
            if self._verifier is not None:
                scope = {**scope, "headers": _without_authorization(headers)}
            await self.app(scope, receive, send)
            return

        token = extract_unique_bearer(headers)
        if token is None:
            await _send_json(send, 401, _AUTH_ERROR_BODY)
            return

        if self._verifier is not None:
            role = _route_role(path)
            grant = None if role is None else self._verifier.verify(token, role)
            if grant is None:
                await _send_json(send, 401, _AUTH_ERROR_BODY)
                return
            scope = {
                **scope,
                _GRANT_SCOPE_KEY: grant,
                "headers": _without_authorization(headers),
            }
        else:
            expected = None if self._get_expected_token is None else self._get_expected_token()
            if expected is None or validate_bearer_token(token, expected).is_err:
                await _send_json(send, 401, _AUTH_ERROR_BODY)
                return

        if method == "POST" and path == "/mcp":
            lifecycle = get_lifecycle_status_facts().value
            if lifecycle is not None and lifecycle.state == "warming":
                await _send_json(send, 503, _MCP_WARMING_ERROR_BODY)
                return

        await self.app(scope, receive, send)

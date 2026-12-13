"""Exercise the grant boundary before SDK admission (no gateway startup)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import NamedTuple

import httpx
import pytest
from starlette.requests import Request
from starlette.types import Receive, Scope, Send

from tela.core.models import CredentialRole, TelaConfig, VerifiedGrant
from tela.shell import gateway_runtime
from tela.shell.gateway_http_auth import extract_bearer_token
from tela.shell.http_auth import (
    BearerAuthMiddleware,
    GrantVerifier,
    get_verified_grant,
    validate_bearer_token,
)

_NOW = datetime(2026, 1, 1, tzinfo=UTC)
_DATA = "data-secret"
_OPERATOR = "operator-secret"
_AUTH_ERROR = {"error": "AUTH_INVALID_TOKEN: bearer token validation failed"}


class AuthFixture(NamedTuple):
    middleware: BearerAuthMiddleware
    admitted: list[tuple[VerifiedGrant | None, list[tuple[bytes, bytes]]]]
    grants: dict[str, VerifiedGrant]


@pytest.fixture
def auth() -> Iterator[AuthFixture]:
    admitted: list[tuple[VerifiedGrant | None, list[tuple[bytes, bytes]]]] = []

    async def downstream(scope: Scope, receive: Receive, send: Send) -> None:
        admitted.append((get_verified_grant(scope), scope.get("headers", [])))
        if scope["type"] == "http":
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

    grants = {}
    for token, role in [(_DATA, CredentialRole.DATA), (_OPERATOR, CredentialRole.OPERATOR)]:
        digest = sha256(token.encode()).hexdigest()
        grants[digest] = VerifiedGrant(
            grant_id=role.value,
            grant_digest=digest,
            subject="alice",
            audience="gateway",
            role=role,
            profile_id="work" if role is CredentialRole.DATA else None,
            expires_at=_NOW + timedelta(minutes=1),
        )
    verifier = GrantVerifier(
        audience="gateway", lookup=grants.get, is_revoked=lambda _: False, now=lambda: _NOW,
    )
    saved = gateway_runtime.get_runtime_status_snapshot().value
    assert saved is not None
    gateway_runtime.set_runtime_config(TelaConfig())
    gateway_runtime.set_runtime_running(True)
    try:
        yield AuthFixture(BearerAuthMiddleware(downstream, verifier=verifier), admitted, grants)
    finally:
        gateway_runtime.set_runtime_running(saved.running)
        gateway_runtime.set_runtime_config(saved.config)


def test_legacy_route_validation_is_explicit() -> None:
    assert validate_bearer_token(_DATA, _DATA).is_ok
    assert validate_bearer_token(_OPERATOR, _DATA).is_err
    assert validate_bearer_token("nön-ascii", _DATA).is_err


def test_middleware_rejects_missing_or_competing_sources(auth: AuthFixture) -> None:
    verifier = GrantVerifier(audience="gateway", lookup=auth.grants.get, is_revoked=lambda _: False)
    with pytest.raises(ValueError, match="exactly one"):
        BearerAuthMiddleware(auth.middleware)
    with pytest.raises(ValueError, match="exactly one"):
        BearerAuthMiddleware(auth.middleware, get_expected_token=lambda: _DATA, verifier=verifier)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("method", "path", "token", "status"),
    [
        ("GET", "/health", None, 200),
        ("POST", "/health", _DATA, 401),
        ("POST", "/health", _OPERATOR, 401),
        *((method, "/mcp", _DATA, 200) for method in ("POST", "GET", "DELETE")),
        *((method, "/mcp", _OPERATOR, 401) for method in ("POST", "GET", "DELETE")),
        *((method, "/mcp", None, 401) for method in ("POST", "GET", "DELETE")),
        ("GET", "/status", _OPERATOR, 200),
        ("GET", "/operator/probe", _OPERATOR, 200),
        ("GET", "/status", _DATA, 401),
        ("GET", "/operator/probe", _DATA, 401),
        ("GET", "/status", None, 401),
        ("GET", "/operator-extra", _OPERATOR, 401),
    ],
)
async def test_role_matrix(
    auth: AuthFixture, method: str, path: str, token: str | None, status: int
) -> None:
    headers = {} if token is None else {"authorization": f"Bearer {token}"}
    headers["x-trace"] = "kept"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth.middleware), base_url="http://test",
    ) as client:
        response = await client.request(method, path, headers=headers)
    assert response.status_code == status
    if status == 401:
        assert response.json() == _AUTH_ERROR
        assert auth.admitted == []
    else:
        [(grant, forwarded)] = auth.admitted
        assert (b"x-trace", b"kept") in forwarded
        assert all(name.lower() != b"authorization" for name, _ in forwarded)
        assert grant == (None if token is None else auth.grants[sha256(token.encode()).hexdigest()])


@pytest.mark.anyio
@pytest.mark.parametrize(
    "values",
    [
        [], [b""], [b"Token data-secret"], [b"Basic YQ=="], [b"Bearer "],
        [b"Bearersecret"], [b"Bearer\tdata-secret"],
        [b"Bearer data-\xff"], [b"Bearer data-secret, Bearer operator-secret"],
        [b"Bearer data-secret", b"Bearer data-secret"],
        [b"Bearer data-secret", b"Bearer operator-secret"],
        [b"", b"Bearer data-secret"], [b"Bearer data-secret", b""],
    ],
)
async def test_rejects_malformed_or_ambiguous_headers(
    auth: AuthFixture, values: list[bytes], caplog: pytest.LogCaptureFixture,
) -> None:
    headers = [(b"Authorization", value) for value in values]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth.middleware), base_url="http://test",
    ) as client:
        response = await client.post(
            "/mcp", headers=headers,
            json={"params": {"clientInfo": {"grant_id": "data", "profile_id": "work"}}},
        )
    assert response.status_code == 401
    assert response.json() == _AUTH_ERROR
    assert auth.admitted == []
    for secret in (_DATA, _OPERATOR):
        assert secret not in response.text
        assert secret not in caplog.text
    # The separate in-repo route adapter must make the same decision over raw fields.
    assert extract_bearer_token(Request({"type": "http", "headers": headers})).is_err


@pytest.mark.anyio
async def test_unknown_bearer_cannot_use_client_info_claims(auth: AuthFixture) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth.middleware), base_url="http://test",
    ) as client:
        response = await client.post(
            "/mcp", headers={"authorization": "Bearer unknown-secret"},
            json={"params": {"clientInfo": {"grant_id": "data", "profile_id": "work"}}},
        )
    assert response.status_code == 401
    assert response.json() == _AUTH_ERROR
    assert auth.admitted == []


@pytest.mark.anyio
@pytest.mark.parametrize("scheme", ["Bearer", "bearer", "BEARER"])
async def test_valid_scheme_is_case_insensitive(auth: AuthFixture, scheme: str) -> None:
    headers = [(b"authorization", f"{scheme} {_DATA}".encode())]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth.middleware), base_url="http://test",
    ) as client:
        response = await client.get("/mcp", headers=headers)
    assert response.status_code == 200
    assert extract_bearer_token(Request({"type": "http", "headers": headers})).value == _DATA


@pytest.mark.anyio
async def test_mount_prefix_does_not_change_the_credential_role(auth: AuthFixture) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth.middleware, root_path="/operator"),
        base_url="http://test",
    ) as client:
        assert (await client.get(
            "/operator/mcp", headers={"authorization": f"Bearer {_OPERATOR}"},
        )).status_code == 401
        assert (await client.get(
            "/operator/mcp", headers={"authorization": f"Bearer {_DATA}"},
        )).status_code == 200
        assert (await client.get(
            "/operator/health", headers={"authorization": f"Bearer {_DATA}"},
        )).status_code == 200
    [data, health] = auth.admitted
    assert data[0] is not None and data[0].role is CredentialRole.DATA
    assert health[0] is None
    assert all(name != b"authorization" for _, headers in auth.admitted for name, _ in headers)


@pytest.mark.anyio
async def test_mcp_warming_is_only_signaled_after_auth(auth: AuthFixture) -> None:
    gateway_runtime.set_runtime_running(False)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth.middleware), base_url="http://test",
    ) as client:
        denied = await client.post("/mcp", headers={"authorization": f"Bearer {_OPERATOR}"})
        warming = await client.post("/mcp", headers={"authorization": f"Bearer {_DATA}"})
        assert denied.status_code == 401
        assert denied.json() == _AUTH_ERROR
        assert warming.status_code == 503
        assert warming.json() == {
            "error": "ADMISSION_REJECTED_WARMING: gateway not ready for MCP admission",
            "code": "ADMISSION_REJECTED_WARMING",
            "transient": True,
            "retry": {"authorized": True, "basis": "gateway_signal", "expectation": "bounded"},
            "gateway_state": "warming",
        }
        assert auth.admitted == []
        gateway_runtime.set_runtime_running(True)
        ready = await client.post("/mcp", headers={"authorization": f"Bearer {_DATA}"})
        assert ready.status_code == 200
    assert len(auth.admitted) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("reason", ["expired", "revoked"])
async def test_mcp_methods_deny_inactive_grants_before_admission(auth: AuthFixture, reason: str) -> None:
    digest = sha256(_DATA.encode()).hexdigest()
    changes = {"expires_at": _NOW} if reason == "expired" else {"revoked": True}
    auth.grants[digest] = VerifiedGrant.model_validate({**auth.grants[digest].model_dump(), **changes})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth.middleware), base_url="http://test",
    ) as client:
        for method in ("POST", "GET", "DELETE"):
            response = await client.request(method, "/mcp", headers={"authorization": f"Bearer {_DATA}"})
            assert response.status_code == 401
            assert response.json() == _AUTH_ERROR
    assert auth.admitted == []


@pytest.mark.anyio
async def test_non_http_scope_passes_through(auth: AuthFixture) -> None:
    async def receive() -> dict[str, str]:
        raise AssertionError("receive not used")

    async def send(message: dict[str, object]) -> None:
        raise AssertionError("send not used")

    await auth.middleware({"type": "lifespan"}, receive, send)
    assert auth.admitted == [(None, [])]

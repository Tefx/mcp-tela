"""Exercise the grant boundary before SDK admission (no gateway startup)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone
from hashlib import sha256
from typing import NamedTuple

import httpx
import pytest
from hypothesis import example, given, strategies as st
from starlette.requests import Request
from starlette.types import Receive, Scope, Send

from tela.core.bearer import bind_connection
from tela.core.models import CredentialRole, ServerConfig, TelaConfig, VerifiedGrant
from tela.shell import downstream, gateway_runtime
from tela.shell.gateway_http_auth import extract_bearer_token
from tela.shell.http_auth import (
    BearerAuthMiddleware,
    GrantVerifier,
    get_verified_grant,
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
def auth(request: pytest.FixtureRequest) -> Iterator[AuthFixture]:
    admitted: list[tuple[VerifiedGrant | None, list[tuple[bytes, bytes]]]] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        admitted.append((get_verified_grant(scope), scope.get("headers", [])))
        if scope["type"] == "http":
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

    grants = {}
    for token, role in [
        (_DATA, CredentialRole.DATA),
        (_OPERATOR, CredentialRole.OPERATOR),
    ]:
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
        audience="gateway",
        lookup=grants.get,
        is_revoked=lambda _: False,
        now=lambda: _NOW,
    )
    warming = getattr(request, "param", "ready") == "warming"
    config = TelaConfig(
        servers={"srv": ServerConfig(name="srv", command="unused")} if warming else {}
    )
    downstream.begin_downstream_startup_tracking(set(config.servers))
    try:
        gateway_runtime.publish_runtime_startup(config, started_at=1.0)
        if not warming:
            gateway_runtime.finish_runtime_startup()
        yield AuthFixture(
            BearerAuthMiddleware(app, verifier=verifier), admitted, grants
        )
    finally:
        gateway_runtime.fence_runtime_admission()
        downstream.begin_downstream_startup_tracking(set())
        gateway_runtime.set_runtime_config(None)


def test_grant_verifier_requires_a_valid_data_bearer(auth: AuthFixture) -> None:
    verifier = GrantVerifier(
        audience="gateway",
        lookup=auth.grants.get,
        is_revoked=lambda _: False,
        now=lambda: _NOW,
    )
    assert verifier.verify(_DATA, CredentialRole.DATA) is not None
    assert verifier.verify(_OPERATOR, CredentialRole.DATA) is None
    assert verifier.verify("nön-ascii", CredentialRole.DATA) is None


def test_middleware_rejects_missing_or_competing_sources(auth: AuthFixture) -> None:
    verifier = GrantVerifier(
        audience="gateway", lookup=auth.grants.get, is_revoked=lambda _: False
    )
    with pytest.raises(TypeError, match="verifier"):
        BearerAuthMiddleware(auth.middleware)
    with pytest.raises(TypeError, match="get_expected_token"):
        BearerAuthMiddleware(
            auth.middleware, get_expected_token=lambda: _DATA, verifier=verifier
        )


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
        transport=httpx.ASGITransport(app=auth.middleware),
        base_url="http://test",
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
        assert grant == (
            None if token is None else auth.grants[sha256(token.encode()).hexdigest()]
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "values",
    [
        [],
        [b""],
        [b"Token data-secret"],
        [b"Basic YQ=="],
        [b"Bearer "],
        [b"Bearersecret"],
        [b"Bearer\tdata-secret"],
        [b"Bearer data-\xff"],
        [b"Bearer data-secret, Bearer operator-secret"],
        [b"Bearer data-secret", b"Bearer data-secret"],
        [b"Bearer data-secret", b"Bearer operator-secret"],
        [b"", b"Bearer data-secret"],
        [b"Bearer data-secret", b""],
    ],
)
async def test_rejects_malformed_or_ambiguous_headers(
    auth: AuthFixture,
    values: list[bytes],
    caplog: pytest.LogCaptureFixture,
) -> None:
    headers = [(b"Authorization", value) for value in values]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth.middleware),
        base_url="http://test",
    ) as client:
        response = await client.post(
            "/mcp",
            headers=headers,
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
@pytest.mark.parametrize("token", [_DATA, "unknown-secret"])
async def test_only_the_verified_bearer_supplies_profile_authority(
    auth: AuthFixture,
    token: str,
) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth.middleware),
        base_url="http://test",
    ) as client:
        response = await client.post(
            "/mcp",
            headers={"authorization": f"Bearer {token}"},
            json={
                "params": {"clientInfo": {"grant_id": "data", "profile_id": "other"}}
            },
        )
    if token == _DATA:
        assert response.status_code == 200
        [(grant, _)] = auth.admitted
        assert grant is not None and grant.profile_id == "work"
    else:
        assert response.status_code == 401
        assert response.json() == _AUTH_ERROR
        assert auth.admitted == []


@pytest.mark.anyio
@pytest.mark.parametrize("scheme", ["Bearer", "bearer", "BEARER"])
async def test_valid_scheme_is_case_insensitive(auth: AuthFixture, scheme: str) -> None:
    headers = [(b"authorization", f"{scheme} {_DATA}".encode())]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth.middleware),
        base_url="http://test",
    ) as client:
        response = await client.get("/mcp", headers=headers)
    assert response.status_code == 200
    assert (
        extract_bearer_token(Request({"type": "http", "headers": headers})).value
        == _DATA
    )


@pytest.mark.anyio
async def test_mount_prefix_does_not_change_the_credential_role(
    auth: AuthFixture,
) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth.middleware, root_path="/operator"),
        base_url="http://test",
    ) as client:
        assert (
            await client.get(
                "/operator/mcp",
                headers={"authorization": f"Bearer {_OPERATOR}"},
            )
        ).status_code == 401
        assert (
            await client.get(
                "/operator/mcp",
                headers={"authorization": f"Bearer {_DATA}"},
            )
        ).status_code == 200
        assert (
            await client.get(
                "/operator/health",
                headers={"authorization": f"Bearer {_DATA}"},
            )
        ).status_code == 200
    [data, health] = auth.admitted
    assert data[0] is not None and data[0].role is CredentialRole.DATA
    assert health[0] is None
    assert all(
        name != b"authorization" for _, headers in auth.admitted for name, _ in headers
    )


@pytest.mark.anyio
@pytest.mark.parametrize("auth", ["warming"], indirect=True)
async def test_mcp_warming_is_only_signaled_after_auth(auth: AuthFixture) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth.middleware),
        base_url="http://test",
    ) as client:
        denied = await client.post(
            "/mcp", headers={"authorization": f"Bearer {_OPERATOR}"}
        )
        warming = await client.post(
            "/mcp", headers={"authorization": f"Bearer {_DATA}"}
        )
        assert denied.status_code == 401
        assert denied.json() == _AUTH_ERROR
        assert warming.status_code == 503
        assert warming.json() == {
            "error": "ADMISSION_REJECTED_WARMING: gateway not ready for MCP admission",
            "code": "ADMISSION_REJECTED_WARMING",
            "transient": True,
            "retry": {
                "authorized": True,
                "basis": "gateway_signal",
                "expectation": "bounded",
            },
            "gateway_state": "warming",
        }
        assert auth.admitted == []
        gateway_runtime.set_runtime_config(TelaConfig())
        downstream.begin_downstream_startup_tracking(set())
        gateway_runtime.finish_runtime_startup()
        ready = await client.post("/mcp", headers={"authorization": f"Bearer {_DATA}"})
        assert ready.status_code == 200
    assert len(auth.admitted) == 1


# Inherit the old token expiry boundary at the trusted-grant seam. Check
# ingress and an already-bound session against the same advancing clock.
@given(
    lifetime_us=st.integers(min_value=1, max_value=60_000_000),
    delta_us=st.integers(min_value=-60_000_000, max_value=60_000_000),
    offset_minutes=st.integers(min_value=-12 * 60, max_value=14 * 60),
)
@example(lifetime_us=1, delta_us=-1, offset_minutes=-300)
@example(lifetime_us=1, delta_us=0, offset_minutes=330)
@example(lifetime_us=1, delta_us=1, offset_minutes=0)
def test_grant_expiry_is_exclusive_at_ingress_and_session_revalidation(
    lifetime_us: int,
    delta_us: int,
    offset_minutes: int,
) -> None:
    expiry = _NOW + timedelta(microseconds=lifetime_us)
    local_zone = timezone(timedelta(minutes=offset_minutes))
    grant = VerifiedGrant(
        grant_id="grant-1",
        grant_digest=sha256(_DATA.encode()).hexdigest(),
        subject="alice",
        audience="gateway",
        role=CredentialRole.DATA,
        profile_id="work",
        expires_at=expiry.astimezone(local_zone),
    )
    now = _NOW
    verifier = GrantVerifier(
        audience="gateway",
        lookup={grant.grant_digest: grant}.get,
        is_revoked=lambda _: False,
        now=lambda: now,
    )
    admitted = verifier.verify(_DATA, CredentialRole.DATA)
    assert admitted is not None and admitted == grant
    connection = bind_connection(admitted, connection_id="session-1", now=now)
    assert connection is not None
    assert connection.profile_id == grant.profile_id
    assert connection.grant_expires_at == expiry

    now = expiry + timedelta(microseconds=delta_us)
    expected = grant if delta_us < 0 else None
    assert verifier.verify(_DATA, CredentialRole.DATA) == expected
    assert verifier.revalidate_session(connection) == expected


@pytest.mark.anyio
@pytest.mark.parametrize("reason", ["expired", "revoked"])
async def test_mcp_methods_deny_inactive_grants_before_admission(
    auth: AuthFixture, reason: str
) -> None:
    digest = sha256(_DATA.encode()).hexdigest()
    changes = {"expires_at": _NOW} if reason == "expired" else {"revoked": True}
    auth.grants[digest] = VerifiedGrant.model_validate(
        {**auth.grants[digest].model_dump(), **changes}
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth.middleware),
        base_url="http://test",
    ) as client:
        for method in ("POST", "GET", "DELETE"):
            response = await client.request(
                method, "/mcp", headers={"authorization": f"Bearer {_DATA}"}
            )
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

"""Legacy initialize fields cannot replace or widen Bearer grant authority.

Provider/profile introspection tools and snake-case-only built-in projections
are retired. Wire name validation is covered by the real provider/prefix tests.
"""

from datetime import UTC, datetime, timedelta
from hashlib import sha256

import pytest
from mcp import types
from starlette.testclient import TestClient

from tela.core.models import ProfileConfig, TelaConfig, VerifiedGrant
from tela.shell import gateway_runtime as runtime
from tela.shell.gateway import GatewayStartupConfig, create_gateway_app
from tela.shell.http_auth import BearerAuthMiddleware, GrantVerifier


@pytest.mark.parametrize(
    "claims",
    [
        {"profile_id": "ops", "profile_name": "ops"},
        {"tools_profile": "ops", "capability_token": {"profile_id": "ops"}},
        {"persona_id": "ops", "instance_id": "ops", "x_trace": "untrusted"},
    ],
)
def test_initialize_hints_never_grant_authority(claims):
    now = datetime.now(UTC)
    grants = {}
    for name, profile in (("data", "dev"), ("operator", None)):
        digest = sha256(name.encode()).hexdigest()
        grants[digest] = VerifiedGrant(
            grant_id=name,
            grant_digest=digest,
            subject="alice",
            audience="local",
            role="data" if profile else "operator",
            profile_id=profile,
            expires_at=now + timedelta(minutes=1),
        )
    verifier = GrantVerifier(
        audience="local", lookup=grants.get, is_revoked=lambda _: False
    )
    app = BearerAuthMiddleware(
        create_gateway_app(GatewayStartupConfig(), verifier),
        verifier=verifier,
    )
    message = {
        "jsonrpc": "2.0",
        "method": "initialize",
        "id": 1,
        "params": {
            "protocolVersion": types.LATEST_PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "fixture", "version": "1", **claims},
        },
    }
    try:
        runtime.publish_runtime_startup(
            TelaConfig(
                profiles={name: ProfileConfig(name=name) for name in ("dev", "ops")}
            ),
            started_at=1.0,
        )
        runtime.finish_runtime_startup()
        with TestClient(
            app,
            base_url="http://localhost",
            headers={"Accept": "application/json, text/event-stream"},
        ) as client:
            for headers in ({}, {"Authorization": "Bearer operator"}):
                rejected = client.post("/mcp", json=message, headers=headers)
                assert rejected.status_code == 401
                assert "mcp-session-id" not in rejected.headers
            assert not runtime.get_runtime_connections_snapshot()
            initialized = client.post(
                "/mcp", json=message, headers={"Authorization": "Bearer data"}
            )
            assert initialized.status_code == 200, initialized.text
            session_id = initialized.headers["mcp-session-id"]
            (session,) = runtime.get_runtime_connections_snapshot()
            assert (session.connection_id, session.profile_id, session.grant_id) == (
                session_id,
                "dev",
                "data",
            )
            assert (
                client.delete(
                    "/mcp",
                    headers={
                        "Authorization": "Bearer data",
                        "Mcp-Session-Id": session_id,
                    },
                ).status_code
                == 200
            )
    finally:
        runtime.fence_runtime_admission()
        runtime.set_runtime_config(None)
        runtime.clear_runtime_connections()

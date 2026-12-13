"""Shared teardown removes the MCP registration, not unsettled work."""

from datetime import UTC, datetime, timedelta

import pytest

from tela.core.models import ConnectionContext, CredentialRole, VerifiedGrant
from tela.shell.connection_lifecycle import cleanup_connection_by_id, dispatch_work
from tela.shell.gateway_runtime import (
    add_runtime_connection,
    capture_session,
    clear_runtime_connections,
    get_captured_session,
)
from tela.shell.http_auth import GrantVerifier
from tela.shell.idle_shutdown import in_flight_count


class _Session:
    async def send_tool_list_changed(self) -> None:
        pass

    async def send_resource_list_changed(self) -> None:
        pass


def test_cleanup_idempotence_and_work_settlement():
    now = datetime.now(UTC)
    grant = VerifiedGrant(
        grant_id="test",
        grant_digest="digest",
        subject="alice",
        audience="gateway",
        role=CredentialRole.DATA,
        profile_id="work",
        expires_at=now + timedelta(minutes=1),
    )
    verifier = GrantVerifier(
        audience="gateway", lookup=lambda _: grant, is_revoked=lambda _: False
    )
    add_runtime_connection(
        ConnectionContext(
            connection_id="conn_test",
            profile_id="work",
            connected_at=now.isoformat(),
            grant_id=grant.grant_id,
            grant_digest=grant.grant_digest,
            subject=grant.subject,
            audience=grant.audience,
            grant_expires_at=grant.expires_at,
        )
    )
    try:
        captured = capture_session(
            "conn_test", _Session(), verifier=verifier, on_gap=lambda: None
        )
        assert captured.is_ok, captured.error
        with pytest.raises(RuntimeError, match="effect outcome unknown"):
            with dispatch_work("conn_test"):
                with dispatch_work("conn_test"):
                    assert in_flight_count("conn_test") == 2
                assert in_flight_count("conn_test") == 1
                assert cleanup_connection_by_id("conn_test") is True
                assert cleanup_connection_by_id("conn_test") is False
                assert get_captured_session("conn_test").is_err
                assert in_flight_count() == 1
                with pytest.raises(PermissionError):
                    with dispatch_work("conn_test"):
                        pytest.fail("removed connection admitted new work")
                raise RuntimeError("effect outcome unknown")
        assert in_flight_count() == 0
    finally:
        clear_runtime_connections()

"""Property regressions for operator probes and cached attachment diagnostics."""

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from tempfile import TemporaryDirectory
from pathlib import Path

import pytest
from hypothesis import given, settings, strategies as st
from starlette.testclient import TestClient

from tela.core.classification import (
    AttachmentDisplayState,
    AttachmentRegistry,
    ClientAttachment,
    Recoverability,
    RuntimeState,
)
from tela.core.models import (
    ConnectionContext,
    CredentialRole,
    ServerConfig,
    TelaConfig,
    VerifiedGrant,
)
from tela.shell import gateway_runtime as runtime
from tela.shell.adr008_registry_events import (
    attachment_registry_path,
    write_attachment_registry,
)
from tela.shell.gateway import GatewayStartupConfig, create_gateway_app
from tela.shell.http_auth import BearerAuthMiddleware, GrantVerifier


@contextmanager
def _client(config, running):
    grants = {}
    for role in CredentialRole:
        digest = sha256(role.value.encode()).hexdigest()
        grants[digest] = VerifiedGrant(
            role=role,
            grant_digest=digest,
            audience="gateway",
            grant_id=role.value,
            subject="operator-test",
            profile_id="dev" if role is CredentialRole.DATA else None,
            expires_at=datetime.now(UTC) + timedelta(minutes=1),
        )
    verifier = GrantVerifier(
        audience="gateway", lookup=grants.get, is_revoked=lambda _: False
    )
    try:
        if running:
            runtime.publish_runtime_startup(config or TelaConfig(), started_at=1.0)
            runtime.finish_runtime_startup()
        else:
            runtime.fence_runtime_admission()
        runtime.set_runtime_config(config)
        with TestClient(
            BearerAuthMiddleware(
                create_gateway_app(GatewayStartupConfig(), verifier),
                verifier=verifier,
            ),
            headers={"Authorization": "Bearer operator"},
        ) as client:
            yield client
    finally:
        runtime.fence_runtime_admission()
        runtime.set_runtime_config(None)


@settings(max_examples=20, deadline=None)
@given(
    configured=st.booleans(),
    running=st.booleans(),
    warming=st.booleans(),
    timeout_seconds=st.floats(min_value=0.1, max_value=10.0),
)
def test_remote_probe_behavior_across_endpoint_states(
    configured, running, warming, timeout_seconds
):
    provider = ServerConfig(name="pending", command="unused")
    config = (
        TelaConfig(servers={"pending": provider} if warming else {})
        if configured
        else None
    )
    with _client(config, running) as client:
        before = runtime.get_runtime_status_snapshot()
        response = client.get(
            "/operator/probe", params={"timeout_seconds": timeout_seconds}
        )
        if configured and running:
            assert response.status_code == 200
            snapshot = response.json()
            assert snapshot["running"] is True
            assert snapshot["state"] == ("warming" if warming else "ready")
            assert snapshot["inventory"] == (
                {"pending": "not_probed"} if warming else {}
            )
            assert (
                snapshot["active_connections"]
                == len(snapshot["connections"])
                == len(before.connections)
            )
        else:
            assert response.status_code != 200
            assert "GATEWAY_NOT_STARTED" in response.json()["error"]
        assert runtime.get_runtime_status_snapshot() == before


@settings(max_examples=25, deadline=None)
@given(
    running=st.booleans(),
    stale=st.booleans(),
    num_attachments=st.integers(0, 5),
    attachment_state=st.sampled_from(["pending", "attached", "stale", "unknown"]),
)
def test_remote_clients_behavior_across_states(
    running, stale, num_attachments, attachment_state
):
    phase = {
        "pending": RuntimeState.INITIALIZING,
        "attached": RuntimeState.ACTIVE,
        "stale": RuntimeState.IDLE,
        "unknown": RuntimeState.UNKNOWN,
    }[attachment_state]
    with TemporaryDirectory() as directory, pytest.MonkeyPatch.context() as patch:
        patch.setenv("HOME", directory)
        recorded = AttachmentRegistry(
            attachments=[
                ClientAttachment(
                    client_id=f"attachment-{index}",
                    client_kind="editor",
                    display_state=AttachmentDisplayState.UNKNOWN,
                    runtime_state=phase,
                    recoverability=Recoverability.STALE
                    if stale or attachment_state == "stale"
                    else Recoverability.RECOVERABLE,
                    connected_at="2026-01-01T00:00:00Z",
                    last_heartbeat="2026-01-01T00:02:00Z",
                )
                for index in range(num_attachments)
            ]
        )
        assert write_attachment_registry(recorded).is_ok
        path: Path = attachment_registry_path()
        before_file = path.read_bytes(), path.stat().st_mode, path.stat().st_mtime_ns
        with _client(TelaConfig(), running) as client:
            before_runtime = runtime.get_runtime_status_snapshot()
            response = client.get("/operator/clients")
            if running:
                assert response.status_code == 200
                rows = [ClientAttachment.model_validate(row) for row in response.json()]
                assert [row.client_id for row in rows] == [
                    item.client_id for item in recorded.attachments
                ]
                assert all(row.runtime_state == phase for row in rows)
                if stale or attachment_state == "stale":
                    assert all(
                        row.stale_candidate and row.display_state == "stale_candidate"
                        for row in rows
                    )
                else:
                    assert all(not row.stale_candidate for row in rows)
                    if attachment_state == "attached":
                        assert all(row.display_state == "healthy" for row in rows)
            else:
                assert response.status_code != 200
                assert "GATEWAY_NOT_STARTED" in response.json()["error"]
            assert runtime.get_runtime_status_snapshot() == before_runtime
        assert (
            path.read_bytes(),
            path.stat().st_mode,
            path.stat().st_mtime_ns,
        ) == before_file


@pytest.mark.parametrize("path", ["/status", "/operator/probe", "/operator/clients"])
def test_operator_routes_reject_data_and_do_not_admit_or_remove_sessions(
    path, tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    with _client(TelaConfig(), True) as client:
        runtime.add_runtime_connection(
            ConnectionContext(
                connection_id="existing-session",
                profile_id="dev",
                connected_at="2026-01-01T00:00:00Z",
            )
        )
        try:
            before = runtime.get_runtime_status_snapshot()
            assert (
                client.get(path, headers={"Authorization": "Bearer data"}).status_code
                == 401
            )
            accepted = client.get(path)
            assert accepted.status_code == 200
            if path == "/operator/clients":
                assert (
                    accepted.json() == []
                )  # A live session does not imply an attachment.
            else:
                payload = accepted.json()
                assert type(payload["active_connections"]) is int
                assert payload["active_connections"] == len(payload["connections"])
                assert "existing-session" in {
                    row["connection_id"] for row in payload["connections"]
                }
                assert all("pid" not in row for row in payload["connections"])
            assert runtime.get_runtime_status_snapshot() == before
            assert not attachment_registry_path().parent.exists()
        finally:
            runtime.remove_runtime_connection("existing-session")

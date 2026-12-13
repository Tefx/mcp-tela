"""Session-idle policy, activity refresh, and orphan cleanup on actual runtime state."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from tela.core.models import (
    ConnectionContext,
    CredentialRole,
    TelaConfig,
    VerifiedGrant,
)
from tela.core.reaper_config import ReaperPolicyConfig
from tela.shell.connection_reaper import (
    ConnectionReaper,
    ReaperConfig,
    ReaperSweepOutcome,
)
from tela.shell.gateway_runtime import (
    add_runtime_connection,
    capture_session,
    clear_runtime_connections,
    get_runtime_config,
    get_runtime_connections_snapshot,
    set_runtime_config,
    touch_connection_activity,
)
from tela.shell.http_auth import GrantVerifier

NOW = datetime(2026, 1, 1, tzinfo=UTC)


class _Session:
    async def send_tool_list_changed(self) -> None:
        pass

    async def send_resource_list_changed(self) -> None:
        pass


def add_connection(cid, *, activity=None, connected=True):
    grant = VerifiedGrant(
        grant_id=cid,
        grant_digest=cid,
        subject="alice",
        audience="gateway",
        role=CredentialRole.DATA,
        profile_id="work",
        expires_at=NOW + timedelta(hours=1),
    )
    add_runtime_connection(
        ConnectionContext(
            connection_id=cid,
            profile_id="work",
            connected_at=(NOW - timedelta(days=1)).isoformat(),
            last_activity=activity or "",
            grant_id=cid,
            grant_digest=cid,
            subject="alice",
            audience="gateway",
            grant_expires_at=grant.expires_at,
        )
    )
    if connected:
        verifier = GrantVerifier(
            audience="gateway",
            lookup=lambda _: grant,
            is_revoked=lambda _: False,
            now=lambda: NOW,
        )
        captured = capture_session(
            cid, _Session(), verifier=verifier, on_gap=lambda: None
        )
        assert captured.is_ok, captured.error


@pytest.fixture(autouse=True)
def runtime_state():
    saved = get_runtime_config()
    yield
    clear_runtime_connections()
    set_runtime_config(saved)


def test_reaper_defaults_and_empty_runtime():
    config = ReaperConfig()
    assert config.sweep_interval_seconds == 30
    assert config.native_idle_ttl_seconds == 0
    with pytest.raises(AttributeError):
        config.native_idle_ttl_seconds = 3
    assert asyncio.run(ConnectionReaper().sweep()) == ReaperSweepOutcome(checked=0)


def test_default_sweep_preserves_long_idle_bound_sessions_and_reaps_orphans():
    add_connection("conn_orphan", connected=False)
    add_connection("conn_live")
    outcome = asyncio.run(ConnectionReaper(now=lambda: NOW).sweep())
    assert outcome == ReaperSweepOutcome(checked=2, reaped_session_gone=["conn_orphan"])
    assert [c.connection_id for c in get_runtime_connections_snapshot()] == [
        "conn_live"
    ]


def test_runtime_ttl_uses_last_activity_and_keeps_boundary_and_fresh_sessions():
    add_connection("conn_stale")
    add_connection("conn_boundary", activity=(NOW - timedelta(seconds=10)).isoformat())
    add_connection("conn_fresh")
    add_connection("conn_bad_timestamp", activity="invalid")
    assert touch_connection_activity("conn_fresh", NOW.isoformat())
    assert not touch_connection_activity("conn_unknown", NOW.isoformat())
    set_runtime_config(
        TelaConfig(reaper=ReaperPolicyConfig(native_idle_ttl_seconds=10))
    )
    reaper = ConnectionReaper(use_runtime_config=True, now=lambda: NOW)
    outcome = asyncio.run(reaper.sweep())
    assert outcome == ReaperSweepOutcome(
        checked=4,
        reaped_stale=["conn_stale"],
        errors=["bad activity timestamp for conn_bad_timestamp"],
    )
    assert {
        c.connection_id: c.last_activity for c in get_runtime_connections_snapshot()
    } == {
        "conn_boundary": (NOW - timedelta(seconds=10)).isoformat(),
        "conn_fresh": NOW.isoformat(),
        "conn_bad_timestamp": "invalid",
    }

"""Recovery is request-scoped; one attachment spans multiple handshakes."""

import pytest

from test_connect_bridge_readiness_contract_freeze import bridge_client as bridge_client
from test_connect_bridge_readiness_contract_freeze import peer as peer, reply, rpc

from tela.commands import connect_cmd
from tela.core.classification import RuntimeEventKind, RuntimeState
from tela.shell.adr008_registry_events import (
    read_attachment_registry,
    read_runtime_events,
)


def test_recovery_exhaustion_is_request_scoped(
    peer, bridge_client, tmp_path, monkeypatch
) -> None:
    def post(handler, message):
        if message["method"] != "tools/list":
            return False
        handler.send_body(404)
        return True

    with (
        peer(post) as (url, _),
        bridge_client(
            url, replacement="http://not-loopback.invalid/mcp", max_recovery=1
        ) as client,
    ):
        client.handshake()
        client.send(rpc("tools/list", "stale"))
        rejection = client.read()
        assert rejection["id"] == "stale"
        assert rejection["error"]["data"]["code"] == "MCP_RESPONSE_INTERRUPTED"
        for identity, expected in (
            (2, "MCP_RECOVERY_FAILED"),
            (3, "BRIDGE_RECOVERY_EXHAUSTED"),
        ):
            client.send(rpc("initialize", identity))
            result = client.read()
            assert result["id"] == identity
            assert result["error"]["data"]["code"] == expected
        client.send(rpc("ping", 4))
        assert client.read()["error"]["data"]["code"] == "MCP_SESSION_REQUIRED"
        client.finish()

    monkeypatch.setenv("HOME", str(tmp_path))
    events = read_runtime_events().value
    assert events is not None
    kinds = [event.kind for event in events.events]
    assert kinds.count(RuntimeEventKind.RECOVERY_PROBE) == 1
    assert kinds.count(RuntimeEventKind.RECOVERY_FAILED) == 2


def test_successful_handshake_resets_recovery_budget_without_new_attachment(
    peer, bridge_client, tmp_path, monkeypatch
) -> None:
    def post(handler, message):
        if message["method"] != "tools/list":
            return False
        handler.send_body(404)
        return True

    with (
        peer(post) as (url, _),
        bridge_client(url, max_recovery=1, client_kind="pi") as client,
    ):
        for identity in (1, 3):
            client.handshake(identity=identity)
            client.send(rpc("tools/list", identity + 1))
            assert client.read()["error"]["data"]["code"] == "MCP_RESPONSE_INTERRUPTED"
        client.handshake(identity=5)
        client.send(rpc("ping", 6))
        assert client.read() == reply(6, {})
        client.finish()

    monkeypatch.setenv("HOME", str(tmp_path))
    registry = read_attachment_registry().value
    events = read_runtime_events().value
    assert registry is not None and events is not None
    assert [(item.client_id, item.runtime_state) for item in registry.attachments] == [
        ("test-bridge", RuntimeState.EXITED),
    ]
    kinds = [event.kind for event in events.events]
    assert kinds.count(RuntimeEventKind.CLIENT_ATTACHMENT_STARTED) == 1
    assert kinds.count(RuntimeEventKind.RECOVERY_SUCCEEDED) == 2
    assert kinds[-2:] == [
        RuntimeEventKind.HOST_TRANSPORT_CLOSED,
        RuntimeEventKind.CLIENT_PROVIDER_EXIT,
    ]


@pytest.mark.parametrize(("kind", "delete_status"), [("pi", 405), ("unknown", 500)])
def test_opt_in_exit_finishes_attachment_without_recovery(
    peer, bridge_client, tmp_path, monkeypatch, kind, delete_status
) -> None:
    def post(handler, message):
        if message["method"] == "ping":
            handler.send_body(404)
            return True
        return False

    with (
        peer(post, delete=lambda handler: handler.send_body(delete_status)) as (url, _),
        bridge_client(url, client_kind=kind, exit_on_session_loss=True) as client,
    ):
        client.handshake()
        client.send(rpc("ping", 2))
        assert client.read()["error"]["data"]["code"] == "MCP_RESPONSE_INTERRUPTED"
        client.expect_eof()

    monkeypatch.setenv("HOME", str(tmp_path))
    registry = read_attachment_registry().value
    events = read_runtime_events().value
    assert registry is not None and events is not None
    [attachment] = registry.attachments
    assert (attachment.client_kind, attachment.runtime_state) == (
        kind,
        RuntimeState.EXITED,
    )
    assert [event.kind for event in events.events] == [
        RuntimeEventKind.CLIENT_ATTACHMENT_STARTED,
        RuntimeEventKind.HEARTBEAT,
        RuntimeEventKind.HOST_TRANSPORT_CLOSED,
        RuntimeEventKind.CLIENT_PROVIDER_EXIT,
    ]


def test_client_kind_precedence_and_recovery_bound(monkeypatch) -> None:
    monkeypatch.setenv("TELA_CLIENT_KIND", "env-kind")
    assert connect_cmd._resolve_client_kind(cli_client_kind="cli-kind") == "cli-kind"
    assert connect_cmd._resolve_client_kind(cli_client_kind=" ") == "env-kind"
    monkeypatch.delenv("TELA_CLIENT_KIND")
    assert connect_cmd._resolve_client_kind(cli_client_kind=None) == "unknown"
    assert (
        connect_cmd.connect_command(max_recovery_attempts=-1).error
        == "INVALID_MAX_RECOVERY_ATTEMPTS: must be >= 0"
    )

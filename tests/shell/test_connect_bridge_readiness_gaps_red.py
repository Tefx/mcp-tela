"""Admission waits only for an authenticated rejection of this initialize."""

import json

import pytest

from tela.shell.mcp_admission_contract import McpAdmissionTransient503
from test_connect_bridge_readiness_contract_freeze import bridge_client as bridge_client
from test_connect_bridge_readiness_contract_freeze import peer as peer, rpc, WAIT


def warming_body():
    # The gateway lifecycle producer still expects the pre-pool get_all_tools
    # return type. Exercise the real HTTP consumer with the published envelope.
    payload: McpAdmissionTransient503 = {
        "error": "ADMISSION_REJECTED_WARMING: try again later",
        "code": "ADMISSION_REJECTED_WARMING",
        "transient": True,
        "retry": {
            "authorized": True,
            "basis": "gateway_signal",
            "expectation": "bounded",
        },
        "gateway_state": "warming",
    }
    return json.dumps(payload).encode()


@pytest.mark.parametrize(
    "case,attempts",
    [
        ("warming_then_ready", 2),
        ("warming_exhausted", 3),
        ("untrusted_warming", 1),
        ("plain_503", 1),
        ("auth_terminal", 1),
        ("invalid_initialize", 1),
    ],
)
def test_bounded_admission(peer, bridge_client, case, attempts):
    canonical = warming_body()
    initialized = []

    def post(handler, message):
        if message["method"] != "initialize":
            return False
        initialized.append(message)
        if case == "warming_then_ready" and len(initialized) == 2:
            return False
        if case == "plain_503":
            handler.send_body(503, b'{"error":"ADMISSION_REJECTED_WARMING: retry"}')
        elif case == "auth_terminal":
            handler.send_body(403, canonical)
        elif case == "invalid_initialize":
            handler.send_json({"jsonrpc": "2.0", "id": 1, "result": {"state": "ready"}})
        else:
            handler.send_body(503, canonical)
        return True

    with (
        peer(post) as (url, seen),
        bridge_client(
            url, trusted=case != "untrusted_warming", max_recovery=2
        ) as client,
    ):
        if case == "warming_then_ready":
            client.handshake()
            client.send(rpc("tools/list", 2))
            assert "result" in client.read()
            client.finish()
        else:
            client.send(rpc("initialize", 1))
            assert client.read()["error"]["data"]["code"] == "MCP_ADMISSION_REJECTED"
            assert client.process.wait(timeout=WAIT) == 1
            assert [
                json.loads(body)["method"]
                for verb, _, _, body in seen.queue
                if verb == "POST"
            ] == ["initialize"] * attempts
    assert len(initialized) == attempts


def test_failed_initialized_notification_fences_pipelined_work(peer, bridge_client):
    def post(handler, message):
        if message["method"] != "notifications/initialized":
            return False
        handler.send_body(403)
        return True

    with peer(post) as (url, seen), bridge_client(url) as client:
        client.handshake()
        client.send(rpc("tools/call", 2, name="never_dispatched"))
        assert client.process.wait(timeout=WAIT) == 1
    assert [
        json.loads(body)["method"] for verb, _, _, body in seen.queue if verb == "POST"
    ] == ["initialize", "notifications/initialized"]
    assert [verb for verb, _, _, _ in seen.queue if verb not in {"POST"}] == ["DELETE"]

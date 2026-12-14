"""Recovery admits future traffic but never guesses an original tool binding."""

import json
import socket
from threading import Event

import pytest

from test_connect_bridge_readiness_contract_freeze import bridge_client as bridge_client
from test_connect_bridge_readiness_contract_freeze import peer as peer, reply, rpc, WAIT
from test_connect_bridge_readiness_contract_freeze import warming_body as warming_body


@pytest.mark.parametrize(
    "failure,executed,ends_epoch",
    [
        ("response_lost", True, True),
        ("404", True, True),
        ("prose", True, False),
        ("warming", False, True),
    ],
)
def test_one_original_attempt_and_no_replay_to_same_name(
    peer, bridge_client, warming_body, failure, executed, ends_epoch
):
    effects = []
    fake = {
        "jsonrpc": "2.0",
        "id": 2,
        "error": {
            "code": -32000,
            "message": "connection refused; stale session; reconnect required",
        },
    }

    def first(handler, message):
        if message["method"] == "tools/list":
            handler.send_json(
                reply(
                    message["id"],
                    {"tools": [{"name": "write", "inputSchema": {"type": "object"}}]},
                )
            )
            return True
        if message["method"] != "tools/call":
            return False
        if executed:
            effects.append("original target")
        if failure == "response_lost":
            handler.connection.shutdown(socket.SHUT_RDWR)
        elif failure == "404":
            handler.send_body(404)
        elif failure == "prose":
            handler.send_json(fake)
        else:
            handler.send_body(503, warming_body)
        return True

    def replacement(handler, message):
        if message["method"] == "tools/list":
            return first(handler, message)
        if message["method"] == "tools/call":
            effects.append("replacement target")
            handler.send_json(reply(message["id"], {"content": []}))
            return True
        return False

    with (
        peer(first) as (original, seen),
        peer(replacement) as (new, new_seen),
        bridge_client(original, replacement=new) as client,
    ):
        client.handshake()
        client.send(rpc("tools/list", 9))
        original_list = client.read()["result"]
        client.send(rpc("tools/call", 2, name="write", arguments={}))
        failure_reply = client.read()
        if failure == "prose":
            assert failure_reply == fake
        else:
            code = "MCP_RESPONSE_INTERRUPTED" if executed else "MCP_NOT_DISPATCHED"
            assert failure_reply["error"]["data"]["code"] == code
        if ends_epoch:
            client.send(rpc("tools/call", 3, name="write", arguments={}))
            assert client.read()["error"]["data"]["code"] == "MCP_SESSION_REQUIRED"
            assert new_seen.empty()
            client.handshake(identity=4)
            client.send(rpc("tools/list", 5))
            assert client.read()["result"] == original_list
            assert effects == (["original target"] if executed else [])
            client.send(rpc("tools/call", 2, name="write", arguments={}))
            assert client.read() == reply(2, {"content": []})
        else:
            assert new_seen.empty()
            client.send(rpc("ping", 5))
            assert client.read() == reply(5, {})
        client.finish()
    assert [
        json.loads(body)["id"]
        for verb, _, _, body in seen.queue
        if verb == "POST" and json.loads(body).get("method") == "tools/call"
    ] == [2]
    assert effects == (["original target"] if executed else []) + (
        ["replacement target"] if ends_epoch else []
    )


def test_lost_get_ends_epoch_and_does_not_retarget_a_stale_cancel(peer, bridge_client):
    end_get, old_closed = Event(), Event()

    def get(handler):
        handler.start_sse()
        end_get.wait(WAIT)

    def old_post(handler, message):
        if message["method"] != "tools/call":
            return False
        handler.start_sse()
        handler.event(rpc("notifications/progress", progressToken=7, progress=1))
        handler.connection.settimeout(WAIT)
        if not handler.connection.recv(1):
            old_closed.set()
        return True

    def new_post(handler, message):
        if message["method"] != "tools/call":
            return False
        handler.start_sse()
        handler.event(rpc("notifications/progress", progressToken=7, progress=2))
        handler.event(reply(message["id"], {"content": []}))
        return True

    with (
        peer(old_post, get) as (old, old_seen),
        peer(new_post) as (new, new_seen),
        bridge_client(old, replacement=new) as client,
    ):
        try:
            client.handshake()
            call = rpc("tools/call", 2, name="echo", _meta={"progressToken": 7})
            client.send(call)
            assert client.read() == rpc(
                "notifications/progress", progressToken=7, progress=1
            )
            end_get.set()
            abandoned = client.read()
            assert abandoned["id"] == 2
            assert abandoned["error"]["data"]["code"] == "MCP_RESPONSE_INTERRUPTED"
            assert old_closed.wait(WAIT)
            # This cancellation belongs to the abandoned epoch, not request 2
            # of the replacement, even if the wire token and request ID recur.
            client.send(rpc("notifications/cancelled", requestId=2))
            client.handshake(identity=3)
            client.send(call)
            assert client.read() == rpc(
                "notifications/progress", progressToken=7, progress=2
            )
            assert client.read() == reply(2, {"content": []})
            client.finish()
        finally:
            end_get.set()
    for seen in (old_seen, new_seen):
        assert all(
            json.loads(body).get("method") != "notifications/cancelled"
            for verb, _, _, body in seen.queue
            if verb == "POST"
        )

"""Recovery admits future traffic but never guesses an original tool binding."""

import json
import select
import socket
from threading import Event

import pytest

from test_connect_bridge_readiness_contract_freeze import bridge_client as bridge_client
from test_connect_bridge_readiness_contract_freeze import peer as peer, reply, rpc, WAIT
from test_connect_bridge_readiness_contract_freeze import warming_body as warming_body


@pytest.mark.parametrize("exit_on_session_loss", [False, True])
@pytest.mark.parametrize(
    "failure,executed,ends_epoch",
    [
        ("response_lost", True, True),
        ("401", True, True),
        ("403", True, True),
        ("404", True, True),
        ("prose", True, False),
        ("plain_503", True, False),
        ("tool_error", True, False),
        ("result_then_transport_loss", True, True),
        ("warming", False, True),
    ],
)
def test_one_original_attempt_and_no_replay_to_same_name(
    peer,
    bridge_client,
    warming_body,
    failure,
    executed,
    ends_epoch,
    exit_on_session_loss,
):
    effects = []
    retired = Event()
    fake = {
        "jsonrpc": "2.0",
        "id": 2,
        "error": {
            "code": -32000,
            "message": "connection refused; stale session; reconnect required",
        },
    }

    tool_error = reply(2, {"isError": True, "content": []})
    valid_result = reply(2, {"content": []})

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
        elif failure in {"401", "403", "404"}:
            handler.send_body(int(failure))
        elif failure == "prose":
            handler.send_json(fake)
        elif failure == "plain_503":
            handler.send_body(503, b'{"message":"ADMISSION_REJECTED_WARMING"}')
        elif failure == "tool_error":
            handler.send_json(tool_error)
        elif failure == "result_then_transport_loss":
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.send_header("Transfer-Encoding", "chunked")
            handler.end_headers()
            event = b"data: " + json.dumps(valid_result).encode() + b"\n\n"
            # Close mid-chunk, after the complete SSE reply in the first chunk.
            handler.wfile.write(f"{len(event):x}\r\n".encode() + event + b"\r\n1\r\n")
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

    def delete(handler):
        handler.send_body(204)
        retired.set()

    with (
        peer(first, delete=delete) as (original, seen),
        peer(replacement) as (new, new_seen),
        bridge_client(
            original, replacement=new, exit_on_session_loss=exit_on_session_loss
        ) as client,
    ):
        client.handshake()
        client.send(rpc("tools/list", 9))
        original_list = client.read()["result"]
        client.send(rpc("tools/call", 2, name="write", arguments={}))
        failure_reply = client.read()
        if failure == "prose":
            assert failure_reply == fake
        elif failure == "tool_error":
            assert failure_reply == tool_error
        elif failure == "result_then_transport_loss":
            assert failure_reply == valid_result
        else:
            code = "MCP_RESPONSE_INTERRUPTED" if executed else "MCP_NOT_DISPATCHED"
            assert failure_reply["error"]["data"]["code"] == code
        rehandshake = ends_epoch and not exit_on_session_loss
        if ends_epoch and exit_on_session_loss:
            client.expect_eof()
            assert new_seen.empty()
        elif rehandshake:
            assert retired.wait(WAIT)
            client.send(rpc("tools/call", 3, name="write", arguments={}))
            assert client.read()["error"]["data"]["code"] == "MCP_SESSION_REQUIRED"
            assert new_seen.empty()
            client.handshake(identity=4)
            client.send(rpc("tools/list", 5))
            assert client.read()["result"] == original_list
            assert effects == (["original target"] if executed else [])
            if failure in {"401", "403"}:
                # Auth failures end the session without granting endpoint recovery.
                assert new_seen.empty()
            else:
                client.send(rpc("tools/call", 2, name="write", arguments={}))
                assert client.read() == reply(2, {"content": []})
        else:
            assert new_seen.empty()
            client.send(rpc("ping", 5))
            assert client.read() == reply(5, {})
        if not (ends_epoch and exit_on_session_loss):
            client.finish()
    assert [
        json.loads(body)["id"]
        for verb, _, _, body in seen.queue
        if verb == "POST" and json.loads(body).get("method") == "tools/call"
    ] == [2]
    assert effects == (["original target"] if executed else []) + (
        ["replacement target"] if rehandshake and failure not in {"401", "403"} else []
    )


@pytest.mark.parametrize(
    ("exit_on_session_loss", "get_status"),
    [(False, 200), (True, 200), (True, 403), (True, 404), (True, None)],
)
def test_lost_get_ends_epoch_and_does_not_retarget_a_stale_cancel(
    peer, bridge_client, exit_on_session_loss, get_status
):
    end_get, old_closed, delete_closed = Event(), Event(), Event()

    def get(handler):
        if get_status == 200:
            handler.start_sse()
        end_get.wait(WAIT)
        if get_status is None:
            handler.connection.shutdown(socket.SHUT_RDWR)
        elif get_status != 200:
            handler.send_body(get_status)

    def stall_delete(handler):
        if select.select([handler.connection], [], [], WAIT)[
            0
        ] and not handler.connection.recv(1):
            delete_closed.set()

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
        peer(old_post, get, delete=stall_delete if exit_on_session_loss else None) as (
            old,
            old_seen,
        ),
        peer(new_post) as (new, new_seen),
        bridge_client(
            old, replacement=new, exit_on_session_loss=exit_on_session_loss
        ) as client,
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
            if exit_on_session_loss:
                # The peer never responds to DELETE; its socket must still settle.
                client.expect_eof(timeout=2.5)
                assert delete_closed.wait(1)
                assert new_seen.empty()
            else:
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
    assert [
        headers["Mcp-Session-Id"]
        for verb, _, headers, _ in old_seen.queue
        if verb == "DELETE"
    ] == ["session-1"]
    for seen in (old_seen, new_seen):
        assert all(
            json.loads(body).get("method") != "notifications/cancelled"
            for verb, _, _, body in seen.queue
            if verb == "POST"
        )

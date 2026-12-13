"""M4 supersedes ADR-009's method-name and status-code replay heuristics."""

import json

import pytest
from test_connect_bridge_readiness_contract_freeze import bridge_client as bridge_client
from test_connect_bridge_readiness_contract_freeze import peer as peer, reply, rpc


@pytest.mark.parametrize("method", ["ping", "tools/list", "tools/call"])
def test_status_alone_never_replays_even_old_safe_methods(
    peer, bridge_client, method
) -> None:
    def reject(handler, message):
        if message.get("id") != 2:
            return False
        handler.send_body(404)
        return True

    with peer(reject) as (old, seen), peer() as (replacement, new_seen):
        with bridge_client(old, replacement=replacement) as host:
            host.handshake()
            host.send(rpc(method, 2))
            result = host.read()
            assert result["id"] == 2
            assert result["error"]["data"]["code"] == "MCP_RESPONSE_INTERRUPTED"
            assert new_seen.empty()
            host.handshake(identity=3)
            host.send(rpc("ping", 4))
            assert host.read() == reply(4, {})
            host.finish()
    for observed, count in ((seen, 1), (new_seen, 0)):
        assert (
            sum(
                json.loads(body).get("id") == 2
                for verb, _, _, body in observed.queue
                if verb == "POST"
            )
            == count
        )


def test_business_result_prose_stays_data_and_notifications_remain_silent(
    peer, bridge_client
) -> None:
    business = {
        "isError": True,
        "content": [{"type": "text", "text": "RECONNECT_REQUIRED: bridge stale"}],
    }

    def post(handler, message):
        if message["method"] != "tools/call":
            return False
        handler.send_json(reply(message["id"], business))
        return True

    with peer(post) as (url, seen), bridge_client(url) as host:
        host.handshake()
        host.send(rpc("notifications/custom"))
        host.send(
            rpc("tools/call", 2, name="tool", arguments={"_meta": {"owned": True}})
        )
        assert host.read() == reply(2, business)
        host.send(rpc("ping", 3))
        assert host.read() == reply(3, {})
        host.finish()
    messages = [json.loads(body) for verb, _, _, body in seen.queue if verb == "POST"]
    assert sum(message["method"] == "initialize" for message in messages) == 1
    assert any(
        message.get("id") == 2
        and message["params"]["arguments"] == {"_meta": {"owned": True}}
        for message in messages
    )


def test_bridge_rejects_batch_without_sending_it(peer, bridge_client) -> None:
    with peer() as (url, seen), bridge_client(url) as host:
        host.send([rpc("ping", 1), rpc("tools/list", 2)])
        assert host.read()["error"]["data"]["code"] == "MCP_INVALID_FRAME"
        assert seen.empty()
        host.finish()

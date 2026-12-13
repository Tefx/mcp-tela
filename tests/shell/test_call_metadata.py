"""Business arguments and protocol extensions cross stdio without rewriting."""

import json

import pytest

from test_connect_bridge_readiness_contract_freeze import bridge_client as bridge_client
from test_connect_bridge_readiness_contract_freeze import peer as peer, reply, rpc


@pytest.mark.parametrize(
    "meta",
    [None, "opaque", {"progressToken": 0, "x-tela-caller": {"profile": "unknown"}}],
)
def test_bridge_preserves_arguments_and_protocol_metadata(
    peer, bridge_client, monkeypatch, meta
):
    monkeypatch.setenv("PI_SESSION_ID", "not-forwarded")
    args = {"_meta": {"trace_id": "tool-owned", "items": [None, 1]}, "value": "你好"}
    sent = json.dumps(
        rpc("tools/call", 2, name="echo", arguments=args, _meta=meta),
        ensure_ascii=False,
    ).encode()

    def post(handler, message):
        if message["method"] != "tools/call":
            return False
        handler.send_json(
            reply(
                2,
                {
                    "structuredContent": message["params"]["arguments"],
                    "content": [],
                    "isError": True,
                },
            )
        )
        return True

    with peer(post) as (url, seen), bridge_client(url) as client:
        client.handshake()
        client.send_bytes(sent)
        assert client.read() == reply(
            2, {"structuredContent": args, "content": [], "isError": True}
        )
        client.finish()
    assert [
        body
        for verb, _, _, body in seen.queue
        if verb == "POST" and json.loads(body).get("id") == 2
    ] == [sent]

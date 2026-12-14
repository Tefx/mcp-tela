"""Admission waits only for an authenticated rejection of this initialize."""

import pytest

from test_connect_bridge_readiness_contract_freeze import bridge_client as bridge_client
from test_connect_bridge_readiness_contract_freeze import peer as peer
from test_connect_bridge_readiness_contract_freeze import warming_body as warming_body
from test_connect_bridge_readiness_contract_freeze import post_methods, rpc, WAIT


@pytest.mark.parametrize(
    "case",
    [
        "warming_exhausted",
        "untrusted_warming",
        "plain_503",
        401,
        403,
        "invalid_initialize",
    ],
)
def test_bounded_admission(peer, bridge_client, warming_body, case):
    # docs/TELA-0.3-CONTRACT.md M4/S1 and docs/INTERFACES.md:37-39:
    # only exact authenticated warming authorizes bounded initialization polling.
    def post(handler, message):
        if case == "plain_503":
            handler.send_body(503, b'{"error":"ADMISSION_REJECTED_WARMING: retry"}')
        elif isinstance(case, int):
            handler.send_body(case, warming_body)
        elif case == "invalid_initialize":
            handler.send_json({"jsonrpc": "2.0", "id": 1, "result": {"state": "ready"}})
        else:
            handler.send_body(503, warming_body)
        return True

    max_recovery = 2
    with (
        peer(post) as (url, seen),
        bridge_client(
            url,
            trusted=case != "untrusted_warming",
            max_recovery=max_recovery,
            admission_wait=0.6,
            http_timeout=0.25,
        ) as client,
    ):
        client.send(rpc("initialize", 1))
        error = client.read()["error"]
        assert error["data"]["code"] == "MCP_ADMISSION_REJECTED"
        assert client.process.wait(timeout=WAIT) == 1
    posts = post_methods(seen)
    assert set(posts) == {"initialize"}
    if case == "warming_exhausted":
        assert "MCP_REQUEST_TIMEOUT" in error["message"]
        assert len(posts) > max_recovery + 1
    else:
        assert posts == ["initialize"]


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
    assert post_methods(seen) == ["initialize", "notifications/initialized"]
    assert [verb for verb, _, _, _ in seen.queue if verb not in {"POST"}] == ["DELETE"]

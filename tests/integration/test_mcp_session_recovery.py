"""Wire settlement and recovery require a fresh standard handshake and discovery."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import timedelta
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread

import httpx
import pytest
from mcp import ClientSession, McpError, types
from mcp.client.streamable_http import streamable_http_client

from test_mcp_auth_wire import Authority, headers, initialize, rpc

from tela.core.models import Posture, ServerConfig
from tela.shell import downstream, downstream_clients
from tela.shell.audit import AuditOutcome, CallAuditEntry, get_audit_entries
from tela.shell.gateway_runtime import get_runtime_connections_snapshot
from tela.shell.idle_shutdown import in_flight_count
from tela.shell.reload import on_config_changed


def test_session_survives_idle_delete_frees_slot_and_fresh_session_requires_discovery(
    tmp_path: Path,
) -> None:
    async def run() -> None:
        authority = Authority(tmp_path)
        authority.provider()
        async with authority.serve() as client:
            first = await initialize(client)
            await asyncio.sleep(0.15)
            assert "result" in await rpc(client, first, "tools/list")
            assert (await client.delete("/mcp", headers=first)).status_code == 200
            assert not get_runtime_connections_snapshot()
            call = {"name": "dev_effect", "arguments": {"value": "once"}}
            assert (
                await client.post(
                    "/mcp",
                    headers=first,
                    json={
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": call,
                    },
                )
            ).status_code == 404
            fresh = await initialize(client)
            assert fresh != first
            assert "error" in await rpc(client, fresh, "tools/call", call)
            assert not (tmp_path / "effects").exists()
            assert "result" in await rpc(client, fresh, "tools/list")
            assert (await rpc(client, fresh, "tools/call", call))["result"]["content"][
                0
            ]["text"] == "once"
            assert (tmp_path / "effects").read_text().splitlines() == ["once"]
            entries = [
                e
                for e in get_audit_entries().value or []
                if isinstance(e, CallAuditEntry)
            ]
            assert [e.outcome for e in entries] == [
                AuditOutcome.NOT_SENT,
                AuditOutcome.RETURNED_SUCCESS,
                AuditOutcome.RETURNED_SUCCESS,
            ]
            assert entries[0].verdict == "allow"  # authorized but undiscovered
            assert entries[0].call_id != entries[1].call_id == entries[2].call_id
            assert [e.attempt.hop for e in entries if e.attempt] == [
                "client_gateway",
                "client_gateway",
                "gateway_provider",
            ]
            assert {
                (e.raw_name, e.server_name, e.tool_name, e.grant_id) for e in entries
            } == {("effect", "local", "dev_effect", "data")}
            # A replacement with the same public names is not the discovered handle.
            authority.config.servers["local"].env["TELA_TEST_INSTRUCTIONS"] = "new"
            assert (await on_config_changed(authority.config)).is_ok
            assert "error" in await rpc(client, fresh, "tools/call", call)
            assert (tmp_path / "effects").read_text().splitlines() == ["once"]
            assert "result" in await rpc(client, fresh, "tools/list")
            assert "result" in await rpc(
                client, fresh, "tools/call", {"name": "dev_ping"}
            )

    asyncio.run(run())


def test_revocation_stops_both_streams_during_dispatch_and_settles_once(
    tmp_path: Path,
) -> None:
    async def run() -> None:
        authority = Authority(tmp_path)
        authority.provider()
        async with authority.serve() as client:
            bound = await initialize(client)
            assert "result" in await rpc(client, bound, "tools/list")
            body = {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "dev_effect",
                    "arguments": {"value": "hold-one"},
                    "_meta": {"progressToken": 0},
                },
            }
            async with (
                client.stream("GET", "/mcp", headers=bound) as events,
                client.stream("POST", "/mcp", headers=bound, json=body) as reply,
            ):
                assert events.status_code == reply.status_code == 200
                lines = reply.aiter_lines()
                async for line in lines:
                    if line.startswith("data: "):
                        progress = json.loads(line[6:])
                        assert progress["method"] == "notifications/progress"
                        assert progress["params"]["progressToken"] == 0
                        break
                assert in_flight_count() == 1
                authority.revoked.add("data")
                rejected = await client.post("/mcp", headers=bound, json=body)
                assert rejected.status_code == 401
                async with asyncio.timeout(3):
                    assert await events.aread() == b""
                    assert not [
                        line async for line in lines if line.startswith("data:")
                    ]
                    while in_flight_count():
                        await asyncio.sleep(0.01)
            assert not get_runtime_connections_snapshot()
            assert (tmp_path / "effects").read_text().splitlines().count(
                "hold-one"
            ) == 1
            assert [
                e.outcome
                for e in get_audit_entries().value or []
                if isinstance(e, CallAuditEntry)
            ] == [AuditOutcome.SENT_UNKNOWN] * 2
            assert (
                await client.get("/operator/probe", headers=headers("operator"))
            ).json()["in_flight"] == 0

    asyncio.run(run())


async def messages(stream: httpx.Response) -> AsyncIterator[dict]:
    async for line in stream.aiter_lines():
        if line.startswith("data: "):
            yield json.loads(line[6:])


def test_independent_get_receives_only_changed_authorized_surfaces(
    tmp_path: Path,
) -> None:
    async def run() -> None:
        authority = Authority(tmp_path)
        authority.provider()
        async with authority.serve() as client:
            bound = await initialize(client)
            limited = await initialize(client, "limited")
            assert not (await rpc(client, limited, "tools/list"))["result"]["tools"]
            assert not (await rpc(client, limited, "resources/list"))["result"][
                "resources"
            ]
            (original,) = (await rpc(client, bound, "resources/list"))["result"][
                "resources"
            ]
            assert "error" in await rpc(
                client, limited, "resources/read", {"uri": original["uri"]}
            )
            async with client.stream("GET", "/mcp", headers=bound) as stream:
                assert stream.status_code == 200
                changes = messages(stream)
                server = authority.config.servers["local"]
                server.instructions = "replacement"
                assert (await on_config_changed(authority.config)).is_ok
                assert (await anext(changes))[
                    "method"
                ] == "notifications/resources/list_changed"
                server.tool_prefix = "work_"
                assert (await on_config_changed(authority.config)).is_ok
                assert (await anext(changes))[
                    "method"
                ] == "notifications/tools/list_changed"
                assert "error" in await rpc(
                    client, bound, "resources/read", {"uri": original["uri"]}
                )
                server.instructions = False
                assert (await on_config_changed(authority.config)).is_ok
                assert (await anext(changes))[
                    "method"
                ] == "notifications/resources/list_changed"
                assert (await client.delete("/mcp", headers=bound)).status_code == 200
                assert not [event async for event in changes]

    asyncio.run(run())


def test_equal_progress_tokens_and_request_ids_do_not_cross_session_cancellation(
    tmp_path: Path,
) -> None:
    async def run() -> None:
        authority = Authority(tmp_path)
        authority.provider()
        async with authority.serve() as client:
            first = await initialize(client)
            second = await initialize(client, "other")
            for session in (first, second):
                assert "result" in await rpc(client, session, "tools/list")

            def hold(value: str) -> dict:
                return {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "dev_effect",
                        "arguments": {"value": value},
                        "_meta": {"progressToken": "same"},
                    },
                }

            async with (
                client.stream("POST", "/mcp", headers=first, json=hold("hold-a")) as a,
                client.stream("POST", "/mcp", headers=second, json=hold("hold-b")) as b,
            ):
                left, right = messages(a), messages(b)
                for source, expected in ((left, "hold-a"), (right, "hold-b")):
                    progress = (await anext(source))["params"]
                    assert (progress["progressToken"], progress["message"]) == (
                        "same",
                        expected,
                    )
                assert (
                    await client.post(
                        "/mcp",
                        headers=first,
                        json={
                            "jsonrpc": "2.0",
                            "method": "notifications/cancelled",
                            "params": {"requestId": 3},
                        },
                    )
                ).status_code == 202
                assert "error" in await anext(left)
                release = await rpc(
                    client,
                    second,
                    "tools/call",
                    {"name": "dev_release", "arguments": {"after_cancel": True}},
                    request_id=4,
                )
                assert "result" in release
                assert (await anext(right))["params"]["message"] == "hold-b"
                assert (await anext(right))["result"]["content"][0]["text"] == "hold-b"
            assert sorted((tmp_path / "effects").read_text().splitlines()) == [
                "cancelled:hold-a",
                "hold-a",
                "hold-b",
            ]

    asyncio.run(run())


def test_official_sdk_client_after_ambiguous_loss_needs_rediscovery(
    tmp_path: Path,
) -> None:
    async def run() -> None:
        authority = Authority(tmp_path)
        authority.provider()
        async with authority.serve() as client:
            client.headers.update(headers())
            async with (
                streamable_http_client(
                    str(client.base_url.join("/mcp")), http_client=client
                ) as (incoming, outgoing, _),
                ClientSession(incoming, outgoing) as session,
            ):
                assert (await session.initialize()).instructions is None
                assert "dev_effect" in {
                    t.name for t in (await session.list_tools()).tools
                }
                with pytest.raises(McpError) as lost:
                    await session.call_tool("dev_effect", {"value": "lost"})
                data = lost.value.error.data
                assert (
                    isinstance(data, dict) and data["code"] == "DOWNSTREAM_UNAVAILABLE"
                )
                details = data["details"]
                assert (
                    details["dispatch"] == "unknown"
                    and details["server_name"] == "local"
                )
                assert details["recovery_attempted"] and details["recovery_eligible"]
                assert details["recovery_stage"] == "reconnect_succeeded"
                assert details["underlying_error"] == "downstream request failed"
                entries = [
                    e
                    for e in get_audit_entries().value or []
                    if isinstance(e, CallAuditEntry)
                ]
                assert [e.outcome for e in entries] == [AuditOutcome.SENT_UNKNOWN] * 2
                with pytest.raises(McpError):
                    await session.call_tool("dev_ping", {})
                assert "dev_ping" in {
                    t.name for t in (await session.list_tools()).tools
                }
                reply = await session.call_tool("dev_ping", {})
                assert (
                    isinstance(reply.content[0], types.TextContent)
                    and reply.content[0].text == "pong"
                )
            assert (tmp_path / "effects").read_text().splitlines() == ["lost"]

    asyncio.run(run())


class Gates:
    def __init__(self):
        self.held = Event()
        self.deliver = Event()
        self.redirect = Event()
        self.release = Event()
        self.cancellable = Event()
        self.cancelling = Event()
        self.hold_list = False


@pytest.fixture
def gates():
    return Gates()


@pytest.fixture
def http_peer(tmp_path: Path, gates):
    effects, openings = [], []
    streams = {}
    release = Event()
    release.set()

    class Peer(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/mcp":
                # Same-origin SSE discovery redirects remain safe.
                self.send_response(307)
                self.send_header("Location", "/events")
                self.end_headers()
                return
            if self.path != "/events":
                effects.append(self.path)
                self.send_error(404)
                return
            endpoint = f"/messages/{self.client_address[1]}"
            streams[endpoint] = self.wfile
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(f"event: endpoint\ndata: {endpoint}\n\n".encode())
                # Do not signal EOF just because a POST failed.
                self.rfile.read(1)
            finally:
                del streams[endpoint]

        def do_POST(self):
            if self.path == "/location":
                effects.append(self.path)
                self.send_error(400)
                return
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if "result" in request:  # Reply to a server ping.
                if self.headers.get("X-Redirect-Pong"):
                    self.send_response(308)
                    self.send_header("Location", "/location")
                    self.end_headers()
                    return
                release.wait(timeout=5)
                self.send_response(202)
                self.end_headers()
                return
            method = request["method"]
            if method == "notifications/cancelled":
                gates.cancelling.set()
                gates.deliver.wait(timeout=5)
                self.send_response(202)
                self.end_headers()
                return
            if method == "notifications/initialized":
                self.send_response(202)
                self.end_headers()
                return
            hold = notify = False
            reply = {"jsonrpc": "2.0", "id": request["id"]}
            if method == "initialize":
                openings.append(request["id"])
                if self.headers.get("X-Redirect-Initialize"):
                    self.send_response(303)
                    self.send_header("Location", "/location")
                    self.end_headers()
                    return
                reply["result"] = {
                    "protocolVersion": types.LATEST_PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "peer", "version": "1"},
                }
            elif method == "tools/list":
                if self.headers.get("X-Redirect-List"):
                    self.send_response(307)
                    self.send_header("Location", "/location")
                    self.end_headers()
                    return
                hold = gates.hold_list and len(openings) == 1
                name = "stale" if hold else "effect"
                reply["result"] = {"tools": [{"name": name, "inputSchema": {}}]}
                if not release.is_set():
                    # Hold the SDK's HTTP writer on the first pong and the
                    # gateway's unbuffered forwarding pump on the second.
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    for ping_id in ("first", "second"):
                        ping = {"jsonrpc": "2.0", "id": ping_id, "method": "ping"}
                        self.wfile.write(f"data: {json.dumps(ping)}\n\n".encode())
                    self.wfile.write(f"data: {json.dumps(reply)}\n\n".encode())
                    return
            else:
                assert method == "tools/call"
                case = request["params"]["arguments"]["case"]
                effects.append(case)
                if case == "cancellable":
                    self.send_response(202)
                    self.end_headers()
                    gates.cancellable.set()
                    return
                if case in ("notify", "held"):
                    notify = case == "notify"
                    hold = case == "held"
                    case = "next"
                if case in (307, 308, "control") and gates.held.is_set():
                    gates.redirect.set()
                    gates.release.wait(timeout=5)
                    if case == "control":
                        case = "next"
                if case in (307, 308):
                    self.send_response(case)
                    self.send_header("Location", "/location")
                    self.end_headers()
                    return
                if case in ("timeout", "gone"):
                    self.send_response(202 if case == "timeout" else 404)
                    self.end_headers()
                    return
                if case == "foreign":
                    reply["id"] = request["id"] + 100
                    case = types.INVALID_PARAMS
                if case == "terminated":
                    reply["id"] = str(request["id"])
                    reply["error"] = {"code": 32600, "message": "Session terminated"}
                elif case == "next":
                    reply["result"] = {"content": [{"type": "text", "text": "ok"}]}
                elif case == "invalid":
                    reply["result"] = {
                        "content": [],
                        "structuredContent": "not-an-object",
                    }
                else:
                    reply["error"] = {
                        "code": case,
                        "message": "private provider message",
                    }
            stream = streams.get(self.path)
            if stream is not None:
                # Accept this POST so the serial legacy writer can send the next.
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.end_headers()
            if notify:
                if stream is None:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    stream = self.wfile
                change = {
                    "jsonrpc": "2.0",
                    "method": "notifications/tools/list_changed",
                }
                stream.write(f"data: {json.dumps(change)}\n\n".encode())
            if hold:
                if self.headers.get("X-Redirect-Pong"):
                    ping = {"jsonrpc": "2.0", "id": request["id"], "method": "ping"}
                    stream.write(f"data: {json.dumps(ping)}\n\n".encode())
                gates.held.set()
                gates.deliver.wait(timeout=5)
            if stream is not None:
                stream.write(f"data: {json.dumps(reply)}\n\n".encode())
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            try:
                self.wfile.write(json.dumps(reply).encode())
            except BrokenPipeError:
                if not hold:  # SDK shutdown can close a gated HTTP request.
                    raise

    with ThreadingHTTPServer(("127.0.0.1", 0), Peer) as peer:
        authority = Authority(tmp_path)
        authority.config.servers["remote"] = ServerConfig(
            name="remote",
            url=f"http://127.0.0.1:{peer.server_port}/mcp",
            family="storage",
            default_posture=Posture.READ_ONLY,
        )
        thread = Thread(target=peer.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield authority, effects, openings, release
        finally:
            release.set()
            gates.release.set()
            gates.deliver.set()
            peer.shutdown()
            thread.join()


@pytest.mark.parametrize(
    "cases",
    [
        (
            types.INVALID_PARAMS,
            408,
            types.CONNECTION_CLOSED,
            "foreign",
            "timeout",
            "gone",
        ),
        ("terminated", "invalid", "gone"),
    ],
    ids=["errors-and-timeouts", "peer-returns-vs-http-404"],
)
def test_downstream_wire_error_is_distinct_from_local_timeout_and_http_404(
    http_peer, cases, monkeypatch: pytest.MonkeyPatch
) -> None:
    authority, effects, openings, _ = http_peer
    if "timeout" in cases:
        # Configure the real SDK's public timeout, without replacing send_request.
        monkeypatch.setattr(
            downstream_clients,
            "ClientSession",
            partial(ClientSession, read_timeout_seconds=timedelta(seconds=0.5)),
        )

    async def run():
        async with authority.serve() as client:
            bound = await initialize(client)
            assert "result" in await rpc(client, bound, "tools/list")
            for case in cases:
                response = await rpc(
                    client,
                    bound,
                    "tools/call",
                    {
                        "name": "effect",
                        "arguments": {"case": case},
                    },
                )
                details = response["error"]["data"]["details"]
                returned = case not in ("foreign", "timeout", "gone")
                assert details["dispatch"] == ("returned" if returned else "unknown")
                assert details["recovery_attempted"] is (case == "gone")
                assert details["recovery_stage"] == (
                    "reconnect_succeeded" if case == "gone" else "not_attempted"
                )
                assert len(openings) == (2 if case == "gone" else 1)
                entries = (
                    await client.get("/operator/audit", headers=headers("operator"))
                ).json()["entries"]
                assert len(entries) == 2 * len(effects)
                rows = entries[-2:]
                assert [r["attempt"]["hop"] for r in rows] == [
                    "client_gateway",
                    "gateway_provider",
                ]
                assert rows[0]["call_id"] == rows[1]["call_id"]
                assert [r["outcome"] for r in rows] == [
                    AuditOutcome.RETURNED_PROTOCOL_ERROR
                    if returned
                    else AuditOutcome.SENT_UNKNOWN
                ] * 2
                assert "private provider message" not in str((response, rows))
        assert effects == list(cases)

    asyncio.run(run())


@pytest.mark.parametrize("transport", ["http", "sse"])
@pytest.mark.parametrize(
    "header,phase", [("Initialize", "initialize"), ("List", "tools_list")]
)
def test_downstream_startup_redirect_fails_without_following(
    http_peer, transport, header, phase
):
    authority, effects, openings, _ = http_peer
    remote = authority.config.servers["remote"]
    remote.transport = transport
    remote.headers[f"X-Redirect-{header}"] = "yes"

    async def run():
        async with asyncio.timeout(3), authority.serve():
            snapshot = downstream.get_downstream_startup_snapshot()
            assert snapshot.degraded_reason == f"provider_{phase}_failed:remote"
        assert len(openings) == 1 and effects == []

    asyncio.run(run())


@pytest.mark.parametrize("transport", ["http", "sse"])
@pytest.mark.parametrize("status", [307, 308])
def test_downstream_post_redirect_recovers_without_replay(http_peer, transport, status):
    authority, effects, openings, _ = http_peer
    authority.config.servers["remote"].transport = transport

    async def run():
        async with authority.serve() as client:
            bound = await initialize(client)
            assert "result" in await rpc(client, bound, "tools/list")
            async with asyncio.timeout(3):
                response = await rpc(
                    client,
                    bound,
                    "tools/call",
                    {"name": "effect", "arguments": {"case": status}},
                )
            assert effects == [status]  # One effect, no /location hit.
            details = response["error"]["data"]["details"]
            assert details["dispatch"] == "unknown"
            assert details["recovery_stage"] == "reconnect_succeeded"
            rows = (
                await client.get("/operator/audit", headers=headers("operator"))
            ).json()["entries"]
            assert [row["attempt"] for row in rows] == [
                {"hop": "client_gateway", "number": 1},
                {"hop": "gateway_provider", "number": 1},
            ]
            assert rows[0]["call_id"] == rows[1]["call_id"]
            assert [row["outcome"] for row in rows] == [AuditOutcome.SENT_UNKNOWN] * 2
            assert "result" in await rpc(client, bound, "tools/list")
            reply = await rpc(
                client,
                bound,
                "tools/call",
                {"name": "effect", "arguments": {"case": "next"}},
            )
            assert reply["result"]["content"][0]["text"] == "ok"
        assert len(openings) == 2
        assert effects == [status, "next"]

    asyncio.run(run())


@pytest.mark.parametrize("transport", ["http", "sse"])
@pytest.mark.parametrize("reload", [False, True])
@pytest.mark.parametrize("status", [307, 308])
def test_redirect_with_concurrent_dispatch(http_peer, gates, transport, reload, status):
    asyncio.run(concurrent_calls(http_peer, gates, transport, reload, status))


def test_streamable_http_normal_drain(http_peer, gates):
    asyncio.run(concurrent_calls(http_peer, gates, "http", True, "control"))


def test_streamable_http_response_before_redirect_survives_drain(http_peer, gates):
    asyncio.run(
        concurrent_calls(http_peer, gates, "http", True, 307, deliver_first=True)
    )


def effect_call(client, bound, case, number):
    params = {"name": "effect", "arguments": {"case": case}}
    return rpc(client, bound, "tools/call", params, number)


async def publish_replacement(authority, tasks):
    registry = downstream.get_registry()
    original = registry.get_tool("effect").target_revision
    authority.config.servers["remote"].headers["X-Generation"] = "replacement"
    swap = tasks.create_task(on_config_changed(authority.config))
    while registry.get_tool("effect").target_revision == original:
        await asyncio.sleep(0.005)
    assert not swap.done()
    return swap


async def concurrent_calls(
    http_peer, gates, transport, reload, status, *, deliver_first=False
):
    authority, effects, openings, _ = http_peer
    remote = authority.config.servers["remote"]
    remote.transport = transport
    async with (
        asyncio.timeout(5),
        authority.serve() as client,
        asyncio.TaskGroup() as tasks,
    ):
        bound = await initialize(client)
        assert "result" in await rpc(client, bound, "tools/list")
        original = downstream.get_registry().get_tool("effect").target_revision
        (owner,) = [
            t for t in asyncio.all_tasks() if t.get_name() == "downstream:remote"
        ]

        call = partial(effect_call, client, bound)
        b = tasks.create_task(call("held", 3))
        assert await asyncio.to_thread(gates.held.wait, 3)
        a = tasks.create_task(call(status, 4))
        assert await asyncio.to_thread(gates.redirect.wait, 3)
        if reload:
            swap = await publish_replacement(authority, tasks)
        if deliver_first:
            gates.deliver.set()
            assert (await b)["result"]["content"][0]["text"] == "ok"
            assert not swap.done()
        gates.release.set()
        redirected = status != "control"
        if redirected:
            details = (await a)["error"]["data"]["details"]
            assert details["dispatch"] == "unknown"
            assert details["recovery_stage"] == (
                "not_attempted" if reload else "reconnect_succeeded"
            )
        else:
            assert (await a)["result"]["content"][0]["text"] == "ok"
        if transport == "sse" or not redirected:
            assert not owner.done() and not b.done()
            if reload:
                assert not swap.done()
            gates.deliver.set()
            assert (await b)["result"]["content"][0]["text"] == "ok"
        elif not deliver_first:
            # The SDK's own request TaskGroup cannot deliver the gated reply.
            assert (await b)["error"]["data"]["details"]["dispatch"] == "unknown"
        if reload:
            assert (await swap).is_ok
        await owner
        assert owner.cancelling() == 0
        rows = (
            await client.get("/operator/audit", headers=headers("operator"))
        ).json()["entries"]
        a_outcome = (
            AuditOutcome.SENT_UNKNOWN if redirected else AuditOutcome.RETURNED_SUCCESS
        )
        b_outcome = (
            AuditOutcome.SENT_UNKNOWN
            if redirected and transport == "http" and not deliver_first
            else AuditOutcome.RETURNED_SUCCESS
        )
        assert sorted(row["outcome"] for row in rows) == sorted(
            [a_outcome, b_outcome] * 2
        )
        assert downstream.get_registry().get_tool("effect").target_revision != original
        assert "result" in await rpc(client, bound, "tools/list")
        assert (await call("next", 5))["result"]["content"][0]["text"] == "ok"
    assert len(openings) == 2 and effects == ["held", status, "next"]


@pytest.mark.parametrize("transport", ["http", "sse"])
def test_redirect_rejects_queued_writes_without_losing_deliverable_calls(
    http_peer, gates, transport
):
    authority, effects, openings, _ = http_peer
    authority.config.servers["remote"].transport = transport

    async def run():
        async with (
            asyncio.timeout(5),
            authority.serve() as client,
            asyncio.TaskGroup() as tasks,
        ):
            bound = await initialize(client)
            assert "result" in await rpc(client, bound, "tools/list")
            b = tasks.create_task(
                downstream.call_tool("remote", "effect", {"case": "held"})
            )
            assert await asyncio.to_thread(gates.held.wait, 3)
            cancelled = tasks.create_task(
                downstream.call_tool("remote", "effect", {"case": "cancellable"})
            )
            assert await asyncio.to_thread(gates.cancellable.wait, 3)
            a = tasks.create_task(
                downstream.call_tool("remote", "effect", {"case": 307})
            )
            assert await asyncio.to_thread(gates.redirect.wait, 3)
            if transport == "http":
                # Requests run concurrently but a notification holds the SDK writer.
                cancelled.cancel()
                assert await asyncio.to_thread(gates.cancelling.wait, 3)
            queued = [
                tasks.create_task(
                    rpc(
                        client,
                        bound,
                        "tools/call",
                        {"name": "effect", "arguments": {"case": "queued"}},
                        n,
                    )
                )
                for n in (3, 4)
            ]
            while in_flight_count() != len(queued):
                await asyncio.sleep(0.005)
            gates.release.set()
            assert (await a).error.details["dispatch"] == "unknown"
            for task in queued:
                assert (await task)["error"]["data"]["details"][
                    "dispatch"
                ] == "not_sent"
            rows = (
                await client.get("/operator/audit", headers=headers("operator"))
            ).json()["entries"]
            assert [(row["outcome"], row["attempt"]["hop"]) for row in rows] == [
                (AuditOutcome.NOT_SENT, "client_gateway")
            ] * 2
            if transport == "sse":
                cancelled.cancel()  # The writer is already closed.
                assert not b.done()
                gates.deliver.set()
                assert (await b).value["content"][0]["text"] == "ok"
            else:
                assert (await b).error.details["dispatch"] == "unknown"
            with pytest.raises(asyncio.CancelledError):
                await cancelled
        assert len(openings) == 2 and effects == ["held", "cancellable", 307]

    asyncio.run(run())


def test_legacy_sse_redirected_pong_does_not_abort_matching_client_id(http_peer, gates):
    authority, effects, openings, _ = http_peer
    remote = authority.config.servers["remote"]
    remote.transport = "sse"
    remote.headers["X-Redirect-Pong"] = "yes"

    async def run():
        async with asyncio.timeout(5), authority.serve(), asyncio.TaskGroup() as tasks:
            call = tasks.create_task(
                downstream.call_tool("remote", "effect", {"case": "held"})
            )
            while len(openings) < 2:
                await asyncio.sleep(0.005)
            assert not call.done()
            gates.deliver.set()
            assert (await call).value["content"][0]["text"] == "ok"
        assert len(openings) == 2 and effects == ["held"]

    asyncio.run(run())


@pytest.mark.parametrize("transport", ["sse", "http"])
@pytest.mark.parametrize("reload", [False, True])
@pytest.mark.parametrize("status", [307, 308])
def test_manual_refresh_during_sibling_redirect(
    http_peer, gates, transport, reload, status
):
    authority, effects, openings, _ = http_peer
    remote = authority.config.servers["remote"]
    remote.transport = transport
    changes = []

    async def changed():
        changes.append(downstream.get_all_tools())

    async def run():
        async with (
            asyncio.timeout(5),
            authority.serve() as client,
            asyncio.TaskGroup() as tasks,
        ):
            bound = await initialize(client)
            assert "result" in await rpc(client, bound, "tools/list")
            # A voluntary refresh, unlike a list_changed invalidation, permits
            # a sibling dispatch while its listing is in flight.
            gates.hold_list = True
            old = downstream.get_registry().get_tool("effect")
            (owner,) = [
                t for t in asyncio.all_tasks() if t.get_name() == "downstream:remote"
            ]
            refresh = tasks.create_task(downstream.re_enumerate("remote"))
            assert await asyncio.to_thread(gates.held.wait, 3)
            # The only outstanding SDK request is the peer's gated tools/list.
            # Observe its typed result, not just a successful socket write.
            (listing,) = [
                task
                for task in asyncio.all_tasks()
                if task.get_coro().__qualname__
                == ClientSession.send_request.__qualname__
            ]
            registry = downstream.get_registry()

            call = partial(effect_call, client, bound)
            a = tasks.create_task(call(status, 3))
            assert await asyncio.to_thread(gates.redirect.wait, 3)
            if reload:
                swap = await publish_replacement(authority, tasks)
            gates.release.set()
            details = (await a)["error"]["data"]["details"]
            assert details["dispatch"] == "unknown"
            assert details["recovery_stage"] == (
                "not_attempted" if reload else "reconnect_succeeded"
            )
            assert effects == [status]
            rows = (
                await client.get("/operator/audit", headers=headers("operator"))
            ).json()["entries"]
            assert [row["outcome"] for row in rows] == [AuditOutcome.SENT_UNKNOWN] * 2
            fresh = registry.get_tool("effect")
            assert fresh.target_revision != old.target_revision
            downstream.set_change_callback(changed)
            if transport == "sse":
                assert not owner.done() and not refresh.done() and not listing.done()
                if reload:
                    assert not swap.done()
                gates.deliver.set()
            # Streamable HTTP's failed SDK task group must settle without a reply.
            await owner
            assert not refresh.cancelled()
            assert (await refresh).is_err
            if transport == "sse":
                assert [tool.name for tool in listing.result().tools] == ["stale"]
            if reload:
                assert (await swap).is_ok
            assert not changes
            assert (
                registry.get_tool("effect") is fresh
                and registry.get_tool("stale") is None
            )
            assert "result" in await rpc(client, bound, "tools/list")
            reply = await call("next", 4)
            assert reply["result"]["content"][0]["text"] == "ok"
        assert len(openings) == 2 and effects == [status, "next"]

    asyncio.run(run())


@pytest.mark.parametrize("transport", ["sse", "http"])
def test_invalidated_notification_refresh_drains_without_republishing(
    http_peer, gates, transport
):
    authority, effects, openings, _ = http_peer
    remote = authority.config.servers["remote"]
    remote.transport = transport

    async def run():
        async with (
            asyncio.timeout(5),
            authority.serve() as client,
            asyncio.TaskGroup() as tasks,
        ):
            bound = await initialize(client)
            assert "result" in await rpc(client, bound, "tools/list")
            registry = downstream.get_registry()
            original = registry.get_tool("effect")
            gates.hold_list = True
            assert (
                await downstream.call_tool("remote", "effect", {"case": "notify"})
            ).is_ok
            assert await asyncio.to_thread(gates.held.wait, 3)
            ((old, refresh),) = downstream._refreshes.items()
            assert registry.get_tool("effect") is None
            assert "error" in await effect_call(client, bound, 307, 3)
            assert (await rpc(client, bound, "tools/list"))["result"]["tools"] == []
            assert effects == ["notify"]
            rows = (
                await client.get("/operator/audit", headers=headers("operator"))
            ).json()["entries"]
            assert [row["outcome"] for row in rows] == [AuditOutcome.NOT_SENT]
            remote.headers["X-Generation"] = "replacement"
            swap = tasks.create_task(on_config_changed(authority.config))
            while (fresh := registry.get_tool("effect")) is None:
                await asyncio.sleep(0.005)
            assert fresh.target_revision != original.target_revision
            assert not old.owner.done() and not refresh.done() and not swap.done()
            gates.deliver.set()
            assert (await swap).is_ok
            await refresh
            assert (
                old.owner.done() and old.inventory is None and not downstream._refreshes
            )
            assert (
                registry.get_tool("effect") is fresh
                and registry.get_tool("stale") is None
            )
            assert "result" in await rpc(client, bound, "tools/list")
            reply = await effect_call(client, bound, "next", 4)
            assert reply["result"]["content"][0]["text"] == "ok"
        assert len(openings) == 2 and effects == ["notify", "next"]

    asyncio.run(run())


def test_legacy_sse_list_drains_after_sibling_redirect(http_peer, gates):
    authority, effects, openings, _ = http_peer
    authority.config.servers["remote"].transport = "sse"

    async def run():
        async with asyncio.timeout(5), authority.serve(), asyncio.TaskGroup() as tasks:
            gates.hold_list = True
            listing = tasks.create_task(downstream.re_enumerate("remote"))
            assert await asyncio.to_thread(gates.held.wait, 3)
            gates.release.set()
            result = await downstream.call_tool("remote", "effect", {"case": 308})
            assert result.error.details["recovery_stage"] == "reconnect_succeeded"
            assert not listing.done()
            shutdown = tasks.create_task(downstream.disconnect_all())
            while downstream.get_connected_server_names():
                await asyncio.sleep(0)
            assert not shutdown.done()
            gates.deliver.set()
            assert "stale refresh" in (await listing).error
            await shutdown
        assert len(openings) == 2 and effects == [308]

    asyncio.run(run())


def test_cancel_before_downstream_send_settles_not_sent(http_peer) -> None:
    authority, effects, openings, release = http_peer
    release.clear()

    async def run():
        async with authority.serve() as client, asyncio.timeout(3):
            bound = await initialize(client)
            assert "result" in await rpc(client, bound, "tools/list")
            async with asyncio.TaskGroup() as tasks:
                call = tasks.create_task(
                    rpc(
                        client,
                        bound,
                        "tools/call",
                        {"name": "effect", "arguments": {"case": "cancelled"}},
                        request_id=3,
                    )
                )
                try:
                    while not in_flight_count():
                        await asyncio.sleep(0)
                    cancelled = await client.post(
                        "/mcp",
                        headers=bound,
                        json={
                            "jsonrpc": "2.0",
                            "method": "notifications/cancelled",
                            "params": {"requestId": 3},
                        },
                    )
                    assert cancelled.status_code == 202 and "error" in await call
                    while in_flight_count():
                        await asyncio.sleep(0)
                finally:
                    release.set()
            # Drain the same transport past the cancelled request.
            assert (await downstream.re_enumerate("remote")).is_ok
            (entry,) = (
                await client.get("/operator/audit", headers=headers("operator"))
            ).json()["entries"]
            assert entry["attempt"]["hop"] == "client_gateway"
            assert entry["verdict"] == "allow"
            assert entry["outcome"] == AuditOutcome.NOT_SENT
        assert len(openings) == 1 and effects == []

    asyncio.run(run())


def test_audit_persistence_failure_does_not_mask_or_repeat_effect(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    authority = Authority(tmp_path)
    authority.provider()

    async def run() -> None:
        async with authority.serve() as client:
            # Fail only after admission: startup must reject an invalid sink.
            output = tmp_path / "audit.jsonl"
            output.unlink()
            output.mkdir()
            bound = await initialize(client)
            assert "result" in await rpc(client, bound, "tools/list")
            reply = await rpc(
                client,
                bound,
                "tools/call",
                {"name": "dev_effect", "arguments": {"value": "committed"}},
            )
            assert reply["result"]["content"][0]["text"] == "committed"
            assert (tmp_path / "effects").read_text().splitlines() == ["committed"]
            assert "Audit persistence failed" in caplog.text
            assert "committed" not in caplog.text
            entries = (
                await client.get("/operator/audit?limit=2", headers=headers("operator"))
            ).json()["entries"]
            assert len(entries) == 2 and entries[0]["call_id"] == entries[1]["call_id"]
            assert {e["outcome"] for e in entries} == {"returned_success"}

    asyncio.run(run())

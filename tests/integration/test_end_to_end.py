"""Trace CLI credentials and SDK messages through a real gateway and provider."""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import signal
import socket
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from time import monotonic

import httpx
import pytest
import uvicorn
from mcp import types
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse

from test_mcp_auth_wire import INIT, Authority, initialize, rpc
from test_mcp_session_recovery import messages
from tela import __version__
from tela.commands.connect_bridge import ADMISSION_WAIT_SECONDS
from tela.core.models import LockfileData, VerifiedGrant
from tela.shell import gateway, gateway_runtime, lockfile
from tela.shell.connection_reaper import ConnectionReaper
from tela.shell.mcp_admission_contract import is_warming_admission_body
from tela.shell.reload import on_config_changed

ROOT = Path(__file__).resolve().parents[2]


class Runtime:
    def __init__(self, root: Path):
        self.root = root
        self.home = root / "home"
        self.home.mkdir()
        self.discovery = self.home / ".tela/gateway.lock"
        self.config = root / "tela.yaml"
        self.grant_file = root / "grants.json"
        self.effects = root / "effects"
        self.env = {
            "HOME": str(self.home),
            "PATH": os.defpath,
            "PYTHONPATH": os.environ.get("PYTHONPATH", str(ROOT / "src")),
            "MYPYPATH": os.environ.get("MYPYPATH", str(ROOT / "src")),
        }
        self.config_data = {
            "version": "0.3.0",
            "profiles": {
                "dev": {"capabilities": {"storage": "read_only"}},
                "ops": {"capabilities": {"storage": "read_write"}},
            },
            "servers": {
                "local": {
                    "command": sys.executable,
                    "args": [
                        str(
                            Path(__file__).parents[1]
                            / "fixtures/fastmcp_stdio_server.py"
                        )
                    ],
                    "family": "storage",
                    "default_posture": "read_only",
                    "tool_overrides": {"effect": {"posture": "read_write"}},
                    "instructions": "first instructions",
                    "env": {"TELA_TEST_EFFECT_FILE": str(self.effects)},
                },
            },
            "audit": {"output": str(root / "audit.jsonl")},
        }
        self.write_config()
        self.grants = {}
        for name, profile in (
            ("dev", "dev"),
            ("ops", "ops"),
            ("missing", "missing"),
            ("operator", None),
        ):
            token = f"opaque-{name}"
            credential = self.root / name
            credential.write_text(token + "\n")
            credential.chmod(0o600)
            self.grants[name] = VerifiedGrant(
                grant_id=name,
                grant_digest=sha256(token.encode()).hexdigest(),
                subject="alice",
                audience="gateway",
                role="data" if profile else "operator",
                profile_id=profile,
                expires_at=datetime.now(UTC) + timedelta(minutes=2),
            )
        self.write_grants()

    def write_config(self) -> None:
        self.config.write_text(json.dumps(self.config_data))

    def write_grants(self) -> None:
        next_file = self.root / "next-grants.json"
        next_file.write_text(
            json.dumps(
                {
                    "audience": "gateway",
                    "grants": [
                        grant.model_dump(mode="json") for grant in self.grants.values()
                    ],
                }
            )
        )
        next_file.chmod(0o600)
        next_file.replace(self.grant_file)

    @asynccontextmanager
    async def process(
        self,
        command: str,
        *args: str | Path,
        cwd: Path | None = None,
        home: Path | None = None,
        prelude: str = "",
    ) -> AsyncIterator[asyncio.subprocess.Process]:
        optimize = ["-O"] if sys.flags.optimize else []
        entrypoint = (
            [
                "-c",
                prelude
                + "\nimport runpy; runpy.run_module('tela', run_name='__main__')",
            ]
            if prelude
            else ["-m", "tela"]
        )
        with (self.root / f"{command}.stderr").open("ab") as stderr:
            child = await asyncio.create_subprocess_exec(
                sys.executable,
                *optimize,
                *entrypoint,
                command,
                *map(str, args),
                cwd=cwd or self.root,
                env=self.env if home is None else {**self.env, "HOME": str(home)},
                stderr=stderr,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                limit=4 * 1024**2,
            )
            try:
                yield child
            finally:
                if child.returncode is None:
                    child.terminate()
                    try:
                        await asyncio.wait_for(child.communicate(), timeout=5)
                    except TimeoutError:
                        child.kill()
                        await child.communicate()

    @asynccontextmanager
    async def serve(
        self, *args: str, wait_ready: bool = True
    ) -> AsyncIterator[httpx.AsyncClient]:
        async with self.process(
            "serve",
            "--config",
            self.config,
            "--grant-file",
            self.grant_file,
            "--documentation-grant",
            "dev",
            "--idle-timeout",
            "0",
            *args,
        ) as daemon:
            async with asyncio.timeout(8):
                while not self.discovery.exists():
                    assert daemon.returncode is None, (
                        self.root / "serve.stderr"
                    ).read_text()
                    await asyncio.sleep(0.02)
            published = LockfileData.model_validate_json(self.discovery.read_bytes())
            assert published.pid == daemon.pid
            assert published.version == __version__
            assert published.config_path == str(self.config.resolve())
            assert self.discovery.stat().st_mode & 0o777 == 0o600
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{published.port}",
                trust_env=False,
            ) as client:
                # Discovery precedes convergence. Observe actual data-plane readiness.
                if wait_ready:
                    async with asyncio.timeout(8):
                        while (
                            opening := await client.post(
                                "/mcp", headers=_headers("dev"), json=INIT
                            )
                        ).status_code == 503:
                            await asyncio.sleep(0.02)
                        assert opening.status_code == 200, opening.text
                        ready = {
                            **_headers("dev"),
                            "Mcp-Session-Id": opening.headers["mcp-session-id"],
                        }
                        assert (
                            await client.delete("/mcp", headers=ready)
                        ).status_code == 200
                yield client
        assert not self.discovery.exists()

    def bridge(
        self,
        name: str,
        config: str | Path | None = None,
        *args: str,
        home: Path | None = None,
        prelude: str = "",
    ):
        return self.process(
            "connect",
            "--config",
            config or self.config,
            "--credential-file",
            self.root / name,
            *args,
            home=home,
            prelude=prelude,
        )

    @asynccontextmanager
    async def hold_provider(self):
        barrier = self.root / "provider-barrier"
        provider = self.config_data["servers"]["local"]
        (program,) = provider["args"]
        provider["args"] = [
            "-c",
            "import fcntl, runpy, sys\n"
            "with open(sys.argv[1]) as gate:\n"
            "    fcntl.flock(gate, fcntl.LOCK_SH)\n"
            "runpy.run_path(sys.argv[2], run_name='__main__')\n",
            str(barrier),
            program,
        ]
        self.write_config()
        with barrier.open("w") as gate:
            fcntl.flock(gate, fcntl.LOCK_EX)
            yield lambda: fcntl.flock(gate, fcntl.LOCK_UN)


@asynccontextmanager
async def observe_bridge(
    runtime: Runtime, upstream: httpx.AsyncClient, *, plain_503: bool = False
):
    """Relay the bridge's real traffic, without polling /mcp on its behalf."""
    posts = asyncio.Queue()
    hop_headers = {b"host", b"connection", b"transfer-encoding"}

    async def relay(scope, receive, send):
        request = Request(scope, receive)
        body = await request.body()
        headers = [(k, v) for k, v in request.headers.raw if k not in hop_headers]
        async with upstream.stream(
            request.method,
            request.url.path,
            headers=headers,
            content=body,
            timeout=httpx.Timeout(5, read=None),
        ) as original:
            post = request.method == "POST" and request.url.path == "/mcp"
            streaming = original.headers.get("content-type", "").startswith(
                "text/event-stream"
            )
            if streaming:
                response = StreamingResponse(original.aiter_raw(), original.status_code)
                if post:
                    posts.put_nowait((json.loads(body), original))
            else:
                response = Response(await original.aread(), original.status_code)
            if plain_503 and post and original.status_code == 503:
                # A front end can emit an ordinary 503, even with matching prose.
                response = Response(
                    b'{"error":"ADMISSION_REJECTED_WARMING: retry"}', 503
                )
            else:
                response.raw_headers = [
                    (k, v)
                    for k, v in original.headers.raw
                    if k.lower() not in hop_headers
                ]
            await response(scope, receive, send)
            if post and not streaming:
                posts.put_nowait((json.loads(body), original))

    # Keep the actual serve discovery record unchanged. Only this observer's
    # bridge resolves the relay port; health and PID still come from serve.
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        published = LockfileData.model_validate_json(runtime.discovery.read_bytes())
        home = runtime.root / "observed-home"
        discovery = home / ".tela/gateway.lock"
        discovery.parent.mkdir(parents=True, mode=0o700)
        discovery.write_text(
            published.model_copy(
                update={"port": listener.getsockname()[1]}
            ).model_dump_json()
        )
        discovery.chmod(0o600)
        server = uvicorn.Server(
            uvicorn.Config(
                relay,
                lifespan="off",
                ws="none",
                access_log=False,
                timeout_graceful_shutdown=2,
            )
        )
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(3):
                while not server.started:
                    assert not task.done()
                    await asyncio.sleep(0.01)
            yield home, posts
        finally:
            server.should_exit = True
            await task


async def observe_warming(posts, *, identity):
    async with asyncio.timeout(6):
        for _ in range(4):
            message, response = await posts.get()
            assert message == {**INIT, "id": identity}
            assert response.status_code == 503, response.text
            assert is_warming_admission_body(response.content), response.text
            assert "mcp-session-id" not in response.headers


def _headers(name: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer opaque-{name}",
        "Accept": "application/json, text/event-stream",
    }


async def send(bridge, method, params=None, *, identity=None):
    assert bridge.stdin is not None
    message = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    if identity is not None:
        message["id"] = identity
    bridge.stdin.write(json.dumps(message).encode() + b"\n")
    await bridge.stdin.drain()


async def receive(bridge, *, timeout=6):
    assert bridge.stdout is not None
    line = await asyncio.wait_for(bridge.stdout.readline(), timeout=timeout)
    assert line, "bridge closed before delivering an MCP message"
    return json.loads(line)


async def reply(bridge, identity):
    async with asyncio.timeout(6):
        while (message := await receive(bridge)).get("id") != identity:
            assert "method" in message, message
    return message


async def request(bridge, identity, method, params=None):
    await send(bridge, method, params, identity=identity)
    return await reply(bridge, identity)


async def admit(bridge, identity=1):
    handshake = await request(bridge, identity, "initialize", INIT["params"])
    result = types.InitializeResult.model_validate(handshake["result"])
    assert result.serverInfo.version == __version__ and result.instructions is None
    await send(bridge, "notifications/initialized")


def call(name, **arguments):
    return {"name": name, "arguments": arguments}


def text(response):
    result = types.CallToolResult.model_validate(response["result"])
    assert not result.isError
    (content,) = result.content
    assert isinstance(content, types.TextContent)
    return content.text


def test_two_profiles_and_document_permission_over_http_and_bridge(tmp_path):
    async def run():
        runtime = Runtime(tmp_path)
        async with runtime.serve() as client:
            async with observe_bridge(runtime, client) as (home, posts):
                for name, status in (("operator", 401), ("missing", 403)):
                    async with runtime.bridge(name, home=home) as rejected:
                        result = await request(
                            rejected, 1, "initialize", INIT["params"]
                        )
                        error = result["error"]
                        assert error["data"]["code"] == "MCP_ADMISSION_REJECTED"
                        assert error["message"] == f"MCP_FORWARD_FAILED: http {status}"
                        assert await asyncio.wait_for(rejected.wait(), timeout=5) == 1
                    message, denied = posts.get_nowait()
                    assert message == INIT
                    assert denied.status_code == status
                    assert "mcp-session-id" not in denied.headers
                    assert posts.empty()
            assert (
                await client.get("/status", headers=_headers("dev"))
            ).status_code == 401
            assert (
                await client.get("/status", headers=_headers("operator"))
            ).status_code == 200
            dev, ops = await initialize(client, "dev"), await initialize(client, "ops")
            async with (
                runtime.bridge("dev") as bridge_dev,
                runtime.bridge("ops") as bridge_ops,
            ):
                await admit(bridge_dev)
                await admit(bridge_ops)
                for profile, bound, bridge in (
                    ("dev", dev, bridge_dev),
                    ("ops", ops, bridge_ops),
                ):
                    http_tools = (await rpc(client, bound, "tools/list"))["result"][
                        "tools"
                    ]
                    stdio_tools = (await request(bridge, 2, "tools/list"))["result"][
                        "tools"
                    ]
                    assert http_tools == stdio_tools
                    names = {tool["name"] for tool in http_tools}
                    assert names >= {"ping", "echo"}
                    assert ("effect" in names) == (profile == "ops")
                    http_call = await rpc(
                        client,
                        bound,
                        "tools/call",
                        call("effect", value=f"{profile}-http"),
                    )
                    stdio_call = await request(
                        bridge,
                        7,
                        "tools/call",
                        call("effect", value=f"{profile}-stdio"),
                    )
                    if profile == "ops":
                        assert text(http_call) == "ops-http"
                        assert text(stdio_call) == "ops-stdio"
                    else:
                        assert "error" in http_call and "error" in stdio_call
                    assert (
                        text(await rpc(client, bound, "tools/call", call("ping")))
                        == "pong"
                    )
                    assert (
                        text(await request(bridge, 3, "tools/call", call("ping")))
                        == "pong"
                    )
                    assert "error" in await rpc(
                        client, bound, "tools/call", call("missing_tool")
                    )
                    assert "error" in await request(
                        bridge, 4, "tools/call", call("missing_tool")
                    )
                status, probe = [
                    (await client.get(path, headers=_headers("operator"))).json()
                    for path in ("/status", "/operator/probe")
                ]
                assert status["total_tool_calls"] == 6

                def counts(snapshot):
                    return {
                        row["connection_id"]: (
                            row["profile_id"],
                            row["tool_call_count"],
                        )
                        for row in snapshot["connections"]
                    }

                assert counts(status) == counts(probe)
                assert sorted(counts(status).values()) == [
                    ("dev", 1),
                    ("dev", 1),
                    ("ops", 2),
                    ("ops", 2),
                ]
                (resource,) = (await rpc(client, dev, "resources/list"))["result"][
                    "resources"
                ]
                uri = {"uri": resource["uri"]}
                assert (await request(bridge_dev, 5, "resources/list"))["result"][
                    "resources"
                ] == [resource]
                for response in (
                    await rpc(client, dev, "resources/read", uri),
                    await request(bridge_dev, 6, "resources/read", uri),
                ):
                    assert (
                        response["result"]["contents"][0]["text"]
                        == "first instructions"
                    )
                assert not (await rpc(client, ops, "resources/list"))["result"][
                    "resources"
                ]
                assert not (await request(bridge_ops, 5, "resources/list"))["result"][
                    "resources"
                ]
                assert "error" in await rpc(client, ops, "resources/read", uri)
                assert "error" in await request(bridge_ops, 6, "resources/read", uri)
                assert runtime.effects.read_text().splitlines() == [
                    "ops-http",
                    "ops-stdio",
                ]

    asyncio.run(run())


def test_bridge_large_payload_progress_and_ambiguous_downstream_loss(tmp_path):
    async def run():
        runtime = Runtime(tmp_path)
        async with runtime.serve(), runtime.bridge("ops") as bridge:
            await admit(bridge)
            assert "result" in await request(bridge, 2, "tools/list")
            large = "x" * (1024**2 + 13)
            assert (
                text(await request(bridge, 3, "tools/call", call("echo", value=large)))
                == large
            )
            for identity, value in ((4, "hold-a"), (5, "hold-b")):
                await send(
                    bridge,
                    "tools/call",
                    {
                        **call("effect", value=value),
                        "_meta": {"progressToken": "same"},
                    },
                    identity=identity,
                )
            progress = [await receive(bridge) for _ in range(2)]
            assert {p["method"] for p in progress} == {"notifications/progress"}
            assert {
                (
                    p["params"]["progressToken"],
                    p["params"]["message"],
                    p["params"]["progress"],
                )
                for p in progress
            } == {
                ("same", "hold-a", 1),
                ("same", "hold-b", 1),
            }
            await send(
                bridge, "tools/call", call("release", after_cancel=False), identity=6
            )
            responses = [await receive(bridge) for _ in range(5)]
            assert {r["id"]: text(r) for r in responses if "id" in r} == {
                4: "hold-a",
                5: "hold-b",
                6: "released",
            }
            assert {
                (
                    p["params"]["progressToken"],
                    p["params"]["message"],
                    p["params"]["progress"],
                )
                for p in responses
                if "method" in p
            } == {
                ("same", "hold-a", 2),
                ("same", "hold-b", 2),
            }
            lost = await request(bridge, 7, "tools/call", call("effect", value="lost"))
            details = lost["error"]["data"]["details"]
            assert details["dispatch"] == "unknown"
            assert details["recovery_stage"] == "reconnect_succeeded"
            assert "error" in await request(bridge, 8, "tools/call", call("ping"))
            assert "result" in await request(bridge, 9, "tools/list")
            assert text(await request(bridge, 10, "tools/call", call("ping"))) == "pong"
            assert sorted(runtime.effects.read_text().splitlines()) == [
                "hold-a",
                "hold-b",
                "lost",
            ]

    asyncio.run(run())


def test_reload_rollback_and_live_document_reauthorization(tmp_path):
    async def run():
        runtime = Runtime(tmp_path)
        async with runtime.serve() as client, runtime.bridge("dev") as bridge:
            bound = await initialize(client, "dev")
            await admit(bridge)
            assert "result" in await rpc(client, bound, "tools/list")
            assert "result" in await request(bridge, 2, "tools/list")
            (original,) = (await rpc(client, bound, "resources/list"))["result"][
                "resources"
            ]
            uri = {"uri": original["uri"]}
            async with client.stream("GET", "/mcp", headers=bound) as events:
                assert events.status_code == 200
                changes = messages(events)
                assert (
                    text(await rpc(client, bound, "tools/call", call("ping"))) == "pong"
                )
                assert (
                    text(await request(bridge, 3, "tools/call", call("ping"))) == "pong"
                )
                provider = runtime.config_data["servers"]["local"]
                provider["command"] = str(tmp_path / "unavailable-provider")
                provider["instructions"] = "must not be published"
                runtime.write_config()
                async with asyncio.timeout(6):
                    while (
                        "config reload failed: DOWNSTREAM_CONNECT_FAILED"
                        not in (tmp_path / "serve.stderr").read_text()
                    ):
                        await asyncio.sleep(0.02)
                # Same previously discovered binding, no relist after rejection.
                assert (
                    text(await rpc(client, bound, "tools/call", call("ping"))) == "pong"
                )
                assert (
                    text(await request(bridge, 4, "tools/call", call("ping"))) == "pong"
                )
                assert (await rpc(client, bound, "resources/read", uri))["result"][
                    "contents"
                ][0]["text"] == "first instructions"
                provider["command"] = sys.executable
                provider["instructions"] = "replacement"
                runtime.write_config()
                assert (await asyncio.wait_for(anext(changes), 6))[
                    "method"
                ] == "notifications/resources/list_changed"
                (replacement,) = (await rpc(client, bound, "resources/list"))["result"][
                    "resources"
                ]
                assert replacement["uri"] != original["uri"]
                assert "error" in await rpc(client, bound, "resources/read", uri)
                assert "error" in await request(bridge, 5, "resources/read", uri)
                fresh_uri = {"uri": replacement["uri"]}
                assert (await request(bridge, 6, "resources/read", fresh_uri))[
                    "result"
                ]["contents"][0]["text"] == "replacement"
                provider["instructions"] = False
                runtime.write_config()
                assert (await asyncio.wait_for(anext(changes), 6))[
                    "method"
                ] == "notifications/resources/list_changed"
                assert not (await rpc(client, bound, "resources/list"))["result"][
                    "resources"
                ]
                assert "error" in await request(bridge, 7, "resources/read", fresh_uri)

    asyncio.run(run())


@pytest.mark.parametrize("command", ["serve", "connect"])
def test_config_traversal_does_not_fall_back_to_sibling_file(tmp_path, command):
    async def run():
        runtime = Runtime(tmp_path)
        (tmp_path / "not-a-directory").touch()
        for spelling in (
            "not-a-directory/../tela.yaml",
            "missing-dir/../tela.yaml",
            "tela.yaml/.",
            "tela.yaml/",
            "missing.yaml/.",
            "missing.yaml/",
        ):
            auth = (
                ("--grant-file", runtime.grant_file)
                if command == "serve"
                else ("--credential-file", tmp_path / "dev")
            )
            async with runtime.process(
                command, "--config", spelling, *auth
            ) as rejected:
                assert await asyncio.wait_for(rejected.wait(), 5) == 1
                assert await rejected.stdout.read() == b""
                log = tmp_path / f"{command}.stderr"
                assert "CONFIG_PATH_RESOLVE_ERROR:" in log.read_text()
                log.unlink()
                assert not runtime.discovery.parent.exists()

    asyncio.run(run())


def test_connect_pins_the_running_daemons_config_owner(tmp_path):
    async def run():
        runtime = Runtime(tmp_path)
        other = tmp_path / "different.yaml"
        other.write_bytes(runtime.config.read_bytes())
        alias = tmp_path / "alias.yaml"
        alias.symlink_to(runtime.config)
        async with runtime.serve() as client:
            discovery = runtime.discovery.read_bytes()
            async with runtime.bridge("dev", alias) as bridge:
                await admit(bridge)
                assert "result" in await request(bridge, 2, "tools/list")
                assert (
                    text(await request(bridge, 3, "tools/call", call("ping"))) == "pong"
                )
                alias.unlink()
                alias.symlink_to(other)
                # Explicit launch authority does not authorize adopting or replacing
                # another live configuration's discovery slot.
                async with runtime.bridge(
                    "dev", alias, "--allow-local-launch"
                ) as rejected:
                    assert await asyncio.wait_for(rejected.wait(), 5) == 1
                    assert (
                        "LOCKFILE_CONFIG_MISMATCH:"
                        in (tmp_path / "connect.stderr").read_text()
                    )
                    assert await rejected.stdout.read() == b""
                assert runtime.discovery.read_bytes() == discovery
                assert (await client.get("/health")).json()[
                    "pid"
                ] == LockfileData.model_validate_json(discovery).pid
                assert (
                    text(await request(bridge, 4, "tools/call", call("ping"))) == "pong"
                )
                bridge.stdin.close()
                assert await asyncio.wait_for(bridge.wait(), 5) == 0

    asyncio.run(run())


@pytest.mark.parametrize("limit", [None, 0, 1], ids=["default", "zero", "one"])
def test_discovery_precedes_warming_admission_and_bridge_converges(tmp_path, limit):
    async def run():
        runtime = Runtime(tmp_path)
        options = () if limit is None else ("--max-recovery-attempts", str(limit))
        async with (
            runtime.hold_provider() as release,
            runtime.serve(wait_ready=False) as client,
            observe_bridge(runtime, client) as (home, posts),
            runtime.bridge("ops", None, *options, home=home) as bridge,
        ):
            assert (await client.get("/health")).json()["ok"] is True
            await send(bridge, "initialize", INIT["params"], identity=1)
            await observe_warming(posts, identity=1)
            status = (await client.get("/status", headers=_headers("operator"))).json()
            assert status["state"] == "warming"
            assert status["active_connections"] == 0
            release()
            initialized = await reply(bridge, 1)
            assert initialized["result"]["serverInfo"]["version"] == __version__
            await send(bridge, "notifications/initialized")
            assert "result" in await request(bridge, 2, "tools/list")
            assert text(await request(bridge, 3, "tools/call", call("ping"))) == "pong"

            # A held call proves dispatch before the real gateway deletes the
            # session. Two such losses at limit=1 require a reset after recovery.
            sessions = []
            effects = []
            for epoch in range(2 if limit == 1 else int(limit == 0)):
                status = (
                    await client.get("/status", headers=_headers("operator"))
                ).json()
                (connection,) = status["connections"]
                sid = connection["connection_id"]
                assert sid not in sessions
                sessions.append(sid)
                identity = 4 + epoch * 4
                effect = f"hold-epoch-{epoch}"
                effects.append(effect)
                await send(
                    bridge,
                    "tools/call",
                    {**call("effect", value=effect), "_meta": {"progressToken": epoch}},
                    identity=identity,
                )
                assert (await receive(bridge))["params"]["message"] == effect
                assert (
                    await client.delete(
                        "/mcp", headers={**_headers("ops"), "Mcp-Session-Id": sid}
                    )
                ).status_code == 200
                failure = await reply(bridge, identity)
                assert failure["error"]["data"]["code"] == "MCP_RESPONSE_INTERRUPTED"
                if limit == 0:
                    denied = await request(
                        bridge, identity + 1, "initialize", INIT["params"]
                    )
                    assert (
                        denied["error"]["data"]["code"] == "BRIDGE_RECOVERY_EXHAUSTED"
                    )
                else:
                    await admit(bridge, identity + 1)
                    assert "result" in await request(bridge, identity + 2, "tools/list")
                    result = await request(
                        bridge, identity + 3, "tools/call", call("ping")
                    )
                    assert text(result) == "pong"

            bridge.stdin.close()
            assert await asyncio.wait_for(bridge.wait(), 5) == 0
            # Count the actual business POSTs as well as the provider effects.
            held_posts = []
            admitted = {}
            while not posts.empty():
                message, response = posts.get_nowait()
                if message["method"] == "initialize":
                    if message["id"] != 1 or response.status_code == 200:
                        assert message["id"] not in admitted
                        assert response.status_code == 200
                        admitted[message["id"]] = response.headers["mcp-session-id"]
                if (
                    message["method"] == "tools/call"
                    and message["params"]["name"] == "effect"
                ):
                    held_posts.append(message["params"]["arguments"]["value"])
            assert held_posts == effects
            assert list(admitted) == ([1, 5, 9] if limit == 1 else [1])
            assert len(set(admitted.values())) == len(admitted)
            if effects:
                assert [
                    line
                    for line in runtime.effects.read_text().splitlines()
                    if not line.startswith("cancelled:")
                ] == effects

    asyncio.run(run())


@pytest.mark.parametrize("end", ["timeout", "interrupt", "plain_503"])
def test_bridge_settles_while_gateway_stays_warming(tmp_path, end):
    # Binding Ledger Item A: 45s overall in production; use short independent
    # budgets to exercise real CLI expiry without holding the provider for 45s.
    assert ADMISSION_WAIT_SECONDS == 45.0
    admission_wait = 0.9
    prelude = (
        "from tela.commands import connect_bridge\n"
        f"connect_bridge.ADMISSION_WAIT_SECONDS = {admission_wait}\n"
        "connect_bridge.ADMISSION_POLL_SECONDS = 0.075\n"
        "connect_bridge.HTTP_TIMEOUT_SECONDS = 0.35"
        if end == "timeout"
        else ""
    )

    async def run():
        runtime = Runtime(tmp_path)
        async with (
            runtime.hold_provider(),
            runtime.serve(wait_ready=False) as client,
            observe_bridge(runtime, client, plain_503=end == "plain_503") as (
                home,
                posts,
            ),
            runtime.bridge("dev", home=home, prelude=prelude) as bridge,
        ):
            start = monotonic()
            await send(bridge, "initialize", INIT["params"], identity=1)
            if end != "plain_503":
                await observe_warming(posts, identity=1)
            if end == "interrupt":
                bridge.send_signal(signal.SIGINT)
            else:
                response = await receive(bridge, timeout=3 if end == "timeout" else 6)
                assert response["id"] == 1
                assert response["error"]["data"]["code"] == "MCP_ADMISSION_REJECTED"
                if end == "timeout":
                    assert response["error"]["message"] == (
                        "MCP_REQUEST_TIMEOUT: admission deadline expired"
                    )
                    assert monotonic() - start >= admission_wait
                else:
                    assert (
                        response["error"]["message"] == "MCP_FORWARD_FAILED: http 503"
                    )
            assert await asyncio.wait_for(bridge.wait(), 5) == 1
            assert await bridge.stdout.read() == b""
            if end == "interrupt":
                assert (
                    "ATTACH_INTERRUPTED:" in (tmp_path / "connect.stderr").read_text()
                )
            if end == "plain_503":
                message, original = posts.get_nowait()
                assert message == INIT and original.status_code == 503
                assert is_warming_admission_body(original.content)
                assert posts.empty()
            status = (await client.get("/status", headers=_headers("operator"))).json()
            assert status["state"] == "warming"
            assert status["active_connections"] == 0

    asyncio.run(run())


def test_remote_bridge_interrupts_stalled_tls_before_http(tmp_path):
    async def run():
        runtime = Runtime(tmp_path)
        with socket.create_server(("127.0.0.1", 0)) as listener:
            listener.setblocking(False)
            port = listener.getsockname()[1]
            async with runtime.bridge(
                "dev", None, "--server", f"https://localhost:{port}"
            ) as bridge:
                await send(bridge, "initialize", INIT["params"], identity=1)
                loop = asyncio.get_running_loop()
                connection, _ = await asyncio.wait_for(loop.sock_accept(listener), 5)
                reader, writer = await asyncio.open_connection(sock=connection)
                try:
                    async with asyncio.timeout(2):
                        header = await reader.readexactly(5)
                        assert header[:1] == b"\x16"
                        hello = await reader.readexactly(
                            int.from_bytes(header[3:5], "big")
                        )
                        assert hello[:1] == b"\x01"
                        bridge.send_signal(signal.SIGTERM)
                        assert await reader.read(1) == b""
                        assert await bridge.wait() == 1
                        assert await bridge.stdout.read() == b""
                finally:
                    writer.close()
                    await writer.wait_closed()
        assert "ATTACH_INTERRUPTED:" in (tmp_path / "connect.stderr").read_text()

    asyncio.run(run())


def test_bridge_refuses_terminal_startup_failure_without_warming_retry(
    tmp_path, monkeypatch
):
    async def run():
        runtime = Runtime(tmp_path)
        authority = Authority(tmp_path)
        authority.provider()
        authority.config.servers["duplicate"] = authority.config.servers[
            "local"
        ].model_copy(update={"name": "duplicate"})
        monkeypatch.setattr(lockfile, "LOCKFILE_PATH", runtime.discovery)
        async with authority.serve(converge=False) as client:
            assert lockfile.write_lockfile(
                LockfileData(
                    pid=os.getpid(),
                    host="127.0.0.1",
                    port=client.base_url.port,
                    config_path=str(runtime.config.resolve()),
                    version=__version__,
                    started_at=datetime.now(UTC).isoformat(),
                )
            ).is_ok
            async with (
                observe_bridge(runtime, client) as (home, posts),
                runtime.bridge("data", home=home) as bridge,
            ):
                await send(bridge, "initialize", INIT["params"], identity=1)
                await observe_warming(posts, identity=1)
                failure = await gateway.gateway_converge_startup()
                assert failure.error and failure.error.startswith("TOOL_CONFLICT:")
                while True:
                    message, response = await asyncio.wait_for(posts.get(), 5)
                    assert message == INIT
                    assert response.status_code == 503
                    if not is_warming_admission_body(response.content):
                        break
                assert response.json()["error"].startswith("GATEWAY_NOT_STARTED:")
                assert "mcp-session-id" not in response.headers
                denied = await reply(bridge, 1)
                assert denied["error"]["data"]["code"] == "MCP_ADMISSION_REJECTED"
                assert denied["error"]["message"] == "MCP_FORWARD_FAILED: http 503"
                assert await asyncio.wait_for(bridge.wait(), 5) == 1
                assert posts.empty()
                assert not gateway_runtime.get_session_registry_snapshot()

    asyncio.run(run())


def test_live_bridge_remains_callable_after_cwd_is_unlinked(tmp_path):
    async def run():
        runtime = Runtime(tmp_path)
        cwd = tmp_path / "bridge-cwd"
        cwd.mkdir()
        async with (
            runtime.serve(),
            runtime.process(
                "connect",
                "--config",
                runtime.config,
                "--credential-file",
                tmp_path / "dev",
                cwd=cwd,
            ) as bridge,
        ):
            await admit(bridge)
            assert "result" in await request(bridge, 2, "tools/list")
            assert text(await request(bridge, 3, "tools/call", call("ping"))) == "pong"
            cwd.rmdir()
            assert text(await request(bridge, 4, "tools/call", call("ping"))) == "pong"
            bridge.stdin.close()
            assert await asyncio.wait_for(bridge.wait(), 5) == 0

    asyncio.run(run())


@pytest.mark.parametrize("orphan", [False, True])
def test_direct_and_connect_share_idle_policy_and_protect_active_dispatch(
    tmp_path, monkeypatch, orphan
):
    runtime = Runtime(tmp_path)
    monkeypatch.setattr(lockfile, "LOCKFILE_PATH", runtime.discovery)
    authority = Authority(tmp_path)
    authority.provider()

    async def run():
        async with authority.serve() as client:
            assert lockfile.write_lockfile(
                LockfileData(
                    pid=os.getpid(),
                    host="127.0.0.1",
                    port=client.base_url.port,
                    config_path=str(runtime.config.resolve()),
                    version=__version__,
                    started_at=datetime.now(UTC).isoformat(),
                )
            ).is_ok
            async with runtime.bridge("data") as bridge:
                direct = await initialize(client)
                await admit(bridge)
                assert "result" in await rpc(client, direct, "tools/list")
                assert "result" in await request(bridge, 2, "tools/list")
                # Sweep a minute into idle without waiting or crossing grant expiry.
                reaper = ConnectionReaper(
                    use_runtime_config=True,
                    now=lambda: datetime.now(UTC) + timedelta(minutes=1),
                )
                ids = list(gateway_runtime.get_session_registry_snapshot())
                assert len(ids) == 2 and direct["Mcp-Session-Id"] in ids
                assert (await reaper.sweep()).reaped_stale == []
                params = {
                    **call("dev_effect", value="hold-http"),
                    "_meta": {"progressToken": 1},
                }
                await send(
                    bridge,
                    "tools/call",
                    {**params, "arguments": {"value": "hold-connect"}},
                    identity=3,
                )
                assert (await receive(bridge))["params"]["message"] == "hold-connect"
                async with client.stream(
                    "POST",
                    "/mcp",
                    headers=direct,
                    json={
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": params,
                    },
                ) as reply_stream:
                    updates = messages(reply_stream)
                    assert (await anext(updates))["params"]["message"] == "hold-http"
                    authority.config.reaper.native_idle_ttl_seconds = 1
                    assert (await on_config_changed(authority.config)).is_ok
                    assert (await reaper.sweep()).reaped_stale == []
                    probe = (
                        await client.get(
                            "/operator/probe", headers=_headers("operator")
                        )
                    ).json()
                    assert [
                        (c["in_flight"], c["tool_call_count"])
                        for c in probe["connections"]
                    ] == [(1, 1)] * 2
                    assert (
                        text(
                            await rpc(
                                client,
                                direct,
                                "tools/call",
                                call("dev_release", after_cancel=False),
                                request_id=4,
                            )
                        )
                        == "released"
                    )
                    assert text(await reply(bridge, 3)) == "hold-connect"
                    assert (await anext(updates))["params"]["progress"] == 2
                    assert text(await anext(updates)) == "hold-http"
                if orphan:
                    for cid in ids:
                        gateway_runtime.release_session(cid)
                swept = await reaper.sweep()
                assert (
                    swept.reaped_session_gone if orphan else swept.reaped_stale
                ) == ids
                assert gateway_runtime.get_runtime_connections_snapshot() == []
                assert (
                    await client.post("/mcp", headers=direct, json=INIT)
                ).status_code == 404
                assert "error" in await request(
                    bridge, 5, "tools/call", call("dev_ping")
                )
                assert runtime.effects.read_text().splitlines() == [
                    "hold-connect",
                    "hold-http",
                ]

    asyncio.run(run())


def test_bridge_idle_reap_requires_fresh_discovery_without_replay(tmp_path):
    async def run():
        runtime = Runtime(tmp_path)
        runtime.config_data["reaper"] = {
            "sweep_interval_seconds": 30,
            "native_idle_ttl_seconds": 0,
        }
        runtime.write_config()
        async with (
            runtime.serve(
                "--reaper-sweep-interval",
                "0.05",
                "--reaper-native-ttl",
                "0.75",
            ) as client,
            runtime.bridge("ops") as bridge,
        ):
            # Both CLI overrides must still win after a verified file reload.
            runtime.config_data["profiles"]["added"] = {}
            runtime.config_data["reaper"] = {
                "sweep_interval_seconds": 40,
                "native_idle_ttl_seconds": 60,
            }
            runtime.write_config()
            async with asyncio.timeout(4):
                while (
                    await client.get("/status", headers=_headers("operator"))
                ).json()["profile_count"] != 3:
                    await asyncio.sleep(0.02)

            async def count():
                payload = (
                    await client.get("/status", headers=_headers("operator"))
                ).json()
                assert type(payload["active_connections"]) is int
                assert isinstance(payload["connections"], list)
                assert len(payload["connections"]) == payload["active_connections"]
                return payload["active_connections"]

            assert await count() == 0  # Attaching a process is not MCP admission.
            await admit(bridge)
            assert "result" in await request(bridge, 2, "tools/list")
            assert (
                text(
                    await request(
                        bridge, 3, "tools/call", call("effect", value="before-idle")
                    )
                )
                == "before-idle"
            )
            assert await count() == 1
            async with asyncio.timeout(4):
                while await count():
                    await asyncio.sleep(0.02)
            assert "error" in await request(
                bridge, 4, "tools/call", call("effect", value="must-not-replay")
            )
            await admit(bridge, 5)
            assert "error" in await request(
                bridge, 6, "tools/call", call("effect", value="must-rediscover")
            )
            assert "result" in await request(bridge, 7, "tools/list")
            assert (
                text(
                    await request(
                        bridge, 8, "tools/call", call("effect", value="after-idle")
                    )
                )
                == "after-idle"
            )
            assert await count() == 1
            assert runtime.effects.read_text().splitlines() == [
                "before-idle",
                "after-idle",
            ]
            bridge.stdin.close()
            assert await asyncio.wait_for(bridge.wait(), 5) == 0
            assert await count() == 0

    asyncio.run(run())


def test_session_churn_leaves_live_peer_callable_and_releases_all_slots(tmp_path):
    async def run():
        runtime = Runtime(tmp_path)
        async with runtime.serve() as client:
            operator = _headers("operator")

            async def count():
                response = await client.get("/status", headers=operator)
                response.raise_for_status()
                return response.json()["active_connections"]

            retained = await initialize(client, "dev")
            assert "result" in await rpc(client, retained, "tools/list")
            for _ in range(3):
                peers = await asyncio.gather(
                    *(initialize(client, "ops") for _ in range(3))
                )
                assert await count() == 4
                closed = await asyncio.gather(
                    *(client.delete("/mcp", headers=peer) for peer in peers)
                )
                assert [response.status_code for response in closed] == [200, 200, 200]
                assert await count() == 1
                assert (
                    text(await rpc(client, retained, "tools/call", call("ping")))
                    == "pong"
                )
            assert (await client.delete("/mcp", headers=retained)).status_code == 200
            assert await count() == 0

    asyncio.run(run())


@pytest.mark.parametrize("end", ["expiry", "revocation"])
@pytest.mark.parametrize("exit_on_session_loss", [False, True], ids=["default", "exit"])
def test_live_grant_end_closes_stream_and_stops_bridge_dispatch(
    tmp_path, end, exit_on_session_loss
):
    options = ("--exit-on-session-loss",) if exit_on_session_loss else ()

    async def run():
        runtime = Runtime(tmp_path)
        if end == "expiry":
            runtime.grants["ops"].expires_at = datetime.now(UTC) + timedelta(seconds=4)
            runtime.write_grants()
        async with (
            runtime.serve() as client,
            runtime.bridge("ops", None, *options) as bridge,
        ):
            bound = await initialize(client, "ops")
            await admit(bridge)
            assert "result" in await rpc(client, bound, "tools/list")
            assert "result" in await request(bridge, 2, "tools/list")
            async with client.stream("GET", "/mcp", headers=bound) as events:
                assert events.status_code == 200
                await send(
                    bridge,
                    "tools/call",
                    {
                        **call("effect", value="hold-live"),
                        "_meta": {"progressToken": 0},
                    },
                    identity=3,
                )
                assert (await receive(bridge))["params"]["message"] == "hold-live"
                if end == "revocation":
                    runtime.grants["ops"].revoked = True
                    runtime.write_grants()
                assert await asyncio.wait_for(events.aread(), 6) == b""
                assert "error" in await reply(bridge, 3)
                assert not bridge.stdin.is_closing()
                if exit_on_session_loss:
                    assert await asyncio.wait_for(bridge.stdout.readline(), 3) == b""
                    assert await asyncio.wait_for(bridge.wait(), 1) == 0
                else:
                    for identity in (4, 6):
                        refusal = await request(
                            bridge,
                            identity,
                            "tools/call",
                            call("effect", value="must-not-dispatch"),
                        )
                        code = refusal["error"]["data"]["code"]
                        assert code == "MCP_SESSION_REQUIRED"
                    assert bridge.returncode is None
                assert (
                    await client.post(
                        "/mcp",
                        headers=bound,
                        json={
                            "jsonrpc": "2.0",
                            "id": 5,
                            "method": "tools/call",
                            "params": call("effect", value="must-not-dispatch"),
                        },
                    )
                ).status_code == 401
                effects = runtime.effects.read_text().splitlines()
                assert (
                    effects.count("hold-live") == 1
                    and "must-not-dispatch" not in effects
                )

    asyncio.run(run())

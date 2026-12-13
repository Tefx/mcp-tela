"""Trace CLI credentials and SDK messages through a real gateway and provider."""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

import httpx
import pytest
from mcp import types

from test_mcp_auth_wire import INIT, Authority, initialize, rpc
from test_mcp_session_recovery import messages
from tela import __version__
from tela.core.models import LockfileData, VerifiedGrant
from tela.shell import gateway_runtime, lockfile
from tela.shell.connection_reaper import ConnectionReaper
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
        self, command: str, *args: str | Path, cwd: Path | None = None
    ) -> AsyncIterator[asyncio.subprocess.Process]:
        optimize = ["-O"] if sys.flags.optimize else []
        with (self.root / f"{command}.stderr").open("ab") as stderr:
            child = await asyncio.create_subprocess_exec(
                sys.executable,
                *optimize,
                "-m",
                "tela",
                command,
                *map(str, args),
                cwd=cwd or self.root,
                env=self.env,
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
                if not wait_ready:
                    yield client
                    return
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

    def bridge(self, name: str, config: str | Path | None = None, *args: str):
        return self.process(
            "connect",
            "--config",
            config or self.config,
            "--credential-file",
            self.root / name,
            *args,
        )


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


async def receive(bridge):
    assert bridge.stdout is not None
    line = await asyncio.wait_for(bridge.stdout.readline(), timeout=6)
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
            for name, status in (("operator", 401), ("missing", 403)):
                denied = await client.post("/mcp", headers=_headers(name), json=INIT)
                assert denied.status_code == status
                assert "mcp-session-id" not in denied.headers
                async with runtime.bridge(name) as rejected:
                    result = await request(rejected, 1, "initialize", INIT["params"])
                    assert result["error"]["data"]["code"] == "MCP_ADMISSION_REJECTED"
                    assert await asyncio.wait_for(rejected.wait(), timeout=5) == 1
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
                        row["connection_id"]: (row["profile_id"], row["tool_call_count"])
                        for row in snapshot["connections"]
                    }

                assert counts(status) == counts(probe)
                assert sorted(counts(status).values()) == [
                    ("dev", 1), ("dev", 1), ("ops", 2), ("ops", 2)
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


def test_discovery_precedes_warming_admission_and_bridge_converges(tmp_path):
    async def run():
        runtime = Runtime(tmp_path)
        barrier = tmp_path / "provider-barrier"
        provider = runtime.config_data["servers"]["local"]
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
        runtime.write_config()
        with barrier.open("w") as gate:
            fcntl.flock(gate, fcntl.LOCK_EX)
            async with (
                runtime.serve(wait_ready=False) as client,
                runtime.bridge("dev") as bridge,
            ):
                assert (await client.get("/health")).json()["ok"] is True
                warming = await client.post("/mcp", headers=_headers("dev"), json=INIT)
                assert warming.status_code == 503
                assert warming.json()["code"] == "ADMISSION_REJECTED_WARMING"
                assert warming.json()["retry"]["authorized"] is True
                status = (
                    await client.get("/status", headers=_headers("operator"))
                ).json()
                assert status["state"] == "warming"
                assert status["active_connections"] == 0
                await send(bridge, "initialize", INIT["params"], identity=1)
                fcntl.flock(gate, fcntl.LOCK_UN)
                initialized = await reply(bridge, 1)
                assert initialized["result"]["serverInfo"]["version"] == __version__
                await send(bridge, "notifications/initialized")
                assert "result" in await request(bridge, 2, "tools/list")
                assert (
                    text(await request(bridge, 3, "tools/call", call("ping"))) == "pong"
                )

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
def test_live_grant_end_closes_stream_and_stops_bridge_dispatch(tmp_path, end):
    async def run():
        runtime = Runtime(tmp_path)
        if end == "expiry":
            runtime.grants["ops"].expires_at = datetime.now(UTC) + timedelta(seconds=4)
            runtime.write_grants()
        async with runtime.serve() as client, runtime.bridge("ops") as bridge:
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
                assert "error" in await request(
                    bridge, 4, "tools/call", call("effect", value="must-not-dispatch")
                )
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

"""Real cold CLI attach: two callers, one launch, and no live session before MCP."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

import httpx
from mcp import types

from tela.core.models import LockfileData, VerifiedGrant

ROOT = Path(__file__).resolve().parents[2]


async def _rpc(child, identity, method, params=None):
    frame = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    if identity is not None:
        frame["id"] = identity
    child.stdin.write(json.dumps(frame).encode() + b"\n")
    await child.stdin.drain()
    if identity is None:
        return None
    async with asyncio.timeout(8):
        while line := await child.stdout.readline():
            response = json.loads(line)
            assert "error" not in response, response
            if response.get("id") == identity:
                return response["result"]
    raise AssertionError(f"bridge closed before replying to {method}")


def test_real_concurrent_cold_attach_shares_one_gateway(tmp_path):
    async def run():
        home = tmp_path / "home"
        home.mkdir()
        discovery = home / ".tela/gateway.lock"
        config = tmp_path / "tela.yaml"
        fixture = Path(__file__).parents[1] / "fixtures/fastmcp_stdio_server.py"
        config.write_text(
            json.dumps(
                {
                    "version": "0.3.0",
                    "profiles": {"work": {"capabilities": {"storage": "read_only"}}},
                    "servers": {
                        "local": {
                            "command": sys.executable,
                            "args": [str(fixture)],
                            "family": "storage",
                            "default_posture": "read_only",
                            "env": {"TELA_TEST_EXPECT_CWD": str(home)},
                        }
                    },
                    "audit": {"output": str(tmp_path / "audit.jsonl")},
                }
            )
        )
        private_grants = tmp_path / "grants.json"
        grants = []
        for name in ("one", "two", "operator"):
            token = f"local-test-{name}"
            credential = tmp_path / name
            credential.write_text(token + "\n")
            credential.chmod(0o600)
            grants.append(
                VerifiedGrant(
                    grant_id=name,
                    grant_digest=sha256(token.encode()).hexdigest(),
                    role="operator" if name == "operator" else "data",
                    profile_id=None if name == "operator" else "work",
                    subject=name,
                    audience="local",
                    expires_at=datetime.now(UTC) + timedelta(minutes=1),
                ).model_dump(mode="json")
            )
        private_grants.write_text(json.dumps({"audience": "local", "grants": grants}))
        private_grants.chmod(0o600)
        env = {
            "HOME": str(home),
            "PATH": os.defpath,
            "PYTHONPATH": os.environ.get("PYTHONPATH", str(ROOT / "src")),
            "MYPYPATH": os.environ.get("MYPYPATH", str(ROOT / "src")),
        }
        python = [sys.executable]
        if sys.flags.optimize:
            python.append("-O")
            env["PYTHONOPTIMIZE"] = "1"  # Also exercise the daemon launched by connect.
        cli = [*python, "-m", "tela"]
        bridges = []
        with (tmp_path / "bridge.stderr").open("wb") as stderr:
            try:
                for name in ("one", "two"):
                    bridges.append(
                        await asyncio.create_subprocess_exec(
                            *cli,
                            "connect",
                            "--config",
                            str(config),
                            "--allow-local-launch",
                            "--grant-file",
                            str(private_grants),
                            "--credential-file",
                            str(tmp_path / name),
                            env=env,
                            cwd=tmp_path,
                            stderr=stderr,
                            stdin=asyncio.subprocess.PIPE,
                            stdout=asyncio.subprocess.PIPE,
                        )
                    )
                async with asyncio.timeout(8):
                    while not discovery.exists():
                        assert all(bridge.returncode is None for bridge in bridges), (
                            tmp_path / "bridge.stderr"
                        ).read_text()
                        await asyncio.sleep(0.02)
                published = LockfileData.model_validate_json(discovery.read_bytes())
                assert published.config_path == str(config.resolve())
                async with httpx.AsyncClient(
                    base_url=f"http://127.0.0.1:{published.port}",
                    trust_env=False,
                    headers={"Authorization": "Bearer local-test-operator"},
                ) as client:
                    assert (await client.get("/status")).json()[
                        "active_connections"
                    ] == 0
                    init = {
                        "protocolVersion": types.LATEST_PROTOCOL_VERSION,
                        "capabilities": {},
                        "clientInfo": {"name": "client", "version": "1"},
                    }
                    assert all(
                        await asyncio.gather(
                            *(_rpc(child, 1, "initialize", init) for child in bridges)
                        )
                    )
                    for child in bridges:
                        await _rpc(child, None, "notifications/initialized")
                        listed = await _rpc(child, 2, "tools/list")
                        assert "ping" in {tool["name"] for tool in listed["tools"]}
                        ping = await _rpc(child, 3, "tools/call", {"name": "ping"})
                        assert ping["content"][0]["text"] == "pong"
                    assert (
                        LockfileData.model_validate_json(discovery.read_bytes())
                        == published
                    )
                    assert (await client.get("/status")).json()[
                        "active_connections"
                    ] == 2
                    for child in bridges:
                        child.stdin.close()
                        assert await asyncio.wait_for(child.wait(), 5) == 0
                    assert (await client.get("/status")).json()[
                        "active_connections"
                    ] == 0
            finally:
                for child in bridges:
                    if child.returncode is None:
                        child.terminate()
                        try:
                            await asyncio.wait_for(child.wait(), 5)
                        except TimeoutError:
                            child.kill()
                            await child.wait()
                if discovery.exists():
                    stop = await asyncio.create_subprocess_exec(
                        *cli,
                        "stop",
                        env=env,
                        cwd=tmp_path,
                        stdout=stderr,
                        stderr=stderr,
                    )
                    try:
                        assert await asyncio.wait_for(stop.wait(), 8) == 0, (
                            tmp_path / "bridge.stderr"
                        ).read_text()
                    finally:
                        if stop.returncode is None:
                            stop.kill()
                            await stop.wait()
        assert not discovery.exists()

    asyncio.run(run())

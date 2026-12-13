"""Exercise the production listener, grant middleware and public SDK over TCP."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

import httpx
from mcp import types

from tela import __version__
from tela.core.models import (
    AuditConfig,
    CredentialRole,
    Posture,
    ProfileConfig,
    ServerConfig,
    TelaConfig,
    VerifiedGrant,
)
from tela.shell import audit, gateway
from tela.shell.credential_store import resolve_local_credential
from tela.shell.gateway_runtime import get_runtime_connections_snapshot
from tela.shell.http_auth import GrantVerifier
from tela.shell.serve_runtime import (
    install_signal_handlers,
    launch_streamable_http_server,
    remove_signal_handlers,
    stop_http_server,
)


class Authority:
    def __init__(self, root: Path):
        self.revoked: set[str] = set()
        self.grants: dict[str, VerifiedGrant] = {}
        self.verifier = GrantVerifier(
            audience="gateway",
            lookup=self.grants.get,
            is_revoked=self.revoked.__contains__,
        )
        self.root = root
        self.config = TelaConfig(
            audit=AuditConfig(output=str(root / "audit.jsonl")),
            profiles={
                "dev": ProfileConfig(
                    name="dev", capabilities={"storage": Posture.READ_WRITE}
                ),
                "empty": ProfileConfig(name="empty"),
            },
        )
        self.add("data")
        self.add("other")
        self.add("operator", None)
        self.add("limited", "empty")

    def add(self, name: str, profile: str | None = "dev", seconds: float = 120) -> None:
        path = self.root / name
        path.write_text(f"opaque-{name}\n")
        path.chmod(0o600)
        digest = sha256(
            resolve_local_credential(path).get_secret_value().encode()
        ).hexdigest()
        self.grants[digest] = VerifiedGrant(
            grant_id=name,
            grant_digest=digest,
            subject="alice",
            audience="gateway",
            role=CredentialRole.DATA if profile else CredentialRole.OPERATOR,
            profile_id=profile,
            expires_at=datetime.now(UTC) + timedelta(seconds=seconds),
        )

    def provider(self) -> None:
        fixture = Path(__file__).parents[1] / "fixtures/fastmcp_stdio_server.py"
        self.config.servers["local"] = ServerConfig(
            name="local",
            command=sys.executable,
            args=[str(fixture)],
            family="storage",
            default_posture=Posture.READ_ONLY,
            tool_prefix="dev_",
            env={
                "TELA_TEST_EFFECT_FILE": str(self.root / "effects"),
                "TELA_TEST_INSTRUCTIONS": "untrusted text",
            },
        )

    @asynccontextmanager
    async def serve(self, *, converge: bool = True) -> AsyncIterator[httpx.AsyncClient]:
        audit.clear_audit_entries()
        assert (await gateway.gateway_prepare_startup(self.config)).is_ok
        try:
            launched = await launch_streamable_http_server(
                config=gateway.GatewayStartupConfig(
                    documentation_grants=frozenset({"data", "limited"})
                ),
                verifier=self.verifier,
            )
            handle = launched.value
            assert handle is not None, launched.error
            install_signal_handlers(asyncio.Event())
            try:
                if converge:
                    assert (await gateway.gateway_converge_startup()).is_ok
                async with httpx.AsyncClient(
                    base_url=f"http://127.0.0.1:{handle.bound_port}", trust_env=False
                ) as client:
                    yield client
            finally:
                remove_signal_handlers()
                await stop_http_server(handle)
        finally:
            await gateway.gateway_shutdown()
        assert not get_runtime_connections_snapshot()


def headers(name: str = "data", sid: str | None = None) -> dict[str, str]:
    result = {
        "Authorization": f"Bearer opaque-{name}",
        "Accept": "application/json, text/event-stream",
    }
    if sid is not None:
        result["Mcp-Session-Id"] = sid
    return result


INIT = {
    "jsonrpc": "2.0",
    "method": "initialize",
    "id": 1,
    "params": {
        "protocolVersion": types.LATEST_PROTOCOL_VERSION,
        "capabilities": {},
        "clientInfo": {"name": "client", "version": "1", "profile_id": "dev"},
    },
}


def payload(response: httpx.Response) -> dict:
    response.raise_for_status()
    return json.loads(
        next(
            line[6:] for line in response.text.splitlines() if line.startswith("data: ")
        )
    )


async def initialize(client: httpx.AsyncClient, name: str = "data") -> dict[str, str]:
    response = await client.post("/mcp", headers=headers(name), json=INIT)
    result = types.InitializeResult.model_validate(payload(response)["result"])
    assert result.instructions is None
    assert result.capabilities.tools and result.capabilities.tools.listChanged
    assert result.capabilities.resources and result.capabilities.resources.listChanged
    bound = headers(name, response.headers["mcp-session-id"])
    acknowledged = await client.post(
        "/mcp",
        headers=bound,
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
    )
    assert acknowledged.status_code == 202
    return bound


async def rpc(
    client: httpx.AsyncClient,
    bound: dict[str, str],
    method: str,
    params: dict | None = None,
    request_id: int = 2,
) -> dict:
    return payload(
        await client.post(
            "/mcp",
            headers=bound,
            json={
                "jsonrpc": "2.0",
                "id": request_id,
                "method": method,
                "params": params or {},
            },
        )
    )


def test_wire_authentication_and_operator_separation(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    authority = Authority(tmp_path)

    async def run() -> None:
        async with authority.serve() as client:
            assert (await client.get("/health")).json() == {
                "ok": True,
                "version": __version__,
                "pid": os.getpid(),
            }
            for bad in (
                [],
                [("authorization", "Bearer wrong")],
                [("authorization", "Bearer\topaque-data")],
                [("authorization", "Beareropaque-data")],
                [("authorization", "Bearer opaque-data")] * 2,
                [("authorization", "Bearer opaque-operator")],
            ):
                for method in ("POST", "GET", "DELETE"):
                    rejected = await client.request(method, "/mcp", headers=bad)
                    assert rejected.status_code == 401
                    assert rejected.json()["error"].startswith("AUTH_INVALID_TOKEN")
                    assert "opaque" not in rejected.text
            assert not get_runtime_connections_snapshot()
            for scheme in ("bearer", "BEARER"):
                result = await client.post(
                    "/mcp",
                    json=INIT,
                    headers={**headers(), "Authorization": f"{scheme} opaque-data"},
                )
                assert payload(result)["result"]["serverInfo"]["version"] == __version__
            for route in (
                "/status",
                "/operator/probe",
                "/operator/audit",
                "/operator/clients",
                "/operator/projection",
            ):
                assert (await client.get(route, headers=headers())).status_code == 401
                result = await client.get(route, headers=headers("operator"))
                assert result.status_code == 200, result.text
                assert "opaque" not in result.text
            for timeout in ("nan", "inf", "-1", "0", "bad"):
                assert (
                    await client.get(
                        f"/operator/probe?timeout_seconds={timeout}",
                        headers=headers("operator"),
                    )
                ).status_code == 400
            assert (
                await client.get(
                    "/operator/probe?timeout_seconds=0.5", headers=headers("operator")
                )
            ).json()["active_connections"] == 2
            for path in ("/connect", "/disconnect"):
                assert (await client.post(path, headers=headers())).status_code == 401

    asyncio.run(run())

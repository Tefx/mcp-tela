"""Exercise actual operator authorization, fact envelopes and projected sizes."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from hashlib import sha256

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from tela.core.enforcement import decide_tool
from tela.core.family import resolve_tools
from tela.core.models import (
    AuditEntry,
    AuditLevel,
    ConnectionContext,
    CredentialRole,
    EnforcementVerdict,
    Posture,
    ProfileConfig,
    ProfileToolOverrides,
    ServerConfig,
    TelaConfig,
    VerifiedGrant,
)
from tela.shell import downstream, gateway_runtime as runtime, http_routes as routes
from tela.shell.mcp_admission_contract import is_warming_admission_body
from tela.core.classification import (
    AttachmentDisplayState,
    AttachmentRegistry,
    ClientAttachment,
    Recoverability,
    RuntimeState,
)
from tela.shell.adr008_registry_events import (
    attachment_registry_path,
    write_attachment_registry,
)
from tela.shell.audit import audit_write, clear_audit_entries
from tela.shell.gateway import GatewayStartupConfig, create_gateway_app
from tela.shell.http_auth import (
    AUTH_ERROR,
    BearerAuthMiddleware,
    GrantVerifier,
    get_verified_grant,
)


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    saved = runtime.get_runtime_status_snapshot()
    runtime.fence_runtime_admission()
    runtime.set_runtime_config(None)
    clear_audit_entries()
    try:
        yield
    finally:
        runtime.fence_runtime_admission()
        downstream.begin_downstream_startup_tracking(set())
        runtime.set_runtime_config(None)
        runtime.clear_runtime_connections()
        runtime.set_runtime_total_tool_calls(saved.total_tool_calls)
        clear_audit_entries()


def grant_for(role: CredentialRole) -> VerifiedGrant:
    return VerifiedGrant(
        grant_id=role.value,
        grant_digest=sha256(role.value.encode()).hexdigest(),
        subject="alice",
        audience="gateway",
        role=role,
        profile_id="dev" if role is CredentialRole.DATA else None,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )


@pytest.mark.parametrize("role", [None, CredentialRole.DATA])
def test_operator_handlers_reject_missing_and_data_grants(role):
    grant = None if role is None else grant_for(role)

    async def run():
        assert routes.handle_status(grant=grant).error == AUTH_ERROR
        assert routes.handle_operator_probe(grant=grant).error == AUTH_ERROR
        assert (await routes.handle_operator_clients(grant=grant)).error == AUTH_ERROR
        assert (await routes.handle_operator_audit(grant=grant)).error == AUTH_ERROR
        assert routes.handle_operator_projection(grant=grant).error == AUTH_ERROR
        assert (
            routes.handle_operator_authorization_explain(grant=grant).error
            == AUTH_ERROR
        )

    asyncio.run(run())


def test_authorization_explain_rejects_revoked_grant_and_blank_profile():
    operator = grant_for(CredentialRole.OPERATOR)
    revoked = operator.model_copy(update={"revoked": True})
    assert (
        routes.handle_operator_authorization_explain(grant=revoked).error == AUTH_ERROR
    )
    invalid = routes.handle_operator_authorization_explain(
        grant=operator, profile_id=" \t"
    )
    assert invalid.error == "INVALID_PARAMETER: profile_id must be a non-empty string"
    runtime.publish_runtime_startup(TelaConfig(), started_at=1.0)
    runtime.finish_runtime_startup()
    runtime.set_runtime_config(None)
    unavailable = routes.handle_operator_authorization_explain(grant=operator)
    assert unavailable.error.startswith("GATEWAY_NOT_STARTED:")


def test_status_probe_and_clients_do_not_mask_absence_or_corruption():
    grant = grant_for(CredentialRole.OPERATOR)

    async def run():
        for result in (
            routes.handle_status(grant=grant),
            routes.handle_operator_probe(grant=grant),
            await routes.handle_operator_clients(grant=grant),
            routes.handle_operator_projection(grant=grant),
        ):
            assert result.value is None and result.error.startswith(
                "GATEWAY_NOT_STARTED:"
            )
        provider = ServerConfig(name="fs", command="unused")
        runtime.publish_runtime_startup(
            TelaConfig(servers={"fs": provider}), started_at=1.0
        )
        runtime.finish_runtime_startup()
        status = routes.handle_status(grant=grant).value
        probe = routes.handle_operator_probe(grant=grant).value
        assert status.state == probe.state == "warming"
        assert status.inventory == probe.inventory == {"fs": "not_probed"}
        assert status.connected_servers == [] and probe.connections == []
        assert (
            status.active_connections
            == probe.active_connections
            == status.total_tool_calls
            == 0
        )
        assert (await routes.handle_operator_clients(grant=grant)).value == []
        path = attachment_registry_path()
        assert not path.exists()
        stored = write_attachment_registry(
            AttachmentRegistry(
                attachments=[
                    ClientAttachment(
                        client_id="local-connect",
                        client_kind="cli",
                        display_state=AttachmentDisplayState.HEALTHY,
                        runtime_state=RuntimeState.ACTIVE,
                        recoverability=Recoverability.STALE,
                        connected_at="2026-01-01T00:00:00Z",
                        last_heartbeat="2026-01-01T00:00:00Z",
                    )
                ]
            )
        )
        assert stored.is_ok, stored.error
        previous = path.read_bytes()
        [attachment] = (await routes.handle_operator_clients(grant=grant)).value
        assert (
            routes.client_attachment_payload(attachment)["display_state"]
            == "stale_candidate"
        )
        assert attachment.client_id == "local-connect" and attachment.stale_candidate
        assert path.read_bytes() == previous
        assert routes.handle_operator_probe(grant=grant).value.active_connections == 0
        path.write_text("invalid json")
        corrupt = await routes.handle_operator_clients(grant=grant)
        assert corrupt.value is None and corrupt.error.startswith(
            "ATTACHMENT_REGISTRY_READ_ERROR:"
        )
        assert str(path) not in corrupt.error
        assert path.read_text() == "invalid json"

    asyncio.run(run())


def test_status_and_probe_publish_live_mcp_connections_without_credentials():
    runtime.publish_runtime_startup(
        TelaConfig(profiles={"dev": ProfileConfig(name="dev")}), started_at=1.0
    )
    runtime.finish_runtime_startup()
    runtime.set_runtime_total_tool_calls(4)
    data = grant_for(CredentialRole.DATA)
    runtime.add_runtime_connection(
        ConnectionContext(
            connection_id="conn_live",
            profile_id="dev",
            connected_at="2026-01-01T00:00:00Z",
            grant_id=data.grant_id,
            grant_digest=data.grant_digest,
            subject=data.subject,
            audience=data.audience,
            grant_expires_at=data.expires_at,
        )
    )
    runtime.increment_tool_calls("conn_live")
    grant = grant_for(CredentialRole.OPERATOR)
    status = routes.handle_status(grant=grant).value
    probe = routes.handle_operator_probe(grant=grant).value
    assert status.state == probe.state == "ready"
    assert status.degraded_reason is probe.degraded_reason is None
    assert (
        status.active_connections
        == probe.active_connections
        == status.profile_count
        == 1
    )
    assert status.total_tool_calls == 5
    assert status.connections == probe.connections
    assert status.connections[0].tool_call_count == 1
    assert (
        routes.OperatorStatusResponse.model_validate_json(status.model_dump_json())
        == status
    )
    assert status.uptime_seconds >= 0
    assert status.server_count == 0 and status.connected_servers == []
    assert not status.audit_entries
    payload = routes.operator_probe_payload(probe)
    assert payload["connections"][0]["grant_expires_at"] == data.expires_at.isoformat()
    for serialized in (json.dumps(payload), status.model_dump_json()):
        assert "conn_live" in serialized
        for secret in ("grant_digest", data.grant_digest, "client_info_snapshot"):
            assert secret not in serialized


def test_operator_audit_pagination_and_invalid_cursor():
    grant = grant_for(CredentialRole.OPERATOR)

    async def run():
        names = [*"abcdef", *(f"extra_{i}" for i in range(95))]
        for tool_name, day in zip(names, [1, 5, 1, 4, 2, 1] + [1] * 95, strict=True):
            await audit_write(
                AuditEntry(
                    timestamp=f"2026-01-0{day}T00:00:00Z",
                    level=AuditLevel.L1,
                    connection_id="conn_a",
                    profile_id="dev",
                    tool_name=tool_name,
                    server_name="fs",
                    verdict=EnforcementVerdict.ALLOW,
                )
            )
        data = grant_for(CredentialRole.DATA)
        verifier = GrantVerifier(
            audience="gateway",
            lookup={g.grant_digest: g for g in (grant, data)}.get,
            is_revoked=lambda _: False,
        )
        app = BearerAuthMiddleware(
            create_gateway_app(GatewayStartupConfig(), verifier), verifier=verifier
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            path = "/operator/audit"
            for headers in ({}, {"Authorization": "Bearer data"}):
                assert (await client.get(path, headers=headers)).status_code == 401
            client.headers["Authorization"] = "Bearer operator"
            oldest = (await client.get(path, params={"limit": 1})).json()
            assert [e["tool_name"] for e in oldest["entries"]] == ["a"]
            assert oldest["has_more"] and oldest["next_cursor"] == "offset:1"
            for params in ({}, {"limit": -1}, {"limit": 0}, {"limit": 101}):
                page = (await client.get(path, params=params)).json()
                assert [e["tool_name"] for e in page["entries"]] == names[:100]
                assert page["has_more"] and page["next_cursor"] == "offset:100"
            for params in (
                {"limit": "1.5"},
                {"window": "unknown"},
                {"window": "recent", "cursor": "offset:0"},
            ):
                invalid = await client.get(path, params=params)
                assert invalid.status_code == 400
                assert invalid.json()["error"].startswith("INVALID_PARAMETER:")
            for params in (
                {"since": "bad"},
                {"since": "bad", "window": "recent"},
                {"since": "2026-01-01", "cursor": "offset:0"},
            ):
                assert (await client.get(path, params=params)).status_code == 400
            filters = {"limit": 2, "since": "2026-01-02T01:00:00+01:00"}
            recent = (
                await client.get(path, params={**filters, "window": "recent"})
            ).json()
            assert [e["tool_name"] for e in recent["entries"]] == ["d", "e"]
            assert recent["next_cursor"] is None and not recent["has_more"]
            first = (
                await client.get(path, params={**filters, "cursor": "offset:0"})
            ).json()
            assert first["has_more"] and first["next_cursor"] == "offset:2"
            assert [e["tool_name"] for e in first["entries"]] == ["b", "d"]
            second = (
                await client.get(
                    path, params={**filters, "cursor": first["next_cursor"]}
                )
            ).json()
            assert not second["has_more"] and second["next_cursor"] is None
            assert [e["tool_name"] for e in second["entries"]] == ["e"]
        assert (
            await routes.handle_operator_audit(grant=grant, cursor="invalid")
        ).error.startswith("AUDIT_QUERY_ERROR:")

    asyncio.run(run())


def test_http_authorization_explain_uses_current_decisions_without_mutation():
    operator = grant_for(CredentialRole.OPERATOR)
    data = grant_for(CredentialRole.DATA)
    revoked: set[str] = set()
    verifier = GrantVerifier(
        audience="gateway",
        lookup={g.grant_digest: g for g in (operator, data)}.get,
        is_revoked=revoked.__contains__,
    )
    app = BearerAuthMiddleware(
        create_gateway_app(GatewayStartupConfig(), verifier), verifier=verifier
    )
    provider = ServerConfig(
        name="fs", command="unused", default_posture=Posture.READ_ONLY
    )
    profiles = {
        "dev": ProfileConfig(name="dev", capabilities={"fs": Posture.READ_ONLY}),
        "blocked": ProfileConfig(name="blocked"),
    }
    [fact] = resolve_tools(
        "fs", provider, [{"name": "read", "inputSchema": {}}], target_revision="handle"
    )
    registry = downstream.get_registry()
    saved = registry.snapshot()
    registry.replace({"fs": [fact]})
    config = TelaConfig(servers={"fs": provider}, profiles=profiles)
    try:
        path = "/operator/authorization/explain"
        headers = {"Authorization": "Bearer operator"}
        with TestClient(app) as client:
            for rejected_headers in ({}, {"Authorization": "Bearer data"}):
                rejected = client.get(
                    path, headers=rejected_headers, params={"profile_id": ""}
                )
                assert rejected.status_code == 401
                assert rejected.json() == {"error": AUTH_ERROR}
            stopped = client.get(path, headers=headers)
            assert stopped.status_code == 503
            assert stopped.json()["error"].startswith("GATEWAY_NOT_STARTED:")

            runtime.publish_runtime_startup(config, started_at=1.0)
            runtime.finish_runtime_startup()
            state_before = runtime.get_runtime_status_snapshot()
            inventory_before = registry.snapshot()
            views_before = {pid: runtime.get_authorized_view(pid) for pid in profiles}

            response = client.get(path, headers=headers)
            assert response.status_code == 200
            rows = response.json()["profiles"]
            assert [row["profile_id"] for row in rows] == ["blocked", "dev"]
            for row in rows:
                [tool] = row["tools"]
                decision = decide_tool(
                    fact, profiles[row["profile_id"]], provider.default_posture
                )
                allowed = decision.verdict is EnforcementVerdict.ALLOW
                assert tool["name"] == fact.name and tool["raw_name"] == fact.raw_name
                assert tool["visible"] is tool["allowed"] is allowed
                assert tool["hidden"] is tool["denied"] is not allowed
                assert tool["stage"] == ("allowed" if allowed else decision.denied_by)
                assert tool.get("error_code") == decision.error_code

            single = client.get(path, headers=headers, params={"profile_id": "dev"})
            assert single.status_code == 200 and single.json() == {
                "profiles": [rows[1]]
            }
            unknown = client.get(
                path, headers=headers, params={"profile_id": "unknown"}
            )
            assert unknown.status_code == 404
            assert unknown.json()["error"].startswith("PROFILE_NOT_FOUND:")
            projection = client.get(
                "/operator/projection",
                headers=headers,
                params={"profile_id": "unknown"},
            )
            assert projection.status_code == 404
            for blank in ("", " \t"):
                invalid = client.get(
                    path, headers=headers, params={"profile_id": blank}
                )
                assert invalid.status_code == 400
                assert invalid.json() == {
                    "error": "INVALID_PARAMETER: profile_id must be a non-empty string"
                }
            revoked.add(operator.grant_id)
            assert client.get(path, headers=headers).status_code == 401

            assert runtime.get_runtime_status_snapshot() == state_before
            assert registry.snapshot() == inventory_before
            views_after = {pid: runtime.get_authorized_view(pid) for pid in profiles}
            assert views_after == views_before
    finally:
        registry.restore(saved)


_STDIO_SERVER = """
import anyio
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.types import Tool

server = Server("projection")

@server.list_tools()
async def tools():
    return [
        Tool(name="z", inputSchema={"type": "object"}),
        Tool(name="hidden", inputSchema={"type": "object"}),
        Tool(name="a", description="café 🔧 `z`", title="工具",
             inputSchema={"type": "object", "description": "入"},
             outputSchema={"type": "object", "description": "出"}),
    ]

async def run():
    async with stdio_server() as (source, sink):
        await server.run(source, sink, server.create_initialization_options())

anyio.run(run)
"""


def test_http_health_and_projection_over_real_downstream():
    operator = grant_for(CredentialRole.OPERATOR)
    data = grant_for(CredentialRole.DATA)
    verifier = GrantVerifier(
        audience="gateway",
        lookup={g.grant_digest: g for g in (operator, data)}.get,
        is_revoked=lambda _: False,
    )

    async def health(_: Request):
        return JSONResponse(routes.handle_health().model_dump(mode="json"))

    async def projection(req: Request):
        result = routes.handle_operator_projection(
            grant=get_verified_grant(req.scope),
            group_by="tool",
            profile_id="dev",
            limit=1,
            cursor=req.query_params.get("cursor"),
        )
        assert result.value is not None, result.error
        return JSONResponse(asdict(result.value))

    async def mcp(_: Request):
        return JSONResponse({"admitted": True})

    app = BearerAuthMiddleware(
        Starlette(
            routes=[
                Route("/health", health),
                Route("/operator/projection", projection),
                Route("/mcp", mcp, methods=["POST"]),
            ]
        ),
        verifier=verifier,
    )
    provider = ServerConfig(
        name="fs",
        command=sys.executable,
        args=["-c", _STDIO_SERVER],
        family="files",
        tool_prefix="fs_",
        rewrite_descriptions=True,
        default_posture=Posture.READ_ONLY,
    )
    missing = ServerConfig(name="missing", command="/nonexistent/tela-test")
    dev = ProfileConfig(
        name="dev",
        capabilities={"files": Posture.READ_ONLY},
        tool_overrides={
            "fs": ProfileToolOverrides(overrides={"hidden": EnforcementVerdict.DENY}),
        },
    )
    config = TelaConfig(
        servers={"fs": provider, "missing": missing},
        profiles={
            "blocked": ProfileConfig(name="blocked"),
            "dev": dev,
            "ops": dev.model_copy(update={"name": "ops"}),
        },
    )

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            health_response = await client.get("/health")
            assert health_response.json() == {
                "ok": True,
                "pid": os.getpid(),
                "version": "0.3.1",
            }
            downstream.begin_downstream_startup_tracking(set(config.servers))
            runtime.publish_runtime_startup(config, started_at=1.0)
            warming = await client.post(
                "/mcp", headers={"authorization": "Bearer data"}
            )
            assert warming.status_code == 503 and is_warming_admission_body(
                warming.content
            )
            runtime.finish_runtime_startup()
            assert (
                routes.handle_operator_projection(grant=operator).value.state
                == "not_probed"
            )
            for token in (None, "data"):
                headers = {"authorization": f"Bearer {token}"} if token else {}
                assert (
                    await client.get("/operator/projection", headers=headers)
                ).status_code == 401
            try:
                published = await downstream.connect_all(
                    {"fs": provider, "missing": missing}
                )
                assert published.is_ok, published.error
                headers = {"authorization": "Bearer operator"}
                response = await client.get("/operator/projection", headers=headers)
                assert response.status_code == 200
                first = response.json()
                assert (
                    first["state"] == "partial" and first["providers_unavailable"] == 1
                )
                assert first["next_cursor"] == "1" and first["totals"]["count"] == 2
                [row] = first["entries"]
                assert row["key"] == {
                    "profile_id": "dev",
                    "provider_id": "fs",
                    "family": "files",
                    "tool_name": "fs_a",
                    "raw_name": "a",
                }
                final = {
                    "name": "fs_a",
                    "description": "café 🔧 `fs_z`",
                    "title": "工具",
                    "inputSchema": {"type": "object", "description": "入"},
                    "outputSchema": {"type": "object", "description": "出"},
                }
                serialized = json.dumps(
                    final, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                )
                assert row["size"] == {
                    "count": 1,
                    "total_bytes": 171,
                    "input_bytes": 37,
                    "output_bytes": 37,
                    "description_bytes": 19,
                }
                assert (
                    row["size"]["total_bytes"]
                    == len(serialized.encode("utf-8"))
                    > len(serialized)
                )
                next_response = await client.get(
                    "/operator/projection?cursor=1", headers=headers
                )
                second = next_response.json()
                assert (
                    second["state"] == "partial" and second["totals"] == first["totals"]
                )
                assert second["next_cursor"] is None
                [row] = second["entries"]
                assert row["key"]["tool_name"] == "fs_z"
                assert (
                    row["size"]["output_bytes"] == row["size"]["description_bytes"] == 0
                )
                for group, expected_rows in (
                    ("profile", 2),
                    ("provider", 1),
                    ("family", 1),
                ):
                    page = routes.handle_operator_projection(
                        grant=operator, group_by=group, family="files", tool_name="fs_a"
                    ).value
                    assert page.totals.count == 2 and page.totals.total_bytes == 342
                    assert len(page.entries) == expected_rows
                    assert sum(entry.size.count for entry in page.entries) == 2
                wrong_cursor = routes.handle_operator_projection(
                    grant=operator, profile_id="dev", cursor="2", group_by="tool"
                )
                assert wrong_cursor.error.startswith("INVALID_PARAMETER:")
                unavailable = routes.handle_operator_projection(
                    grant=operator, provider_id="missing"
                ).value
                assert (
                    unavailable.state == "unavailable"
                    and unavailable.entries is unavailable.totals is None
                )
                empty = routes.handle_operator_projection(
                    grant=operator, profile_id="blocked", provider_id="fs"
                ).value
                assert (
                    empty.state == "empty"
                    and empty.entries == []
                    and empty.totals.count == 0
                )
                assert routes.handle_status(grant=operator).value.inventory == {
                    "fs": "available",
                    "missing": "unavailable",
                }
                assert (
                    await client.post("/mcp", headers={"authorization": "Bearer data"})
                ).status_code == 200
                assert (await client.post("/mcp", headers=headers)).status_code == 401
            finally:
                await downstream.disconnect_all()

    asyncio.run(run())


@pytest.mark.parametrize(
    "query",
    [
        {"limit": 0},
        {"limit": 101},
        {"cursor": "-1"},
        {"cursor": "9" * 13},
        {"group_by": "unknown"},
    ],
)
def test_projection_rejects_invalid_pagination_and_grouping(query):
    result = routes.handle_operator_projection(
        grant=grant_for(CredentialRole.OPERATOR), **query
    )
    assert result.error.startswith("INVALID_PARAMETER:")

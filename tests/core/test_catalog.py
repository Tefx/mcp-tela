"""The catalog preserves MCP definitions and verifies callable bindings."""

from copy import deepcopy

import pytest
from mcp.types import Tool

from tela.core.catalog import CatalogTool, project_tool, verify_tool_binding
from tela.core.config import parse_config
from tela.core.family import resolve_tools
from tela.core.models import ServerConfig
from tela.shell.downstream_registry import DownstreamRegistry


def test_only_configured_profiles_exist() -> None:
    assert parse_config({"version": "0.3.0"}, {}).profiles == {}
    configured = parse_config({"version": "0.3.0", "profiles": {"read_only": {}}}, {})
    assert set(configured.profiles) == {"read_only"}
    assert configured.profiles["read_only"].capabilities == {}


def test_full_mcp_definition_round_trip_and_snapshot() -> None:
    downstream = Tool.model_validate({
        "name": "read", "title": "Read", "description": "", "inputSchema": {"type": "object"},
        "outputSchema": {"type": "object"}, "annotations": {"readOnlyHint": True},
        "_meta": {"key": {"values": [1, 2]}}, "icons": [{"src": "https://example.com/icon.png"}],
        "execution": {"taskSupport": "optional"}, "x-example": {"extension": True},
    })
    raw = downstream.model_dump(by_alias=True, exclude_none=True)
    expected = deepcopy(raw)
    config = ServerConfig(name="fs", command="cmd")
    fact, = resolve_tools("fs", config, [raw], target_revision="handle-1")
    raw["_meta"]["key"]["values"].append(3)
    assert isinstance(fact, CatalogTool)
    projected = fact.mcp_definition()
    assert fact.name == fact.base_name == expected["name"]
    assert projected == expected
    assert Tool.model_validate(projected).model_dump(by_alias=True, exclude_none=True) == expected
    assert (fact.server_name, fact.raw_name, fact.target_revision) == ("fs", "read", "handle-1")
    projected.clear()
    assert fact.mcp_definition() == expected


@pytest.mark.parametrize("length", [128, 129, 256])
def test_composed_public_name_round_trips_through_mcp_sdk(length: int) -> None:
    prefix = "disk_"
    raw_name = "r" * (length - len(prefix))
    cfg = ServerConfig(name="fs", command="cmd", tool_prefix=prefix)
    fact, = resolve_tools("fs", cfg, [{"name": raw_name, "inputSchema": {}}])
    assert isinstance(fact, CatalogTool)
    assert Tool.model_validate(fact.mcp_definition()).name == prefix + raw_name


@pytest.mark.parametrize("name", ["", "a.b", "a b", "name\n", "a\x00b"])
def test_catalog_rejects_invalid_public_name(name: str) -> None:
    with pytest.raises(ValueError, match="invalid public tool name"):
        project_tool(
            {"name": "read", "inputSchema": {}}, provider_id="fs", raw_name="read",
            base_name=name, family="fs", posture=None,
        )


@pytest.mark.parametrize("change", ["contract", "reconnect", "restart", "provider", "raw_name"])
def test_same_public_name_cannot_verify_against_a_replaced_binding(change: str) -> None:
    cfg = ServerConfig(name="fs", command="cmd", tool_prefix="fs_")
    raw = {"name": "read", "inputSchema": {"type": "object"}}
    old, = resolve_tools("fs", cfg, [raw], target_revision="handle-1")
    registry = DownstreamRegistry()
    registry.register("fs", [old])
    assert registry.get_tool(old.name) is old

    provider, handle = "fs", "handle-1"
    if change == "contract":
        raw["outputSchema"] = {"type": "object"}
    elif change in {"reconnect", "restart"}:
        handle = f"{change}-handle-2"
    elif change == "provider":
        provider = "other"
    else:
        raw["name"] = "fs_read"
        cfg = ServerConfig(name="fs", command="cmd")  # Same proposed name.
    new, = resolve_tools(provider, cfg, [raw], target_revision=handle)
    if change == "restart":
        registry = DownstreamRegistry()
    else:
        registry.unregister("fs")
    registry.register(provider, [new])
    assert isinstance(old, CatalogTool) and isinstance(new, CatalogTool)
    assert new.name == new.base_name == old.name == "fs_read"
    assert new.binding_digest != old.binding_digest
    current = registry.get_tool(old.name)
    assert current is new
    assert not verify_tool_binding(old, current)
    assert verify_tool_binding(new, current)  # An updated tools/list fact can verify.
    assert new.raw_name == raw["name"]


def test_unrelated_tool_and_refresh_keep_their_names() -> None:
    cfg = ServerConfig(name="fs", command="cmd")
    read = {"name": "read", "inputSchema": {"type": "object", "properties": {"a": {}, "b": {}}}}
    write = {"name": "write", "inputSchema": {"type": "object"}}
    old_read, old_write = resolve_tools("fs", cfg, [read, write], target_revision="same-handle")
    write["outputSchema"] = {"type": "object"}
    read["inputSchema"]["properties"] = {"b": {}, "a": {}}
    new_write, new_read = resolve_tools("fs", cfg, [write, read], target_revision="same-handle")
    assert isinstance(old_read, CatalogTool) and isinstance(new_read, CatalogTool)
    assert new_read.name == old_read.name == "read"
    assert new_read.contract_revision == old_read.contract_revision
    assert new_read.binding_digest == old_read.binding_digest
    assert verify_tool_binding(old_read, new_read)
    assert isinstance(old_write, CatalogTool) and isinstance(new_write, CatalogTool)
    assert new_write.name == old_write.name == "write"
    assert new_write.binding_digest != old_write.binding_digest
    assert not verify_tool_binding(old_write, new_write)


def test_projected_inventory_without_a_handle_cannot_verify() -> None:
    cfg = ServerConfig(name="fs", command="cmd")
    raw = [{"name": "read", "inputSchema": {}}]
    projected, = resolve_tools("fs", cfg, raw)
    bound, = resolve_tools("fs", cfg, raw, target_revision="handle")
    assert projected.name == bound.name == "read"
    assert projected.target_revision is None
    assert projected.contract_revision == bound.contract_revision
    assert not verify_tool_binding(projected, projected)
    assert not verify_tool_binding(projected, bound)
    assert not verify_tool_binding(bound, projected)
    assert not verify_tool_binding(None, bound)
    assert not verify_tool_binding(bound, None)

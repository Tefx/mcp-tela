"""Family, classification and metadata are resolved before name projection."""

import pytest

from tela.core.catalog import CatalogTool
from tela.core.family import resolve_family, resolve_tools
from tela.core.models import Posture, ServerConfig, ToolOverride


def test_family_precedence_and_provider_identity() -> None:
    cfg = ServerConfig(name="config_label", command="cmd")
    assert resolve_family("provider", "read", cfg) == "provider"
    cfg = ServerConfig(
        name="config_label", command="cmd", family="fs",
        tool_overrides={"special": ToolOverride(family="override")},
    )
    assert resolve_family("provider", "read", cfg) == "fs"
    assert resolve_family("provider", "special", cfg) == "override"


def test_empty_inventory_and_preserved_partial_metadata() -> None:
    cfg = ServerConfig(name="fs", command="cmd")
    assert resolve_tools("fs", cfg, [], target_revision="handle") == []
    raw = [
        {"name": "one", "inputSchema": {}, "title": "Tool One"},
        {"name": "two", "inputSchema": {}, "outputSchema": {"type": "object"}},
        {"name": "three", "inputSchema": {}, "annotations": {"readOnlyHint": True, "destructiveHint": False}},
        {"name": "four", "inputSchema": {}},
    ]
    tools = resolve_tools("fs", cfg, raw, target_revision="handle")
    assert [tool.posture for tool in tools] == [None, None, Posture.READ_ONLY, None]
    for original, tool in zip(raw, tools, strict=True):
        assert isinstance(tool, CatalogTool)
        assert tool.raw_name == original["name"]
        assert tool.base_name == tool.raw_name
        assert tool.server_name == tool.family == "fs"
        assert tool.mcp_definition() == {**original, "name": tool.name}


@pytest.mark.parametrize("provider,revision", [("", "handle"), (" \t", "handle"), ("fs", ""), ("fs", "\n")])
def test_missing_identity_fails_before_projection(provider: str, revision: str) -> None:
    with pytest.raises(ValueError, match="provider id|target revision"):
        resolve_tools(provider, ServerConfig(name="fs", command="cmd"), [], target_revision=revision)


@pytest.mark.parametrize("raw", [{}, {"name": "read"}, {"name": "read", "inputSchema": []}])
def test_invalid_wire_envelope_is_rejected(raw) -> None:
    with pytest.raises(ValueError):
        resolve_tools("fs", ServerConfig(name="fs", command="cmd"), [raw], target_revision="handle")


@pytest.mark.parametrize("excluded", [False, True])
def test_duplicate_raw_names_rejected_before_any_index(excluded: bool) -> None:
    cfg = ServerConfig(name="fs", command="cmd", exclude_tools=["read"] if excluded else [])
    with pytest.raises(ValueError, match="duplicate raw tool name"):
        resolve_tools("fs", cfg, [{"name": "read", "inputSchema": {}}] * 2, target_revision="h1")

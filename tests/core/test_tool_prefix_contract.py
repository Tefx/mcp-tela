"""Prefixing, raw-name overrides and same-provider description references."""

import pytest
from hypothesis import given, strategies as st
from pydantic import ValidationError

from tela.core.catalog import CatalogTool, verify_tool_binding
from tela.core.conflict import detect_conflicts
from tela.core.family import resolve_tools
from tela.core.models import Posture, ServerConfig, TelaConfig, ToolOverride


@given(st.from_regex(r"[A-Za-z0-9_-]{1,13}", fullmatch=True))
def test_prefix_projection_preserves_routing_identity(raw_name: str) -> None:
    raw = [{"name": raw_name, "inputSchema": {}}]
    for prefix in (None, "disk_", "tela_", "tela"):
        cfg = ServerConfig(name="fs", command="cmd", tool_prefix=prefix)
        fact, = resolve_tools("fs", cfg, raw, target_revision="handle")
        expected = (prefix or "") + raw_name
        assert isinstance(fact, CatalogTool)
        assert fact.name == fact.base_name == expected
        assert fact.mcp_definition()["name"] == expected
        assert fact.raw_name == raw_name


@pytest.mark.parametrize("raw_length", [123, 124])
def test_long_prefixed_name_is_published_without_truncation(raw_length: int) -> None:
    raw_name = "r" * raw_length
    cfg = ServerConfig(name="fs", command="cmd", tool_prefix="disk_")
    tools = resolve_tools("fs", cfg, [{"name": raw_name, "inputSchema": {}}], target_revision="handle")
    fact, = tools
    assert fact.name == "disk_" + raw_name
    assert fact.raw_name == raw_name
    assert detect_conflicts({"fs": tools}) == []


@pytest.mark.parametrize("rewrite", [False, True])
def test_empty_prefix_matches_omitted_prefix_even_with_description_rewriting(rewrite: bool) -> None:
    raw = [
        {"name": "read", "inputSchema": {}, "description": "Use `write` or `remote`."},
        {"name": "write", "inputSchema": {}},
    ]
    empty = ServerConfig(name="fs", command="cmd", tool_prefix="", rewrite_descriptions=rewrite)
    omitted = ServerConfig(name="fs", command="cmd", rewrite_descriptions=rewrite)
    tools = resolve_tools("fs", empty, raw, target_revision="handle")
    assert tools == resolve_tools("fs", omitted, raw, target_revision="handle")
    assert [tool.name for tool in tools] == ["read", "write"]
    assert tools[0].description == raw[0]["description"]


def test_distinct_prefixes_coexist_but_same_prefix_conflicts() -> None:
    raw = [{"name": "read", "inputSchema": {}}]
    cfg = TelaConfig(servers={
        "a": ServerConfig(name="a", command="cmd", tool_prefix="a_"),
        "b": ServerConfig(name="b", command="cmd", tool_prefix="b_"),
    })
    a = resolve_tools("a", cfg.servers["a"], raw, target_revision="a-handle")
    b = resolve_tools("b", cfg.servers["b"], raw, target_revision="b-handle")
    assert detect_conflicts({"a": a, "b": b}) == []
    assert a[0].name != b[0].name
    same = resolve_tools("b", cfg.servers["a"], raw, target_revision="b-handle")
    conflicts = detect_conflicts({"a": a, "b": same})
    assert [(c.tool_name, c.servers) for c in conflicts] == [("a_read", ["a", "b"])]


@pytest.mark.parametrize("rewrite", [False, True])
def test_filter_override_and_description_rewrite_use_raw_names(rewrite: bool) -> None:
    cfg = ServerConfig(
        name="fs", command="cmd", tool_prefix="disk_", rewrite_descriptions=rewrite,
        exclude_tools=["skip"],
        tool_overrides={
            "delete": ToolOverride(family="override", posture=Posture.DESTRUCTIVE),
            "disk_read": ToolOverride(posture=Posture.DESTRUCTIVE),
        },
    )
    read, delete = resolve_tools("fs", cfg, [
        {"name": "read", "inputSchema": {}, "description": "Use `delete`, `skip`, and `remote`."},
        {"name": "delete", "inputSchema": {}, "annotations": {"readOnlyHint": True}},
        {"name": "skip"},  # Excluded before definition validation/classification.
    ], target_revision="handle")
    assert delete.posture is Posture.DESTRUCTIVE and delete.family == "override"
    assert read.posture is None
    assert read.description == f"Use `{delete.name if rewrite else 'delete'}`, `skip`, and `remote`."


def test_prefix_change_changes_only_the_public_name() -> None:
    cfg = ServerConfig(name="fs", command="cmd")
    raw = [{"name": "read", "inputSchema": {}}]
    old, = resolve_tools("fs", cfg, raw, target_revision="handle")
    cfg = ServerConfig(name="fs", command="cmd", tool_prefix="disk_")
    new, = resolve_tools("fs", cfg, raw, target_revision="handle")
    assert isinstance(old, CatalogTool) and isinstance(new, CatalogTool)
    assert new.name == "disk_read" and old.name == "read"
    assert new.raw_name == old.raw_name
    assert new.contract_revision == old.contract_revision
    assert new.binding_digest == old.binding_digest
    assert verify_tool_binding(old, new)


def test_retired_builtin_name_is_ordinary_but_dotted_syntax_is_invalid() -> None:
    cfg = ServerConfig(name="fs", command="cmd")
    tool, = resolve_tools("fs", cfg, [{"name": "tela_list_profiles", "inputSchema": {}}], target_revision="h1")
    assert tool.raw_name == "tela_list_profiles"
    with pytest.raises(ValidationError, match="dotted syntax"):
        ServerConfig(name="fs", command="cmd", tool_prefix="tela.")
    with pytest.raises(ValueError, match="invalid public tool name"):
        resolve_tools("fs", cfg, [{"name": "tela.read", "inputSchema": {}}], target_revision="h1")

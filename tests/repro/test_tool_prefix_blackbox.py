"""Prefix parity: only builtin-only reservations were deleted in 0.3."""

import pytest

from tela.core.conflict import ConflictType, detect_conflicts
from tela.core.family import resolve_tools
from tela.core.models import Posture, ServerConfig, ToolOverride


TOOLS = [
    {"name": name, "inputSchema": {"type": "object"}}
    for name in ("read_file", "write_file", "delete_file")
]


def test_two_providers_route_raw_names_and_conflict_only_on_exposed_names() -> None:
    work = ServerConfig(
        name="work",
        command="cmd",
        tool_prefix="work_",
        tool_overrides={"delete_file": ToolOverride(posture=Posture.DESTRUCTIVE)},
    )
    personal = ServerConfig(name="personal", command="cmd", tool_prefix="personal_")
    first = resolve_tools("work", work, TOOLS)
    second = resolve_tools("personal", personal, TOOLS)
    assert [t.name for t in first] == [
        "work_read_file",
        "work_write_file",
        "work_delete_file",
    ]
    assert [t.name for t in second] == [
        "personal_read_file",
        "personal_write_file",
        "personal_delete_file",
    ]
    for group, provider in ((first, "work"), (second, "personal")):
        assert [t.raw_name for t in group] == ["read_file", "write_file", "delete_file"]
        assert {t.server_name for t in group} == {provider}
    assert first[-1].posture is Posture.DESTRUCTIVE
    assert not detect_conflicts({"work": first, "personal": second})
    personal.tool_prefix = "work_"
    conflicts = detect_conflicts(
        {"work": first, "personal": resolve_tools("personal", personal, TOOLS)}
    )
    assert len(conflicts) == 3 and {c.tool_name for c in conflicts} == {
        t.name for t in first
    }
    assert all(c.conflict_type is ConflictType.NAME_COLLISION for c in conflicts)


@pytest.mark.parametrize("prefix", [None, "", "tela", "tela_"])
def test_unreserved_prefix_and_omission(prefix: str | None) -> None:
    provider = ServerConfig(name="work", command="cmd", tool_prefix=prefix)
    for tool, raw in zip(resolve_tools("work", provider, TOOLS), TOOLS, strict=True):
        assert (
            tool.name == f"{prefix or ''}{raw['name']}" and tool.raw_name == raw["name"]
        )


@pytest.mark.parametrize(
    ("prefix", "name"), [("tel", "a.custom"), ("", "tela.custom"), ("tela.", "custom")]
)
def test_dotted_names_are_still_invalid(prefix: str, name: str) -> None:
    with pytest.raises(ValueError):
        config = ServerConfig(name="work", command="cmd", tool_prefix=prefix)
        resolve_tools("work", config, [{"name": name, "inputSchema": {}}])

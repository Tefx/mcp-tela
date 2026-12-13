"""Operator, listing and call projections agree on current profile authority."""

import pytest

from tela.core.enforcement import decide_tool, explain_authorization
from tela.core.family import resolve_tools
from tela.core.models import (
    EnforcementVerdict, Posture, ProfileConfig, ProfileToolOverrides, ServerConfig, TelaConfig,
)
from tela.shell.authorization_explain import handle_authorization_explain
from tela.shell.downstream import get_registry
from tela.shell.gateway_runtime import get_runtime_config, set_runtime_config
from tela.shell.upstream_utils import enforce_tool_call, filter_tools_for_profile


@pytest.mark.parametrize("ceiling", [None, *Posture])
@pytest.mark.parametrize("rule", [None, *EnforcementVerdict])
@pytest.mark.parametrize("default", list(Posture))
def test_explain_visible_matches_list_and_call(ceiling, rule, default) -> None:
    cfg = ServerConfig(name="fs", command="cmd", family="storage", tool_prefix="disk_")
    tools = resolve_tools("fs", cfg, [
        {"name": "read", "inputSchema": {}, "annotations": {"readOnlyHint": True}},
        {"name": "write", "inputSchema": {}, "annotations": {"readOnlyHint": False}},
        {"name": "delete", "inputSchema": {}, "annotations": {"destructiveHint": True}},
        {"name": "unclassified", "inputSchema": {}},
    ], target_revision="handle")
    profile = ProfileConfig(
        name="dev", capabilities={} if ceiling is None else {"storage": ceiling},
        tool_overrides={} if rule is None else {"fs": ProfileToolOverrides(overrides={"read": rule})},
    )
    before = profile.model_dump()
    listed = filter_tools_for_profile({"fs": tools}, profile, {"fs": default})
    assert listed.is_ok and listed.value is not None
    for tool in tools:
        fact_before = tool.model_dump()
        decision = decide_tool(tool, profile, default)
        call = enforce_tool_call(tool.raw_name, tool, profile, default)
        assert call.is_ok and call.value == decision
        explanation = explain_authorization(tool, profile, default)
        allowed = decision.verdict is EnforcementVerdict.ALLOW
        assert explanation["visible"] is explanation["allowed"] is allowed
        assert explanation["hidden"] is explanation["denied"] is not allowed
        assert (tool in listed.value) is allowed
        if not allowed:
            assert explanation["stage"] == decision.denied_by
            assert explanation["error_code"] == decision.error_code
            assert decision.error_message in explanation["reason"]
        assert tool.model_dump() == fact_before
    assert profile.model_dump() == before


def test_handler_projects_current_profile_over_the_published_fact() -> None:
    provider = ServerConfig(name="fs", command="cmd", default_posture=Posture.READ_ONLY)
    fact, = resolve_tools("fs", provider, [{"name": "read", "inputSchema": {}}], target_revision="handle")
    registry = get_registry()
    previous_inventory = registry.snapshot()
    previous_config = get_runtime_config().value
    try:
        registry.clear()
        registry.register("fs", [fact])
        for ceiling, visible in ((Posture.READ_ONLY, True), (Posture.NONE, False)):
            profile = ProfileConfig(name="dev", capabilities={"fs": ceiling})
            set_runtime_config(TelaConfig(servers={"fs": provider}, profiles={"dev": profile}))
            response = handle_authorization_explain("dev")
            assert response.is_ok and response.value is not None
            row = response.value["profiles"][0]["tools"][0]
            assert row["name"] == fact.name
            assert row["raw_name"] == "read"
            assert row["visible"] is visible
        assert handle_authorization_explain("unknown").error == "PROFILE_NOT_FOUND: profile 'unknown' not found"
    finally:
        registry.restore(previous_inventory)
        set_runtime_config(previous_config)


def test_handler_rejects_malformed_operator_profile_identifier() -> None:
    with pytest.raises(ValueError, match="profile id"):
        handle_authorization_explain(" \t")

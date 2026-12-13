"""Complete profile authority matrix, including explicit and effective NONE."""

from itertools import product

import pytest
from hypothesis import given, strategies as st

from tela.core.enforcement import check_posture, decide_tool, enforce, posture_le
from tela.core.family import resolve_tools
from tela.core.models import (
    EnforcementResult, EnforcementVerdict, Posture, ProfileConfig,
    ProfileToolOverrides, ServerConfig, ToolOverride,
)


_ALLOW = EnforcementVerdict.ALLOW
_DENY = EnforcementVerdict.DENY
_POSTURES = tuple(Posture)


@pytest.mark.parametrize("classified,ceiling,default,rule", product(
    (None, *_POSTURES), (None, *_POSTURES), _POSTURES, (None, _ALLOW, _DENY),
))
def test_decision_matrix(classified, ceiling, default, rule) -> None:
    facts = resolve_tools("fs", ServerConfig(
        name="fs", command="cmd", family="io", tool_prefix="disk_",
        tool_overrides={"read": ToolOverride(posture=classified)},
    ), [{"name": "read", "inputSchema": {}}], target_revision="handle-1")
    profile = ProfileConfig(
        name="configured", capabilities={} if ceiling is None else {"io": ceiling},
        tool_overrides={} if rule is None else {"fs": ProfileToolOverrides(overrides={"read": rule})},
    )
    result = decide_tool(facts[0], profile, default)
    effective = default if classified is None else classified
    allowed_postures = {
        None: (), Posture.NONE: (), Posture.READ_ONLY: (Posture.READ_ONLY,),
        Posture.READ_WRITE: (Posture.READ_ONLY, Posture.READ_WRITE),
        Posture.DESTRUCTIVE: (Posture.READ_ONLY, Posture.READ_WRITE, Posture.DESTRUCTIVE),
    }
    expected_stage = (
        "family_admission" if ceiling is None else
        "tool_override" if rule is _DENY else
        None if effective in allowed_postures[ceiling] else "posture_ceiling"
    )
    assert result.verdict is (_ALLOW if expected_stage is None else _DENY)
    assert result.denied_by == expected_stage
    if expected_stage == "posture_ceiling" and classified is None and default is Posture.NONE:
        assert result.error_code == "TOOL_UNCLASSIFIED"


def test_explicit_none_is_denied_even_with_higher_ceiling_and_default() -> None:
    assert check_posture(Posture.NONE, Posture.READ_WRITE, Posture.NONE).verdict is _DENY
    assert check_posture(Posture.NONE, Posture.READ_WRITE, Posture.READ_ONLY).verdict is _DENY


@given(st.sampled_from(_POSTURES), st.sampled_from(_POSTURES), st.sampled_from(_POSTURES))
def test_posture_order_is_reflexive_antisymmetric_transitive(a, b, c) -> None:
    assert posture_le(a, a)
    if posture_le(a, b) and posture_le(b, a):
        assert a is b
    if posture_le(a, b) and posture_le(b, c):
        assert posture_le(a, c)


def test_call_adapter_cannot_substitute_routing_name_or_override_transport_denial() -> None:
    cfg = ServerConfig(name="fs", command="cmd", tool_prefix="disk_")
    fact, = resolve_tools("fs", cfg, [{"name": "read", "inputSchema": {}}], target_revision="h1")
    profile = ProfileConfig(name="dev", capabilities={"fs": Posture.READ_ONLY})
    admission = EnforcementResult(verdict=_ALLOW)
    assert enforce("read", fact, profile, admission, Posture.READ_ONLY).verdict is _ALLOW
    assert enforce(fact.name, fact, profile, admission, Posture.READ_ONLY).verdict is _DENY
    assert enforce("", fact, profile, admission, Posture.READ_ONLY).verdict is _DENY
    denial = EnforcementResult(verdict=_DENY, denied_by="transport")
    assert enforce("read", fact, profile, denial, Posture.READ_ONLY) is denial

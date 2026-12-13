"""Pure profile decisions over admitted tool facts; no availability or I/O."""

from __future__ import annotations

from tela.core.errors import AUTHZ_DENY, TOOL_UNCLASSIFIED
from tela.core.models import (
    EnforcementResult, EnforcementVerdict, Posture, ProfileConfig, ResolvedTool,
)


_POSTURE_ORDER = {
    Posture.NONE: 0,
    Posture.READ_ONLY: 1,
    Posture.READ_WRITE: 2,
    Posture.DESTRUCTIVE: 3,
}


def posture_le(a: Posture, b: Posture) -> bool:
    if not isinstance(a, Posture) or not isinstance(b, Posture):
        raise ValueError("posture comparison requires Posture values")
    return _POSTURE_ORDER[a] <= _POSTURE_ORDER[b]


def _deny(stage: str, reason: str, code: str = AUTHZ_DENY) -> EnforcementResult:
    return EnforcementResult(
        verdict=EnforcementVerdict.DENY,
        denied_by=stage,
        error_code=code,
        error_message=reason,
    )


def check_posture(
    tool_posture: Posture | None,
    family_ceiling: Posture,
    default_posture: Posture,
) -> EnforcementResult:
    """Apply a default only to an absent classification, never to explicit NONE."""
    if (
        (tool_posture is not None and not isinstance(tool_posture, Posture))
        or not isinstance(family_ceiling, Posture)
        or not isinstance(default_posture, Posture)
    ):
        raise ValueError("posture policy requires Posture values")
    effective = default_posture if tool_posture is None else tool_posture
    if effective is Posture.NONE:
        if tool_posture is None:
            return _deny("posture_ceiling", "Tool is unclassified and has no effective default", TOOL_UNCLASSIFIED)
        return _deny("posture_ceiling", "Tool posture is NONE")
    if family_ceiling is Posture.NONE or not posture_le(effective, family_ceiling):
        return _deny("posture_ceiling", f"Tool posture {effective.value} exceeds ceiling {family_ceiling.value}")
    return EnforcementResult(verdict=EnforcementVerdict.ALLOW)


def decide_tool(
    tool: ResolvedTool, profile: ProfileConfig, default_posture: Posture,
) -> EnforcementResult:
    """Answer profile authority for list, call, documentation, and operator views.

    The caller supplies the current profile. Family selects only the ceiling;
    a tool rule matches the stored provider and exact raw name, never spelling.
    """
    ceiling = profile.capabilities.get(tool.family)
    if ceiling is None:
        return _deny("family_admission", f"Family '{tool.family}' is not admitted by profile_id '{profile.name}'")
    if not tool.raw_name:
        return _deny("tool_identity", "Tool is missing its raw identity")
    rules = profile.tool_overrides.get(tool.server_name)
    if rules is not None and rules.overrides.get(tool.raw_name) is EnforcementVerdict.DENY:
        return _deny("tool_override", f"Tool '{tool.raw_name}' explicitly denied by profile override")
    return check_posture(tool.posture, ceiling, default_posture)


def enforce(
    tool_name: str,
    tool: ResolvedTool,
    profile: ProfileConfig,
    token_result: EnforcementResult,
    default_posture: Posture,
) -> EnforcementResult:
    """Adapt the pre-cutover Shell call interface to the pure profile decision.

    Transport authentication is upstream and cannot be granted by this decision.
    The legacy routing argument may only repeat the stored raw identity.
    """
    if token_result.verdict is EnforcementVerdict.DENY:
        return token_result
    if not tool_name or tool_name != tool.raw_name:
        return _deny("tool_identity", "Routing name does not match the admitted raw tool identity")
    return decide_tool(tool, profile, default_posture)


def explain_authorization(
    tool: ResolvedTool, profile: ProfileConfig, default_posture: Posture,
) -> dict[str, object]:
    """Render the same decision without fabricating a transport auth result."""
    decision = decide_tool(tool, profile, default_posture)
    allowed = decision.verdict is EnforcementVerdict.ALLOW
    explanation: dict[str, object] = {
        "visible": allowed,
        "hidden": not allowed,
        "allowed": allowed,
        "denied": not allowed,
        "stage": "allowed" if allowed else decision.denied_by,
        "reason": "authorized" if allowed else f"{decision.denied_by}: {decision.error_message}",
    }
    if not allowed:
        explanation.update(error_code=decision.error_code, denied_by=decision.denied_by)
    return explanation

"""Operator presentation of the pure per-tool authorization decision."""

from __future__ import annotations

from tela.core.enforcement import explain_authorization
from tela.core.errors import GATEWAY_NOT_STARTED, PROFILE_NOT_FOUND
from tela.core.models import Posture
from tela.shell.downstream import get_all_tools
from tela.shell.gateway_runtime import get_runtime_config
from tela.shell.result import Result


def handle_authorization_explain(profile_id: str | None = None) -> Result[dict[str, object], str]:
    """Explain authority for current configured profiles and enumerated tools."""
    if profile_id is not None and (not isinstance(profile_id, str) or not profile_id.strip()):
        raise ValueError("profile id must be a non-empty string")
    config = get_runtime_config().value
    if config is None:
        return Result(error=f"{GATEWAY_NOT_STARTED}: gateway has not been started")
    if profile_id is not None and profile_id not in config.profiles:
        return Result(error=f"{PROFILE_NOT_FOUND}: profile '{profile_id}' not found")

    inventory = get_all_tools()
    if inventory.value is None:
        return Result(error=inventory.error or "DOWNSTREAM_UNAVAILABLE: tool inventory unavailable")

    profiles = []
    for current_id in [profile_id] if profile_id is not None else sorted(config.profiles):
        profile = config.profiles[current_id]
        tools = []
        for provider_id, facts in sorted(inventory.value.items()):
            provider = config.servers.get(provider_id)
            default = provider.default_posture if provider is not None else Posture.NONE
            for tool in facts:
                tools.append({
                    "name": tool.name,
                    "raw_name": tool.raw_name,
                    "server_name": tool.server_name,
                    "family": tool.family,
                    "posture": tool.posture.value if tool.posture is not None else None,
                    "default_posture": default.value,
                    **explain_authorization(tool, profile, default),
                })
        profiles.append({
            "profile_id": current_id,
            "capabilities": {
                family: posture.value for family, posture in sorted(profile.capabilities.items())
            },
            "tools": tools,
        })
    return Result(value={"profiles": profiles})

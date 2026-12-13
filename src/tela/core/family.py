"""Resolve complete downstream inventories into classified tool facts."""

from __future__ import annotations

import re

from tela.core.catalog import admit_tool, project_tool, valid_identifier
from tela.core.classification import classify_tool
from tela.core.models import ResolvedTool, ServerConfig


def resolve_family(provider_id: str, raw_name: str, server_config: ServerConfig) -> str:
    """Use raw tool override, provider-wide override, then provider identity."""
    if not valid_identifier(provider_id) or not valid_identifier(raw_name):
        raise ValueError("provider id and raw tool name must be non-empty identifiers")
    override = server_config.tool_overrides.get(raw_name)
    if override is not None and override.family is not None:
        return override.family
    return server_config.family or provider_id


def rewrite_tool_description(description: str, raw_names_to_exposed: dict[str, str]) -> str:
    """Replace exact, backtick-quoted names with this provider's published names."""
    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        return f"`{raw_names_to_exposed.get(name, name)}`"

    return re.sub(r"`([^`]+)`", replace, description)


def resolve_tools(
    server_name: str,
    server_config: ServerConfig,
    tool_list: list[dict],
    *,
    target_revision: str | None = None,
) -> list[ResolvedTool]:
    """Validate raw identities before projecting a complete provider inventory.

    The Shell supplies a handle revision unique across replacement/restart and
    reuses it when refreshing the same handle. Older callers can omit it for
    projection only; those facts cannot pass callable binding verification.
    """
    if not valid_identifier(server_name):
        raise ValueError("provider id must be a non-empty identifier")
    if target_revision is not None and not valid_identifier(target_revision):
        raise ValueError("target revision must be a non-empty identifier")
    if not isinstance(tool_list, list):
        raise ValueError("tool inventory must be a list")
    seen: set[str] = set()
    excludes = set(server_config.exclude_tools)
    resolved: list[ResolvedTool] = []
    for raw in tool_list:
        if not isinstance(raw, dict):
            raise ValueError("tool definition must be an object")
        raw_name = raw.get("name")
        if not isinstance(raw_name, str) or not valid_identifier(raw_name):
            raise ValueError("raw tool name must be a non-empty identifier")
        if raw_name in seen:
            raise ValueError(f"duplicate raw tool name: {raw_name!r}")
        seen.add(raw_name)
        if raw_name in excludes:
            continue
        if not isinstance(raw.get("inputSchema"), dict):
            raise ValueError("tool inputSchema must be an object")
        projected = project_tool(
            raw,
            provider_id=server_name,
            raw_name=raw_name,
            base_name=f"{server_config.tool_prefix or ''}{raw_name}",
            family=resolve_family(server_name, raw_name, server_config),
            posture=classify_tool(raw_name, server_config, raw.get("annotations")),
        )
        resolved.append(
            projected if target_revision is None
            else admit_tool(projected, target_revision=target_revision)
        )

    if server_config.rewrite_descriptions and server_config.tool_prefix:
        names = {tool.raw_name: tool.name for tool in resolved if tool.raw_name is not None}
        for i, tool in enumerate(resolved):
            if tool.description:
                resolved[i] = tool.model_copy(update={
                    "description": rewrite_tool_description(tool.description, names),
                })
    return resolved

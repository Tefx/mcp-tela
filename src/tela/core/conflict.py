"""Validate publication candidates before they are indexed by public name."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from enum import Enum

from pydantic import BaseModel

from tela.core.catalog import valid_public_name
from tela.core.models import ResolvedTool


class ConflictType(str, Enum):
    NAME_COLLISION = "name_collision"
    INVALID_NAME = "invalid_name"


class ToolConflict(BaseModel):
    """One invalid or multiply claimed public name and its owners."""

    tool_name: str
    servers: list[str]
    conflict_type: ConflictType = ConflictType.NAME_COLLISION


def detect_conflicts(
    all_tools: Mapping[str, Sequence[ResolvedTool]],
) -> list[ToolConflict]:
    """Check public names without discarding duplicate rows."""
    owners: dict[str, list[str]] = defaultdict(list)
    for provider_id, tools in all_tools.items():
        for tool in tools:
            if provider_id != tool.server_name:
                raise ValueError("catalog provider does not match tool provider")
            owners[tool.name].append(provider_id)

    conflicts: list[ToolConflict] = []
    for name, providers in sorted(owners.items()):
        if not valid_public_name(name):
            kind = ConflictType.INVALID_NAME
        elif len(providers) > 1:
            kind = ConflictType.NAME_COLLISION
        else:
            continue
        conflicts.append(ToolConflict(tool_name=name, servers=sorted(set(providers)), conflict_type=kind))
    return conflicts

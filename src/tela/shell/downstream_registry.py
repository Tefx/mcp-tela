"""Validate complete inventories before publishing their derived lookup."""

from __future__ import annotations

from copy import deepcopy

from tela.core.conflict import detect_conflicts
from tela.core.models import ResolvedTool


class DownstreamRegistry:
    def __init__(self) -> None:
        self._by_server: dict[str, list[ResolvedTool]] = {}
        self._by_name: dict[str, ResolvedTool] = {}

    def replace(self, inventory: dict[str, list[ResolvedTool]]) -> None:
        conflicts = detect_conflicts(inventory)
        if conflicts:
            details = "; ".join(
                f"{c.tool_name} in [{', '.join(c.servers)}]" for c in conflicts
            )
            raise ValueError(f"TOOL_CONFLICT: {details}")
        self._by_server = {name: list(tools) for name, tools in inventory.items()}
        self._by_name = {
            tool.name: tool for tools in inventory.values() for tool in tools
        }

    def register(self, server_name: str, tools: list[ResolvedTool]) -> None:
        self.replace({**self._by_server, server_name: tools})

    def unregister(self, server_name: str) -> None:
        for tool in self._by_server.pop(server_name, []):
            del self._by_name[tool.name]

    def get_published_server_names(self) -> set[str]:
        """Return provider keys, including inventories with no tools."""
        return set(self._by_server)

    def get_all_tools(self) -> dict[str, list[ResolvedTool]]:
        return {name: list(tools) for name, tools in self._by_server.items()}

    def get_tool_server(self, tool_name: str) -> str | None:
        tool = self.get_tool(tool_name)
        return tool.server_name if tool else None

    def get_tool(self, tool_name: str) -> ResolvedTool | None:
        return self._by_name.get(tool_name)

    def get_raw_tool(self, provider: str, raw_name: str) -> ResolvedTool | None:
        return next(
            (
                tool
                for tool in self._by_server.get(provider, [])
                if tool.raw_name == raw_name
            ),
            None,
        )

    def snapshot(self) -> dict[str, list[ResolvedTool]]:
        return deepcopy(self._by_server)

    def restore(self, snap: dict[str, list[ResolvedTool]]) -> None:
        self.replace(deepcopy(snap))

    def clear(self) -> None:
        self._by_server.clear()
        self._by_name.clear()

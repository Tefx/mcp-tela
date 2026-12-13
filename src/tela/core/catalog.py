"""Pure tool facts with separate public names and callable bindings."""

from __future__ import annotations

import re
from copy import deepcopy
from hashlib import sha256
from json import dumps

from pydantic import Field

from tela.core.models import Posture, ResolvedTool


_PUBLIC_NAME = re.compile(r"[A-Za-z0-9_-]+")
_STANDARD_FIELDS = frozenset({
    "name", "inputSchema", "outputSchema", "description", "annotations", "title", "_meta",
})


def valid_public_name(name: str) -> bool:
    """Require a non-empty public name matching ``[A-Za-z0-9_-]+``."""
    return _PUBLIC_NAME.fullmatch(name) is not None


def valid_identifier(value: object) -> bool:
    return (
        isinstance(value, str) and bool(value.strip())
        and not any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
    )


def _digest(value: object) -> str:
    return sha256(dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _binding_key(tool: ResolvedTool) -> tuple[str, str | None, str | None, str | None]:
    return tool.server_name, tool.raw_name, tool.target_revision, tool.contract_revision


def verify_tool_binding(discovered: ResolvedTool | None, current: ResolvedTool | None) -> bool:
    """Verify facts matched by public name by the caller; an unbound fact never matches."""
    if discovered is None or current is None:
        return False
    key = _binding_key(discovered)
    return all(key) and key == _binding_key(current)


class CatalogTool(ResolvedTool):
    """A tool fact with full MCP metadata, optionally bound to a runtime handle."""

    raw_name: str
    contract_revision: str
    definition_extensions: dict[str, object] = Field(default_factory=dict)

    @property
    def base_name(self) -> str:
        return self.name

    @property
    def binding_digest(self) -> str:
        return _digest(_binding_key(self))

    def mcp_definition(self) -> dict[str, object]:
        """Project the full public tool definition without leaking internal fields."""
        definition: dict[str, object] = {
            **self.definition_extensions,
            "name": self.name,
            "inputSchema": self.schema_,
        }
        for wire_name, value in (
            ("title", self.title),
            ("description", self.description if "description" in self.model_fields_set else None),
            ("annotations", self.annotations),
            ("outputSchema", self.output_schema),
            ("_meta", self.meta),
        ):
            if value is not None:
                definition[wire_name] = value
        return deepcopy(definition)


def project_tool(
    raw: dict[str, object],
    *,
    provider_id: str,
    raw_name: str,
    base_name: str,
    family: str,
    posture: Posture | None,
) -> CatalogTool:
    """Project an already identified/classified tool without assuming a handle."""
    if not valid_public_name(base_name):
        raise ValueError("invalid public tool name: expected a non-empty name matching [A-Za-z0-9_-]+")
    definition = deepcopy(raw)
    fields = {
        "name": base_name,
        "raw_name": raw_name,
        "server_name": provider_id,
        "contract_revision": _digest(definition),
        "family": family,
        "posture": posture,
        "schema_": definition["inputSchema"],
        "annotations": definition.get("annotations"),
        "title": definition.get("title"),
        "output_schema": definition.get("outputSchema"),
        "meta": definition.get("_meta"),
        "definition_extensions": {
            key: value for key, value in definition.items() if key not in _STANDARD_FIELDS
        },
    }
    if definition.get("description") is not None:
        fields["description"] = definition["description"]
    return CatalogTool.model_validate(fields, strict=True)


def admit_tool(tool: CatalogTool, *, target_revision: str) -> CatalogTool:
    """Bind a projected fact to a trusted handle revision, not downstream metadata."""
    if not valid_identifier(target_revision):
        raise ValueError("target revision must be a non-empty identifier")
    return tool.model_copy(update={"target_revision": target_revision})

"""Tela configuration schemas and shared runtime payloads."""

from __future__ import annotations

from datetime import UTC
from enum import Enum
from sys import maxsize
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictStr,
    field_validator,
    model_validator,
)
from tela.core.reaper_config import ReaperPolicyConfig


# --- Enumerations ---


class Posture(str, Enum):
    """Tool posture levels used by profile ceilings."""

    NONE = "none"
    READ_ONLY = "read_only"
    READ_WRITE = "read_write"
    DESTRUCTIVE = "destructive"


class CredentialRole(str, Enum):
    """Disjoint access roles for verified Bearer grants."""

    DATA = "data"
    OPERATOR = "operator"


class GatewayTransport(str, Enum):
    """Gateway transport contract for runtime startup.

    ``HTTP`` is the MCP Streamable HTTP transport (spec 2025-03-26+).
    ``SSE`` is the legacy SSE transport, retained for backward compatibility.
    """

    STDIO = "stdio"
    SSE = "sse"
    HTTP = "http"


class EnforcementVerdict(str, Enum):
    """Outcome of the enforcement chain for a tool call."""

    ALLOW = "allow"
    DENY = "deny"


class AuditLevel(str, Enum):
    """Audit logging granularity level."""

    L1 = "L1"
    L2 = "L2"
    L3 = "L3"


# --- Configuration ---


def _validate_identifier(value: str) -> str:
    if not value.strip() or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError("must be a non-empty identifier without control characters")
    return value


Identifier = Annotated[StrictStr, AfterValidator(_validate_identifier)]


class _ConfigModel(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class ToolOverride(_ConfigModel):
    """Per-tool override within a server config."""

    family: Identifier | None = None
    posture: Posture | None = None


class ServerConfig(_ConfigModel):
    """Downstream settings; exclusions and overrides use raw tool names."""

    name: Identifier
    command: Identifier | None = None
    args: list[StrictStr] = Field(default_factory=list, strict=True)
    url: Identifier | None = None
    transport: Literal["http", "sse"] | None = None
    env: dict[Identifier, StrictStr] = Field(default_factory=dict)
    headers: dict[StrictStr, StrictStr] = Field(default_factory=dict, repr=False)
    family: Identifier | None = None
    tool_prefix: StrictStr | None = None
    exclude_tools: list[Identifier] = Field(default_factory=list, strict=True)
    tool_overrides: dict[Identifier, ToolOverride] = Field(default_factory=dict)
    rewrite_descriptions: StrictBool = False
    default_posture: Posture = Posture.NONE
    instructions: StrictBool | StrictStr | None = None

    @field_validator("tool_prefix")
    @classmethod
    def _validate_tool_prefix(cls, value: str | None) -> str | None:
        if value:
            _validate_identifier(value)
            if "." in value:
                raise ValueError("tool_prefix cannot contain dotted syntax")
        return value


# --- Profile Configuration ---


class ProfileToolOverrides(_ConfigModel):
    """Rule candidates for one provider, keyed by raw tool name."""

    overrides: dict[Identifier, EnforcementVerdict] = Field(default_factory=dict)


class ProfileConfig(_ConfigModel):
    """Family ceilings and tool rules scoped to configured providers."""

    name: Identifier
    capabilities: dict[Identifier, Posture] = Field(default_factory=dict)
    tool_overrides: dict[Identifier, ProfileToolOverrides] = Field(default_factory=dict)


class AuditConfig(_ConfigModel):
    """Audit logging contract shape."""

    level: AuditLevel = AuditLevel.L2
    output: Identifier | None = "~/.tela/audit.jsonl"
    max_entries: int = Field(default=10_000, strict=True, ge=0, le=maxsize)


class TelaConfig(_ConfigModel):
    """The admitted Tela 0.3.0 configuration and startup inputs."""

    version: Literal["0.3.0"] = "0.3.0"
    servers: dict[Identifier, ServerConfig] = Field(default_factory=dict)
    profiles: dict[Identifier, ProfileConfig] = Field(default_factory=dict)
    audit: AuditConfig = Field(default_factory=AuditConfig)
    reaper: ReaperPolicyConfig = Field(default_factory=ReaperPolicyConfig)


# --- Runtime Types ---


class VerifiedGrant(BaseModel):
    """Grant facts from a trusted resolver, not client claims or raw credentials."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    grant_id: Identifier
    grant_digest: Identifier
    subject: Identifier
    audience: Identifier
    role: CredentialRole
    profile_id: Identifier | None = None
    issued_at: AwareDatetime | None = None
    not_before: AwareDatetime | None = None
    expires_at: AwareDatetime
    revoked: StrictBool = False

    @model_validator(mode="after")
    def _validate_grant(self) -> Self:
        if self.role is CredentialRole.DATA and self.profile_id is None:
            raise ValueError("data grants require a profile_id")
        if self.role is CredentialRole.OPERATOR and self.profile_id is not None:
            raise ValueError("operator grants must not have a profile_id")
        expires_at = self.expires_at.astimezone(UTC)
        not_before = self.not_before.astimezone(UTC) if self.not_before is not None else None
        if not_before is not None and not_before > expires_at:
            raise ValueError("not_before must be at or before expires_at")
        if self.issued_at is not None:
            issued_at = self.issued_at.astimezone(UTC)
            if issued_at > expires_at:
                raise ValueError("issued_at must be at or before expires_at")
            if not_before is not None and issued_at > not_before:
                raise ValueError("issued_at must be at or before not_before")
        return self


class ResolvedTool(BaseModel):
    """A tool after family mapping, name exposure, and classification.

    Acceptance semantics for tool-prefix work:
    - ``name`` is the final exposed upstream tool name used by tools/list,
      tools/call lookup, conflict detection, and reload diff semantics.
    - ``raw_name`` stores the downstream-advertised tool name before any
      configured prefix is applied.
    - Downstream routing continues to target ``raw_name``; callers must not
      derive routing names by stripping ``name`` at call time.
    - Key-path observability for this feature must preserve
      ``server_name + raw_name + name`` together anywhere audit/status/log
      evidence is claimed.
    """

    name: str
    raw_name: str | None = None
    # NOTE: ``None`` preserves compatibility for pre-contract instances; the
    # authoritative interface for prefixed resolution expects this to carry the
    # downstream-advertised name.
    server_name: str
    family: str
    posture: Posture | None = None
    schema_: dict = Field(default_factory=dict)
    description: str = ""
    annotations: dict | None = None
    title: str | None = None
    output_schema: dict | None = None
    target_revision: str | None = None
    contract_revision: str | None = None
    meta: dict[str, object] | None = None


class ConnectionContext(BaseModel):
    """Per-connection state for an upstream client.

    The canonical identity field is ``profile_id``. All shared
    runtime/audit/tool-facing surfaces bind canonical ``profile_id`` only.
    """

    model_config = {"extra": "forbid"}

    connection_id: str
    profile_id: str
    connected_at: str
    tool_call_count: int = 0
    last_activity: str = ""
    # System audit events are unbound; MCP sessions require a full grant.
    grant_id: Identifier | None = None
    grant_digest: Identifier | None = None
    subject: Identifier | None = None
    audience: Identifier | None = None
    grant_expires_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def _validate_grant_binding(self) -> Self:
        binding = (
            self.grant_id,
            self.grant_digest,
            self.subject,
            self.audience,
            self.grant_expires_at,
        )
        if any(value is not None for value in binding) and None in binding:
            raise ValueError("grant binding requires all grant identity fields and expiry")
        return self


class EnforcementResult(BaseModel):
    """Result of the enforcement chain for a single tool call."""

    verdict: EnforcementVerdict
    denied_by: str | None = None
    error_code: str | None = None
    error_message: str | None = None


class MetaField(BaseModel):
    """Per-call tracing metadata injected by anima.

    Validation policy: tela accepts any dict as _meta from tool call
    arguments and stores it as-is. The MetaField model is used for
    typed access to known fields only.
    """

    trace_id: str
    event_id: str | None = None
    idempotency_key: str | None = None
    instance_id: str | None = None
    persona_id: str | None = None


class AuditEntry(BaseModel):
    """A single audit log entry.

    The canonical identity field is ``profile_id`` and audit entries bind that
    canonical identity only.
    """

    model_config = {"extra": "forbid"}

    timestamp: str
    level: AuditLevel
    connection_id: str
    profile_id: str
    tool_name: str
    server_name: str
    verdict: EnforcementVerdict
    denied_by: str | None = None
    error_code: str | None = None
    latency_ms: float | None = None
    param_hash: str | None = None
    request_content: dict | None = None
    response_content: dict | None = None
    meta: MetaField | None = None


class GatewayStatus(BaseModel):
    """Runtime status of the gateway."""

    uptime_seconds: float
    server_count: int
    connected_servers: list[str] = Field(default_factory=list)
    active_connections: int
    profile_count: int
    total_tool_calls: int
    # Lifecycle and diagnostic fact fields from BRIDGE_STATUS_FACT_FIELDS contract
    state: str | None = None
    discovery_source: (
        Literal["lockfile", "autostart", "explicit_server", "startup_follower"] | None
    ) = None
    config_path: str | None = None
    requested_config_path: str | None = None
    config_mismatch: bool = False
    degraded_reason: str | None = None


class LockfileData(BaseModel):
    """Persisted gateway metadata for local discovery, not authentication."""

    # Legacy lockfiles may contain secrets; do not echo values in parse errors.
    model_config = {"extra": "forbid", "hide_input_in_errors": True}

    pid: int
    host: str
    port: int
    started_at: str
    config_path: str
    version: str


class HealthResponse(BaseModel):
    """Liveness response for `GET /health`."""

    ok: Literal[True] = True
    pid: int
    version: str


class TelaError(BaseModel):
    """Structured error response."""

    code: str
    message: str
    details: dict | None = None

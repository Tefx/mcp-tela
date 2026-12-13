"""Tela configuration schemas and shared runtime payloads."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
import re
from typing import Annotated, Literal, Self, TypedDict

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


_CAPABILITY_TOKEN_DATETIME_PATTERN = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"
)


def _validate_capability_token_datetime(value: str) -> str:
    """Validate canonical CapabilityToken date-time fields.

    Examples:
        >>> _validate_capability_token_datetime("2026-01-01T00:00:00Z")
        '2026-01-01T00:00:00Z'
    """

    if _CAPABILITY_TOKEN_DATETIME_PATTERN.fullmatch(value) is None:
        raise ValueError(
            "must be a canonical date-time with timezone (RFC3339/JSON-schema date-time)"
        )
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("must be a valid date-time") from exc
    if parsed.tzinfo is None:
        raise ValueError("must include timezone information")
    return value


# --- Enumerations ---


class Posture(str, Enum):
    """Tool posture levels used by profile ceilings."""

    NONE = "none"
    READ_ONLY = "read_only"
    READ_WRITE = "read_write"
    DESTRUCTIVE = "destructive"


class AuthMode(str, Enum):
    """Authentication mode for gateway startup."""

    TOKEN = "token"
    OPEN = "open"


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


class DefaultProfileResolutionStatus(str, Enum):
    """Outcome contract for open-mode default-profile resolution."""

    RESOLVED = "resolved"
    MISSING = "missing"
    AMBIGUOUS = "ambiguous"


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
    output: Identifier = "~/.tela/audit.jsonl"


class _ConfigReaperPolicy(ReaperPolicyConfig):
    """Use the shared reaper fields and defaults with strict file admission."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class TelaConfig(_ConfigModel):
    """The admitted Tela 0.3.0 configuration and startup inputs."""

    version: Literal["0.3.0"] = "0.3.0"
    servers: dict[Identifier, ServerConfig] = Field(default_factory=dict)
    profiles: dict[Identifier, ProfileConfig] = Field(default_factory=dict)
    audit: AuditConfig = Field(default_factory=AuditConfig)
    reaper: ReaperPolicyConfig = Field(default_factory=_ConfigReaperPolicy)

    @field_validator("reaper", mode="before")
    @classmethod
    def _validate_reaper(cls, value: object) -> ReaperPolicyConfig:
        if isinstance(value, ReaperPolicyConfig):
            value = value.model_dump()
        return _ConfigReaperPolicy.model_validate(value)


class CapabilityToken(BaseModel):
    """Token presented by upstream client at connection time.

    The canonical identity field is ``profile_id``. Legacy alias fields are
    rejected fail-closed before authorization.

    Examples:
        >>> tok = CapabilityToken(token_id="tok_1", profile_id="dev", persona_ref="persona.dev", instance_id="inst-1", issued_at="2026-01-01T00:00:00Z", expires_at="2026-12-31T23:59:59Z", token_version="0.1.0", signature="abc")
        >>> tok.profile_id
        'dev'
    """

    model_config = {"extra": "forbid"}

    token_id: str = Field(pattern=r"^tok_")
    profile_id: str
    persona_ref: str
    instance_id: str
    max_depth: int | None = Field(default=None, ge=0, strict=True)
    issued_at: str
    expires_at: str
    token_version: Literal["0.1.0"]
    signature: str

    @field_validator("issued_at", "expires_at")
    @classmethod
    def _validate_canonical_datetime(cls, value: str) -> str:
        return _validate_capability_token_datetime(value)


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


class ProviderInfo(TypedDict):
    """Per-provider summary returned by tela_list_providers."""

    provider_name: str
    profile_id: str
    status: str  # "connected" | "disconnected" | "failed"
    tool_prefix: str | None
    tool_count: int
    tool_names: list[str]  # post-enforcement-filter exposed names


class ProfileInfo(TypedDict):
    """Per-profile summary returned by tela_list_profiles.

    Canonical schema (hard cut): ``profile_id``, ``capabilities``, ``default``.
    No retired payload keys are emitted.
    """

    profile_id: str
    capabilities: dict[str, str]
    default: bool


class ConnectionContext(BaseModel):
    """Per-connection state for an upstream client.

    The canonical identity field is ``profile_id``. All shared
    runtime/audit/tool-facing surfaces bind canonical ``profile_id`` only.

    Recovery-critical fields (idle reconnect / explicit re-initialize):
    - ``init_mode``: Records which auth path established this connection
      (TOKEN or OPEN). Cannot be derived from empty initialize — required
      for correct reconnect semantics.
    - ``client_info_snapshot``: Preserves the clientInfo dict from MCP
      initialize. For token mode, carries the original capability-token
      fields needed for revalidation. Without this snapshot, reconnect
      cannot re-derive the token validation context.
    - ``bridge_connection_id``: Records the HTTP /connect bridge
      connection ID when the upstream client connected via bridge. Allows
      the gateway to correlate initialized MCP sessions back to their
      /connect-registration.
    """

    model_config = {"extra": "forbid"}

    connection_id: str
    profile_id: str
    connected_at: str
    tool_call_count: int = 0
    last_activity: str = ""
    init_mode: AuthMode | None = None
    client_info_snapshot: dict[str, str] | None = None
    bridge_connection_id: str | None = None
    # Unbound contexts are accepted for legacy callers until the MCP cutover.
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
    """Persisted gateway lockfile contract.

    Required fields:
    - pid: Process id of the running gateway.
    - host: Host bound by gateway startup.
    - port: Port bound by gateway startup.
    - token: Bearer token stored for local client reuse.
    - started_at: ISO-8601 start timestamp.
    - config_path: Source config path used at startup.
    - version: Gateway/runtime contract version.
    """

    pid: int
    host: str
    port: int
    token: str
    started_at: str
    config_path: str
    version: str


class HealthResponse(BaseModel):
    """Liveness response for `GET /health`."""

    status: Literal["ok"] = "ok"
    pid: int


class StatusResponse(GatewayStatus):
    """Full runtime status response for `GET /status`."""

    connections: list[ConnectionContext] = Field(default_factory=list)
    audit_entries: list[AuditEntry] = Field(default_factory=list)


class ConnectRequest(BaseModel):
    """Registration payload for bridge connection endpoints."""

    model_config = {"extra": "forbid"}

    server_name: str = Field(strict=True)


class DisconnectRequest(BaseModel):
    """Deregistration payload for bridge connection endpoints."""

    model_config = {"extra": "forbid"}

    connection_id: str = Field(strict=True)


class TelaError(BaseModel):
    """Structured error response."""

    code: str
    message: str
    details: dict | None = None


# --- Contract dataclasses ---


@dataclass(frozen=True)
class RuntimeBindingContract:
    """CLI-to-gateway runtime binding authority for `tela start`.

    Contract semantics:
    - `transport=GatewayTransport.STDIO` when CLI omits `--port`.
    - `transport=GatewayTransport.HTTP` when CLI provides `--port` (default remote).
    - `transport=GatewayTransport.SSE` when CLI provides `--port --transport sse`.
    - `cli_default_profile` reflects `--default-profile` without guessing.
    """

    config_path: str
    transport: GatewayTransport
    port: int | None
    cli_default_profile: str | None


@dataclass(frozen=True)
class InitializeProfileBinding:
    """Explicit upstream initialize profile-binding contract for open mode.

    `status` captures acceptance outcome. If status is not `RESOLVED`,
    `resolved_default_profile` must remain `None` and initialization must be
    rejected by the shell boundary.
    """

    status: DefaultProfileResolutionStatus
    resolved_default_profile: str | None


@dataclass(frozen=True)
class TokenInitBinding:
    """Token-mode initialize binding contract.

    Binds a capability token validation result to the connection's profile.
    Shell must reject initialization if `token_result.verdict` is DENY.

    The canonical identity field is ``profile_id`` and all shared surfaces bind
    that canonical identity only.

    Examples:
        >>> from tela.core.models import EnforcementResult, EnforcementVerdict
        >>> result = EnforcementResult(verdict=EnforcementVerdict.ALLOW)
        >>> binding = TokenInitBinding(token_result=result, profile_id="dev")
        >>> binding.profile_id
        'dev'
        >>> binding.token_result.verdict
        <EnforcementVerdict.ALLOW: 'allow'>
    """

    token_result: EnforcementResult
    profile_id: str

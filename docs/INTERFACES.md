# tela -- Interface Specification

For operator walkthroughs and deployment examples, see `docs/USAGE.md`.

## 1. Purpose

`tela` is the concrete MCP gateway and authorization layer.

It exposes downstream MCP servers through one upstream endpoint and enforces:
- profile binding
- family capability ceilings
- concrete tool posture checks

It does not own:
- persona identity
- runtime approval workflow
- runtime read-only mode semantics

## 2. CLI Surface

```text
tela connect [--config path] [--default-profile name] [--server host:port] [--token tok] [--client-kind kind] [--max-recovery-attempts N]
tela serve   [--config path] [--port N] [--host addr] [--default-profile name] [--idle-timeout sec] [--reaper-sweep-interval sec] [--reaper-native-ttl sec] [--reaper-bridge-ttl sec] [--token tok]
tela stop
tela status  [--json] [--probe] [--probe-timeout sec] [--clients]
tela doctor  [--json] [--recover] [--probe-timeout sec] [--recover-timeout sec]
tela profiles [--config path] [--json]
tela connections [--json]
tela audit   [--json] [--since ISO-8601] [--limit N]
```

`tela connect` is the client entry point (stdio bridge with auto-discover/auto-start).
Each connect process is recorded as a client-neutral client attachment against
the shared runtime; multiple attachments can share one gateway runtime and are
visible with `tela status --clients`.
`tela serve` is the server entry point (HTTP gateway).
`tela stop` is the local operator stop surface (lockfile discovery + SIGTERM + bounded exit wait + lockfile cleanup).
`tela status --probe` actively checks only the current lockfile endpoint and does not cold-start an absent runtime.
CLI-only recovery is the operator recovery posture: `tela doctor` is passive without `--recover`, and `tela doctor --recover` is the only recovery mutation path. Remote recovery is absent; if a remote recovery surface is ever introduced by mistake, it must reject explicitly with `REMOTE_RECOVERY_NOT_ALLOWED` rather than performing recovery.
Query commands (`status`, `connections`, `audit`) discover the running server via
`~/.tela/gateway.lock` and query over HTTP. Lockfile presence does not imply readiness; runtime readiness belongs to `GET /status` and shared runtime state.

Recovery budgets are per event/request for `tela connect`; unrelated client events do not inherit exhausted attempts. Host stdio EOF is recorded as `host_transport_closed` before provider-exit diagnostics.
## 3. Configuration Contract

Top-level sections:
- `servers`
- `profiles`
- `auth`
- `audit`

### 3.1 Servers

Each server defines one downstream MCP provider.

Required transport choice:
- `command` for stdio
- `url` for Streamable HTTP (default, MCP 2025-03-26+), omitted `transport`
- `url` + `transport: sse` for SSE (legacy)

Optional gateway controls:
- `family`
- `default_posture`
- `tool_overrides`
- `tool_prefix`
- `exclude_tools`
- `nested_gateway`
- `env`
- `headers`
- `instructions`

#### `tool_prefix` contract:
- type is `str | None` (default: `None`)
- when set, all non-excluded tools from this server are exposed upstream with the prefix prepended
- `tool_overrides` remain keyed by raw downstream tool names, not prefixed names
- conflict detection uses final exposed names (after filtering and prefixing)
- final exposed MCP tool names must remain snake_case (`^[a-z][a-z0-9_]*$`); prefixes like `host_` are recommended, while dotted exposed names are not valid shared MCP tool names
- `tool_prefix="tela."` and `tool_prefix="tela_"` are reserved and rejected at validation
- plain `tool_prefix="tela"` (without `.` or `_`) is accepted because it does not enter the reserved namespaces and can still produce snake_case names such as `telaread_file`
- omitted `tool_prefix` preserves backward-compatible behavior (raw names unchanged)
- prefix-only changes count as tool-surface changes (trigger reload/re-enumeration)

#### `exclude_tools` contract:
- type is `list[str]` (default: `[]`)
- entries match raw downstream tool names, not prefixed exposed names
- filtering happens before `tool_prefix`, family classification, posture classification, conflict detection, and registry registration
- excluded tools are absent from `tools/list`, downstream call routing, conflict detection, and `tela_list_providers.tool_names/tool_count`
- changing `exclude_tools` counts as a tool-surface change (trigger reload/re-enumeration)

#### `nested_gateway` contract:
- type is `bool` (default: `false`)
- `true` explicitly declares this downstream server is another Tela gateway
- `nested_gateway: true` requires non-empty `tool_prefix`; omitted or empty prefix fails closed with `NESTED_TELA_PREFIX_REQUIRED`
- `true` adds the child Tela built-ins `tela_list_providers` and `tela_list_profiles` to the effective raw-name exclude set
- the parent gateway's own `tela_list_providers` and `tela_list_profiles` remain exposed as the only gateway-owned built-in MCP tools
- if a downstream exposes child Tela built-ins such as `tela_list_providers` or `tela_list_profiles` with omitted/empty `tool_prefix`, startup fails closed with actionable `NESTED_TELA_PREFIX_REQUIRED`
- omitted `nested_gateway` with a valid `tool_prefix` preserves prefixed child built-ins such as `host_tela_list_providers` unless `exclude_tools` is configured
- nested-Tela trigger detection must not silently hide tools unless `nested_gateway` or `exclude_tools` is configured
- changing `nested_gateway` counts as a tool-surface change (trigger reload/re-enumeration)

`env` contract:
- type is `dict[str, str]` (`VAR_NAME -> value`)
- omitted `env` defaults to `{}`
- explicit `env: {}` is equivalent to omitting `env`
- parser accepts `${VAR}` placeholders in env values and resolves them from parse-time environment input
- unresolved `${VAR}` placeholders are rejected during parse as configuration errors

`headers` contract:
- type is `dict[str, str]` (`Header-Name -> value`)
- valid only for URL transports (Streamable HTTP and legacy SSE)
- invalid for stdio `command` transports and rejected during config validation
- parser accepts the same `${VAR}` / `$VAR` parse-time expansion rules as `env`
- downstream `headers` are transit configuration and do not change upstream `auth` semantics

`instructions` contract:
- type is `bool | str | None` (default: `None`)
- `None` / omitted means passthrough downstream instructions when available
- `false` suppresses that server's downstream instruction section
- string values override the downstream instructions for that server
- full merge semantics are defined in §7.4 Instructions Configuration

### 3.2 Profiles

Profiles are capability ceilings only.

```yaml
profiles:
  developer:
    capabilities:
      filesystem: read_write
      git: read_only
    tool_overrides:
      filesystem:
        overrides:
          delete_file: deny
```

Normative rules:
- profile authorization is expressed through `capabilities: family -> posture`
- `tool_overrides` may further restrict or selectively expose tools
- no override may exceed the family capability ceiling
- tela profiles do not include approval or runtime side-effect policy

### 3.3 Authentication

Supported modes:
- `open`
- `token`

In token mode, a CapabilityToken binds the connection to one canonical tela
profile identity via `profile_id`.

**Canonical token validation** follows `contracts/capability_token.schema.json` in this repository:
- `token_id` must match `^tok_`
- `token_version` must equal `0.1.0` (**explicit and required**; no default, no fallback)
- `issued_at` and `expires_at` must be RFC3339/JSON-schema `date-time` strings with timezone
- `max_depth`, when present, must be an integer `>= 0`
- legacy alias fields are rejected fail-closed with local code `alias_field_present` and an initialize audit log record

At admission, `token_version` is validated explicitly; absence returns
`missing_required_field`, while other canonical schema mismatches return
`token_schema_invalid`.

### 3.4 Audit

Audit logging is configured independently of authorization semantics.

Levels: `L1` (minimal), `L2` (standard), `L3` (verbose diagnostic).

Each `AuditEntry` includes:
- `timestamp`, `level`, `instance_id`, `connection_id`, `profile_id`
- `tool_name`, `server_name`, `verdict`, `denied_by`, `error_code`
- `latency_ms`, `param_hash` (L2+), `request_content`/`response_content` (L3)
- `meta` (trace fields from `_meta` argument)

Operator-facing output uses the canonical bound identity `profile_id`; this
interface does not define any alternate shared profile-binding field.

`instance_id` is generated per `tela serve` invocation and identifies the
server instance that produced each entry.

## 4. Posture Model

Posture ordering:

```text
none < read_only < read_write < destructive
```

Meaning:
- `none`: denied
- `read_only`: observation only
- `read_write`: mutating but not destructive
- `destructive`: high-risk or irreversible operations

## 5. Tool Classification

Concrete tool posture is determined by tela from, in priority order:
1. explicit server/tool override
2. MCP tool annotations (`readOnlyHint`, `destructiveHint`) when present
3. server `default_posture`

If no valid classification is available, tela falls back to conservative denial
according to gateway configuration.

## 6. Enforcement Model

### 6.1 Connection bind

At connection establishment, tela binds the session to exactly one profile.

In token mode, the binding comes from the token's `profile_id`.
In open mode, the binding comes from one explicit local default profile.

**Canonical binding identity:** The `profile_id` field is the sole canonical
identity for profile admission and audit attribution. No alternate binding
vocabulary exists at shared boundaries.

### 6.2 Per-call authorization

Per-call authorization is:

1. family admission
2. tool override application
3. posture comparison against the bound family ceiling

Core rule:

```text
allow iff tool_posture <= profile.capabilities[tool.family]
```

There is no separate side-effect policy layer in tela.
Approval and runtime read-only behavior are owned by the runtime layer.

## 7. MCP Surface

### Upstream behavior

The upstream MCP surface exposes:
- filtered `tools/list`
- authorized `tools/call`
- built-in tool: `tela_list_profiles`
- built-in tool: `tela_list_providers`

`tools/list` is emitted in canonical ascending exposed-tool-name order after
profile filtering and after adding gateway-owned built-ins. It does not preserve
raw downstream enumeration order, server configuration order, or registry
insertion order as public semantics.

### 7.1 MCP Resources

There are currently no built-in MCP resources.

Current tela-owned MCP built-ins use snake_case names (`tela_list_profiles` and
`tela_list_providers`). Downstream `tool_prefix="tela."` and
`tool_prefix="tela_"` are reserved and rejected at validation.

### 7.1a Built-in and operator surfaces summary

Built-in MCP tools:

| Surface | Kind | Access method | Status |
|---------|------|---------------|--------|
| `tela_list_profiles` | MCP tool | `tools/call` with `{}` | Built-in; requires admitted session |
| `tela_list_providers` | MCP tool | `tools/call` with `{}` | Built-in; requires admitted session |

Operator CLI surfaces:

| Surface | Kind | Access method | Status |
|---------|------|---------------|--------|
| `tela profiles` | CLI | `tela profiles` | Operator-only (not MCP built-in) |
| `tela status` | CLI | `tela status` | Operator-only, observation-only diagnostic |
| `tela status --probe` | CLI | `tela status --probe` | Operator-only, observation-only (no cold-start/recovery) |
| `tela status --clients` | CLI | `tela status --clients` | Operator-only, read-only attachment registry view |
| `tela connections` | CLI | `tela connections` | Operator-only (not MCP built-in) |
| `tela audit` | CLI | `tela audit` | Operator-only, reads recent entries from `/status` |
| `tela doctor` | CLI | `tela doctor` | Operator-only, observation-only diagnostic |
| `tela doctor --recover` | CLI | `tela doctor --recover` | Operator-only recovery mutation |
| `tela stop` | CLI | `tela stop` | Operator-only local process control (SIGTERM via lockfile) |

HTTP companion and transport surfaces:

| Surface | Kind | Access method | Status |
|---------|------|---------------|--------|
| `GET /health` | HTTP | none | Liveness endpoint |
| `GET /status` | HTTP | Bearer token | Full runtime status (includes `audit_entries` recent-only, limit 100) |
| `GET /operator/probe` | HTTP | Bearer token | Observation-only current-endpoint snapshot; no cold-start/recovery |
| `GET /operator/clients` | HTTP | Bearer token | Read-only attachment registry; no admission-state mutation |
| `GET /operator/audit` | HTTP | Bearer token | Read-only paginated audit projection; no admission-state mutation |
| `GET /operator/authorization/explain` | HTTP | Bearer token | Diagnostic-only; no RBAC mutation, no second authority |
| `POST /connect` | HTTP | Bearer token | Bridge registration; non-readiness lifecycle plumbing only |
| `POST /disconnect` | HTTP | Bearer token | Bridge deregistration |
| `POST /mcp` | HTTP | Bearer token | Streamable HTTP MCP transport endpoint; readiness-gated admission surface |

**Canonical builtin semantics:**
- Built-in MCP tools (`tela_list_profiles`, `tela_list_providers`) require an **admitted session/connection** at call time
- Input is strictly `{}` (empty object); additional properties are rejected
- Provider listing visibility is filtered by the **calling connection's bound profile**
- Audit attribution for builtin tool calls uses the caller's `profile_id`

**Operator diagnostic semantics (branch B surfaces):**
- `GET /status` `audit_entries` are **recent-only** (bounded to 100 entries, no cursor pagination)
- Distinct paginated audit query (`audit_query_paginated`) provides cursor/limit semantics and is wired to the read-only `GET /operator/audit` operator route
- `GET /operator/probe` and `tela status --probe` are **observation-only**: they read the current runtime snapshot and never invoke startup, recovery, registration, or admission paths
- `GET /operator/clients` and `tela status --clients` are **read-only**: they read the attachment registry without mutating admission state, registering clients, or deleting stale candidates
- `GET /operator/authorization/explain` is **diagnostic-only**: it snapshots the current enforcement configuration and explains per-tool verdicts without mutating authorization state, admitting sessions, or introducing a second RBAC authority
- `tela doctor --recover` is the only operator **recovery** surface that performs recovery/stale-candidate cleanup mutations; `tela stop` is separate local process control, and all diagnostic/listing operator surfaces are non-mutating

### 7.2 HTTP Endpoints

| Endpoint | Auth | Purpose |
|----------|------|---------|
| `GET /health` | None | Liveness check: `{"status":"ok","pid":N}` |
| `GET /status` | Bearer token | Full runtime status (audit entries: recent-only, limit 100) |
| `GET /operator/probe` | Bearer token | Observation-only current-endpoint snapshot; no cold-start/recovery |
| `GET /operator/clients` | Bearer token | Read-only attachment registry; no admission-state mutation |
| `GET /operator/audit` | Bearer token | Read-only paginated audit projection; no admission-state mutation |
| `GET /operator/authorization/explain` | Bearer token | Diagnostic-only authorization visibility; no RBAC mutation |
| `POST /connect` | Bearer token | Register bridge connection; non-readiness lifecycle plumbing only |
| `POST /disconnect` | Bearer token | Unregister bridge connection |
| `POST /mcp` | Bearer token | MCP Streamable HTTP endpoint; readiness-gated admission surface |

`POST /connect` uses canonical request/response wiring:

```json
{
  "server_name": "bridge_abc123"
}
```

Successful response:

```json
{
  "connection_id": "bridge_abc123",
  "status": "connected"
}
```

Current-slice admission boundary:
- `POST /mcp` is the only new readiness-gated HTTP admission surface in this slice
- `POST /connect` remains registration/lifecycle plumbing and must not be treated as readiness truth
- `POST /connect` must not be used as a readiness cache or admission proof for ordinary MCP traffic
- gateway runtime lifecycle plus `GET /status` is the sole readiness authority for bridge and operator consumers
- `tela connect` may query or relay runtime readiness facts but must not create local readiness state, cached readiness truth, or competing lifecycle labels
- `tela connect` readiness waiting must be driven by `GET /status` observations (status-driven polling) rather than fixed sleep intervals or bridge-local lifecycle guesses
- readiness retry is authorized only when the gateway emits the transient non-ready contract defined for `POST /mcp`; bridge consumers must not invent readiness retry permission from other signals
- `ready` and `degraded` are admission-eligible terminal startup states for the bridge; `degraded` means MCP traffic may proceed against the partial registry while operators can see `degraded_reason`
- if `GET /status` continues to report `warming` or another non-admission state past the bounded wait policy, `tela connect` must exit cleanly and boundedly instead of looping indefinitely

**Explicit non-goal**: This slice does not expand `shutting_down` lifecycle handling. The `shutting_down` state from ADR-004 remains deferred and is not part of current runtime behavior. Bridge retry/admission must not assume or key off a `shutting_down` state label.

### 7.2a Operator Diagnostic Routes

The `GET /operator/*` endpoints share a common diagnostic contract:

1. **Read-only**: None of these endpoints mutate gateway state, register clients, admit sessions, disconnect sessions, recover downstream connections, or alter enforcement verdicts.
2. **No cold-start / no recovery**: `GET /operator/probe` observes the current runtime snapshot without starting, recovering, or waiting for a gateway that is not already running.
3. **No second authority**: `GET /operator/authorization/explain` is a visibility projection of the single canonical enforcement chain (profile → posture → classification → verdict). It does not introduce a second RBAC authority or mutate authorization state.
4. **Bounded audit pagination**: `GET /operator/audit` delegates to `audit_query_paginated`; it does not expand `GET /status.audit_entries` or expose unbounded history.

#### `GET /operator/probe`

Returns a current-endpoint `OperatorProbeSnapshot` observing runtime state without startup, recovery, or state mutation.

**Request**: `GET /operator/probe?timeout_seconds=5.0`

**Auth**: Bearer token required.

**Query parameters**:
| Parameter | Type | Default | Semantics |
|-----------|------|---------|-----------|
| `timeout_seconds` | finite float `> 0` | `5.0` | Probe timeout; this in-process observation does not perform a retry loop. Zero, negative, non-finite, and malformed values are rejected at the HTTP boundary with a controlled 4xx response. |

**Response fields**:
| Field | Type | Semantics |
|-------|------|-----------|
| `running` | bool | Whether the current runtime snapshot is running |
| `state` | str | Lifecycle state observed from current snapshot: `warming`, `ready`, `degraded` |
| `degraded_reason` | str \| null | Diagnostic reason when snapshot is not fully healthy |
| `active_connections` | int | Numeric count of active runtime connections |
| `connections` | list[dict] | Structural connection snapshot (distinct from count) |

**Contract**: Observation-only. Never invokes startup, recovery, registration, admission, disconnect, or session-release paths. `timeout_seconds` mirrors the CLI probe surface but does not perform retry loops or mutate state.

#### `GET /operator/clients`
Returns client attachments from the ADR-008 attachment registry. Read-only: does not register clients, admit sessions, disconnect, release sessions, recover, compact terminal history, or rewrite registry contents. The registry bytes remain unchanged.

**Auth**: Bearer token required.

**Response**: JSON array of `ClientAttachment` objects.

When the runtime is not active, returns an empty array to avoid fabricating remote client state for an absent endpoint.
#### `GET /operator/audit`

Returns a bounded cursor page from the audit store. Read-only: does not admit sessions, call tools, disconnect, recover, or mutate audit entries.

**Auth**: Bearer token required.

**Query parameters**:
| Parameter | Type | Default | Semantics |
|-----------|------|---------|-----------|
| `cursor` | str | null | Opaque `offset:<N>` cursor from the previous response's `next_cursor`; omitted starts at the oldest retained audit entry. Malformed cursors return `AUDIT_QUERY_ERROR`. |
| `limit` | int | 100 | Requested page size. Omitted, zero, and negative values use the default 100; values above the hard maximum are clamped to 100 by `audit_query_paginated`. Non-integer HTTP query values are rejected with 400. |

**Response fields**:
| Field | Type | Semantics |
|-------|------|-----------|
| `entries` | list[AuditEntry] | Audit entries in deterministic append order for the requested page |
| `next_cursor` | str \| null | Cursor for the next page, or null at end-of-history |
| `has_more` | bool | Whether more entries exist after this page |

**Contract**: Observation-only and distinct from `GET /status.audit_entries`, which remains recent-only and bounded to 100 entries without cursor pagination.

#### `GET /operator/authorization/explain`

Returns a diagnostic projection of the current authorization configuration for one or all profiles. Does not admit sessions, call tools, mutate connections, or alter enforcement verdicts.

**Auth**: Bearer token required.

**Query parameters**:
| Parameter | Type | Default | Semantics |
|-----------|------|---------|-----------|
| `profile_id` | str | null (all profiles) | Optional profile filter; when absent, all configured profiles are included |

**Response**: JSON object with `profiles` array, each containing `profile_id`, `capabilities`, and per-tool authorization explanations.

**Contract**: Diagnostic-only. No RBAC mutation, no second enforcement authority — the single canonical chain (profile → posture → classification → verdict) remains authoritative.

### 7.2.1 `POST /mcp` transient 503 contract

When the gateway is reachable but still in the existing `warming` lifecycle state
during convergence, `POST /mcp` must reject ordinary MCP admission with HTTP
`503` and the machine-readable contract defined in
`contracts/mcp_admission_transient_503.schema.json`.

Required machine-readable fields for downstream consumers:

- `code = "ADMISSION_REJECTED_WARMING"`
- `transient = true`
- `retry.authorized = true`
- `retry.basis = "gateway_signal"`
- `retry.expectation = "bounded"`
- `gateway_state = "warming"`

Normative response shape:

```json
{
  "error": "ADMISSION_REJECTED_WARMING: gateway not ready for MCP admission",
  "code": "ADMISSION_REJECTED_WARMING",
  "transient": true,
  "retry": {
    "authorized": true,
    "basis": "gateway_signal",
    "expectation": "bounded"
  },
  "gateway_state": "warming"
}
```

Normative consumer rules:

- bridge and downstream retry logic **must** key retry eligibility from the
  gateway-authored fields `code`, `transient`, and `retry.authorized`
- bridge and downstream retry logic **must not** authorize retry from bare
  client inference over HTTP `503`, connection timing, or prior `/connect`
  success
- HTTP `503` alone is **not** sufficient authorization to retry
- bounded retry is authorized only for this gateway-authored transient warming
  signal; the contract does not authorize indefinite retry loops
- this slice does **not** introduce any new public lifecycle value beyond the
  existing readiness vocabulary; `gateway_state` remains `warming`
- `GET /status` remains the readiness authority; this `/mcp` error is an
  admission-time projection of that authority, not a second source of truth
- `POST /connect` remains registration plumbing only and must not become
  bridge-owned readiness truth for MCP admission decisions

Degraded-state admission behavior:

- `degraded` is not a transient retry signal and does not use the warming 503 contract.
- When `GET /status.state == "degraded"` after startup convergence, `POST /mcp` is admitted through the normal MCP transport path.
- `tools/list` and `tools/call` operate on the currently registered partial tool registry; tools from failed providers are absent or unavailable rather than hidden behind a second readiness gate.
- Bridge consumers may proceed on `ready` or `degraded`; they must surface/retain `degraded_reason` for operator diagnostics and must not treat degraded as authorization for indefinite retry.
- Direct HTTP MCP clients should expect the same behavior: warming gets the machine-readable 503 above; degraded does not get a special HTTP admission response.

### 7.2.1a MCP session lifetime and HTTP 404 recovery

The upstream gateway requires `mcp>=1.30.0,<2` and creates FastMCP with
`session_idle_timeout=None, max_sessions=None`. Tela's connection reaper and
gateway process `--idle-timeout` own liveness; local attachment heartbeats are
not MCP HTTP traffic and must not leave long-running clients subject to a
separate SDK idle timer. The SDK's new 10,000-session admission cap is disabled
to preserve pre-1.30 behavior: Tela's disconnect/reaper cleanup currently releases
its own session registry without terminating the SDK transport.

A `POST /mcp` carrying a non-empty `mcp-session-id` that receives HTTP `404`
encountered the Streamable HTTP unknown/expired-session rejection before MCP
handler execution. The bridge records `request_sent=True`, `mcp_admitted=False`
and uses its existing per-request bounded recovery budget to re-register via
`POST /connect`, initialize without a session id, then send the rejected frame
once, including `tools/call`. Later frames retain the new session id. This path
still performs normal readiness, authentication, profile binding, and audit checks.

A 404 without a non-empty outgoing session id and other non-warming HTTP errors
remain request-level `MCP_FORWARD_FAILED` without recovery. Unknown admission
for an interrupted unsafe request remains `MCP_RESPONSE_INTERRUPTED` without
replay. See ADR-009 for the complete lifecycle matrix.

### 7.2.2 Tool Metadata Passthrough

The `tools/list` response includes metadata fields preserved from downstream servers:

| Field | Type | Description |
|-------|------|-------------|
| `annotations` | dict \| null | MCP tool annotations including `readOnlyHint`, `destructiveHint`, `openWorldHint` |
| `title` | string \| null | Human-readable tool title |
| `outputSchema` | dict \| null | JSON schema for tool output if provided |

These fields are passed through unmodified from the downstream server and used for:
- Posture classification (annotations)
- Tool display (title)
- Client-side validation (outputSchema)

#### `tools/call` request metadata

Tela preserves MCP `params._meta` separately from tool `arguments`, including
opaque extension keys such as `x-codex-turn-metadata` and an explicitly supplied
`progressToken`. Omitted `progressToken` remains absent.

Tela adds `params._meta["x-tela-caller"]` on forwarded calls only when the key
is absent. This best-effort observation always includes `tela_pid` and
`parent_pid`. It omits `cwd` if reading the working directory raises `OSError`,
and includes `pi_session_id` and `pi_session_file` only if their respective
`PI_SESSION_ID` and `PI_SESSION_FILE` environment variables are non-empty.
Unavailable observations do not fail `tools/call` or terminate `tela connect`.

`tela connect` captures this context before HTTP forwarding, so a shared gateway
daemon preserves the bridge process's identity. Direct gateway callers receive
the gateway process's context. Nested gateways and downstream reconnect retries
preserve existing caller context and all other request metadata unchanged. These
descriptive fields are not authentication or authorization claims.

Tool argument `arguments._meta` retains its separate audit-only behavior: Tela
strips it before downstream invocation and does not merge it into protocol metadata.

### 7.2.2 `GET /status` Response Schema
The status endpoint returns a `StatusResponse` containing gateway runtime state. It is read-only: it does not compact or rewrite `client-attachments.json`, start recovery, or mutate connection state. Response fields have the following guarantees:

**Authoritative Fields** (directly from runtime state):
| Field | Type | Semantics |
|-------|------|-----------|
| `uptime_seconds` | float | Gateway process uptime in seconds |
| `server_count` | int | Number of configured downstream servers |
| `connected_servers` | list[str] | Server names currently connected |
| `active_connections` | int | **Numeric count** of active upstream connections |
| `profile_count` | int | Number of configured profiles |
| `total_tool_calls` | int | Cumulative tool calls since startup |
| `connections` | list[ConnectionContext] | **Structural collection** of connection contexts |
| `audit_entries` | list[AuditEntry] | **Recent-only** audit log entries (hard limit 100; no cursor pagination) |
| `state` | str | Lifecycle state: `warming`, `ready`, or `degraded` |
| `degraded_reason` | str \| null | Machine-readable reason when `state == "degraded"` |
| `discovery_source` | str \| null | How endpoint was resolved: `lockfile`, `autostart`, `explicit_server`, `startup_follower` |
| `config_path` | str \| null | Config path owned by running gateway |
| `requested_config_path` | str \| null | Config path requested by this query |
| `config_mismatch` | bool | Whether requested config differs from running gateway |

**Lifecycle States**:
- `warming`: Gateway HTTP endpoint is bound but downstream server connections are still initializing
- `ready`: Downstream servers are connected and tool registry is converged
- `degraded`: Gateway is reachable but not all downstream servers are connected

**Current-slice exclusion**:
- this contract does **not** add a public `shutting_down` value to `GET /status`
- bridge retry/admission behavior in the current slice must be keyed from the existing runtime snapshot semantics above, not from a new teardown state label
- any future teardown-state expansion must be planned as a separate architecture slice before this schema changes
- bridge-local state or lockfile discovery must not be documented as a substitute authority for the `state` field
- **Non-goal confirmation**: No `shutting_down` expansion in this slice per ADR-004 deferred status

**Audit entries are recent-only**:
- `audit_entries` in `GET /status` is a **bounded recent summary** with a hard maximum of 100 entries; it is not a paginated query surface
- `GET /operator/audit` is the HTTP route for paginated audit access; the in-process `audit_query_paginated` shell surface provides its cursor/limit semantics (cursor format: `offset:<N>`; default limit: 100; maximum limit: 100)
- The CLI `tela audit` command reads the full `audit_entries` from the remote status payload and applies local `--since`/`--limit` filtering client-side; it does not use cursor pagination
- `GET /status.audit_entries` remains recent-only and does not expose cursor pagination; use `GET /operator/audit` for paginated HTTP access

**Count-vs-Collection Semantics**:
- `active_connections` is an **int count** for numeric comparisons (e.g., `active_connections >= 1`)
- `connections` is a **list** of `ConnectionContext` objects for structural inspection
- These fields are logically related but semantically distinct: `len(connections)` should equal `active_connections` in steady state, but only `active_connections` is authoritative for count semantics

**ConnectionContext** (structural, repo-local runtime view):
```json
{
  "connection_id": "bridge_abc123",
  "profile_id": "developer",
  "connected_at": "2026-03-25T12:00:00Z",
  "tool_call_count": 5,
  "last_activity": "2026-03-25T12:05:00Z"
}
```

`profile_id` is the canonical bound identity.

`last_activity` is an ISO-8601 UTC timestamp updated on each client interaction
(tool calls, tool list requests, connection registration). Empty string when no
activity has been recorded since connection establishment.

**AuditEntry** (structural):
```json
{
  "timestamp": "2026-03-25T12:00:00Z",
  "level": "L2",
  "event": "tool_call",
  "connection_id": "bridge_abc123",
  "tool_name": "filesystem/read_file",
  "details": {}
}
```

**Field Presence Guarantees**:
- All fields in `StatusResponse` are **guaranteed present** (non-null) in successful responses
- List fields (`connections`, `audit_entries`, `connected_servers`) are guaranteed present and may be empty (`[]`)
- `active_connections` is guaranteed to be the integer count (never null or omitted)
- Nullable fields (`degraded_reason`, `discovery_source`, etc.) are guaranteed present but may be `null`
### 7.3 Lockfile Contract

Location: `~/.tela/gateway.lock`

When `tela connect` autostarts a shared gateway, the daemon uses a stable
working directory (normally its home directory), not the connecting project's
directory or the config file's directory. Relative provider commands and audit
output paths resolve in that daemon context. A manually launched `tela serve`
continues to use its launch directory.

```json
{
  "pid": 12345,
  "host": "127.0.0.1",
  "port": 49152,
  "token": "bearer-token-here",
  "started_at": "2026-03-22T10:00:00Z",
  "config_path": "/path/to/tela.yaml",
  "version": "0.1.0"
}
```

**Critical semantics**: The lockfile is **discovery truth only**, written atomically
by `tela serve` after HTTP server bind but before downstream server startup completes.

**What the lockfile means**:
- An HTTP endpoint is bound and discoverable
- Bearer token for HTTP auth is available
- Config ownership is recorded (for concurrent startup coordination)

**What the lockfile does NOT mean**:
- Downstream servers are connected (check `connected_servers` in status)
- Tool enumeration succeeded (check runtime status)
- Registry convergence completed (check runtime status)
- Ready to serve tool calls (check `state` field in status)

Stale detection via PID liveness check.

**Extra Field Handling**: Extra fields in the lockfile are **accepted** and
silently ignored. Only the 7 required fields above are guaranteed to be present
in the parsed `LockfileData`. This follows Pydantic's default `extra="ignore"`
behavior. Clients should not rely on presence of extra fields.

### 7.4 Bearer Token

Every `tela serve` instance auto-generates a bearer token on startup using
`secrets.token_urlsafe(32)`. The token is:

- printed to stderr when started manually (not visible when auto-started by
  `tela connect`, since stderr is redirected)
- stored in the lockfile `token` field
- required on all HTTP endpoints except `GET /health`
- validated via constant-time comparison (`hmac.compare_digest`)

Override with `--token` or `TELA_BEARER_TOKEN` for fixed tokens in
automation/CI. Local `tela connect` reads the token from the lockfile
automatically. Remote clients pass it via `--token` or `TELA_BEARER_TOKEN`.

This bearer token is independent of config `auth.mode` (which controls
MCP-level profile binding via CapabilityToken).

### `tela_list_profiles` Built-in Tool

`access: tools/call` with an admitted session/connection and exact empty input `{}`.

Canonical payload shape:

```json
[
  {
    "profile_id": "developer",
    "capabilities": {
      "filesystem": "read_write",
      "git": "read_only"
    },
    "default": false
  }
]
```

`profile_id` is the canonical admission and shared-surface identity that token
issuance, verification, and builtin audit attribution bind.

The MCP tool result carries the exact canonical JSON array as `application/json`
content; tela does not emit Python `repr(...)` approximations for this surface.

At most one entry may carry `default: true`. If multiple configured profiles do
so, tela rejects the shared profile-list surface with
`invalid_default_profile_state` instead of emitting an invalid payload.

### `tela_list_providers` Built-in Tool

`access: tools/call` with an admitted session/connection and exact empty input `{}`.

Runtime-truthful payload shape:

```json
[
  {
    "provider_name": "fs",
    "profile_id": "developer",
    "status": "connected",
    "tool_prefix": null,
    "tool_count": 2,
    "tool_names": ["read_file", "write_file"]
  }
]
```

`provider_name`, `profile_id`, `status`, `tool_prefix`, `tool_count`, and
`tool_names` are the current builtin surface keys. `tool_count` and `tool_names`
reflect the tools that remain after server-level filtering, prefix resolution,
and profile enforcement. Provider entries are emitted in ascending
`provider_name` order, and `tool_names` is emitted in ascending exposed-tool-name
order. The builtin result carries the exact JSON array as `application/json`
content.

Canonical builtin rule set for both `tela_list_profiles` and
`tela_list_providers`:

- calls require a live admitted session/connection; there is no builtin-session bypass
- arguments must be exactly `{}`; non-object payloads are rejected with `wrong_type` and extra keys are rejected with `extra_key`
- provider visibility binds to the calling connection's admitted `profile_id`
- builtin audit attribution binds to the calling connection's admitted `profile_id`
- profile-list entries are emitted in ascending `profile_id` order, with capability families emitted in ascending family-name order
- regression coverage: `tests/shell/test_gateway.py::test_streamable_http_builtin_call_requires_admitted_session`, `tests/shell/test_gateway.py::test_streamable_http_builtin_call_accepts_only_exact_empty_object`, `tests/shell/test_builtin_tools.py::test_handle_list_providers_uses_bound_connection_profile_in_token_mode`

### 7.3 Session and Notification Forwarding

The gateway implements MCP `notifications/tools/list_changed` forwarding from downstream servers to upstream clients.

**Session Capture:**
- Upstream MCP sessions are captured during handler registration and stored in a thread-safe registry (`connection_id` → session)
- Sessions are released automatically on disconnect

**Notification Flow:**
1. Downstream server sends `notifications/tools/list_changed`
2. Gateway triggers hot reload re-enumeration
3. On successful reload, notifications are broadcast to all captured upstream sessions
4. Each notification is sent via `session.send_tool_list_changed()`

**Fallback:**
- If no session is captured (e.g., stdio transports), notifications are skipped silently with a debug log
- Failed notifications remove stale sessions from the registry

### 7.4 Instructions Configuration

The `instructions` field in `ServerConfig` controls how downstream server instructions are merged into the upstream server's instructions.

**Merge semantics:**
1. Tela top-level gateway instructions, when present, are emitted first.
2. After the gateway instructions, tela appends zero or more downstream server sections.
3. Downstream sections are appended in configured server iteration order.
4. For each downstream server:
   - `instructions: false` → no section is appended for that server
   - `instructions: <string>` → append a server section using the explicit override string
   - `instructions: null` / omitted → append a server section using the downstream server's own advertised instructions, if any
5. When a downstream section is appended and tools are known, an `Available tools:` list is appended inside that server's section.

**Conflict handling:**
- Runtime composition is append-only: gateway block first, then downstream sections.
- Runtime does not implement semantic conflict detection/resolution for instruction text.
- Contradictory downstream text remains present as appended content.
- Mitigation is explicit configuration or spec/doc revision: suppress a section, provide per-server replacement text, or make an explicit follow-up contract change.

**Configuration table:**

| Value | Behavior |
|-------|----------|
| `null` (default) | Passthrough: use downstream server's instructions if available |
| `false` | Suppress: exclude this server's instructions entirely |
| string | Override: use the provided string instead of downstream instructions |

**Merged output format:**
```markdown
<tela gateway instructions here>

## ServerName

<instructions or override>

Available tools:
- tool_1
- tool_2
```

## 8. Invariants

- tela is profile-only
- tela does not consume PersonaSpec or JobSpec directly
- tela enforces capability ceilings, not workflow policy
- runtime approval and temporary read-only execution remain outside the gateway
- tool metadata fields (`annotations`, `title`, `outputSchema`) are preserved from downstream through upstream
- notification forwarding operates on best-effort basis with graceful degradation for transports that don't support session capture

## 9. Downstream fastmcp Client Contract

This section defines the shell-side integration contract for connecting to
downstream MCP providers via `mcp.client`/fastmcp session clients.

### 9.0a FastMCP Translation Boundary

FastMCP v2+ provides FastMCP through multiple import paths. This section documents
the authoritative translation boundary for tela.

**Authority tuple (AUTH-MCP-FASTMCP resolved):**

| Authority Layer | Value | Purpose |
|-----------------|-------|---------|
| Package declaration | `fastmcp>=2.0.0` (pyproject.toml) | Dependency resolution — the distribution package name |
| Runtime import authority | `from mcp.server.fastmcp import FastMCP` | Internal tela shell import — used in `gateway.py`, `gateway_runtime.py` |
| Manifest/header authority | Implementation-agnostic | User-facing docs (`surface_instructions.py`) describe capability, not import paths |

**Translation rule:**
- Tela's shell modules import `FastMCP` from `mcp.server.fastmcp`.
- This is the correct internal path for FastMCP v2+.
- Manifests and user-facing documentation must not prescribe `from fastmcp import FastMCP` as the tela canonical import — runtime uses `mcp.server.fastmcp`.
- Tests and fixtures may use either path depending on test fixture requirements; this does not indicate inconsistency.

### 9.1 `connect_all` transport behavior

`connect_all(servers)` iterates configured servers and selects exactly one
connection mode per server:

- stdio server contract: `ServerConfig.command` is required; client connect uses
  `command`, `args`, and `env` from config.
- Streamable HTTP server contract: `ServerConfig.url` is required; client connect uses
  `url`. This is the default when `transport` is omitted.
- SSE server contract: `ServerConfig.url` is required and
  `ServerConfig.transport` must be `"sse"`; client connect uses `sse_client`.
- mixed transport fields (`command` and `url` both set) are invalid and must be
  rejected as a config/runtime contract violation.

Per-server session results are stored in `_clients` only after successful session
establishment.

### 9.2 `_clients` mapping shape

Runtime mapping contract:

```text
_clients: dict[str, ClientSession]
```

- key: canonical `server_name` from `servers` mapping.
- value: connected downstream client session object used for `tools/list`,
  `tools/call`, and re-enumeration.
- invariant: key exists iff that server is currently connected.

### 9.3 Session lifecycle contract

- startup (`connect_all`): attempt sessions for all configured servers, enumerate
  each successful provider, and publish the successful subset when the exposed
  tool namespace has no conflicts.
- provider connect/enumeration failure during startup: close that provider's
  failed handle best-effort; keep successfully connected providers in `_clients`,
  publish their resolved tools, and report degraded startup diagnostics.
- fail-closed startup errors: tool-name conflicts or configuration/validation
  errors close opened handles, clear `_clients`, and leave the resolved registry
  empty.
- shutdown (`disconnect_all`): close all sessions best-effort, clear `_clients`,
  and clear resolved tool registry.
- reload/re-enumeration: session identity in `_clients` is reused when transport
  endpoint is unchanged; replaced only when reconnect is required.

### 9.4 Error handling contract
- transport/session establishment errors are surfaced as structured gateway-owned errors with server context.
- tool invocation on a missing or unconnected server returns `DOWNSTREAM_UNAVAILABLE` and follows the ADR-006 recovery contract.
- any valid downstream `CallToolResult`, including `isError=true`, is a successfully transported MCP response and passes through unchanged with its content and extension fields.
- timeout, transport, protocol, malformed-response, authorization, and exhausted-recovery failures remain gateway-owned error paths; they are not synthesized from `CallToolResult.isError`.
- `connect_all` rejects tool-name conflicts across servers and tears down opened sessions before returning conflict error.
### 9.5 Retry and Reconnection Semantics
#### Startup: downstream connect failure

`connect_all` uses `asyncio.gather` to connect all configured servers
concurrently. Provider startup convergence is partial for connect/enumeration
failures:

- A failed or timed-out provider's client handle is closed best-effort.
- Successfully connected and enumerated providers remain eligible for registry publication.
- Provider failures are recorded in startup diagnostics and reflected through `GET /status.degraded_reason`.
- `connect_all` returns success after publishing successful providers when the exposed tool namespace has no conflicts.
- No retry or backoff is attempted during startup convergence.

If no provider connects successfully, startup convergence still completes and
`GET /status` reports `state: "degraded"` with a startup diagnostic reason.
Tool-name conflicts among successful providers remain fail-closed: opened handles
are closed, the registry is cleared, and `connect_all` returns `TOOL_CONFLICT`.

#### Steady state: failure-triggered recovery

The healthy path sends the tool call directly without a probe. Any valid
`CallToolResult` is returned upstream unchanged. In particular,
`CallToolResult(isError=true)` is an application-level result: Tela preserves its
content and does not treat it as a liveness failure.

Only an eligible pre-dispatch disconnected-client exception starts per-server
recovery:

1. Open a new client session to the same server.
2. Re-enumerate tools from the new session.
3. Route the fresh tool list through the single-server convergence kernel
   (`on_server_reconnect`) for resolution, registration, and conflict checks.
4. Swap the accepted handle and close the old handle best-effort.
5. Retry the original tool call once.
6. Return any valid retry `CallToolResult` unchanged, including `isError=true`.

Transport, protocol, timeout, malformed-response, convergence, and exhausted
recovery failures remain Tela-owned errors. A retry never starts a second
recovery cycle for the same original call.

#### Hot reload: reconnect behavior on config change

When `on_config_changed` detects server additions, removals, or configuration
changes:

1. Computes the diff between old and new server sets (added, removed, changed).
2. If any servers were removed or changed: calls `disconnect_all()` followed by
   `connect_all(new_config.servers)` — a full reconnect cycle.
3. No per-server incremental reconnect is supported. The full
   `disconnect_all` + `connect_all` path is the safe path that preserves
   conflict-detection invariants across the entire server set.

**No retry on reload failure.** If `connect_all` fails during reload, the error
is returned to the caller. The previous server connections are already torn down.

#### Manual reconnect

There is no dedicated manual reconnect CLI command or HTTP endpoint. Operators
can trigger reconnection by:

- Restarting `tela serve`.
- Modifying the config file (if a file watcher is configured).
- Calling `gateway_reload_config_from_disk` programmatically.
### 9.6 Connection Reaper

The connection reaper is a background async task that periodically removes
orphaned and idle upstream connections.

**Public types (`shell/connection_reaper.py`):**

| Type | Kind | Fields |
|------|------|--------|
| `ReaperConfig` | frozen dataclass | `sweep_interval_seconds: float = 30.0`, `native_idle_ttl_seconds: float = 120.0`, `bridge_idle_ttl_seconds: float = 900.0` |
| `ReaperSweepOutcome` | frozen dataclass | `checked: int`, `reaped_session_gone: list[str]`, `reaped_stale: list[str]`, `errors: list[str]` |
| `ConnectionReaper` | class | `start()`, `stop()`, `sweep()` — all return `Result` |

**Activity tracking (`shell/gateway_runtime.py`):**

| Function | Signature | Purpose |
|----------|-----------|---------|
| `touch_connection_activity` | `(connection_id: str, timestamp: str) -> Result[bool, str]` | Update `last_activity` for a connection under `_runtime_lock` |

**Model field (`core/models.py`):**

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `ConnectionContext.last_activity` | `str` | `""` | ISO-8601 UTC timestamp of last client interaction |

**Sweep behavior:**

1. Session probe (`conn_*` only): if the upstream session is no longer in the
   session registry, the connection is reaped.
2. Staleness check (all types): if `last_activity` (or `connected_at` fallback)
   exceeds the connection-type TTL, the connection is reaped.
3. After each reap, `idle_manager.decrement()` is called to maintain the
   connection count for idle shutdown.

**Lifecycle:**

- Starts after `gateway_converge_startup` succeeds.
- Stops before `gateway_shutdown` tears down downstreams.

## 10. Operational Limits and Constraints

### 10.1 Audit

| Limit | Value | Enforced | Source |
|-------|-------|----------|--------|
| In-memory buffer max entries | 10,000 | Yes — `deque(maxlen=10000)` | `shell/audit.py` |
| Status endpoint audit entries | 100 most recent | Yes — `handle_status()` calls `get_recent_audit_entries()` | `shell/http_routes.py`, `shell/audit.py` |
| Status summary limit (default/max) | 100 / 100 | Yes — `get_recent_audit_entries()` normalizes omitted, zero, or negative limits to 100 and clamps larger values to 100 | `shell/audit.py` |
| Paginated audit limit (default/max) | 100 / 100 | Yes — `audit_query_paginated()` normalizes omitted, zero, or negative limits to 100 and clamps larger values to 100 | `shell/audit.py` |
| Paginated audit cursor | `offset:<N>` | Yes — malformed or negative offsets return `AUDIT_QUERY_ERROR`; omitted cursor starts at offset 0 | `shell/audit.py` |
| `tela audit` CLI source | Recent `/status.audit_entries` summary | Yes — `audit_command()` queries remote status and applies local `--since`/`--limit` filtering to the returned summary | `commands/audit_cmd.py`, `commands/remote_state.py` |

### 10.2 Configuration

| Limit | Value | Enforced | Source |
|-------|-------|----------|--------|
| Max servers | No limit enforced | — | Pydantic `dict` with no max size |
| Max profiles | No limit enforced | — | Pydantic `dict` with no max size |
| Server name length | No limit enforced | — | YAML dict key, no validation |
| Profile name length | No limit enforced | — | YAML dict key, no validation |
| Tool override count per server | No limit enforced | — | Pydantic `dict` with no max size |
| Env vars per server | No limit enforced | — | Pydantic `dict` with no max size |

### 10.3 Runtime

| Limit | Value | Enforced | Source |
|-------|-------|----------|--------|
| Max upstream connections | No limit enforced | — | `_runtime.connections` is an unbounded `list` |
| Idle timeout range | `[0, ∞)` float seconds | `0` disables auto-shutdown | `shell/idle_shutdown.py` |
| Idle timeout default | 300 seconds | Yes — CLI `--idle-timeout` default | `cli.py` |
| Max tool calls counter | No limit enforced | — | `_runtime.total_tool_calls` is an unbounded `int` |
| Reaper sweep interval | 30.0 seconds | Yes — `ReaperConfig.sweep_interval_seconds` | `shell/connection_reaper.py` |
| Native idle TTL | 120.0 seconds | Yes — `ReaperConfig.native_idle_ttl_seconds` | `shell/connection_reaper.py` |
| Bridge idle TTL | 900.0 seconds (0 = disabled) | Yes — `ReaperConfig.bridge_idle_ttl_seconds` | `shell/connection_reaper.py` |

### 10.4 Tool Registry

| Limit | Value | Enforced | Source |
|-------|-------|----------|--------|
| Max tools per server | No limit enforced | — | `_tools_by_server` is an unbounded `list` |
| Total tools across servers | No limit enforced | — | `_tool_to_server` is an unbounded `dict` |
| Tool name length | No limit enforced | — | String key, no validation |
| Tool enumeration timeout | No limit enforced | — | Relies on MCP client session timeout |
| Tool enumeration pagination | Automatic | Yes — follows `nextCursor` until `None` | `downstream_clients.py` |

### 10.5 HTTP / Transport

| Limit | Value | Enforced | Source |
|-------|-------|----------|--------|
| Request body max size | No limit enforced | — | Starlette/uvicorn defaults apply |
| MCP connect timeout | `10.0` seconds | Yes — `HTTP_TIMEOUT_SECONDS` | `shell/connect_bridge.py` |
| MCP write timeout | `10.0` seconds | Yes — `HTTP_TIMEOUT_SECONDS` | `shell/connect_bridge.py` |
| MCP response timeout | `None` (unbounded) | Yes | `shell/bridge_http.py` |
| Control-plane HTTP timeout | `10.0` seconds | Yes — `HTTP_TIMEOUT_SECONDS` | `shell/http_client.py` |
| Bearer token length | ≥43 chars (generated) | Post-condition enforced on generation | `shell/lockfile.py` |
| Bearer token entropy | 32 bytes (`secrets.token_urlsafe(32)`) | Yes | `shell/lockfile.py` |
| Startup leadership retries | 3 | Yes — `START_RACE_RETRIES` | `shell/startup_coordinator.py` |
| Follower poll interval | 0.1 seconds | Yes — `FOLLOWER_WAIT_POLL_SECONDS` | `shell/startup_coordinator.py` |
| Race wait window | 0.3 seconds | Yes — `RACE_WAIT_SECONDS` | `shell/startup_coordinator.py` |

### 10.6 Lockfile

| Limit | Value | Enforced | Source |
|-------|-------|----------|--------|
| Lockfile directory permissions | `0o700` | Yes | `shell/lockfile.py` |
| Lockfile file permissions | `0o600` | Yes | `shell/lockfile.py` |
| Stale detection | PID liveness via `os.kill(pid, 0)` | Yes | `shell/lockfile.py` |

## 6.3 Error Response Semantics

### Authorization denial (MCP enforcement chain)

When the 3-step enforcement chain denies a tool call, the error is returned
as a `TelaError` via MCP error semantics:

| Denial reason | `denied_by` | `error_code` | Message template |
|--------------|-------------|--------------|------------------|
| Family not in profile capabilities | `family_admission` | `AUTHZ_DENY` | `"Family '{family}' is not admitted by profile '{profile_id}'"` |
| Tool explicitly denied by override | `tool_override` | `AUTHZ_DENY` | `"Tool '{tool_name}' explicitly denied by profile override"` |
| Posture exceeds family ceiling | `posture_ceiling` | `AUTHZ_DENY` | `"Tool posture {posture} exceeds ceiling {ceiling}"` |
| Unclassified tool with `default_posture=none` | `posture_ceiling` | `TOOL_UNCLASSIFIED` | `"Tool is unclassified and server default_posture is NONE"` |

The enforcement result is wrapped in a `TelaError(code=..., message=...)` and
raised as a `RuntimeError` by the upstream MCP handler. The MCP framework
serializes this as a standard MCP error response.

These operator-facing message templates report the canonical bound identity
using `profile_id`.

### Missing/invalid bearer token (HTTP)

| Condition | HTTP status | Response body |
|-----------|-------------|---------------|
| Missing `Authorization` header | 401 | `{"error": "AUTH_INVALID_TOKEN: bearer token validation failed"}` |
| `Authorization` header without `Bearer ` prefix | 401 | `{"error": "AUTH_INVALID_TOKEN: bearer token validation failed"}` |
| Empty token after `Bearer ` prefix | 401 | `{"error": "AUTH_INVALID_TOKEN: bearer token validation failed"}` |
| Token mismatch (constant-time comparison) | 401 | `{"error": "AUTH_INVALID_TOKEN: bearer token validation failed"}` |
| Token unavailable during startup race | 401 | `{"error": "AUTH_INVALID_TOKEN: bearer token validation failed"}` |

The `BearerAuthMiddleware` (raw ASGI) handles auth for all HTTP routes except
`GET /health`. It uses `hmac.compare_digest` for constant-time comparison.

### Other HTTP error codes

| Condition | HTTP status | Error prefix |
|-----------|-------------|--------------|
| Invalid request payload (JSON parse / validation) | 400 | `INVALID_REQUEST:` |
| Connection not found on disconnect | 404 | `CONNECTION_NOT_FOUND:` |
| Gateway not started | 503 | `GATEWAY_NOT_STARTED:` |
| MCP admission rejected while warming | 503 | `ADMISSION_REJECTED_WARMING:` |

For `POST /mcp`, a `503` with `ADMISSION_REJECTED_WARMING` is the only
current-slice gateway-authored transient admission signal. Consumers must not
invent retry semantics for other `503` responses without a separate contract.

### Connection limits

No connection limit is enforced. The `_runtime.connections` list is unbounded.
Any number of upstream bridge connections may register concurrently.

### 7.5 Tool Enumeration Failure Modes

#### Startup enumeration failure

During `connect_all`, tool enumeration is attempted for every configured server
after transport connection succeeds. If enumeration fails for one server:

- The client handle for that failed server is closed (best-effort via `aclose()`).
- Other servers that connected and enumerated successfully remain eligible for registry publication.
- The failed server is recorded in downstream startup diagnostics with a `DOWNSTREAM_CONNECT_FAILED` reason.
- `connect_all` may still return success when at least the non-failed server results can be registered without conflicts.

**Partial registry is allowed for provider startup failures.** Successfully connected
servers are registered, failed servers are reported through provider diagnostics,
and the gateway reports a degraded runtime state rather than `warming` once startup
convergence completes. Conflict rollback remains all-or-nothing for conflicting
exposed tool names.

#### Runtime `tools/list_changed` handling

When a downstream server sends `notifications/tools/list_changed`:

1. The event-entry adapter (`_handle_tools_list_changed`) re-enumerates the
   server's tools via `_enumerate_client_tools`.
2. If re-enumeration fails: a warning is logged; the previous tool list for
   that server is preserved. No registry mutation occurs.
3. If re-enumeration succeeds: the fresh tool list is routed through the
   single-server convergence kernel (`on_tools_changed`).
4. **Conflict detection:** The kernel tentatively registers the new tools, then
   runs `detect_conflicts` against the full registry (all servers).
   - On conflict: registry is rolled back to the pre-update snapshot (atomic
     rollback via `snapshot()`/`restore()`). A `TOOL_CONFLICT` audit warning
     is written. The update is rejected. Previous tools remain.
   - On no conflict: registry is updated. Upstream clients are notified.
5. **Atomic swap:** Registration uses `unregister(server_name)` then
   `register(server_name, new_tools)` within the `_registry_lock`. This is
   effectively an atomic replace for one server's tool set.

#### Unclassified tool behavior

Tools that cannot be classified (no explicit override, no MCP annotations, and
`default_posture = none`) receive `posture = None` in the `ResolvedTool`. At
enforcement time:

- **Posture:** The enforcement chain uses `default_posture` as fallback. If
  `default_posture` is `none`, the tool is denied with error code
  `TOOL_UNCLASSIFIED`.
- **Visibility:** Unclassified tools **are** registered in the downstream
  registry and **are** visible in the full tool list. However, they are
  filtered out of `tools/list` responses by `filter_tools_for_profile` when
  the enforcement check returns `DENY`.
- **Audit:** Denied unclassified tool calls produce audit entries with
  `denied_by="posture_ceiling"` and `error_code="TOOL_UNCLASSIFIED"`.

## 3.4a Audit Entry Value Enumerations

### `verdict`

| Value | Meaning |
|-------|---------|
| `allow` | Tool call was authorized and forwarded to downstream |
| `deny` | Tool call was rejected by the enforcement chain |

Type: `EnforcementVerdict` enum (`str`). Exactly two values.

### `denied_by`

Populated only when `verdict == "deny"`. Identifies which enforcement step
rejected the call:

| Value | Enforcement step | Description |
|-------|-----------------|-------------|
| `family_admission` | Step 1 | Tool's family is not in the profile's `capabilities` map |
| `tool_override` | Step 2 | Profile has an explicit `deny` override for this tool |
| `posture_ceiling` | Step 3 | Tool's posture exceeds the profile's family ceiling, or tool is unclassified with `default_posture=none` |
| `tool_conflict` | System | Used in audit warnings for tool-name conflicts during reload/reconnect (not a per-call denial) |

When `verdict == "allow"`, `denied_by` is `null`.

### `error_code`

Populated only when `verdict == "deny"`. Machine-readable error classification:

| Value | Meaning | Used by |
|-------|---------|---------|
| `AUTHZ_DENY` | Authorization denied by policy | `family_admission`, `tool_override`, `posture_ceiling` |
| `TOOL_UNCLASSIFIED` | Tool has no posture and server `default_posture` is `none` | `posture_ceiling` |
| `TOOL_CONFLICT` | Tool name conflict across servers | Reload/reconnect conflict warnings |

When `verdict == "allow"`, `error_code` is `null`.

### Additional error codes (non-audit, MCP/HTTP surface)
| Error code | Surface | Condition |
|------------|---------|-----------|
| `GATEWAY_NOT_STARTED` | MCP + HTTP | Gateway runtime not initialized |
| `TOOL_NOT_FOUND` | MCP | Tool name not in downstream registry |
| `PROFILE_NOT_FOUND` | MCP | Initialize or subsequent calls reference a profile not present in runtime config |
| `invalid_tool_name` | MCP | Shared MCP tool name is not canonical snake_case |
| `wrong_type` | MCP | Built-in tela tool received a non-object argument payload |
| `extra_key` | MCP + HTTP | Built-in tela tool or `POST /connect` received unexpected keys |
| `DOWNSTREAM_UNAVAILABLE` | MCP | Downstream transport is unavailable, malformed, or recovery is exhausted (see ADR-006). A valid `CallToolResult(isError=true)` is returned unchanged and is not a gateway error. |
| `DOWNSTREAM_CONNECT_FAILED` | Startup | Transport connection or enumeration failed |
| `NESTED_TELA_PREFIX_REQUIRED` | Startup | Downstream `tools/list` returned raw `tela_list_providers` or `tela_list_profiles` while `tool_prefix` is omitted/empty, or `nested_gateway: true` was configured without a non-empty prefix; configure a non-empty prefix and use `nested_gateway: true` or explicit raw-name `exclude_tools` |
| `INITIALIZE_REJECTED` | MCP | Token validation failed, token profile is unknown, or no default profile |
| `AUTH_INVALID_TOKEN` | HTTP | Bearer token validation failed |
| `CONNECTION_NOT_FOUND` | HTTP | Disconnect for unknown connection_id |
| `INTERNAL_ERROR` | MCP | Unexpected internal failure |
| `SESSION_ALREADY_BOUND` | Internal | Session capture attempted on already-bound connection |
| `SESSION_NOT_FOUND` | Internal | No captured session for connection_id |
| `SESSION_NOT_REGISTERED` | Internal | Reverse lookup failed for session |
| `NOTIFICATION_SEND_FAILED` | Internal | Failed to send `tools/list_changed` to upstream |
| `CONFIG_FILE_MISSING` | Startup | Config file not found at path |
| `CONFIG_FILE_READ_ERROR` | Startup | OS error reading config file |
| `CONFIG_PARSE_ERROR` | Startup | YAML parse or Pydantic validation error |
| `CONFIG_ENV_UNSET` | Startup | `${VAR}` placeholder references unset env var |
| `PROFILE_NOT_FOUND` | Startup | CLI `--default-profile` names unknown profile |
| `OPEN_MODE_DEFAULT_PROFILE_MISSING` | Startup | Open mode with no default profile |
| `OPEN_MODE_DEFAULT_PROFILE_AMBIGUOUS` | Startup | Multiple profiles marked `default: true` |
| `invalid_default_profile_state` | MCP | Shared profile-list payload would contain multiple `default: true` entries |
| `alias_field_present` | MCP | A legacy alias field appeared on shared token surfaces |
| `token_schema_invalid` | MCP | CapabilityToken failed canonical schema validation |
| `TOKEN_INVALID` | MCP | CapabilityToken HMAC validation failed |
| `TOKEN_EXPIRED` | MCP | CapabilityToken past expiry |
| `LOCKFILE_READ_ERROR` | Discovery | Lockfile missing or unreadable |
| `LOCKFILE_STALE` | Discovery | Lockfile PID not alive |
| `LOCKFILE_PARSE_ERROR` | Discovery | Lockfile JSON invalid |
| `LOCKFILE_WAIT_TIMEOUT` | Discovery | Timed out waiting for lockfile |
| `DISCOVERY_FAILED` | Discovery | Could not discover or auto-start server |
| `IDLE_MANAGER_ALREADY_INITIALIZED` | Startup | `init_idle_manager` called twice |
| `CONNECTION_COUNT_UNDERFLOW` | Internal | Disconnect without matching connect |
| `AUDIT_INIT_ERROR` | Startup | Cannot create audit log directory |
| `AUDIT_WRITE_ERROR` | Runtime | Cannot write to audit JSONL file |
| `AUDIT_QUERY_ERROR` | Runtime | Invalid timestamp format in query |

Application-level tool failures remain allowed MCP results. Audit keeps denial-only fields (`denied_by`, `error_code`) unset and records only bounded response classification (for example `{"isError": true}`), never unrestricted downstream content.
### ADR-006 `DOWNSTREAM_UNAVAILABLE` Error Payload

When recovery is attempted or considered, `TelaError.details` for `DOWNSTREAM_UNAVAILABLE` uses these field names per ADR-006:

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `server_name` | `str` | Yes | Target downstream server name |
| `recovery_attempted` | `bool` | Yes | Whether any recovery was tried |
| `recovery_eligible` | `bool` | Yes | Whether the failure class qualified for recovery |
| `recovery_stage` | `str` | When `recovery_attempted=true` | One of: `"not_attempted"`, `"reconnect_started"`, `"reconnect_succeeded"`, `"convergence_rejected"`, `"retry_failed"`, `"recovery_timeout"`, `"classifier_unknown"` |
| `config_missing` | `bool` | Optional | `true` when server was removed from runtime config during recovery |
| `underlying_error` | `str` | Yes | String representation of the original failure |

Recovery is attempted only for eligible disconnect-class failures (see ADR-006 for classifier details). Timeout errors, connection resets after dispatch, and downstream application errors are ineligible and return `recovery_eligible=false`.

## 3.1a Config Loading Edge Cases

### ENV placeholder expansion

`${VAR}` placeholders in server `env` values are expanded at parse time using
the process environment (`os.environ`):

- **Syntax:** `${VAR_NAME}` and `$VAR_NAME` are both supported.
- **Unset variables:** Unresolved placeholders raise
  `ConfigContractError(code="CONFIG_ENV_UNSET")` — they are **not** silently
  ignored or left as literal strings. This is a hard startup error.
- **Special characters:** Variable names follow standard shell naming
  (`[A-Za-z_][A-Za-z0-9_]*`). The expansion uses regex matching, so variable
  names with special characters in braces are matched greedily.
- **Nested expansion:** Not supported. `${${VAR}}` is not valid.
- **Empty value:** If the env var is set but empty (`VAR=""`), the empty string
  is substituted. This is not an error.
- **Recursive expansion in env values:** Expansion is applied recursively to
  all string values in the YAML object graph, not just `env` fields. Any
  string value in the config containing `${VAR}` will be expanded.

### File-not-found behavior

- **Missing config file:** Returns `Result(error="CONFIG_FILE_MISSING: configuration file not found at {path}")`.
- **Default path:** When no `--config` is specified, defaults to `tela.yaml`
  in the current working directory.
- **OS read errors:** Returns `Result(error="CONFIG_FILE_READ_ERROR: {exc}")`.

### YAML parse errors

- **Invalid YAML:** Returns `Result(error="CONFIG_PARSE_ERROR: invalid YAML: {exc}")`.
- **Non-mapping top level:** Returns `Result(error="CONFIG_PARSE_ERROR: top-level YAML document must be a mapping")`.
- **Empty file:** `yaml.safe_load` returns `None`, which is treated as `{}`
  (empty config). This produces a valid `TelaConfig` with defaults.

### Unknown field handling

Unknown fields in the YAML config are handled by Pydantic's default behavior:

- **`TelaConfig`:** Unknown top-level keys are silently ignored (Pydantic
  default `extra="ignore"`).
- **`ServerConfig`:** Unknown server fields are silently ignored.
- **`ProfileConfig`:** Unknown profile fields are silently ignored.
- **`AuthConfig`:** Unknown auth fields are silently ignored.
- **`AuditConfig`:** Unknown audit fields are silently ignored.

No warning is emitted for unknown fields. This is by design for forward
compatibility — newer config versions may add fields that older `tela`
versions should ignore.

### Config reload trigger conditions

Config reload (`on_config_changed`) is triggered by:

1. `tela serve` wiring `watch_config_changes`, which polls the running
   `config_path` mtime and calls `gateway_reload_config_from_disk` when it changes.
2. `gateway_reload_config_from_disk` when invoked by another runtime adapter.
3. Programmatic calls to `on_config_changed(new_config)` with a new
   `TelaConfig` object.

The CLI server therefore has built-in polling-based hot reload for the loaded
config file. Embedded/non-CLI integrations that do not run `tela serve` must
call the reload callback themselves; there is no separate OS-native file watcher
contract beyond the mtime polling loop.

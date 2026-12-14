# Tela 0.3.0 interfaces

This reference describes the Tela Python gateway. See the [target contract](TELA-0.3-CONTRACT.md), [operator guide](USAGE.md) and [retirement ledger](CONFIRMED-SURFACE-CONTRACT.md#retirement-ledger) before migrating from 0.2.0.

## Configuration admission

The runtime reads UTF-8 YAML with the required literal `version: "0.3.0"`. `servers` and `profiles` are mappings; only the mapping keys name providers and profiles. Inline `name`/`id`, duplicate YAML keys, unknown fields, bad types, empty/blank identifiers and bad static provider references are errors. `$VAR` and `${VAR}` expand once in string values, not keys; unset variables are errors. Validation does not contact providers. A missing dynamic raw-tool rule target binds nothing; unavailable enumeration is not proof of absence.

| Scope | Fields and meaning |
| --- | --- |
| `servers.<provider>` | Use `command` (stdio; optional `args` and `env`) **or** `url` (HTTP(S), no user info; optional `headers`, `transport: http` or legacy `sse`). URL transport defaults to Streamable HTTP. Use the canonical final MCP endpoint. HTTP headers must be strings with valid names/values and no case-insensitive duplicates. |
| Provider policy | `family` defaults to the provider identity when no more specific family applies. `default_posture` defaults to `none`. `tool_overrides.<raw-tool>` sets `family` or `posture`; `exclude_tools` matches raw names before projection. `tool_prefix` prepends a string to the exposed name, and `rewrite_descriptions` can rewrite same-provider backtick references. Omitted/empty prefix is no prefix. Final names are checked before publication; dotted syntax and conflicts fail closed. |
| Provider documentation | `instructions` omitted, `null` or `true` uses downstream text; `false` suppresses it; a string replaces it (empty text is not published). It never enters initialize. |
| `profiles.<profile>` | `capabilities` maps family IDs to posture ceilings. `tool_overrides.<provider>.overrides.<raw-tool>` takes `allow`/`deny`. Overrides do not grant capabilities or lift ceilings. No implicit or built-in profile. |
| `audit` | `level: L1`, `L2` (default) or `L3`; `output` defaults to `~/.tela/audit.jsonl`, or `null` for memory only; `max_entries` defaults to `10000` and bounds retained in-memory history. |
| `reaper` | `sweep_interval_seconds` defaults to `30`; `native_idle_ttl_seconds` defaults to `0` (off), for all MCP sessions including bridge-created ones. `serve --reaper-sweep-interval` and `--reaper-native-ttl` override YAML across reload. `bridge_idle_ttl_seconds` and its CLI override are retired and rejected. |

Postures order as `none < read_only < read_write < destructive`. Missing family, explicit deny, effective `none`, missing effective classification and exceeding the ceiling deny. Classification and availability are separate. The decision is shared by list, call, document visibility and operator views. Tool target identity is `(provider_id, raw_name)` plus runtime target and contract identity; exposed names are not reverse-parsed to route calls.

## Credentials and sessions

Use one opaque Bearer in the `Authorization` header. Data grants are bound to a configured profile. Operator grants have no profile and cannot enter `/mcp`; data grants cannot access `/status` or `/operator/*`. Grant subject, audience, unique grant ID, digest, lifetime and revocation come from a trusted private file, not `clientInfo` or tool arguments. A different Bearer cannot reuse a session even for the same subject. Revalidation covers POST/GET/DELETE, dispatch and protected delivery; expiry/revocation closes the affected session without implying earlier work was not executed.

Client credential files are explicit paths to same-user private regular files; no symlinks, no fallback from explicit HTTPS to local state, and no credential in discovery, argv values, or unrelated child environments. Local reuse targets discovered loopback. Cold start additionally requires launch authority and a trusted grant file. Serve plaintext on loopback only; use a trusted HTTPS front end for remote access. See [provisioning](USAGE.md#provision-grants-and-credentials).

## MCP over HTTP and stdio

| Surface | Admission and result |
| --- | --- |
| `/mcp` POST, GET, DELETE | Official MCP Streamable HTTP with data Bearer and standard session headers. Initialize and send `notifications/initialized`; GET supports independent SSE delivery and DELETE ends the session. Gateway GET does not support resuming with `Last-Event-ID`. No separate `/connect` or `/disconnect` registration. |
| `initialize` | Static server information and capabilities, no catalog or concatenated instructions. |
| `tools/list` | Deterministic pages (100, sorted by exposed name). Opaque revision-bound cursors; restart discovery on an invalid or stale cursor. Definitions retain known and supported metadata, including title, schemas, annotations and description. |
| `tools/call` | Requires a current authorized and callable binding; stale bindings require rediscovery. `arguments._meta` remains tool-owned. Protocol `params._meta` is separate non-authoritative extension data. Valid content, structured output and business errors survive the bridge. |
| `resources/list` / `resources/read` | Revisioned `text/plain` instructions, only for grants explicitly enabled by `serve --documentation-grant <grant-id>` and providers with at least one authorized visible tool. Direct reads reauthorize even for a previously listed URI. Use the returned URI unchanged. |
| Tool/resource list changes | Independent MCP notifications for committed changes to authorized views. A notification is not an acknowledgment or replay queue; controlled consumers relist or start a fresh session after gaps. |

An authenticated POST rejected while warming can receive HTTP `503` with the exact [admission envelope](../contracts/mcp_admission_transient_503.schema.json). Check the 4096-byte cap, strict UTF-8, duplicate keys and closed envelope; only correlate the machine-readable pre-dispatch signal to the original authenticated attempt. A plain 503, matching prose, a lockfile, or a health check cannot authorize replay. `ready` and `degraded` admit; terminal startup failure and teardown fence `/mcp` before cleanup and never issue the warming authorization. Authentication and authorization failures do not authorize retry. No new lifecycle state is defined by the envelope.

The stdio bridge (`tela connect`) admits via MCP, not `/status`. Each host `initialize` gets one **45.0-second monotonic budget** shared by all its HTTP attempts and warming polls. Only the exact authenticated warming rejection permits another attempt. Poll pauses are at most **0.25 seconds**; each HTTP attempt is capped at **`min(10.0 seconds, remaining budget)`**, including DNS, TCP, TLS (when applicable), and request/response I/O. A stalled attempt does not turn into another warming poll. The separate `notifications/initialized` ACK has its own **10.0-second** I/O bound and is not retried. Time between host frames counts against neither bound. There is no new timeout option.

`--exit-on-session-loss` (default `False`) makes the bridge close stdio on **established** session loss, even if stdin remains open. The common epoch-termination path handles GET completion/disconnect/failure (except HTTP 405), `tools/list` cancellation or unusable settlement (JSON-RPC error, no matching reply, or non-object result), and fatal POST failures (non-status transport errors, HTTP 401/403/404, or authenticated warming). GET 405, other POST status failures without that warming evidence (unless `tools/list` has no matching reply), and valid business replies, including `isError: true` and ordinary non-discovery JSON-RPC errors, do not alone terminate the epoch. Pre-ACK failures remain admission failures, not established session loss.

The bridge preserves valid replies, settles outstanding requests once, ignores retired workers' late events and attempts bounded best-effort DELETE before closing. It does not replay business traffic, recover in-process, or launch a replacement on this opt-in exit. That **S1** exit lets a capable stdio host start a fresh connection for future calls; it gives no automatic recovery guarantee for the independent **S3** client in `clients/pi/`.

By default the pipe stays open after loss for a host-initiated fresh handshake. `--max-recovery-attempts` (default `3`) limits post-loss endpoint recovery, not warming polls; `0` refuses recovery when required (`BRIDGE_RECOVERY_EXHAUSTED`) without disabling initial admission. HTTP 401/403 do not trigger endpoint recovery. A successful `notifications/initialized` ACK resets the counter. The bridge keeps stdin, POST responses, and the independent GET stream concurrent, emits protocol messages on stdout, and uses stderr for diagnostics. Active business POSTs and the independent GET stream have no response deadline. Cancellation and progress stay scoped to the originating request and session epoch. See [settlement and downstream redirects](DESIGN.md#transport-and-settlement).

## Operations

Routes below are GET. An absent, unauthorized, unavailable or not-probed observation is not an empty result. [Usage](USAGE.md#operate-and-diagnose) lists CLI counterparts; CLI-only recovery is local and explicit.

| Route | Response |
| --- | --- |
| `/health` | Unauthenticated minimal liveness `{ok: true, pid, version}`; not MCP readiness. CLI `--version` and `-v` report the same version. |
| `/status` | Operator-only runtime summary: lifecycle, inventory, counts, live connection rows and recent audit facts. Observes published state; does not contact downstream providers. |
| `/operator/probe` | Operator-only live snapshot of gateway facts (including inventory and in-flight work), no retry, recovery, or provider polling. Optional positive finite `timeout_seconds`. |
| `/operator/clients` | Operator-only attachment history from the gateway host; not a list of live sessions or processes on a remote client. |
| `/operator/audit` | Operator-only audit history. With neither `cursor` nor `window`, page forward from `offset:0` (oldest match). Returns `entries` in append order, `next_cursor`, and `has_more`. Use `window=recent` for the most recent matches instead. |
| `/operator/authorization/explain` | Operator-only, read-only explanation of allow/deny decisions for currently enumerated tools across configured profiles. Optional `?profile_id=...` selects one exact profile (blank: `400`; unknown: `404`). Does not probe providers or grant tool access. |
| `/operator/projection` | Operator-only sizes of final authorized tool definitions, not schemas, documents or authorization to call tools. |

### `/operator/projection`

Use `group_by=profile|provider|family|tool` (default `profile`). `profile_id`, `provider_id`, `family`, and `tool_name` are exact filters (`tool_name` is exposed). `limit` is 1–100 (default 50). `next_cursor` is a decimal row offset for the same query over the live catalog; restart after changes. Rows sort lexicographically by key; tool rows use `(profile, provider, family, exposed name, raw name)`. Totals cover all matches before paging. A tool visible to two profiles is counted twice when querying both.

Sum each complete definition serialized as compact, sorted-key JSON with literal Unicode and encoded as UTF-8, without array/envelope bytes. Breakdown counts only the serialized values of `inputSchema`, `outputSchema` and `description` (absent values contribute zero); total also includes keys and other fields. **Bytes are not tokens.** The response distinguishes `available`, `empty`, `partial`, `not_probed` and `unavailable`, with provider observation counts. Missing totals/entries (`null`) do not mean zero tools.

## Audit and errors

`GET /operator/audit` applies `since` before paging or selecting a window. For both modes, an omitted `limit`, a value ≤ 0 or a value > 100 means 100. A non-integer `limit`, an unknown `window` or any combination of `window` and `cursor` returns `400 INVALID_PARAMETER`. `window=recent` returns the last `limit` matches in append order with `next_cursor: null` and `has_more: false`.

`tela audit` requires `--limit` in 1–100 (default 100). Without `--cursor` it requests `window=recent`: apply `--since` first, then return the most recent `--limit` matching entries in append order. `--json` writes JSONL (one object per line, no lines when no entries match). To page through history, start with `--cursor offset:0`; with `--json`, this mode returns the `entries`, `next_cursor`, and `has_more` envelope. In either mode, `--since` takes a timestamp with a timezone and includes entries at or after it. Keep the same `--since` when following `next_cursor`.

Authorization (`allow`/`deny`) does not certify forwarding. Audit includes independent settlement, the gateway-owned call ID and per-hop attempt identity where observed, plus non-secret profile/grant/provider/raw and exposed identities where known. L1 records facts only; L2 adds stable parameter hashes when applicable; L3 adds redacted shape diagnostics for successful calls, not full bodies. Allowlisted protocol trace IDs may be hashed as untrusted correlation, never taken from tool arguments. A persistence failure is surfaced separately and never triggers replay. See the [stable symbolic error catalog](../contracts/errors.yaml); its numeric IDs are neither HTTP statuses nor JSON-RPC codes. A valid MCP `isError: true` result is a business result, not a gateway protocol rejection.

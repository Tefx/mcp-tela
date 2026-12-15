# Tela 0.3.1 usage

Tela aggregates real MCP providers over stdio, Streamable HTTP or legacy SSE. Clients use the gateway over standard authenticated Streamable HTTP or through the stdio bridge. Read [Interfaces](INTERFACES.md) for exact semantics and the [retirement ledger](CONFIRMED-SURFACE-CONTRACT.md#retirement-ledger) before replacing a 0.2.0 deployment.

## Configure and validate locally

```sh
cp tela.yaml.example tela.yaml
# Edit the downstream command/arguments and profiles for your installation.
tela profiles --config tela.yaml --json
```

Use `version: "0.3.0"`; configure explicit profiles, even for personal use. Provider and profile IDs are their YAML keys. `default_posture: read_only` classifies provider tools without a more specific posture; use raw tool names for `exclude_tools` and provider/profile tool overrides. Prefix exposed names to avoid collisions, not to change tool identity. Use a canonical final HTTP MCP endpoint (not a redirect); configure remote headers with `$VAR` or `${VAR}` environment expansion rather than embedding secrets. Protect the provider process and use a conservative profile ceiling.

`instructions: false` suppresses provider docs, a string replaces them, and omission uses provider text. Instructions are untrusted optional resources, not a prompt added to initialization. Profiles alone do not give document access.

## Provision grants and credentials

Credential issuance is external to Tela. For each intended client provision a high-entropy opaque Bearer and a grant for its SHA-256 digest. Keep the clear Bearer in a private, same-user regular file (mode `0600`, no symlinks), optionally ending with one newline. Use separate Bearers for data and operator access; do not place the Bearer on a command line, in gateway YAML, discovery, or a child-wide environment. The grant file is a separate private regular JSON file containing an audience and grant records. Use a distinct grant ID and digest per record, and an aware future expiry. Example **shape only** (fill in real digests and operational expiry offline):

```text
{
  "audience": "workstation",
  "grants": [
    {"grant_id": "local-data", "grant_digest": "<64 lowercase hex digits>",
     "subject": "alice", "audience": "workstation", "role": "data",
     "profile_id": "personal", "expires_at": "<RFC 3339 timestamp with timezone>"},
    {"grant_id": "local-ops", "grant_digest": "<different 64 lowercase hex digits>",
     "subject": "bob", "audience": "workstation", "role": "operator",
     "expires_at": "<RFC 3339 timestamp with timezone>"}
  ]
}
```

`issued_at` and `not_before` are optional aware timestamps. Revoke by atomically replacing the grant file with the record removed or `revoked: true`; keep the audience fixed. The running gateway rereads the file; invalid/unreadable replacements fail closed. A `data` grant must name a profile in the gateway config; an `operator` grant has no profile.

## Run and connect

**Local explicit service:**

```sh
tela serve --config tela.yaml --grant-file /private/tela/grants.json \
  --port 8080 --documentation-grant local-data
```

Default bind is `127.0.0.1` with an ephemeral port (`--port 0`). Listener is plaintext loopback only. Omit the documentation grant unless this credential should be allowed to read provider documents. `--documentation-grant` is repeatable; resources still require a visible tool from the provider.

**Local stdio reuse:** set the MCP command to `tela` and args to `connect --config /path/to/tela.yaml --credential-file /private/tela/data.bearer`. **Local stdio cold start:** append `--allow-local-launch --grant-file /private/tela/grants.json`; neither missing/invalid credentials nor an auth failure authorizes replacing a live process. `--client-kind` (or `TELA_CLIENT_KIND`) labels client attachment history only. Run `connect` as an MCP subprocess, not an interactive command; stdout is the protocol stream. More than one client can share the same runtime with separate sessions.

**Remote:** terminate verified HTTPS at a trusted front end for the loopback listener. Forward `/mcp` and its session headers, stream SSE without buffering, and address the upstream using its permitted loopback `Host`; do not redirect MCP POSTs or disable origin checks. Configure a standard Streamable HTTP client at `https://mcp.example.com/mcp` with the data Bearer, or configure `tela connect --server https://mcp.example.com --credential-file /private/tela/remote.bearer` for stdio. Explicit remote selection bypasses local discovery and never launches a local gateway. Do not use one environment-wide token for unrelated endpoints or roles.

A discovery record does not prove readiness. Each host `initialize` has a **45.0-second monotonic budget** for `/mcp` admission. The bridge polls only after an authenticated warming rejection of that attempt, waiting at most **0.25 seconds** between HTTP attempts. Each attempt has an end-to-end I/O cap of **`min(10.0 seconds, remaining budget)`**. The separate `notifications/initialized` ACK has a **10.0-second** bound and is not retried. There is no new timeout option. A degraded gateway can admit clients; terminal startup failure, teardown, a plain 503 and credential rejection cannot authorize waiting.

For single-session stdio hosts that cannot reinitialize on the same pipe, append `--exit-on-session-loss` (default `False`). On established session loss, `connect` preserves valid replies, settles outstanding requests once and closes stdout even if stdin stays open. See [the exact loss triggers and non-triggers](INTERFACES.md#mcp-over-http-and-stdio). The exiting bridge does not replay a call, recover in-process, or launch a replacement. This is **S1**: the host decides whether and when to start a new connection. It is not an automatic **S3** recovery feature.

Without the flag, the pipe stays open after loss for a host-initiated fresh handshake. `--max-recovery-attempts` (default `3`) limits post-loss endpoint recovery; `0` disables that recovery without disabling initial warming admission. A successful `notifications/initialized` ACK resets the counter. If tools are missing, distinguish unavailable inventory from denial or an empty list. If a tool response is interrupted, do not blindly repeat the call: the effect may already have occurred. Reconnect for future work, relist on changed bindings, and use application-level evidence when deciding how to proceed.

## Operate and diagnose

| Command | What it does |
| --- | --- |
| `tela status --json` | Passive local discovery/history; reports `not_probed`, not live inventory. |
| `tela status --clients --json` | Read local client-neutral attachment history, not live gateway sessions. |
| `tela doctor --json` | Passive local diagnosis, including registry/event errors; without `--recover` it does not change state. |
| `tela profiles --config tela.yaml --json` | Parse the local config and list explicit profiles; no discovery or network. |
| `tela status --probe --credential-file /private/tela/operator.bearer --json` | Observe gateway runtime without cold-start or recovery. `--probe` and `--clients` are mutually exclusive. |
| `tela connections --credential-file /private/tela/operator.bearer --json` | List live MCP sessions, not cached per-process attachments. |
| `tela audit --credential-file /private/tela/operator.bearer --limit 50 --json` | Without a cursor, apply `--since` first (if given), then return the most recent 50 matching entries in append order. `--json` emits one JSON object per line (JSONL), or no lines if nothing matches. |
| `tela audit --credential-file /private/tela/operator.bearer --cursor offset:0 --limit 50 --json` | Start paginating audit history. `--json` emits a single envelope with `entries`, `next_cursor`, and `has_more`. Pass `next_cursor` as `--cursor` for the next page. |
| `tela profiles --projection --credential-file /private/tela/operator.bearer --group-by tool --profile-id personal --json` | Measure the real authorized projection in serialized UTF-8 bytes, **not tokens**. Filter by provider/family/exposed name or group by profile, provider, family or tool. Use the same filters when continuing a page. |
| `tela doctor --recover --credential-file /private/tela/operator.bearer` | Explicit local probe/recovery. Starting an absent runtime also requires `--data-credential-file` and `--grant-file` (and `--config` if not the default). It rejects remote recovery. |
| `tela stop` | Stop the discovered local process only after checking ownership. |

Unlike `GET /operator/audit`, which pages forward from `offset:0` by default, `tela audit` requests `window=recent` unless you supply `--cursor`. The CLI accepts `--limit` from 1 to 100 (default 100); the HTTP route normalizes omitted or out-of-range integer limits to 100.

In both audit modes, `--since` accepts a timestamp with a timezone (for example, `2026-01-01T00:00:00Z`) and includes entries at or after it. Keep the same `--since` on subsequent pages.

Online observation commands accept `--server https://mcp.example.com` for an explicit remote operator target where applicable. A data credential will not work. `/health` is only liveness and version (`ok`, `pid`, `version`), not readiness; `tela --version` and `tela -v` report the installed version. If a probe reports unauthorized, fix the credential; do not clean up the process on that evidence.

To diagnose why a tool is visible or denied, send `GET /operator/authorization/explain?profile_id=personal` with an operator Bearer. Omit `profile_id` to inspect all configured profiles. The read-only response explains decisions for currently enumerated tools; use `/status` to check provider availability separately.

`serve --idle-timeout` defaults to 300 seconds (`0` disables process idle exit). Session idle eviction is separate: `reaper.native_idle_ttl_seconds` or `serve --reaper-native-ttl` (default `0`, disabled). The setting applies equally to direct and bridge sessions. Grant expiry and orphan cleanup still apply. The old `bridge_idle_ttl_seconds` field is rejected. Config reload is transactional; a rejected change does not replace the current catalog or remove previously callable targets. Grant revocation remains independent. Audit L1 records facts, L2 adds hashes, L3 adds redacted success diagnostics; configure `audit.output` for persistence or `null` to retain only memory history.

## Pi 1.10.0 stdio

The separate `clients/pi/` S3 delivery, not the Python wheel, targets Pi **1.10.0**. Use an MCP stdio entry with the same `tela connect` command and credential-file arguments above. Install/register the independent extension according to its own delivery instructions when available; installing `mcp-tela` does not install or activate it. The design separates `s3_pi_core` (lightweight search, inspect with continuation and indirect execution) from `s3_pi_surface` (explicit declare/release and host registration). Search/inspect/indirect execution must not populate the model's native declaration set. Release is not revocation. Do not configure direct Pi HTTP on the strength of the gateway's direct HTTP support. Native Pi MCP can use the S1 exit flag to reconnect for a new call; that is separate from S3 registry and declaration behavior. No automatic S3 recovery is promised.

## Cutover

Pin gateway and client versions. Stage new credentials/configuration and use an isolated state directory or home so rollback can return to the old version **and** old state. Stop and verify process ownership before switching live runtimes; avoid letting permissive version ranges pull in an incompatible 0.3.0. Do not point 0.3.0 at old token configuration or assume automatic migration. Use a separate `HOME` for cutover and rollback so the legacy `~/.tela/gateway.lock` and `~/.tela/audit.jsonl` stay with the old installation; do not copy them into the new home. See [local verification](CI-REPO-LOCAL-SHARED-SURFACE-GATES.md) for the repo gate and its limits.

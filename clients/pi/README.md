# Tela for Pi

This independent extension targets **Pi 1.10.0 with stateful MCP over `tela connect` stdio only**. Pi owns the MCP connection; Tela owns authorization, dispatch and gateway audit. This directory is not part of the Tela Python distribution.

## Set up

1. Install a compatible Tela gateway/CLI and provision a Tela data credential for your profile. See `tela connect --help` for local launch and remote gateway options. Use a private credential file; do not put a bearer in Pi settings or command arguments.
2. Add one server named `tela` to Pi's user `mcp.json` (normally `~/.pi/agent/mcp.json`) **or** the trusted project's `.pi/mcp.json`. Use `codemode`, not `direct` or `deferred`. An absolute executable path ending in `tela` also works. Do not register a second Tela server or override this entry in the other scope.

   ```json
   {
     "mcpServers": {
       "tela": {
         "command": "tela",
         "args": ["connect", "--credential-file", "/path/to/private/data-credential"],
         "exposure": "codemode"
       }
     }
   }
   ```

3. Add the absolute `clients/pi` directory to `extensions` in Pi settings, or use `pi -e /path/to/clients/pi/index.ts` for a smoke check. Keep Pi's built-in MCP support enabled. Use `/mcp` to diagnose connections, and reload the extension after changing the server configuration. SDK hosts using this extension should use Pi's normal file-backed MCP configuration so the extension and the connector see the same entry.

## Discover, inspect and call

| Tool | What it does |
| --- | --- |
| `tela_search` | Return reachable exact tool names, namespaces, and first-line summaries (up to 20 candidates; summaries are abbreviated). Does not load any native tool. |
| `tela_inspect` | Inspect `input`, `output` (Pi's wrapper), or `mcp-structured-output`. Use a JSON Pointer such as `/required`, `/properties/query`, or `/oneOf/0`; `followRef: true` follows one document-root local `$ref` at a time. The normalized host schema is not the original wire definition. |
| `tela_execute` | Call an exact name with an `arguments` object through Pi's normal validation, permissions, events and cancellation, without declaring it. A tool need not be declarable to be called indirectly. A failed or interrupted call is not automatically retried by the extension. |
| `tela_project` | Continue a schema or result using its `continuation` and `nextOffset` until `nextOffset` is `null`. Concatenate `text` slices before parsing JSON. Offsets are UTF-16 offsets; each slice costs at most 8,192 bytes as an encoded JSON string. |

The four tools also work from Pi Code Mode. In Pi 1.10.0, `renderToolSignature` defaults to a 16,000-character input cutoff (`args: unknown`). Code Mode `api()` does **not** use that cutoff, but stops expanding local `$ref`s after 32 references (for example, `ref_32?: unknown`). Use `tela_inspect` for the full normalized schema. Pi clips model-facing MCP text at 20,480 bytes. Result paging uses Pi's post-policy result, including structured MCP data, not just the clipped text. Pages preserve `isError` and a boolean `partial` when supplied by the tool's structured output. A page boundary does not imply a partial upstream result. The 16 most recent open continuations are kept in memory and expire on branch/session change, an observed catalog gap, or eviction; a schema continuation also fails if its definition changed. A completed result can be paged without calling the tool again.

## Native working set

- `/tela list` shows active Tela tools and whether Tela added them or they were selected directly.
- `/tela declare mcp__tela__example` explicitly adds one available, declarable tool for the next model request. Already-active tools are not taken into Tela ownership.
- `/tela release mcp__tela__example` removes only a Tela-added declaration. It neither erases history nor revokes indirect access. Tela's own search, inspection and execution do not write declaration history.

Tela records explicit changes as branch-local custom entries. Pi restores the actual loadout from its model-request transcript, and Tela restores release ownership from the active branch on resume, tree navigation, or fork. Let Pi make a model request after a change before relying on transcript-based restore; Tela does not re-activate unavailable names or replay a loadout over the user's choices. Pi exposes no owner or change event for an active selection. Tela drops ownership on an observed removal; it cannot tell if another extension re-selected an owned name without an observable removal. Release waits if other restored declarations may still be pending.

## Pi 1.10.0 boundaries

- **Activating entry points.** Pi's built-in `tool_search` can activate even `codemode` MCP tools. Pi has no per-namespace exclusion hook for that loader; Tela reports the conflict and blocks `tool_search` calls while the Tela catalog is configured/visible. Disable `tool_search` and use `tela_search` instead. `codemode` remains usable. Conflicting config, same-name extension registrations, or observable tool collisions fail closed for affected Tela operations. Tela does not silently rewrite `mcp.json` or remove direct choices: a conflicting tool may still appear in Pi's own loadout until the operator fixes the configuration. Pi does not expose registrations already shadowed before the extension can observe them. It also does not expose the effective connector transport for a tool; use the documented file-backed setup, not a custom MCP extension or an SDK config override.
- **Refresh.** Tela orders only public observations: Tela registration conflicts in `mcp_servers_change`, `getPendingNamespaces()`, registry withdrawals, and bridge session loss visible in Pi's tool events. A known gap blocks discovery, inspection, paging, declaration, and direct and indirect calls. Use `/reload` for a fresh handshake and listing; reading the unchanged registry cannot recover a lost session. A returned MCP business error does not signal session loss. Names observed being withdrawn stay unavailable until reload, even if they reappear. Pi 1.10.0 exposes neither all notification arrivals nor the request order of private same-connection `tools/list` completions. Pi can publish an older listing after a newer one. Tela cannot detect that reversal without an observable contradiction and does not disable all tools for this host limitation. An empty registry is not proof of an empty, authorized catalog.
- **Audit and transport.** Pi's `ctx.executeTool` cannot set MCP `params._meta.client_trace_id`. `tela_execute` rejects an explicit `clientTraceId` rather than writing it into tool arguments. Tool-owned `arguments._meta` is passed through normally. Pi's nested call IDs are not Tela gateway audit IDs. Pi direct HTTP is **not supported or verified** here; its session-expiry recovery is not evidence of safe non-replay.

## Verify

```sh
cd clients/pi
PI_1_10_PACKAGE_DIR=/path/to/pi-1.10.0/node_modules/@earendil-works/pi-coding-agent npm test
```

The host tests use the installed Pi 1.10.0 SDK, an offline scripted model, and a real stdio peer behind a fixture `tela` launcher. They observe Pi's next-request declarations, policy events, cancellation on the wire, restore, and Pi's out-of-order listing behavior. They do not exercise a live gateway credential or audit store. Set `PI_1_10_PACKAGE_DIR` to enable these tests; otherwise the host tests are explicitly skipped. The real `tela connect` bridge-loss test against a loopback gateway that drops the notification stream also **requires `TELA_TEST_PYTHON`** set to an absolute Python executable. If that interpreter needs help importing Tela, additionally set `PYTHONPATH` to the checkout's `src` directory.

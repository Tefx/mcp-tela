# Tela

Tela 0.3.0 is an MCP capability gateway. It combines real downstream MCP tools behind one endpoint and uses explicit grants and profiles to control what each session can see and call. Clients decide what to discover or declare to a model; Tela does not manage model context or budgets.

## Get started

1. Install the pinned gateway, for example `uv tool install 'mcp-tela==0.3.0'` when that release is available.
2. Copy [`tela.yaml.example`](tela.yaml.example) to `tela.yaml` and adapt the downstream command and profiles. Start with `tela profiles --config tela.yaml --json` to validate and inspect the file without starting anything.
3. Provision a private grant file and a matching private data Bearer file as described in [Usage](docs/USAGE.md#provision-grants-and-credentials). The gateway does not issue credentials.
4. Start a loopback gateway and configure the client's stdio command:

   ```sh
   tela serve --config tela.yaml --grant-file /private/tela/grants.json
   tela connect --config tela.yaml --credential-file /private/tela/data.bearer
   ```

   `serve` stays running; run `connect` as the MCP client's subprocess, not as an interactive shell. For local cold start, add `--allow-local-launch --grant-file /private/tela/grants.json` to `connect`. For a remote gateway, use `connect --server https://mcp.example.com --credential-file /private/tela/remote.bearer`; it never discovers or launches locally. Standard clients can also connect directly to the authenticated Streamable HTTP `/mcp` endpoint.

## Public surfaces

- `tools/list` and `tools/call` operate on authorized downstream tools only. `initialize` is independent of inventory size. Provider instructions, if allowed by the grant and current profile, are untrusted documents accessed via `resources/list` and `resources/read`.
- `status`, `status --clients`, `doctor` and `profiles --config` are passive by default. Use `status --probe`, `profiles --projection`, `connections`, or `audit` with a separate operator credential for online observations. `doctor --recover` and `stop` are local-only operations. See [Usage](docs/USAGE.md) for exact invocations.
- `/health` reports `{ok, pid, version}`; `--version` and `-v` report the same version. Health and a discovery record are not MCP admission. `/status` and `/operator/*` are operator-only. Projection sizes are serialized UTF-8 bytes, not tokens.
- Session recovery does not mean replay. Neither a lost response nor HTTP 404 proves non-execution. Configure downstream HTTP URLs at their canonical final endpoints; Tela rejects POST redirects. Audit separates authorization, dispatch evidence and returned business/protocol outcomes.

## Upgrading and Pi

0.3.0 is a hard cut from 0.2.0: pin versions and isolate old state, credentials and configuration. There is no automatic migration or compatibility mode. Set `version: "0.3.0"` and use explicit profiles and grants. The session idle setting is `reaper.native_idle_ttl_seconds` (default `0`, disabled); `bridge_idle_ttl_seconds` is rejected. See the [retirement ledger](docs/CONFIRMED-SURFACE-CONTRACT.md#retirement-ledger).

The separately delivered `clients/pi/` integration targets Pi **1.10.0** over stdio (`tela connect`), not direct Pi HTTP. It is not included in the Python wheel. See [Pi client usage and scope](docs/USAGE.md#pi-1100-stdio) before treating the independent extension as installed.

## Reference

- [Usage](docs/USAGE.md) · [Interfaces](docs/INTERFACES.md) · [Design](docs/DESIGN.md)
- [Confirmed surfaces and baseline regression matrix](docs/CONFIRMED-SURFACE-CONTRACT.md)
- [Tela 0.3.0 target contract](docs/TELA-0.3-CONTRACT.md) · [Local and CI verification](docs/CI-REPO-LOCAL-SHARED-SURFACE-GATES.md)

MIT — see [LICENSE](LICENSE).

# Tela 0.3.0 confirmed surfaces and regression inheritance

**Baseline:** `c6b386b93a1ca8edc7d0a5c904c03fa72020316f` (0.2.0). **Delivery scope:** the Python gateway in this checkout. [Tela 0.3.0 target contract](TELA-0.3-CONTRACT.md) governs; older ADRs, migration documents and `AGENT_INTERFACE.md` are historical where they disagree with this delivery.

| Surface | Published behavior | Runtime witness |
| --- | --- | --- |
| Streamable HTTP `/mcp` and stdio `tela connect` | Grant-bound sessions, static initialization, authorized pagination and calls, no gateway tool aliases. | `test_gateway.py`, `test_mcp_auth_wire.py`, `test_end_to_end.py` |
| Provider documentation | Explicit grant permission and visible tool required, untrusted revisioned resources, reauthorized reads; no initialize merge. | `test_merge_instructions.py`, `test_notification_forwarding.py` |
| Cold admission | Authenticated warming 503 permits repeating that `initialize` only: one 45.0-second monotonic budget per host `initialize`, poll pauses ≤ 0.25 seconds, and each HTTP exchange capped at `min(10.0 seconds, remaining budget)`. The separate `notifications/initialized` ACK has a 10.0-second bound, no retry, and no new timeout option. Terminal startup failure and teardown refuse without warming authorization. No business POST replay, bridge registration step, or new lifecycle label. | `test_end_to_end.py`, `test_mcp_readiness_gate.py`, `test_surface_contract.py`, `test_bridge_http.py`, `test_contract_schemas.py` |
| S1 established stdio session loss | `--exit-on-session-loss` (default `False`) closes stdio on loss after preserving valid replies and settling pending work once; the host can start a fresh connection. No replay, in-process recovery or replacement launch on exit. The default waits on the same pipe for a host-initiated handshake; `--max-recovery-attempts` defaults to `3`, `0` refuses required post-loss endpoint recovery, and successful ACK resets the counter. See [triggers and non-triggers](INTERFACES.md#mcp-over-http-and-stdio). | `test_connect_recovery_red.py`, `test_connect_bridge_readiness_contract_freeze.py`, `test_adr008_connect_survival.py`, `test_end_to_end.py` |
| Local diagnostics and live operator reads | Passive by default; explicit probes observe but do not launch/recover. `/health` is minimal and `/status` and `/operator/*` require operator credentials. Authorization explanations report current profile decisions; projection summaries measure UTF-8 bytes, not tokens. | `test_adr008_status_cli.py`, `test_http_routes.py`, `test_cli_wiring.py` |
| Operational lifecycle | Authorized autostart, ownership-checked discovery/stop and version handover; idle, expiry and orphan handling are distinct from attachments. Reload publishes atomically; recover for future work without replaying uncertain calls. | `test_adr008_attachment_workflows.py`, `test_startup_coord_liveness.py`, `test_connection_reaper.py`, `test_reload.py`, `test_mcp_session_recovery.py` |
| Audit | Independent authorization and settlement across attempts and hops; L1 facts, L2 hashes, L3 redacted success diagnostics. Persistence failure does not repeat an effect. | `test_audit_levels.py`, `test_mcp_session_recovery.py` |
| Pi S3 | Separate `clients/pi/` delivery, Pi 1.10.0 stdio target, not part of the gateway wheel. No automatic S3 recovery is implied by S1 host reconnection. No Pi direct HTTP claimed. | Separate `s3_pi_core` and `s3_pi_surface` delivery; not verified by Python CI. |

## Retirement ledger

No compatibility alias, implicit auth fallback or automatic migration. Cut over and roll back with isolated `HOME`s; the legacy lock and audit paths are not migrated in place. For exact behavior see [Interfaces](INTERFACES.md) and [Design](DESIGN.md).

| ID | Retired | What remains |
| --- | --- | --- |
| R1 | Open and old token modes, `AuthMode`, `CapabilityToken`, `core/token.py`, token signature/rotation, `clientInfo` auth, automatic/default/builtin profiles and `--default-profile`, persona/instance/depth authority, printed/discovery/argv bearer values and old agent/token/profile-list schemas. | Explicit private local/remote Bearers, verified data/operator grants, explicit config profiles, independent revocation. |
| R2 | `/connect`, `/disconnect`, registration IDs/late binding, `start`, `RuntimeBindingContract`, `bind_gateway_startup`, bridge-specific registration/reaper semantics, `bridge_idle_ttl_seconds` and `--reaper-bridge-ttl`. | Standard MCP sessions, `serve` and stdio `connect`, shared native session policy (`native_idle_ttl_seconds`, `--reaper-native-ttl`). The word “bridge” still names the stdio transport adapter. |
| R3 | Gateway `builtin_tools` (`tela_list_profiles`, `tela_list_providers`), `nested_gateway`, builtin-only name reservations and child-builtin hiding, startup manifest and instruction concatenation (`surface_instructions`). | Ordinary downstream tools, raw exclusions/prefixes, operator views, authorized revisioned resources. |
| R4 | Ownership/injection of tool `arguments._meta`, agent/process/path metadata and raw error promotion. | Unchanged business arguments, separate MCP metadata, validated trace correlation, bounded redacted audit. |
| R5 | Implicit probes, status-only replay and `allow` as forwarding evidence, partial replacement after failed reload, generic `http_client` request/retry subsystem and its `HTTP_CONNECT_ERROR` / `HTTP_INVALID_URL` result strings. | Passive reads, explicit operator observation and recovery, original-attempt settlement, atomic publication. `http_client` validates direct gateway URLs; the bridge owns handshake admission policy. See the [Streamable HTTP TaskGroup boundary](DESIGN.md#transport-and-settlement). |
| R6 | Private SDK hooks, standalone FastMCP dependency, obsolete compatibility/test-only production wrappers and explanatory-only internal snapshots, digest-only notification authority. | Public official `mcp` SDK composition, behavior and observable notification tests. A test fixture filename mentioning FastMCP is not a production dependency. |
| R7 | `INVAR.md`, Guard/`deal`, `core/contracts.py`, decorator/marker/budget/waiver engine, mandatory doctests, infallible Result wrappers. | Explicit typed validation, ordinary/optimized regression tests and pure-Core import direction. |

Non-goals include gateway search/activation/budgeting, an OAuth platform, a second registry/schema engine or Pi MCP stack, provider-specific gateway policy, and a delayed-schema protocol. Standard MCP clients still receive standard definitions.

## Baseline Regression Inheritance Matrix

Inventory: `git diff --name-status c6b386b93a1ca8edc7d0a5c904c03fa72020316f..HEAD -- tests/` against the full baseline `git ls-tree -r` listing, including unchanged files and the root proof. Counting unit: **one baseline Python test file/suite**, not parametrized cases. **94/94: 4 retained, 86 ported, 4 retired.** A port can consolidate cases in the same path; the matrix identifies the successor file and contract it exercises rather than claiming old test IDs still collect. Mixed suites inherit their surviving behavior and drop the explicitly retired behavior in the ledger. Supporting fixtures and standalone non-`test_*.py` repros are listed separately. Paths in the tables are relative to `tests/` unless otherwise noted.

### Retained (4)

| Baseline and successor suite | Retained behavior |
| --- | --- |
| `core/test_adr008_attachment_lifecycle.py` | Attachment state, bridge headers/timeouts and historical lifecycle. |
| `core/test_classification.py` | Classification precedence and overrides, extended with explicit NONE and name admission. |
| `core/test_conflict.py` | Duplicate and conflicting exposed names, plus namespace checks. |
| `shell/test_adr008_registry_events.py` | Registry/event persistence, corruption, bounded records and concurrency. |

### Ported (86)

“Same path” means the named baseline file remains the named successor, with rewritten or consolidated tests.

| Baseline suite | Successor and inherited obligation |
| --- | --- |
| `black_box/test_reaper_black_box.py` | Same path + `integration/test_end_to_end.py`: periodic sweep, work exclusion and the shared direct/stdio idle policy; R2 separate bridge deadlines retired. |
| `core/test_authorization_explain_red.py` | Same path + `shell/test_http_routes.py`: `GET /operator/authorization/explain` reports the same profile decisions as list/call; projections use the same authorized view. |
| `core/test_capability_only_profiles.py` | Same path: canonical capabilities and per-raw-tool rules, retired profile aliases rejected (R1). |
| `core/test_catalog.py` | Same path: configured profiles only, complete MCP definitions and binding/name checks (R1, R3). |
| `core/test_config.py` | Same path + `shell/test_config_loader.py`: transport admission, YAML keys, static references and env errors. |
| `core/test_enforcement.py` | Same path: posture order, list/call decision matrix, explicit NONE and ceiling. |
| `core/test_env_field.py` | Same path: stdio environment, header expansion, defaults and invalid values. |
| `core/test_errors.py` | Same path + `test_contract_schemas.py`: symbolic codes and HTTP mapping, without old token codes (R1). |
| `core/test_family.py` | Same path: family precedence, raw identity, complete inventory and envelope validation. |
| `core/test_hard_cut_vocab.py` | Same path + `core/test_capability_only_profiles.py`: strict capabilities, no profile aliases. |
| `core/test_models.py` | Same path: runtime data shapes and strict config, grant binding replaces legacy identity (R1, R2). |
| `core/test_nested_gateway_contract.py` | `core/test_tool_prefix_contract.py`, `core/test_config.py`, `core/test_core_purity.py`: raw exclusion/prefix and import direction; special child builtin behavior retired (R3). |
| `core/test_tool_prefix_contract.py` | Same path: prefix composition, collisions, omission, raw exclusions and same-provider description references. |
| `integration/test_adr008_attachment_workflows.py` | Same path: shared real runtime, EOF, permission/ownership and handover. |
| `integration/test_audit_levels.py` | Same path: L1/L2/L3, safe correlations, independent outcomes and observer failures. |
| `integration/test_end_to_end.py` | Same path: real HTTP and stdio, profiles/docs, large results, renewal without replay, reload and unlinked CWD. |
| `integration/test_hot_reload.py` | Same path + `shell/test_reload.py`: atomic publication, notification, live rollback and audit changes. |
| `integration/test_mcp_auth_wire.py` | Same path: real TCP SDK routes, role separation and rejection before session creation. |
| `integration/test_mcp_session_recovery.py` | Same path: reconnect without replay, ambiguous loss effect counts, expiry/revocation, progress isolation and transport settlement. |
| `integration/test_token_mode_initialize.py` | Same path: unique grant binding/profile and hard deadline instead of token-mode selection (R1). |
| `repro/test_adr006_runtime_hardening_probes.py` | Same path + `shell/test_downstream_runtime_connection.py`: SDK authority, real stdio and healthy peer during recovery. |
| `repro/test_blockers.py` | Same path + `integration/test_end_to_end.py`: CLI help, config identity, audit storage, absent diagnostics and real runtime operation. |
| `repro/test_conn_v2_blackbox.py` | `integration/test_adr008_attachment_workflows.py`, `repro/test_hard_interrupt.py`, `shell/test_http_routes.py`, `shell/test_lockfile.py`: cold start, explicit listener, interruption and schemas; registration retired (R2). |
| `repro/test_connect_runtime_liveness.py` | Same path + `integration/test_end_to_end.py`: concurrent real cold attach, readiness and maintained stdio liveness. |
| `repro/test_connection_count_semantics.py` | `shell/test_http_routes.py`, `shell/test_adr008_status_cli.py`, `shell/test_cli_wiring.py`: live count vs connection rows vs attachment history, absence vs empty. |
| `repro/test_disconnect_cleanup.py` | `integration/test_end_to_end.py::test_session_churn_leaves_live_peer_callable_and_releases_all_slots`, `shell/test_connection_lifecycle.py`, `shell/test_notification_forwarding.py`: settlement, bounded registrations and notifications with standard sessions (R2). |
| `repro/test_gate_blocker_regressions.py` | `repro/test_startup_coord_liveness.py`, `shell/test_bridge_http.py`, `shell/test_http_client.py`, `shell/test_repo_local_ci_gate.py`: launch ownership, delivery evidence and real exit propagation. Old generic replay and source-text soak witnesses not gate authorities (R5, R6). |
| `repro/test_hard_interrupt.py` | Same path + `shell/test_connect_bridge_signals.py`: process/signal teardown and interrupted reads. |
| `repro/test_high.py` | Same path: empty identity, explicit NONE, concurrent audit; focused `core/test_core_purity.py` replaces mechanism checks (R7). |
| `repro/test_liveness.py` | `integration/test_end_to_end.py`, `repro/test_connect_runtime_liveness.py`, `shell/test_adr008_status_cli.py`: explicit/implicit runtime, stdio initialization and truthful observation. |
| `repro/test_loop4_remediation.py` | Same path + `shell/test_cli_wiring.py`: local profile query and CLI-to-runtime contract without aliases (R1, R3). |
| `repro/test_low.py` | Same path + `core/test_core_purity.py`: package/static guardrails and safe audit; retired machinery checks (R6, R7). |
| `repro/test_medium.py` | Same path: config/errors, audit time comparison and model defaults. |
| `repro/test_query_commands_remote_state.py` | Same path: explicit recovery followed by supported operator queries against a live gateway. |
| `repro/test_runtime_boundary_immutability.py` | Same path: detached nested config and connection snapshots; old explanatory boundaries retired (R6). |
| `repro/test_seam_convergence_proof.py` | `integration/test_end_to_end.py::test_discovery_precedes_warming_admission_and_bridge_converges`, `shell/test_mcp_readiness_gate.py`, `shell/test_downstream_recovery.py`: discovery before readiness, truthful degradation, full enumeration and recovery without redundant replay. Old early registration is retired (R2, R6). |
| `repro/test_startup_coord_liveness.py` | Same path: launch authority, concurrent follower, stale discovery, exact PID and unlinked CWD. |
| `repro/test_tool_prefix_blackbox.py` | Same path: real raw/exposed routing, conflicts and name validation; R3 reservations retired. |
| `shell/test_adr008_connect_survival.py` | Same path: attachment labels, request-scoped recovery and handshake reset. |
| `shell/test_adr008_docs_parity.py` | Same path + `shell/test_adr008_status_cli.py`, `integration/test_adr008_attachment_workflows.py`: passive commands, local recovery and client-neutral attachment behavior instead of prose checks. |
| `shell/test_adr008_doctor_cli.py` | Same path: passive observations, corrupt registry/discovery and no recovery without authority. |
| `shell/test_adr008_recover_decision_behavior_red.py` | Same path: recovery parser/boundary and invalid/stale discovery decisions. |
| `shell/test_adr008_status_cli.py` | Same path: passive and explicit probe behavior, attachments and missing/corrupt distinctions. |
| `shell/test_adr009_contract_red.py` | Same path + `shell/test_connect_recovery_red.py`, `shell/test_bridge_http.py`: fail-closed unsettled calls, business responses and notification behavior instead of method/status-based replay. |
| `shell/test_audit.py` | Same path: sink lifecycle, bounded history and timestamp/query behavior. |
| `shell/test_audit_paginated_query_red.py` | Same path + `shell/test_http_routes.py`: bounded pagination and deterministic continuation. |
| `shell/test_bearer_token.py` | Same path: Bearer constraints plus real private file, role, session and credential isolation checks. |
| `shell/test_bridge_http.py` | Same path: wire framing, deadlines, cancellation, authoritative warming and non-replay. |
| `shell/test_call_metadata.py` | Same path + `shell/test_upstream.py`, `integration/test_audit_levels.py`: wire argument passthrough and separate protocol/audit correlation; no injection (R4). |
| `shell/test_cli_wiring.py` | Same path: public commands/options, real operator reads and retired options. |
| `shell/test_config_loader.py` | Same path: YAML/errors/env through the real loader; no default-profile plumbing. |
| `shell/test_connect_bridge_readiness_contract_freeze.py` | Same path: initialize-first admission, duplex SDK traffic, cancellation, framing and large results. |
| `shell/test_connect_bridge_readiness_gaps_red.py` | Same path: bounded admission and failed-handshake fencing. |
| `shell/test_connect_bridge_signals.py` | Same path: repeated stop signals and partial stdin frame teardown. |
| `shell/test_connect_cmd.py` | Same path + `repro/test_startup_coord_liveness.py`: independent authorities, interruption and explicit remote bypass. |
| `shell/test_connect_recovery_red.py` | Same path: no replay or stale cancel retargeting after epoch loss. |
| `shell/test_connection_lifecycle.py` | Same path: idempotent cleanup and settlement of work. |
| `shell/test_connection_reaper.py` | Same path + `integration/test_end_to_end.py`: orphan, activity, idle and dispatch conservation. |
| `shell/test_downstream.py` | Same path + `shell/test_downstream_runtime_connection.py`: startup, reuse, enumeration and lease management, atomic failure. |
| `shell/test_downstream_recovery.py` | Same path + `integration/test_mcp_session_recovery.py`: real responses, schema pinning, refresh, causal recovery. |
| `shell/test_downstream_runtime_connection.py` | Same path: SDK transport/headers, hung-provider isolation and receive-loop liveness. |
| `shell/test_gateway.py` | Same path + `integration/test_end_to_end.py`: live lifecycle, authorized projection, readiness, cleanup and conflicts (R1–R3). |
| `shell/test_gateway_lifecycle_authority.py` | Same path: status facts derived from actual lifecycle, not discovery. |
| `shell/test_hard_cut_shared_surfaces.py` | Same path + `test_contract_schemas.py`: verified profile wire/audit identity and shipped catalog, legacy aliases retired. |
| `shell/test_http_auth.py` | Same path + `integration/test_mcp_auth_wire.py`: active grant and role checks applied before admission. |
| `shell/test_http_client.py` | Same path: direct gateway URL validation (HTTPS or literal loopback HTTP). Generic retry and `HTTP_CONNECT_ERROR` / `HTTP_INVALID_URL` assertions are retired (R5); attempt classification, credential handling and non-replay remain covered by `shell/test_bridge_http.py` and the real loopback proofs in `integration/test_end_to_end.py`. |
| `shell/test_http_routes.py` | Same path: operator/status/audit schemas, real health and projection views, and mounted authorization explanation. |
| `shell/test_idle_shutdown.py` | Same path + `integration/test_end_to_end.py`: arm/disarm process idle and protect work. |
| `shell/test_list_tools_metadata.py` | Same path + `core/test_catalog.py`: retain definition metadata and optional fields. |
| `shell/test_lockfile.py` | Same path: atomic publication, owner-only cleanup, permissions and invalid record rejection. |
| `shell/test_mcp_admission_contract_freeze.py` | Same path (schema and producer tests) + `shell/test_surface_contract.py`, `shell/test_bridge_http.py`: real warming and attempt evidence. Two obsolete `/connect` prose checks were removed (R2, R6); both remaining behavioral checks run in the unfiltered suite. |
| `shell/test_mcp_readiness_gate.py` | Same path + `shell/test_surface_contract.py`: warming, degraded and ready paths and startup failure cleanup. |
| `shell/test_merge_instructions.py` | Same path + `shell/test_surface_contract.py`: passthrough/replacement/suppression as authorized revisioned resources, not ordering or merge (R3). |
| `shell/test_nested_gateway_runtime.py` | `repro/test_tool_prefix_blackbox.py`, `core/test_tool_prefix_contract.py`, `shell/test_notification_forwarding.py`: ordinary child tool filtering/routing, conflicts and refresh. Builtin-only policy retired (R3). |
| `shell/test_notification_forwarding.py` | Same path + `integration/test_mcp_session_recovery.py`: refresh ordering, gaps, and separate authorized tool/resource notifications. |
| `shell/test_operator_remote_diagnostics_red.py` | Same path + `shell/test_http_routes.py`: operator role and real probe/client response states. |
| `shell/test_query_commands_remote_state.py` | Same path: explicit remote transport, discovery bypass and absence/failure distinction. |
| `shell/test_reload.py` | Same path + `integration/test_hot_reload.py`: full rollback proven by calls, state reuse and content-based detection. |
| `shell/test_repo_local_ci_gate.py` | Same path: real schema expected-red with clean recovery; wording/history checks retired (R3, R6). |
| `shell/test_serve_cmd.py` | Same path + `integration/test_adr008_attachment_workflows.py`: startup authority, version handover and failure cleanup. |
| `shell/test_shared_surface_runtime_hard_cut.py` | Same path + `integration/test_mcp_auth_wire.py`: metadata confers no auth; verified grants drive current wire surfaces (R1, R4). |
| `shell/test_status_truth_verification.py` | Same path + `shell/test_http_routes.py`: distinct discovery/readiness and live session facts. |
| `shell/test_stop_cmd.py` | Same path + `integration/test_adr008_attachment_workflows.py`: ownership and timeout without destructive cleanup. |
| `shell/test_surface_contract.py` | Same path + `shell/test_merge_instructions.py`: no builtin or operator tools, current resources, real admission/schema and config, not legacy instruction merge or source vocabulary (R3, R6). |
| `shell/test_upstream.py` | Same path + `shell/test_gateway.py`, `shell/test_http_routes.py`, `integration/test_mcp_auth_wire.py`: preserved tool/error/metadata semantics, authorization and operator split. Not deleted; old aggregate suite replaced. |
| `test_contract_schemas.py` | Same path: exact error catalog and live warming producer/consumer, retired wire schemas removed (R1, R3, R4). |

### Retired (4)

| Baseline suite | Ledger reason / replacement |
| --- | --- |
| `core/test_token.py` | R1: CapabilityToken format, signature, rotation and old initialization no longer exist. Grant behavior has its own successors in `shell/test_bearer_token.py` and `integration/test_mcp_auth_wire.py`. |
| `integration/test_open_mode.py` | R1/R2: open/default-profile binding and old `start` contract retired. `integration/test_end_to_end.py` and `shell/test_cli_wiring.py` cover selected profiles, stdio and HTTP under the grant model. |
| `shell/test_builtin_tools.py` | R3: provider/profile builtin tool payloads and registrations retired. `shell/test_surface_contract.py`, `shell/test_http_routes.py` and `shell/test_cli_wiring.py` cover the role split and replacement surfaces. |
| **Repo root** `test_bounded_503.py` | R1/R2/R6: removed stale standalone proof that imported retired `AuthMode` and broke bare pytest collection (historical references remain in plan evidence). Superseded by `shell/test_http_client.py` + `shell/test_bridge_http.py` + `shell/test_mcp_admission_contract_freeze.py` and the mounted warming transition in `shell/test_surface_contract.py`. |

### Supporting baseline files (14; not counted above)

| Baseline support file(s) | Disposition |
| --- | --- |
| `black_box/__init__.py`, `repro/__init__.py`, `repro/conftest.py` | Retained package/runner support. |
| `fixtures/fastmcp_stdio_server.py` | Ported in place to official SDK behavior (R6); used by real process integration suites. |
| `fixtures/mcp_initialize_hang_server.py`, `fixtures/mcp_tools_list_hang_server.py` | Retained hang fixtures; `shell/test_downstream_runtime_connection.py` exercises healthy-peer isolation. |
| `repro/issue_adr006_black_box_ambiguous_fail_closed.py` | Retired (R6): the manual shim raised after the SDK received the reply. Superseded by automated wire lost-reply coverage in `integration/test_mcp_session_recovery.py` and `shell/test_downstream_recovery.py`, with complementary SDK and recovery lifecycle coverage in `repro/test_adr006_runtime_hardening_probes.py`. |
| `repro/issue_adr006_black_box_exhausted_recovery.py`, `repro/issue_adr006_black_box_healthy_path.py`, `repro/issue_adr006_black_box_recovery_transparency.py` | Ported in place as manual repros; automated equivalents in `repro/test_adr006_runtime_hardening_probes.py`, `shell/test_downstream_recovery.py` and `integration/test_mcp_session_recovery.py`. |
| `repro/runtime_snapshot.py`, `repro/spec_verify_structural_collapse_liveness.py` | Retired internal snapshots/proofs (R2/R6). Runtime behavior in `shell/test_gateway_lifecycle_authority.py`, `repro/test_startup_coord_liveness.py`, `integration/test_end_to_end.py`. |
| `repro/runtime_snapshot_minimal.yaml` | Retained historical fixture file, not a 0.3.0 config example; use `tela.yaml.example` for current admission. |
| `repro/soak_cold_start.sh` | Retained manual soak, not run by this delivery; `repro/test_connect_runtime_liveness.py` verifies bounded real concurrent cold attach. |

The matrix maps source-suite inheritance, not proof that every 0.2.0 fixture or synthetic mutation still runs. Clean-wheel cutover/rollback and the separate Pi live-host acceptance are not established by these checks.

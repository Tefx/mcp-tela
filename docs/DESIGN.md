# Tela 0.3.0 design

Tela owns server capabilities, grants, authorization, execution and operational truth. Clients own discovery and model declarations. The [target contract](TELA-0.3-CONTRACT.md) sets guarantees; [Interfaces](INTERFACES.md) documents the gateway boundary.

## Runtime and trust boundaries

- **Core is pure.** `core/config.py`, `models.py`, `catalog.py` and `enforcement.py` own validation, structured tool facts and the shared authorization decision. Shell decodes YAML, reads credential files and provides clocks, transport results and inventories. External invariants are explicit checks that survive optimized Python; no Invar/Guard or replacement waiver framework.
- **One authority at publication.** The Shell gateway and downstream registry publish admitted config, complete enumerations, authorized tool and resource projections and real handles coherently. Prefixes, classification and provider documentation are projections, not alternate routing or session authorities. Raw exclusions are applied before exposure. A visible tool keeps a binding identity; a stale name must not silently acquire a different target or contract.
- **Grants are independent of catalogs.** The HTTP boundary binds an MCP session to verified grant identity, subject, audience and profile. Session operations, actual dispatch and protected streams check validity; invalidation is not rolled back by config publication. The operator role describes policy/runtime and cannot execute as data. Client-local credentials, explicit remote credentials and launch authority are distinct paths.
- **Discovery is not readiness.** `serve` hosts loopback HTTP and publishes secret-free process discovery; `connect` attaches by stdio using standard MCP admission. Local startup is coordinated; version replacement and stop verify the process owner. One local client attachment belongs to a `connect` process across handshakes. The registry is client-neutral history, not admission or live session count. Host EOF records `host_transport_closed`; passive commands do not create state. Online observation does not cold-start; `doctor --recover` is explicitly local.
- **Four lifetimes are separate.** Grant expiry/revocation fences protected delivery. Session reaping handles orphan registrations or explicit session idle TTL and skips in-flight work. Process idle exit is separately controlled by `--idle-timeout`. Attachments are history, not liveness markers. Default `native_idle_ttl_seconds: 0` disables idle session eviction, not orphan cleanup or grant expiry.

## Convergence and notifications

The gateway can be warming before downstream convergence. Initial connection failure can yield degraded service (even with no available tools); invalid configuration or publication conflicts fail startup. Terminal failure and shutdown fence MCP admission before asynchronous teardown can yield; the listener may still respond, but cannot return a warming retry signal. Reload is atomic: an unavailable added/replacement provider or failed publication rejects the candidate, including proposed removals. Keep previously callable targets; an unchanged unavailable provider need not block unrelated changes. A loss in committed inventory is degradation, not an empty enumeration. Compare config contents rather than relying on increasing mtime.

The opener task owns each downstream SDK context and its exit. Reuse unaffected connections; a dispatched call retains its original lease and output contract. Discard observations from retired handles or older refreshes, while allowing legitimate events on reused handles. Receive callbacks schedule refresh outside the receive loop. Publish authorized list changes separately for tools and documents. A failed notification is not success: end the session or invalidate and rediscover at a controlled consumer, not via a replay queue.

## Transport and settlement

Use public APIs from the official `mcp` SDK for stdio, Streamable HTTP and legacy downstream SSE. Recovery creates an endpoint for future requests; it does not retarget an uncertain in-flight call. Resubmission requires proof that the **original** attempt did not dispatch, the same target and contract, renewed admission, completed handshake where needed, a bounded recovery budget and no cancellation. A local pre-dispatch failure or an authenticated, attempt-correlated warming rejection can provide proof; HTTP status or human prose alone cannot. The stdio bridge repeats only `initialize` on that warming evidence, with a single 10.0-second monotonic deadline covering polling and I/O and pauses capped at 0.25 seconds. It never copies a business POST into a recovered session. `--max-recovery-attempts` caps attempts after loss independently of the handshake deadline; the completed handshake resets the counter. `http_client` validates gateway URLs only: there is no generic request retry subsystem or `HTTP_CONNECT_ERROR` / `HTTP_INVALID_URL` result contract. Request and progress IDs are scoped by originating session and request, including when a downstream is shared.

| Evidence | Settlement |
| --- | --- |
| Original operation proved not dispatched | `NOT_SENT` (`not_sent`) |
| Dispatched or dispatch cannot be ruled out, no matching reply | `SENT_UNKNOWN` (`sent_unknown`); never replay on this evidence |
| Matching successful MCP result | `returned_success`, preserving content and structured output |
| Matching MCP result with `isError: true` | `returned_business_error`; not a transport failure |
| Matching JSON-RPC error or rejected reply contract | Protocol failure, not a business result or proof of non-dispatch |

Downstream POST redirects (3xx redirects, including 307/308) are rejected without following `Location`; configure `url` as the canonical final MCP endpoint. A rejected redirect does not prove the remote operation was not executed. For Streamable HTTP, Tela correlates the observed 404 POST with the SDK error for the original request to distinguish transport/session loss from an actual provider JSON-RPC error; neither an original nor a recovery 404 authorizes replay. A status alone does not establish that the whole transport died.

**Architect Option 2 — Streamable HTTP SDK TaskGroup boundary.** With official `mcp` 1.30.0, a failed POST can terminate the SDK's shared TaskGroup, so a sibling Streamable HTTP response may no longer be deliverable. Tela does not actively cancel an initialized shared owner on a redirect; it keeps leases through settlement and collects replies the SDK can still deliver. Do not claim a successful drain after SDK termination. Settle dispatched work without a matching reply as `sent_unknown`, and non-dispatched or returned work according to its own evidence. No synthetic acceptance, following redirects or replay. This exclusion does not extend to legacy SSE, where the reader can still deliver replies after the writer fails.

Audit is an observer: gateway call identity joins the original attempt facts from the client→gateway and gateway→provider hops. L1 records facts, L2 adds parameter hashes, L3 adds success-only redacted shape diagnostics. Protocol trace correlation is untrusted and hashed; business arguments are neither credential authority nor trace authority. Audit persistence failure is visible independently and cannot undo or repeat an effect.

## Independent Pi delivery

The S3 design is separately delivered under `clients/pi/`, excluded from the Tela Python wheel. Its first target is **Pi 1.10.0 via stdio**, using the normal `tela connect` path. The gateway has no Pi-specific authority.

- `s3_pi_core`: use public host MCP registry and Code Mode mechanisms for lightweight reachable search, bounded schema inspection and continuation, indirect execution through host permission/cancellation, and output projection that preserves errors, partial status and continuation. Do not render or inject full definitions merely to search. Host-normalized definitions are not original wire definitions.
- `s3_pi_surface`: explicit declaration/release manages only extension-added native choices and preserves direct choices and history; release is not revocation. Reconcile refreshes, availability and grant changes; fail closed where public host hooks cannot guarantee policy or refresh ordering.

These are delivery boundaries, not proof from the Python checkout that a particular Pi host has passed live transcript, refresh or large-result acceptance. Direct Pi HTTP is not claimed. Standard direct MCP HTTP is a gateway surface independent of S3.

## Non-goals

No gateway search, declaration/activation, model budgeting, sanitizer, delayed-schema protocol, universal tool proxy, OAuth platform, shadow catalog, second Pi MCP stack, bespoke schema engine, vendor-private patch, or provider-specific policy in shared mechanisms. See the [explicit retirement ledger](CONFIRMED-SURFACE-CONTRACT.md#retirement-ledger) for incompatible old surfaces.

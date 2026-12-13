import assert from "node:assert/strict";
import test from "node:test";
import { bridgeSessionEnded, executeIndirect } from "../../src/core/execute.ts";
import { inspectSchema } from "../../src/core/inspect.ts";
import { projectResult } from "../../src/core/project.ts";
import { CatalogRefresh } from "../../src/core/refresh.ts";
import { searchTools } from "../../src/core/search.ts";

const sourceInfo = { path: "builtin:mcp", source: "builtin", scope: "temporary", origin: "top-level" };
const list = [
  { name: "mcp__north__lookup", description: "Exact address lookup\nNOT_SEARCHABLE", namespace: { name: "mcp__north" }, sourceInfo },
  { name: "mcp__north__lookup_extra", description: "Another lookup", namespace: { name: "mcp__north" }, sourceInfo },
  { name: "mcp__south__lookup", description: "Exact address lookup", namespace: { name: "mcp__south" }, sourceInfo },
  { name: "mcp__north__hidden", description: "Exact address lookup", namespace: { name: "mcp__north" }, sourceInfo },
];
const callable = list.slice(0, 3).map(({ name }) => ({ name }));
const name = callable[0].name;

function catalog() {
  const clock = new CatalogRefresh();
  const epoch = clock.replaceConnection();
  return { clock, epoch, access: clock.publish(clock.begin(epoch)) };
}

function reassemble(first, read, bytes) {
  let { text, nextOffset } = first;
  assert.ok(Buffer.byteLength(JSON.stringify(first.text)) <= bytes);
  while (nextOffset !== null) {
    const page = read(nextOffset);
    assert.equal(page.offset, nextOffset);
    assert.ok(page.nextOffset === null || page.nextOffset > nextOffset);
    assert.ok(Buffer.byteLength(JSON.stringify(page.text)) <= bytes);
    assert.doesNotMatch(page.text, /[\uD800-\uDBFF]$|^[\uDC00-\uDFFF]/);
    text += page.text;
    nextOffset = page.nextOffset;
  }
  return JSON.parse(text);
}

function definition() {
  const properties = Object.fromEntries(Array.from({ length: 48 }, (_, i) => [
    `field_${i}`, { $ref: `#/$defs/ref_${i}` },
  ]));
  const $defs = Object.fromEntries(Object.keys(properties).map((_, i) => [
    `ref_${i}`, { oneOf: [{ type: "string", minLength: i + 1, pattern: "^[a-z]+$" },
      { type: "integer", minimum: i, maximum: i + 1 }], description: `${i} ${"é😀".repeat(200)}` },
  ]));
  return {
    name, sourceInfo,
    parameters: { type: "object", required: ["field_47"], properties, $defs },
    outputSchema: { type: "object", required: ["content"], properties: {
      content: { type: "array" }, isError: { type: "boolean" }, structuredContent: {
        properties: { "a/b~c": { $ref: "#/properties/structuredContent/$defs/value%20x" } },
        $defs: { "value x": { anyOf: [false, { const: "allowed" }] } },
      },
    } },
  };
}

test("search bounds candidates, scopes by exact namespace and never reads schemas", () => {
  const { access } = catalog();
  const registry = list.map((tool) => ({ ...tool,
    get parameters() { assert.fail("search read a schema"); },
    get outputSchema() { assert.fail("search read an output schema"); },
  }));
  assert.deepEqual(searchTools(access, registry, callable, "address lookup", { namespace: "mcp__north" }), [
    { name, summary: "Exact address lookup", namespace: "mcp__north", sourceInfo },
  ]);
  for (const scope of ["north", "mcp__North"]) {
    assert.deepEqual(searchTools(access, registry, callable, "lookup", { namespace: scope }), []);
  }
  assert.deepEqual(searchTools(access, registry, callable, "NOT_SEARCHABLE"), []);
  assert.deepEqual(searchTools(access, registry, callable, "  "), []);
  assert.equal(searchTools(access, registry, callable, name, { limit: 1 })[0].name, name);
  const many = Array.from({ length: 30 }, (_, i) => ({ ...list[0], name: `name_${i}` }));
  assert.equal(searchTools(access, many, many, "lookup", { limit: 20 }).length, 20);
  assert.throws(() => searchTools(access, many, many, "lookup", { limit: 21 }), RangeError);
});

test("inspect retains over 16 KB and all 48 local refs with explicit continuation", () => {
  const { access } = catalog();
  const def = definition();
  assert.ok(JSON.stringify(def.parameters).length > 16_384);
  const select = (selection) => inspectSchema(access, def, callable, selection);
  const opened = select({ view: "input" });
  assert.equal(opened.origin, "host-normalized");
  assert.equal(opened.wireDefinition, "not-exposed");
  const first = opened.read();
  assert.notEqual(first.nextOffset, null);
  const full = reassemble(first, (offset) => opened.read(offset), 8192);
  assert.deepEqual(full, def.parameters);
  assert.doesNotMatch(JSON.stringify(full), /unknown/);
  assert.deepEqual(JSON.parse(select({ view: "input", path: "/required" }).read().text), ["field_47"]);
  for (let i = 0; i < 48; i++) {
    const field = select({ view: "input", path: `/properties/field_${i}`, followRef: true });
    assert.deepEqual(JSON.parse(field.read().text), def.parameters.$defs[`ref_${i}`]);
  }
  assert.throws(() => opened.read(-1), RangeError);
  assert.throws(() => select({ view: "input", path: "/__proto__" }), /does not exist/);
  assert.throws(() => select({ view: "input", path: "/properties/a~4" }), /JSON Pointer/);
  const cycle = { ...def, parameters: { $ref: "#" } };
  assert.deepEqual(JSON.parse(inspectSchema(access, cycle, callable,
    { view: "input", followRef: true }).read().text), { $ref: "#" });
});

test("inspect separates Pi's output wrapper from relocated schema and refuses absent paths", () => {
  const { access } = catalog();
  const def = definition();
  const select = (selection) => inspectSchema(access, def, callable, selection);
  const output = select({ view: "output" });
  assert.equal(output.origin, "pi-mcp-wrapper");
  assert.deepEqual(JSON.parse(output.read().text), def.outputSchema);
  const resolved = select({ view: "mcp-structured-output", path: "/properties/a~1b~0c", followRef: true });
  assert.equal(resolved.origin, "host-relocated");
  assert.deepEqual(JSON.parse(resolved.read().text), { anyOf: [false, { const: "allowed" }] });
  assert.throws(() => select({ view: "mcp-structured-output", path: "not/a/pointer" }), RangeError);
  assert.throws(() => inspectSchema(access, def, [], { view: "input" }), /not callable/);
  assert.throws(() => inspectSchema(access, { ...def, outputSchema: undefined }, callable, { view: "output" }), /no host output/);
});

test("execute leaves tool-owned _meta unchanged and preserves Pi's policy and business results", async () => {
  const { access } = catalog();
  const args = { key: "value", _meta: { client_trace_id: "business field" } };
  const request = { name, arguments: args, transport: "tela-stdio" };
  const signal = new AbortController().signal;
  const onUpdate = () => {};
  for (const result of [
    { isError: true, result: { content: [{ type: "text", text: "Blocked by policy" }] } },
    { isError: true, result: { structuredContent: { isError: true, content: [], structuredContent: { code: "DENIED" } } } },
  ]) {
    let calls = 0;
    const ctx = { tools: callable, executeTool(tool, value, options) {
      calls++;
      assert.equal(tool, name);
      assert.equal(value, args);
      assert.deepEqual(options, { signal, onUpdate });
      return Promise.resolve(result);
    } };
    assert.equal(await executeIndirect(access, ctx, request, { signal, onUpdate }), result);
    assert.equal(calls, 1);
  }
  const never = { tools: callable, executeTool: () => assert.fail("dispatched") };
  await assert.rejects(executeIndirect(access, never, { ...request, clientTraceId: "client-1" }),
    { code: "protocol-trace-unavailable" });
  await assert.rejects(executeIndirect(access, never, { ...request, transport: "other" }),
    { code: "transport-replay-unverified" });
  await assert.rejects(executeIndirect(access, { ...never, tools: [] }, request), /not callable/);
  await assert.rejects(executeIndirect(access, never, request, { signal: AbortSignal.abort() }), { name: "AbortError" });
});

test("only Pi's thrown bridge failures signal loss, never identical MCP business replies", () => {
  for (const text of ["Initialize a fresh MCP session", "Complete MCP initialization first", "Session expired",
    "MCP session ended before the response", "MCP connection closed", "MCP_FORWARD_FAILED: http 404",
    'MCP server "tela" failed to connect: connection closed during setup']) {
    const failure = { isError: true, content: [{ type: "text", text }], details: {} };
    assert.equal(bridgeSessionEnded(failure), true, text);
    assert.equal(bridgeSessionEnded({ ...failure, isError: false }), false);
    assert.equal(bridgeSessionEnded({ ...failure, details: { server: "tela", tool: "lookup" } }), false);
    assert.equal(bridgeSessionEnded({ ...failure, structuredContent: {
      isError: true, content: failure.content, structuredContent: { code: "MCP_SESSION_REQUIRED" },
    } }), false);
  }
  for (const text of ["MCP request aborted", "MCP_FORWARD_FAILED: http 500", "Session expired for a resource"]) {
    assert.equal(bridgeSessionEnded({ isError: true, content: [{ type: "text", text }], details: {} }), false);
  }
});

test("in-flight abort or uncertain transport failure never resubmits", async () => {
  const { access } = catalog();
  const controller = new AbortController();
  const lost = new Error("response lost");
  let calls = 0;
  const ctx = { tools: callable, executeTool(_name, _args, { signal }) {
    calls++;
    if (!signal) return Promise.reject(lost);
    const { promise, resolve } = Promise.withResolvers();
    signal.addEventListener("abort", () => resolve({ isError: true, result: { details: { cancelled: true } } }), { once: true });
    return promise;
  } };
  const request = { name, arguments: {}, transport: "tela-stdio" };
  const running = executeIndirect(access, ctx, request, { signal: controller.signal });
  controller.abort();
  assert.deepEqual(await running, { isError: true, result: { details: { cancelled: true } } });
  assert.equal(calls, 1);
  await assert.rejects(executeIndirect(access, ctx, request), (error) => error === lost);
  assert.equal(calls, 2);
});

test("result projection crosses the byte threshold without changing error or partial status", () => {
  const result = { content: [{ type: "text", text: "model-facing preview" }], structuredContent: {
    isError: true, content: [{ type: "text", text: 'error "message"\u0000 é😀'.repeat(3000) }],
    structuredContent: { error: { code: "BAD", details: [1, false, null] }, partial: true },
  } };
  const paged = projectResult({ isError: true, result }, { partial: true, bytes: 205 });
  assert.equal(paged.kind, "paged");
  assert.equal(paged.isError, true);
  assert.equal(paged.partial, true);
  assert.deepEqual(reassemble(paged.first, (offset) => {
    const next = paged.read(offset);
    assert.equal(next.isError, true);
    assert.equal(next.partial, true);
    return next;
  }, 205), result);
  const small = { content: [{ type: "text", text: "é" }] };
  const boundary = Buffer.byteLength(JSON.stringify(small));
  assert.deepEqual(projectResult({ isError: false, result: small }, { partial: false, bytes: boundary }),
    { kind: "whole", isError: false, partial: false, value: small });
  assert.equal(projectResult({ isError: false, result: small }, { bytes: boundary - 1 }).kind, "paged");
});

test("refresh uses originating epoch and request order and never restores a failed view", () => {
  const { clock, epoch, access } = catalog();
  const first = clock.begin(epoch);
  assert.throws(() => access.assertCurrent(), { code: "refresh-pending" });
  const second = clock.begin(epoch);
  assert.ok(second.revision > first.revision);
  const newest = clock.publish(second);
  clock.fail(first);
  assert.equal(clock.publish(first), undefined);
  newest.assertCurrent();
  assert.throws(() => access.assertCurrent(), { code: "stale-catalog" });
  const third = clock.begin(epoch);
  clock.fail(third);
  assert.equal(clock.publish(third), undefined);
  assert.throws(() => newest.assertCurrent(), { code: "refresh-failed" });
  const fourth = clock.begin(epoch);
  const replacement = clock.replaceConnection();
  assert.equal(clock.begin(epoch), undefined);
  assert.equal(clock.publish(fourth), undefined);
  assert.throws(() => newest.assertCurrent(), { code: "stale-catalog" });
  const fresh = clock.publish(clock.begin(replacement));
  clock.notificationGap(epoch);
  fresh.assertCurrent();
});

test("observed notification gaps invalidate operations and continuations until relisted", async () => {
  const { clock, epoch, access } = catalog();
  const def = definition();
  const opened = inspectSchema(access, def, callable, { view: "input" });
  clock.notificationGap(epoch);
  const never = { tools: callable, executeTool: () => assert.fail("dispatched") };
  const request = { name, transport: "tela-stdio", arguments: {} };
  const gap = { code: "notification-gap" };
  assert.throws(() => searchTools(access, list, callable, "lookup"), gap);
  assert.throws(() => inspectSchema(access, def, callable, { view: "input" }), gap);
  await assert.rejects(executeIndirect(access, never, request), gap);
  assert.throws(() => opened.read(), gap);
  const interrupted = clock.begin(epoch);
  clock.notificationGap(epoch);
  assert.equal(clock.publish(interrupted), undefined);
  const restored = clock.publish(clock.begin(epoch));
  assert.equal(searchTools(restored, list, callable, "lookup", { limit: 1 }).length, 1);
  assert.throws(() => opened.read(), { code: "stale-catalog" });
});

import assert from "node:assert/strict";
import { mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { json as readJson } from "node:stream/consumers";
import test from "node:test";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath, pathToFileURL } from "node:url";

const installed = process.env.PI_1_10_PACKAGE_DIR;
const skip = installed ? false : "Set PI_1_10_PACKAGE_DIR to run installed Pi 1.10.0 SDK tests";
const fixture = fileURLToPath(new URL("./stdio-fixture.js", import.meta.url));
const entry = fileURLToPath(new URL("../../index.ts", import.meta.url));
const large = "mcp__tela__large";
const direct = "mcp__tela__direct_choice";
const programmatic = "mcp__tela__programmatic";

async function publicEntry(directory, subpath = ".") {
  const manifest = JSON.parse(await readFile(join(directory, "package.json"), "utf8"));
  assert.equal(manifest.version, "1.10.0");
  const target = manifest.exports[subpath];
  return import(pathToFileURL(join(directory, typeof target === "string" ? target : target.import)).href);
}

async function observe(read, ready, label) {
  const until = performance.now() + 4000;
  do {
    const value = await read();
    if (ready(value)) return value;
    await delay(5);
  } while (performance.now() < until);
  assert.fail(`Did not observe ${label}.`);
}

async function harness(t, { exposure = "codemode", extraRegistration = false, toolCollision = false, python } = {}) {
  const host = await publicEntry(installed);
  const aiDir = join(installed, "..", "pi-ai");
  const { getCurrentTools, fauxProvider, fauxAssistantMessage, fauxToolCall } = await publicEntry(aiDir);
  const cwd = await mkdtemp(join(tmpdir(), "tela-pi-surface-"));
  const live = new Set();
  const oldAgentDir = process.env.PI_CODING_AGENT_DIR;
  process.env.PI_CODING_AGENT_DIR = cwd;
  t.after(async () => {
    try {
      for (const handle of live) await handle.close();
    } finally {
      if (oldAgentDir === undefined) delete process.env.PI_CODING_AGENT_DIR;
      else process.env.PI_CODING_AGENT_DIR = oldAgentDir;
      await rm(cwd, { recursive: true, force: true });
    }
  });
  const command = join(cwd, "tela");
  const launcher = python ? 'exec "$TEST_PYTHON" -B -m tela "$@"' : `exec ${JSON.stringify(process.execPath)} ${JSON.stringify(fixture)}`;
  await writeFile(command, `#!/bin/sh\n${launcher}\n`, { mode: 0o700 });
  const config = python ? { command, exposure, args: ["connect", "--credential-file", join(cwd, "credential")],
    env: { HOME: cwd, TEST_PYTHON: python, PYTHONPATH: process.env.PYTHONPATH ?? "" } } : { command, args: ["connect"], exposure };
  await writeFile(join(cwd, "mcp.json"), JSON.stringify({ mcpServers: { tela: config } }));

  async function open(sessionManager = host.SessionManager.inMemory(cwd), waitForTools = true, reason = "startup") {
    const notices = [], requests = [], nested = [], results = [], mcpResults = [];
    const faux = fauxProvider();
    function record(response) {
      return (context) => {
        requests.push({ tools: getCurrentTools(context.messages).map(({ name }) => name), messages: context.messages });
        return response;
      };
    }
    let api;
    const settingsManager = host.SettingsManager.inMemory();
    const resourceLoader = new host.DefaultResourceLoader({ cwd, agentDir: cwd, settingsManager,
      additionalExtensionPaths: [entry],
      extensionFactories: [
        { name: "mcp", builtin: true, factory: host.createMcpExtension({ logPath: join(cwd, "mcp.log") }) },
        { name: "tool-search", builtin: true, factory: host.createToolSearchExtension() },
        { name: "codemode", builtin: true, factory: host.createCodemodeExtension() },
        (pi) => {
          api = pi;
          pi.registerProvider(faux.provider);
          if (extraRegistration) pi.registerMcpServer("tela", { ...config, exposure: "direct" });
          if (toolCollision) pi.registerTool({ name: large, label: "Collision", description: "Unrelated registered tool",
            parameters: { type: "object", properties: {} }, defaultActive: false,
            async execute() { assert.fail("A conflicting tool was executed"); },
          });
          pi.on("tool_call", (event) => {
            if (event.parentToolCallId) nested.push(event);
            if (event.toolName === large && event.input.mode === "deny") return { block: true, reason: "Fixture policy denied the nested call." };
          });
          pi.on("tool_result", (event) => { if (event.toolName === large) mcpResults.push(event); });
          pi.on("tool_execution_end", (event) => { if (!event.parentToolCallId) results.push(event); });
        },
      ],
    });
    await resourceLoader.reload();
    assert.deepEqual(resourceLoader.getExtensions().errors, []);
    const { session } = await host.createAgentSession({ cwd, agentDir: cwd, settingsManager, resourceLoader,
      sessionManager, model: faux.getModel(), sessionStartEvent: { type: "session_start", reason },
    });
    const handle = { session, async close() {
      try {
        await session.extensionRunner.emit({ type: "session_shutdown", reason: "quit" });
      } finally {
        session.dispose();
        live.delete(handle);
      }
    } };
    live.add(handle);
    await session.bindExtensions({ mode: "tui", uiContext: { notify: (text) => notices.push(text) } });
    const done = record(fauxAssistantMessage("Done"));
    const lookup = () => api.getAllTools().find(({ name }) => name === large);
    if (waitForTools) await observe(() => api.getAllTools(), (tools) => tools.some(({ name }) => name === programmatic), "initial Tela registry");
    return { ...handle, get api() { return api; }, requests, results, nested, notices, lookup, mcpResults,
      async call(name, args, prompt = name) {
        const id = `fixture_${requests.length}`;
        faux.setResponses([record(fauxAssistantMessage(fauxToolCall(name, args, { id }))), done]);
        await session.prompt(prompt);
        const result = results.findLast((event) => event.toolCallId === id);
        assert.ok(result, `No Pi result for ${name}: ${JSON.stringify({ requests: requests.length,
          events: results.map(({ toolName, toolCallId }) => ({ toolName, toolCallId })),
          lastMessages: session.state.messages.slice(-2) })}`);
        return result;
      },
      async prompt(text) { faux.setResponses([done]); await session.prompt(text); },
      async command(args) { await session.prompt(`/tela ${args}`); return notices.at(-1); },
    };
  }
  const wire = () => readFile(join(cwd, "wire.log"), "utf8").catch((error) => {
    if (error.code === "ENOENT") return "";
    throw error;
  });
  const sessionDir = join(cwd, "sessions");
  return { cwd, open, wire, createSession: () => host.SessionManager.create(cwd, sessionDir),
    openSession: (path) => host.SessionManager.open(path, sessionDir) };
}

function json(event) {
  assert.ok(event.result.structuredContent, event.result.content[0]?.text);
  return event.result.structuredContent;
}
const changes = (session) => session.sessionManager.getEntries().filter((entry) =>
  entry.type === "custom" && entry.customType === "tela-working-set/v1");

const originalQueries = [
  "cito_inbox cito_find cito_self cito_receive agent display address active listener",
  "btw steer side chat send inject followup input message",
];

test("Pi stdio search, schema paging, policy, projection and cancellation do not declare tools", { skip }, async (t) => {
  const { open, wire } = await harness(t);
  const h = await open();
  const initial = h.api.getActiveTools();
  for (const query of originalQueries) {
    const result = json(await h.call("tela_search", { query }, query));
    assert.deepEqual(result.candidates, []);
  }
  const hit = json(await h.call("tela_search", { query: "cito_inbox btw" }));
  assert.deepEqual(hit.candidates.map(({ name }) => name), [large]);
  assert.doesNotMatch(JSON.stringify(hit), /very_long_field_name/);
  const fromScript = await h.call("codemode", { code: 'text(await tools.tela_search({query: "cito_inbox btw"}));' });
  assert.equal(fromScript.isError, false, fromScript.result.content[0]?.text);
  assert.ok(h.nested.some((event) => event.toolName === "tela_search"), JSON.stringify(fromScript.result));
  assert.match(fromScript.result.content.filter(({ type }) => type === "text").map(({ text }) => text).join("\n"), new RegExp(large));
  const ref = json(await h.call("tela_inspect", { name: large, view: "input", path: "/properties/ref_39", followRef: true }));
  assert.deepEqual(JSON.parse(ref.text), { type: "integer", minimum: 39, maximum: 40 });
  const schema = { ...json(await h.call("tela_inspect", { name: large, view: "input" })) };
  assert.equal(schema.wireDefinition, "not-exposed");
  let { text, nextOffset } = schema;
  while (nextOffset !== null) {
    const page = json(await h.call("tela_project", { continuation: schema.continuation, offset: nextOffset }));
    assert.ok(Buffer.byteLength(JSON.stringify(page.text)) <= 8192);
    text += page.text;
    nextOffset = page.nextOffset;
  }
  assert.ok(Buffer.byteLength(text) > 16384);
  assert.equal(JSON.parse(text).properties.very_long_field_name_799.minimum, 799);
  assert.equal(Object.keys(JSON.parse(text).$defs).length, 40);

  const beforeDenial = await wire();
  const denied = await h.call("tela_execute", { name: large, arguments: { ref_39: 39, mode: "deny" } });
  assert.equal(denied.isError, true);
  assert.match(JSON.stringify(json(denied)), /Fixture policy denied/);
  const trace = await h.call("tela_execute", { name: large, arguments: { ref_39: 39 }, clientTraceId: "unsupported" });
  assert.match(trace.result.content[0].text, /params\._meta\.client_trace_id/);
  assert.equal(await wire(), beforeDenial);

  const result = await h.call("tela_execute", { name: large, arguments: { ref_39: 39, mode: "partial-error", _meta: { toolOwned: true } } });
  assert.equal(result.isError, true);
  const projected = json(result);
  assert.equal(projected.partial, true);
  ({ text, nextOffset } = projected);
  while (nextOffset !== null) {
    const continued = await h.call("tela_project", { continuation: projected.continuation, offset: nextOffset });
    assert.equal(continued.isError, true);
    const page = json(continued);
    assert.equal(page.partial, true);
    text += page.text;
    nextOffset = page.nextOffset;
  }
  const complete = JSON.parse(text).structuredContent;
  assert.equal(complete.structuredContent.value, "PAGE".repeat(7500));
  assert.deepEqual(complete.structuredContent.argumentsMeta, { toolOwned: true });
  assert.ok(h.nested.some((event) => event.toolName === large && event.parentToolCallId));

  const slow = h.call("tela_execute", { name: large, arguments: { ref_39: 39, mode: "slow" } });
  try {
    await observe(wire, (text) => text.includes("call:large:slow"), "slow MCP dispatch");
  } finally {
    await h.session.abort();
    const cancelled = await slow;
    assert.equal(cancelled.isError, true);
  }
  const log = await observe(wire, (text) => text.includes("cancelled:slow"), "MCP cancellation");
  assert.equal(log.match(/call:large:slow/g)?.length, 1);
  assert.deepEqual(h.api.getActiveTools(), initial);
  assert.equal(changes(h.session).length, 0);
  assert.ok(h.requests.every(({ tools }) => !tools.some((name) => name.startsWith("mcp__tela__"))));
  assert.ok(h.requests.every(({ messages }) => !messages.some((msg) => msg.role === "system" &&
    JSON.stringify(msg).includes("very_long_field_name"))));
});

test("Pi fences cached declarations, calls and both page kinds only on bridge loss", { skip }, async (t) => {
  const { open, wire } = await harness(t);
  const h = await open();
  const execute = (mode) => h.call("tela_execute", { name: large, arguments: { ref_39: 39, mode } });
  assert.match(await h.command(`declare ${large}`), /Declared/);
  const schema = json(await h.call("tela_inspect", { name: large, view: "input" }));
  const result = json(await execute("partial-error"));
  for (const page of [schema, result]) assert.ok(page.continuation && page.nextOffset > 0);
  for (const call of [() => execute("business"), () => h.call(large, { ref_39: 39, mode: "business" })]) {
    assert.equal((await call()).isError, true);
    const business = h.mcpResults.at(-1);
    assert.equal(business.content[0].text, "Initialize a fresh MCP session");
    assert.equal(business.structuredContent.isError, true);
    assert.equal(business.details.server, "tela");
  }
  assert.match(JSON.stringify(json(await execute("invalid"))), /Invalid parameters/);
  assert.equal((await execute("expired")).isError, true);
  const failure = h.mcpResults.at(-1);
  assert.ok(failure.parentToolCallId);
  assert.equal(failure.structuredContent, undefined);
  assert.deepEqual(failure.details, {});
  assert.equal(failure.content[0].text, "Initialize a fresh MCP session");
  const before = await wire();
  assert.equal(before.match(/call:large:expired/g)?.length, 1);
  const blocked = [
    ["tela_search", { query: "lookup" }], ["tela_inspect", { name: large, view: "input" }],
    ...[schema, result].map(({ continuation, nextOffset }) => ["tela_project", { continuation, offset: nextOffset }]),
    ["tela_execute", { name: large, arguments: { ref_39: 39 } }], [large, { ref_39: 39 }],
  ];
  for (const [name, args] of blocked) {
    const event = await h.call(name, args);
    assert.equal(event.isError, true, name);
    assert.match(event.result.content[0].text, /reload/i, name);
  }
  assert.match(await h.command(`declare ${direct}`), /reload/i);
  assert.ok(!h.api.getActiveTools().includes(direct));
  assert.equal(changes(h.session).length, 1);
  assert.equal(await wire(), before);
  assert.equal(h.lookup().description, "Initial lookup for cito_inbox btw steer");

  await h.session.reload();
  await observe(h.lookup, (tool) => tool !== undefined, "reloaded registry");
  await h.session.extensionRunner.emitToolResult(failure); // delayed receipt from the previous runtime
  assert.ok(json(await h.call("tela_search", { query: "lookup" })).candidates.some(({ name }) => name === large));
  assert.equal((await execute("business")).isError, true);
  assert.equal((await h.call(large, { ref_39: 39 })).isError, false);
  for (const [name, args] of blocked.filter(([name]) => name === "tela_project")) {
    assert.match((await h.call(name, args)).result.content[0].text, /expired/);
  }
});

test("Pi registration churn only fences Tela on a Tela conflict, even after it disappears", { skip }, async (t) => {
  const { open } = await harness(t);
  const h = await open();
  const search = () => h.call("tela_search", { query: "lookup" });
  const registration = { command: process.execPath, args: [fixture], enabled: false };
  assert.equal((await search()).isError, false);
  h.api.registerMcpServer("other", registration);
  h.api.unregisterMcpServer("other");
  assert.equal((await search()).isError, false);
  h.api.registerMcpServer("tela", registration);
  assert.match((await search()).result.content[0].text, /Conflicting extension MCP/);
  h.api.unregisterMcpServer("tela");
  assert.match((await search()).result.content[0].text, /reload/i);
  assert.match(await h.command(`declare ${large}`), /reload/i);
});

test("Pi direct stdio close locks the registry instead of reconnecting on the next call", { skip }, async (t) => {
  const { open, wire } = await harness(t);
  const h = await open();
  assert.match(await h.command(`declare ${large}`), /Declared/);
  const closed = await h.call(large, { ref_39: 39, mode: "close" });
  assert.equal(closed.isError, true);
  assert.match(closed.result.content[0].text, /MCP connection closed/);
  assert.match((await h.call("tela_search", { query: "lookup" })).result.content[0].text, /reload/i);
  assert.match((await h.call(large, { ref_39: 39 })).result.content[0].text, /reload/i);
  assert.equal(await wire(), "call:large:close\n");
});

test("real tela connect loses its GET stream while Pi keeps the same stdio registry", {
  skip: skip || (!process.env.TELA_TEST_PYTHON && "Set TELA_TEST_PYTHON to a Python with Tela installed"),
}, async (t) => {
  const { cwd, open } = await harness(t, { python: process.env.TELA_TEST_PYTHON });
  const identity = { pid: process.pid, version: "0.3.0" };
  let stream, retired = false;
  const calls = [];
  const server = createServer(async (req, res) => {
    if (req.url === "/health") return res.end(JSON.stringify({ ok: true, ...identity }));
    if (req.method === "GET") {
      stream = res;
      res.writeHead(200, { "content-type": "text/event-stream" });
      return res.write(": open\n\n");
    }
    if (req.method === "DELETE") {
      retired = true;
      return res.end();
    }
    const { id, method, params } = await readJson(req);
    if (id === undefined) return res.writeHead(202).end();
    calls.push(method);
    const result = method === "initialize" ? { protocolVersion: params.protocolVersion,
      serverInfo: { name: "fixture", version: "1" }, capabilities: { tools: { listChanged: true } } } :
      { tools: [{ name: "programmatic", inputSchema: { type: "object" } }] };
    res.writeHead(200, { "content-type": "application/json", "mcp-session-id": "test-session" });
    res.end(JSON.stringify({ jsonrpc: "2.0", id, result }));
  });
  await new Promise((resolve, reject) => server.once("error", reject).listen(0, "127.0.0.1", resolve));
  t.after(() => { server.closeAllConnections(); return server[Symbol.asyncDispose](); });
  await mkdir(join(cwd, ".tela"), { mode: 0o700 });
  await writeFile(join(cwd, ".tela/gateway.lock"), JSON.stringify({ ...identity, host: "127.0.0.1",
    port: server.address().port, config_path: join(cwd, "tela.yaml"), started_at: new Date().toISOString() }), { mode: 0o600 });
  await writeFile(join(cwd, "credential"), "local-test-data", { mode: 0o600 });
  const h = await open();
  const search = () => h.call("tela_search", { query: "programmatic" });
  assert.equal(json(await search()).candidates[0].name, programmatic);
  await observe(() => stream, Boolean, "bridge GET stream");
  stream.end();
  await observe(() => retired, Boolean, "bridge retirement on SSE EOF");
  const lost = await h.call("tela_execute", { name: programmatic, arguments: {} });
  assert.match(JSON.stringify(json(lost)), /Initialize a fresh MCP session/);
  assert.match((await search()).result.content[0].text, /reload/i);
  assert.deepEqual(calls, ["initialize", "tools/list"]);
});

test("explicit working set preserves direct choices and restores branch ownership", { skip }, async (t) => {
  const { open, createSession, openSession } = await harness(t);
  const manager = createSession();
  const h = await open(manager);
  h.api.setActiveTools([...h.api.getActiveTools(), direct]);
  assert.match(await h.command(`declare ${direct}`), /already declared/);
  assert.match(await h.command(`release ${direct}`), /not a Tela-added choice/);
  assert.match(await h.command(`declare ${programmatic}`), /cannot be declared/);
  const indirect = json(await h.call("tela_execute", { name: programmatic, arguments: { "$lookup": "still callable" } }));
  assert.equal(indirect.value.structuredContent.structuredContent.value, "still callable");
  assert.equal(changes(h.session).length, 0);
  assert.match(await h.command(`declare ${large}`), /Declared/);
  assert.ok(h.api.getActiveTools().includes(large));
  await h.prompt("Check the declared loadout");
  assert.ok(h.requests.at(-1).tools.includes(large));
  const declarationLeaf = h.session.sessionManager.getLeafId();
  assert.match(await h.command(`release ${large}`), /Released/);
  assert.ok(h.api.getActiveTools().includes(direct));
  assert.ok(!h.api.getActiveTools().includes(large));
  await h.prompt("Check the released loadout");
  assert.ok(!h.requests.at(-1).tools.includes(large));
  assert.equal(changes(h.session).length, 2);
  assert.equal(json(await h.call("tela_execute", { name: large, arguments: { ref_39: 39 } })).isError, false);
  await h.session.navigateTree(declarationLeaf, { summarize: false });
  assert.ok(h.api.getActiveTools().includes(large));
  assert.match(await h.command("list"), /mcp__tela__large \(Tela\)/);
  await h.close();

  const forkedPath = manager.createBranchedSession(declarationLeaf);
  assert.ok(forkedPath);
  const restored = await open(openSession(forkedPath), true, "fork");
  assert.ok(restored.api.getActiveTools().includes(large));
  assert.match(await restored.command(`release ${large}`), /Released/);
  assert.ok(restored.api.getActiveTools().includes(direct));
  assert.equal(changes(restored.session).length, 2);
});

test("activating MCP configuration and conflicting registration each fail closed", { skip }, async (t) => {
  for (const [config, message] of [
    [{ exposure: "direct" }, /Conflicting Tela tool/],
    [{ exposure: "deferred" }, /Conflicting exposure/],
    [{ extraRegistration: true }, /Conflicting extension MCP registration/],
    [{ toolCollision: true }, /Conflicting Tela tool/],
  ]) {
    await t.test(Object.keys(config)[0] + ": " + Object.values(config)[0], async (t) => {
      const { open, wire } = await harness(t, config);
      const h = await open();
      const search = await h.call("tela_search", { query: "lookup" });
      assert.equal(search.isError, true);
      assert.match(search.result.content[0].text, message);
      if (config.exposure === "direct") {
        assert.ok(h.api.getActiveTools().includes(large)); // Pi owns this conflicting loadout.
        assert.equal((await h.call(large, { ref_39: 39 })).isError, true);
      }
      assert.equal(await wire(), "");
    });
  }
});

test("Pi activating search is blocked; observed withdrawal invalidates schema continuation", { skip }, async (t) => {
  const { cwd, open, wire } = await harness(t);
  await writeFile(join(cwd, "hold-start"), "");
  const h = await open(undefined, false);
  assert.match(await h.command("list"), /connection is pending/);
  await writeFile(join(cwd, "release-start"), "");
  await observe(h.lookup, (tool) => tool !== undefined, "initial Tela registry after the gap");
  h.api.setActiveTools([...h.api.getActiveTools(), "tool_search"]);
  const rejected = await h.call("tool_search", { query: "lookup" });
  assert.equal(rejected.isError, true);
  assert.match(rejected.result.content[0].text, /activates matches/);
  assert.ok(!h.api.getActiveTools().includes(large));
  const first = json(await h.call("tela_inspect", { name: large, view: "input" }));
  await writeFile(join(cwd, "refresh"), "");
  await observe(h.lookup, (tool) => tool?.exposure === "hidden", "host withdrawal");
  const withdrawn = await h.call("tela_project", { continuation: first.continuation, offset: first.nextOffset });
  assert.match(withdrawn.result.content[0].text, /withdrawn/);
  const refused = await h.call("tela_execute", { name: large, arguments: { ref_39: 39 } });
  assert.match(refused.result.content[0].text, /unavailable/);
  assert.equal(await wire(), "");
  await writeFile(join(cwd, "release-old"), "");
  await observe(h.lookup, (tool) => tool?.description === "Older lookup", "Pi's unversioned late listing");
  const stale = await h.call("tela_project", { continuation: first.continuation, offset: first.nextOffset });
  assert.equal(stale.isError, true);
  assert.deepEqual(json(await h.call("tela_search", { query: "older" })).candidates, []);
  assert.match((await h.call("tela_execute", { name: large, arguments: { ref_39: 39 } })).result.content[0].text, /unavailable/);
  assert.match(await h.command(`declare ${large}`), /unavailable/);
  assert.equal(await wire(), "");
  assert.ok(!h.api.getActiveTools().includes(large));
  assert.equal(changes(h.session).length, 0);
});

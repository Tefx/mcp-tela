import assert from "node:assert/strict";
import { readFile, mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath, pathToFileURL } from "node:url";
import test from "node:test";
import { inspectSchema } from "../../src/core/inspect.ts";
import { CatalogRefresh } from "../../src/core/refresh.ts";
import { searchTools } from "../../src/core/search.ts";

const installed = process.env.PI_1_10_PACKAGE_DIR;
const fixture = fileURLToPath(new URL("./stdio-fixture.js", import.meta.url));

async function publicEntry(directory) {
  const manifest = JSON.parse(await readFile(join(directory, "package.json"), "utf8"));
  assert.equal(manifest.version, "1.10.0");
  return import(pathToFileURL(join(directory, manifest.exports["."].import)).href);
}

async function observe(read, predicate, label) {
  const until = performance.now() + 3000;
  do {
    const value = read();
    if (predicate(value)) return value;
    await delay(5);
  } while (performance.now() < until);
  assert.fail(`Did not observe ${label} in the public Pi registry.`);
}

test("Pi 1.10.0 stdio SDK registry exposes full schemas and publishes stale same-epoch refreshes", {
  skip: installed ? false : "Set PI_1_10_PACKAGE_DIR to the installed Pi package to run this host probe",
}, async () => {
  const { createAgentSession, createMcpExtension, DefaultResourceLoader, SessionManager, SettingsManager } =
    await publicEntry(installed);
  const { renderToolSignature, DEFAULT_INPUT_SCHEMA_MAX_CHARS } =
    await publicEntry(join(installed, "..", "pi-codemode"));
  const agentDir = await mkdtemp(join(tmpdir(), "tela-pi-core-"));
  let session;
  let api;
  const lookup = () => api.getAllTools().find(({ name }) => name === "mcp__fixture__large");
  try {
    const cwd = agentDir;
    const settingsManager = SettingsManager.inMemory();
    const resourceLoader = new DefaultResourceLoader({ cwd, agentDir, settingsManager,
      extensionFactories: [{ name: "mcp", builtin: true, factory: createMcpExtension() }, (pi) => {
        api = pi;
        pi.registerMcpServer("fixture", { command: process.execPath, args: [fixture], cwd, exposure: "codemode" });
      }],
    });
    await resourceLoader.reload();
    ({ session } = await createAgentSession({ cwd, agentDir, settingsManager, resourceLoader,
      sessionManager: SessionManager.inMemory(cwd),
    }));
    await session.bindExtensions({});
    const tool = await observe(lookup, (entry) => entry?.description === "Initial", "initial listing");
    assert.ok(!session.getActiveToolNames().includes(tool.name));
    assert.equal(DEFAULT_INPUT_SCHEMA_MAX_CHARS, 16_000);
    const hostDefinition = { name: tool.name, inputSchema: tool.parameters, outputSchema: tool.outputSchema };
    assert.match(renderToolSignature(hostDefinition), /\(args: unknown\)/);
    assert.match(renderToolSignature(hostDefinition, { inputMaxChars: 100_000 }), /very_long_field_name_799/);
    const { $defs, properties } = tool.parameters;
    const refOnly = { type: "object", $defs,
      properties: Object.fromEntries(Object.entries(properties).filter(([name]) => name.startsWith("ref_"))) };
    const refs = renderToolSignature({ name: tool.name, inputSchema: refOnly }, { inputMaxChars: 100_000 });
    assert.match(refs, /ref_\d+\??: unknown/); // independent of the rendered size limit

    // The fixture holds its initial catalog stable until start-refresh. This
    // test-only evidence allows snapshot inspection; it is not a Pi freshness hook.
    const clock = new CatalogRefresh();
    const access = clock.publish(clock.begin(clock.replaceConnection()));
    assert.deepEqual(searchTools(access, api.getAllTools(), [tool], "initial", { namespace: "mcp__fixture" }),
      [{ name: tool.name, namespace: "mcp__fixture", summary: "Initial", sourceInfo: tool.sourceInfo }]);
    assert.ok(!session.getActiveToolNames().includes(tool.name));
    const open = (selection) => inspectSchema(access, tool, [tool], selection);
    const scan = open({ view: "input" });
    let { text, nextOffset } = scan.read();
    assert.notEqual(nextOffset, null);
    while (nextOffset !== null) {
      const page = scan.read(nextOffset);
      text += page.text;
      nextOffset = page.nextOffset;
    }
    assert.ok(Buffer.byteLength(text) > 16_384);
    assert.deepEqual(JSON.parse(text), tool.parameters);
    assert.deepEqual(JSON.parse(open({ view: "input", path: "/properties/ref_39", followRef: true }).read().text),
      { type: "integer", minimum: 39, maximum: 40 });
    assert.deepEqual(JSON.parse(open({ view: "mcp-structured-output", path: "/properties/value", followRef: true }).read().text),
      { type: "string", minLength: 3 });

    await writeFile(join(cwd, "start-refresh"), "");
    await observe(lookup, (entry) => entry?.description === "Newer", "newer response first");
    await writeFile(join(cwd, "release-old"), "");
    await observe(lookup, (entry) => entry?.description === "Older", "older response overwriting newer");
  } finally {
    try {
      if (session && api) {
        api.unregisterMcpServer("fixture");
        await observe(lookup, (entry) => !entry || entry.exposure === "hidden", "fixture withdrawal");
      }
    } finally {
      session?.dispose();
      await rm(agentDir, { recursive: true, force: true });
    }
  }
});

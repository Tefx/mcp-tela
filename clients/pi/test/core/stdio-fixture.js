// Isolated MCP stdio peer used to control the order of real Pi list responses.
import { existsSync, watch } from "node:fs";
import { createInterface } from "node:readline";

const properties = Object.fromEntries([
  ...Array.from({ length: 800 }, (_, i) => [`very_long_field_name_${i}`, { type: "integer", minimum: i }]),
  ...Array.from({ length: 40 }, (_, i) => [`ref_${i}`, { $ref: `#/$defs/value_${i}` }]),
]);
const inputSchema = { properties, required: ["ref_39"],
  $defs: Object.fromEntries(Array.from({ length: 40 }, (_, i) =>
    [`value_${i}`, { type: "integer", minimum: i, maximum: i + 1 }])) };
const outputSchema = { type: "object", properties: { value: { $ref: "#/$defs/X" } },
  $defs: { X: { type: "string", minLength: 3 } } };
const send = (message) => process.stdout.write(`${JSON.stringify({ jsonrpc: "2.0", ...message })}\n`);
const respond = (id, result) => send({ id, result });
const tools = (description) => ({ tools: [{ name: "large", description, inputSchema, outputSchema }] });
const notify = () => send({ method: "notifications/tools/list_changed" });
let lists = 0;
let older;
let releaseWatcher;
const stdin = createInterface({ input: process.stdin });
stdin.on("close", () => releaseWatcher?.close());
stdin.on("line", (line) => {
  const { id, method } = JSON.parse(line);
  if (method === "initialize") {
    respond(id, { protocolVersion: "2025-11-25", serverInfo: { name: "fixture", version: "1" },
      capabilities: { tools: { listChanged: true } } });
  } else if (method === "tools/list") {
    if (++lists === 1) {
      respond(id, tools("Initial"));
      // Wait for an explicit test trigger so startup is not part of the race.
      watchFor("start-refresh", notify);
    } else if (lists === 2) {
      older = id;
      notify();
    } else if (lists === 3) {
      respond(id, tools("Newer"));
      watchFor("release-old", () => respond(older, tools("Older")));
    }
  } else if (id !== undefined) {
    send({ id, error: { code: -32601, message: "Unexpected fixture request" } });
  }
});

function watchFor(file, action) {
  const ready = () => {
    if (!existsSync(file)) return;
    releaseWatcher.close();
    action();
  };
  releaseWatcher = watch(process.cwd(), ready);
  ready();
}

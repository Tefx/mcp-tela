import { appendFileSync, existsSync, watch } from "node:fs";
import { createInterface } from "node:readline";

const inputSchema = { type: "object", required: ["ref_39"], properties: Object.fromEntries([
  ...Array.from({ length: 800 }, (_, i) => [`very_long_field_name_${i}`, { type: "integer", minimum: i }]),
  ...Array.from({ length: 40 }, (_, i) => [`ref_${i}`, { $ref: `#/$defs/value_${i}` }]),
  ["mode", { enum: ["slow", "partial-error", "deny", "business", "expired", "close", "invalid"] }],
]), $defs: Object.fromEntries(Array.from({ length: 40 }, (_, i) =>
  [`value_${i}`, { type: "integer", minimum: i, maximum: i + 1 }])) };
const send = (message) => process.stdout.write(`${JSON.stringify({ jsonrpc: "2.0", ...message })}\n`);
const list = (id, description, includeLarge = true) => send({ id, result: { tools: [
  ...(includeLarge ? [{ name: "large", description, inputSchema }] : []),
  { name: "direct_choice", description: "A user-selected lookup", inputSchema: { type: "object" } },
  { name: "programmatic", description: "Programmatic lookup", inputSchema: { type: "object", properties: { "$lookup": { type: "string" } }, required: ["$lookup"] } },
] } });
const notify = () => send({ method: "notifications/tools/list_changed" });
const mark = (line) => appendFileSync("wire.log", `${line}\n`);
const stdin = createInterface({ input: process.stdin });
let watcher;
let lists = 0;
let older;
let slow;
stdin.on("close", () => watcher?.close());
stdin.on("line", (line) => {
  const { id, method, params } = JSON.parse(line);
  if (method === "initialize") {
    send({ id, result: { protocolVersion: "2025-11-25", serverInfo: { name: "fixture", version: "1" },
      capabilities: { tools: { listChanged: true } } } });
  } else if (method === "tools/list") {
    if (++lists === 1) {
      const initial = () => {
        list(id, "Initial lookup for cito_inbox btw steer");
        watchFor("refresh", notify);
      };
      if (existsSync("hold-start")) watchFor("release-start", initial);
      else initial();
    } else if (lists === 2) {
      older = id;
      notify();
    } else if (lists === 3) {
      list(id, "Newer lookup", false);
      watchFor("release-old", () => list(older, "Older lookup"));
    }
  } else if (method === "tools/call") {
    mark(`call:${params.name}:${params.arguments.mode ?? "ordinary"}`);
    if (params.arguments.mode === "slow") {
      slow = id;
      return;
    }
    const message = "Initialize a fresh MCP session";
    switch (params.arguments.mode) {
      case "business":
        return send({ id, result: { isError: true, content: [{ type: "text", text: message }] } });
      case "expired":
        return send({ id, error: { code: -32000, message, data: { code: "MCP_SESSION_REQUIRED" } } });
      case "invalid":
        return send({ id, error: { code: -32602, message: "Invalid parameters" } });
      case "close":
        return process.exit(0);
    }
    const error = params.arguments.mode === "partial-error";
    const value = error ? "PAGE".repeat(7500) : params.arguments.$lookup ?? "lookup complete";
    send({ id, result: { content: [{ type: "text", text: value }], structuredContent: {
      value, argumentsMeta: params.arguments._meta, ...(error ? { partial: true } : {}),
    }, ...(error ? { isError: true } : {}) } });
  } else if (method === "notifications/cancelled" && params.requestId === slow) {
    mark("cancelled:slow");
  } else if (id !== undefined) {
    send({ id, error: { code: -32601, message: "Unexpected fixture request" } });
  }
});

function watchFor(file, action) {
  const ready = () => {
    if (!existsSync(file)) return;
    watcher.close();
    action();
  };
  watcher = watch(process.cwd(), ready);
  ready();
}

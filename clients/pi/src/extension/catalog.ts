import { readFile } from "node:fs/promises";
import { basename, join } from "node:path";
import { CONFIG_DIR_NAME, getAgentDir, type ExtensionAPI, type ExtensionContext } from "@earendil-works/pi-coding-agent";
import { bridgeSessionEnded } from "../core/execute.ts";
import { type CatalogAccess, CatalogError, CatalogRefresh, type RefreshTicket } from "../core/refresh.ts";

export const namespace = "mcp__tela";
const prefix = `${namespace}__`;
const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);
const isTelaConnect = (config: Record<string, unknown>) =>
  typeof config.command === "string" && basename(config.command) === "tela" &&
  Array.isArray(config.args) && config.args[0] === "connect";

// Read only the documented configuration needed to establish transport and
// detect overrides. Pi, not this extension, validates and loads the servers.
async function readEntries(path: string) {
  let text: string;
  try {
    text = await readFile(path, "utf8");
  } catch (error) {
    if (isRecord(error) && error.code === "ENOENT") return [];
    throw new Error(`Cannot read Pi MCP configuration at ${path}.`);
  }
  try {
    const config: unknown = JSON.parse(text.replace(/^\uFEFF/, ""));
    if (!isRecord(config) || (config.mcpServers !== undefined && !isRecord(config.mcpServers))) throw new Error();
    return Object.entries(config.mcpServers ?? {});
  } catch {
    throw new Error(`Invalid Pi MCP configuration at ${path}.`);
  }
}

async function verifyConfig(ctx: ExtensionContext) {
  const global = join(getAgentDir(), "mcp.json");
  const paths = ctx.isProjectTrusted() ? new Set([global, join(ctx.cwd, CONFIG_DIR_NAME, "mcp.json")]) : [global];
  let found = false;
  for (const path of paths) {
    for (const [name, config] of await readEntries(path)) {
      if (name !== "tela") {
        if (isRecord(config) && config.enabled !== false && isTelaConnect(config)) {
          throw new Error(`Conflicting Tela MCP entry "${name}" in ${path}; keep only the "tela" entry.`);
        }
        continue;
      }
      if (found) throw new Error(`Conflicting "tela" MCP override in ${path}; configure it in one scope only.`);
      found = true;
      if (!isRecord(config) || !isTelaConnect(config) || Object.hasOwn(config, "url") ||
          (config.type !== undefined && config.type !== "stdio") || config.protocol !== undefined ||
          config.enabled === false) {
        throw new Error(`Configure "tela" in ${path} as enabled stateful MCP using "tela connect" over stdio.`);
      }
      if (config.exposure !== "codemode" || (config.toolExposure !== undefined &&
          (!isRecord(config.toolExposure) || Object.values(config.toolExposure).some((value) =>
            value !== "codemode" && value !== "hidden")))) {
        throw new Error(`Conflicting exposure for "tela" in ${path}; use codemode (per-tool hidden is allowed).`);
      }
    }
  }
  if (!found) throw new Error('No "tela" MCP entry found. Configure "tela connect" with exposure "codemode" in Pi mcp.json.');
}

export function createCatalog(pi: ExtensionAPI) {
  const clock = new CatalogRefresh();
  let epoch = clock.replaceConnection();
  let setup: { kind: "pending" } | { kind: "failed"; error: Error } |
    { kind: "configured"; ticket: RefreshTicket } | { kind: "ready"; access: CatalogAccess } = { kind: "pending" };
  // Pi passes the same validated input object to tool_call and tool_result,
  // even for nested calls. IDs can repeat, and blocked calls have no result.
  const calls = new WeakMap<object, symbol>();
  let reported: string | undefined;
  let collision: Error | undefined;
  const seen = new Set<string>();
  const withdrawn = new Set<string>();

  function reset() {
    epoch = clock.replaceConnection();
    setup = { kind: "pending" };
    reported = undefined;
    collision = undefined;
    seen.clear();
    withdrawn.clear();
  }
  pi.on("session_start", async (_event, ctx) => {
    reset();
    // Pi exposes only the current winner of tool registrations; remember a
    // startup collision before the background MCP listing can shadow it.
    collision = findCollision(pi.getAllTools());
    const ticket = clock.begin(epoch);
    if (!ticket) return;
    try {
      await verifyConfig(ctx);
      if (ticket.epoch === epoch) setup = { kind: "configured", ticket };
    } catch (error) {
      if (ticket.epoch !== epoch) return;
      const problem = error instanceof Error ? error : new Error("Could not verify Tela MCP configuration.");
      setup = { kind: "failed", error: problem };
      ctx.ui.notify(problem.message, "error");
    }
  });
  pi.on("session_shutdown", reset);
  // This event reports extension registrations, not relists of the file-backed
  // server. Unrelated changes neither interrupt nor restore Tela's epoch.
  function registrationConflict(servers: ReturnType<ExtensionAPI["getMcpServers"]>) {
    return servers.find(({ name, config }) => name === "tela" || (config.enabled !== false && isTelaConnect(config)));
  }
  pi.on("mcp_servers_change", ({ servers }) => {
    if (registrationConflict(servers)) clock.notificationGap(epoch);
  });
  pi.on("tool_result", (event) => {
    const started = calls.get(event.input);
    if (!started) return;
    calls.delete(event.input);
    if (bridgeSessionEnded(event)) clock.notificationGap(started);
  });

  function problem(registry: ReturnType<ExtensionAPI["getAllTools"]>) {
    const registration = registrationConflict(pi.getMcpServers());
    if (registration) return new Error(`Conflicting extension MCP registration "${registration.name}"; use Pi mcp.json only.`);
    collision ??= findCollision(registry);
    return collision;
  }

  function findCollision(registry: ReturnType<ExtensionAPI["getAllTools"]>) {
    const found = registry.find((tool) => tool.name.startsWith(prefix) &&
      (tool.sourceInfo.path !== "builtin:mcp" || (tool.namespace?.name === namespace &&
       tool.exposure !== "codemode" && tool.exposure !== "deferred" && tool.exposure !== "hidden")));
    return found && new Error(`Conflicting Tela tool "${found.name}" (${found.exposure}, ${found.sourceInfo.path}).`);
  }

  function observe(registry: ReturnType<ExtensionAPI["getAllTools"]>) {
    const pending = pi.getPendingNamespaces().some((entry) => entry.namespace.name === namespace);
    if (pending && setup.kind === "ready") clock.notificationGap(epoch);
    const present = new Set<string>();
    const tools = registry.filter((tool) => {
      if (tool.namespace?.name !== namespace || !tool.name.startsWith(prefix) || tool.sourceInfo.path !== "builtin:mcp") return false;
      if (tool.exposure !== "hidden") present.add(tool.name);
      else withdrawn.add(tool.name); // Pi uses hidden registrations for withdrawals.
      return tool.exposure === "deferred" || tool.exposure === "codemode";
    });
    for (const name of seen) if (!present.has(name)) withdrawn.add(name);
    seen.clear();
    for (const name of present) seen.add(name);
    // Pi cannot prove an apparent reappearance is newer than a withdrawal.
    // Re-admit affected names only on a fresh session runtime/handshake.
    return { pending, tools: tools.filter((tool) => !withdrawn.has(tool.name)) };
  }

  const discoveryConflict = "Pi tool_search activates matches, including codemode tools. Disable it for this session and use tela_search.";
  const hasTela = (registry: ReturnType<ExtensionAPI["getAllTools"]>) =>
    setup.kind === "configured" || setup.kind === "ready" || registry.some(({ name }) => name.startsWith(prefix));
  pi.on("before_agent_start", (_event, ctx) => {
    const registry = pi.getAllTools();
    observe(registry);
    const conflict = problem(registry)?.message ?? (setup.kind === "failed" ? setup.error.message : undefined) ??
      (hasTela(registry) && pi.getActiveTools().includes("tool_search") ? discoveryConflict : undefined);
    if (conflict && conflict !== reported) ctx.ui.notify(conflict, "warning");
    reported = conflict;
  });
  pi.on("tool_call", (event) => {
    // Do not rewrite someone else's active selection. Fail closed at dispatch
    // instead: Pi 1.10 has no per-namespace filter for its activating search.
    if (event.toolName === "tool_search") {
      if (hasTela(pi.getAllTools())) return { block: true, reason: discoveryConflict };
    } else if (event.toolName.startsWith(prefix)) {
      try {
        if (!read().tools.some(({ name }) => name === event.toolName)) {
          return { block: true, reason: "Tela tool is unavailable or was withdrawn; reload Pi to rediscover it." };
        }
        calls.set(event.input, epoch);
      } catch (error) {
        return { block: true, reason: error instanceof Error ? error.message : String(error) };
      }
    }
  });

  function read() {
    const registry = pi.getAllTools();
    const conflict = problem(registry);
    if (conflict) throw conflict;
    const { pending, tools } = observe(registry);
    if (setup.kind === "failed") throw setup.error;
    if (setup.kind === "ready") setup.access.assertCurrent();
    if (setup.kind === "pending" || pending) {
      throw new CatalogError("notification-gap", "Tela MCP setup or connection is pending. Check /mcp and try again once connected.");
    }
    if (tools.length === 0) {
      throw new Error("No eligible Tela tools are visible in Pi's registry. Check /mcp for connection and exposure status; reload after withdrawal.");
    }
    // Publish the startup ticket once. Re-reading Pi's cache cannot prove a
    // relist, much less the order of its same-connection tools/list responses.
    if (setup.kind === "configured") {
      const access = clock.publish(setup.ticket);
      if (!access) throw new CatalogError("notification-gap", "Tela MCP setup was interrupted. Reload Pi to reconnect.");
      setup = { kind: "ready", access };
    }
    return { access: setup.access, tools };
  }
  return { read };
}

export type TelaCatalog = ReturnType<typeof createCatalog>;

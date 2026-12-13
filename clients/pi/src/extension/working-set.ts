import { getCurrentTools } from "@earendil-works/pi-ai";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";
import type { TelaCatalog } from "./catalog.ts";

const history = "tela-working-set/v1";
const literal = new Set(["const", "enum", "default", "examples"]);

// Pi 1.10 documents the provider property-name restriction but exposes no
// declarability bit or check in ExtensionAPI. Check it only at declaration.
function declarable(schema: unknown): boolean {
  if (Array.isArray(schema)) return schema.every(declarable);
  if (typeof schema !== "object" || schema === null) return true;
  return Object.entries(schema).every(([key, value]) => {
    if (literal.has(key)) return true;
    if (key === "properties" && value && typeof value === "object" && !Array.isArray(value)) {
      return Object.entries(value).every(([name, property]) => /^[A-Za-z0-9_.-]{1,64}$/.test(name) && declarable(property));
    }
    return declarable(value);
  });
}

export function registerWorkingSet(pi: ExtensionAPI, catalog: TelaCatalog) {
  const owned = new Set<string>();
  let restoredNames: string[] = [];
  const restore = (_event: unknown, ctx: ExtensionContext) => {
    owned.clear();
    const systemMessages = [];
    for (const entry of ctx.sessionManager.getBranch()) {
      if (entry.type === "custom" && entry.customType === history) {
        const data: unknown = entry.data;
        if (!data || typeof data !== "object" || !("name" in data) || typeof data.name !== "string" || !("action" in data)) continue;
        if (data.action === "declare") owned.add(data.name);
        if (data.action === "release") owned.delete(data.name);
      } else if (entry.type === "message" && entry.message.role === "system") {
        systemMessages.push(entry.message);
        for (const { name } of entry.message.toolsRemoved ?? []) owned.delete(name);
      }
    }
    restoredNames = getCurrentTools(systemMessages).map(({ name }) => name);
  };
  pi.on("session_start", restore); // Pi emits this with reason "fork" for forks.
  pi.on("session_tree", restore);
  pi.on("session_shutdown", () => { owned.clear(); restoredNames = []; });
  // Pi settles its pending restored loadout when the first run starts.
  pi.on("agent_start", () => { restoredNames = []; });

  function observeSelection() {
    const active = new Set(pi.getActiveTools());
    // Do not infer removal during startup while Pi is still restoring pending
    // declarations. Once a name is present in the registry, its omission is real.
    for (const tool of pi.getAllTools()) {
      if (!active.has(tool.name)) owned.delete(tool.name);
    }
    return active;
  }
  pi.on("before_agent_start", () => { observeSelection(); });

  pi.registerCommand("tela", {
    description: "Tela working set: /tela list | /tela declare <name> | /tela release <name>",
    handler: async (args, ctx) => {
      await ctx.waitForIdle();
      const [action = "list", name, ...extra] = args.trim().split(/\s+/).filter(Boolean);
      try {
        const active = observeSelection();
        const { tools } = catalog.read();
        if (action === "list" && !name) {
          const selected = tools.filter(({ name }) => active.has(name));
          ctx.ui.notify(selected.length ? selected.map(({ name }) =>
            `${name} (${owned.has(name) ? "Tela" : "direct"})`).join("\n") : "No Tela tools are declared.", "info");
          return;
        }
        if ((action !== "declare" && action !== "release") || !name || extra.length) {
          throw new Error("Usage: /tela list | /tela declare <name> | /tela release <name>");
        }
        const tool = tools.find((candidate) => candidate.name === name);
        if (!tool) throw new Error(`Tela tool "${name}" is unavailable.`);
        if (action === "declare") {
          if (active.has(name)) {
            ctx.ui.notify(`${name} is already declared; its selection is unchanged.`, "info");
            return;
          }
          if (!declarable(tool.parameters)) throw new Error(`${name} cannot be declared by Pi; use tela_execute instead.`);
          pi.setActiveTools([...active, name]);
          if (!pi.getActiveTools().includes(name)) throw new Error(`Pi did not activate ${name}; check tool selection settings.`);
          owned.add(name);
        } else {
          if (!owned.has(name)) throw new Error(`${name} is not a Tela-added choice on this branch; no tools were released.`);
          // Pi 1.10 has no public list of pending restored declarations. Removing
          // a restored name can clear other pending names, even unrelated ones.
          if (restoredNames.includes(name) && restoredNames.some((restored) => !active.has(restored))) {
            throw new Error("Pi may still be restoring other declarations. Wait for them or run a turn before releasing this tool.");
          }
          active.delete(name);
          pi.setActiveTools([...active]);
          owned.delete(name);
        }
        pi.appendEntry(history, { action, name });
        ctx.ui.notify(`${action === "declare" ? "Declared" : "Released"} ${name}.`, "info");
      } catch (error) {
        ctx.ui.notify(error instanceof Error ? error.message : String(error), "error");
      }
    },
  });
}

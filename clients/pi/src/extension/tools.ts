import type { JsonValue } from "@earendil-works/pi-ai";
import type { ExtensionAPI, ExtensionToolContext } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";
import { executeIndirect } from "../core/execute.ts";
import { inspectSchema } from "../core/inspect.ts";
import { projectResult } from "../core/project.ts";
import { searchTools } from "../core/search.ts";
import { namespace, type TelaCatalog } from "./catalog.ts";

const outputSchema = Type.Record(Type.String(), Type.Unknown());
const toolName = Type.String({ description: "Exact Tela tool name from tela_search" });
const offset = Type.Integer({ minimum: 0 });
const reachesTools = () => [namespace];
function reply(data: object, isError = false) {
  const text = JSON.stringify(data);
  // The same JSON envelope reaches the model and Code Mode. In particular,
  // omit optional undefined fields in both and don't expose a closure.
  const structuredContent: JsonValue = JSON.parse(text);
  return { content: [{ type: "text" as const, text }], structuredContent, details: undefined, isError };
}

export function registerTools(pi: ExtensionAPI, catalog: TelaCatalog) {
  // Completed payloads stay session/branch-local. Only continuations are kept.
  type PageReader = (offset: number, callable: ExtensionToolContext["tools"],
    current: ReturnType<TelaCatalog["read"]>) => ReturnType<typeof reply>;
  const pages = new Map<string, PageReader>();
  let branch = Symbol();
  const reset = () => { pages.clear(); branch = Symbol(); };
  pi.on("session_start", reset);
  pi.on("session_tree", reset);
  pi.on("session_shutdown", reset);
  function retain(read: PageReader) {
    if (pages.size >= 16) {
      const oldest = pages.keys().next();
      if (!oldest.done) pages.delete(oldest.value);
    }
    const continuation = crypto.randomUUID();
    pages.set(continuation, read);
    return continuation;
  }

  pi.registerTool({
    name: "tela_search", label: "Search Tela tools",
    description: "Find reachable Tela tools by name or summary without declaring them. Use tela_inspect for schemas.",
    parameters: Type.Object({ query: Type.String({ maxLength: 2048 }),
      limit: Type.Optional(Type.Integer({ minimum: 1, maximum: 20 })) }, { additionalProperties: false }),
    outputSchema, reachesTools,
    async execute(_id, { query, limit }, _signal, _update, ctx) {
      const { access, tools } = catalog.read();
      const candidates = searchTools(access, tools, ctx.tools, query, limit === undefined ? {} : { limit });
      return reply({ candidates: candidates.map(({ summary, ...candidate }) => ({ ...candidate,
        summary: summary.length > 512 ? `${summary.slice(0, 512)}…` : summary,
      })) });
    },
  });

  pi.registerTool({
    name: "tela_inspect", label: "Inspect Tela schema",
    description: "Read a bounded page of a normalized schema or JSON Pointer (e.g. /required). Follow one local $ref if requested. Continue with tela_project.",
    parameters: Type.Object({ name: toolName, view: Type.Union([
      Type.Literal("input"), Type.Literal("output"), Type.Literal("mcp-structured-output"),
    ]), path: Type.Optional(Type.String()), followRef: Type.Optional(Type.Boolean()) }, { additionalProperties: false }),
    outputSchema, reachesTools,
    async execute(_id, { name, view, path, followRef }, _signal, _update, ctx) {
      const selection = { view, ...(path === undefined ? {} : { path }), ...(followRef === undefined ? {} : { followRef }) };
      const { access, tools } = catalog.read();
      const tool = tools.find((tool) => tool.name === name);
      if (!tool) throw new Error(`Tela tool "${name}" is unavailable.`);
      const { origin, wireDefinition, read } = inspectSchema(access, tool, ctx.tools, selection);
      const first = read();
      let continuation: string | undefined;
      if (first.nextOffset !== null) {
        continuation = retain((offset, callable, current) => {
          const visible = current.tools.find((candidate) => candidate.name === name);
          if (!visible || visible.parameters !== tool.parameters || visible.outputSchema !== tool.outputSchema) {
            throw new Error("Tela schema changed or was withdrawn; inspect it again.");
          }
          const page = inspectSchema(current.access, visible, callable, selection).read(offset);
          return reply({ origin, wireDefinition, ...page, continuation });
        });
      }
      return reply({ origin, wireDefinition, ...first, continuation });
    },
  });

  pi.registerTool({
    name: "tela_execute", label: "Execute Tela tool indirectly",
    description: "Call one Tela tool through Pi permissions, without declaring it. Continue large results with tela_project. Never automatically retries.",
    parameters: Type.Object({ name: toolName, arguments: Type.Record(Type.String(), Type.Unknown()),
      clientTraceId: Type.Optional(Type.String()) }, { additionalProperties: false }),
    outputSchema, reachesTools,
    async execute(_id, request, signal, onUpdate, ctx) {
      const entered = branch;
      const { access, tools } = catalog.read();
      if (!tools.some(({ name }) => name === request.name)) throw new Error(`Tela tool "${request.name}" is unavailable.`);
      const outcome = await executeIndirect(access, ctx, { name: request.name, arguments: request.arguments,
        transport: "tela-stdio", ...(request.clientTraceId === undefined ? {} : { clientTraceId: request.clientTraceId }) },
        { ...(signal ? { signal } : {}), ...(onUpdate ? { onUpdate } : {}) });
      if (entered !== branch) throw new Error("Tela session branch changed during the call; the call was not retried.");
      const envelope = outcome.result.structuredContent;
      const data = envelope && typeof envelope === "object" && "structuredContent" in envelope
        ? envelope.structuredContent : undefined;
      const partial = data && typeof data === "object" && "partial" in data && typeof data.partial === "boolean"
        ? data.partial : undefined;
      const projected = projectResult(outcome, partial === undefined ? {} : { partial });
      if (projected.kind === "whole") return reply(projected, projected.isError);
      access.assertCurrent();
      const continuation = retain((offset) => reply({ ...projected.read(offset), continuation }, projected.isError));
      return reply({ kind: "paged", isError: projected.isError, partial: projected.partial,
        ...projected.first, continuation }, projected.isError);
    },
  });

  pi.registerTool({
    name: "tela_project", label: "Continue Tela output",
    description: "Read the next bounded JSON text page of a Tela schema or result. Pass its continuation and nextOffset.",
    parameters: Type.Object({ continuation: Type.String(), offset }, { additionalProperties: false }),
    outputSchema,
    async execute(_id, { continuation, offset }, _signal, _update, ctx) {
      const read = pages.get(continuation);
      if (!read) throw new Error("Tela continuation expired or belongs to a different session branch.");
      return read(offset, ctx.tools, catalog.read());
    },
  });
}

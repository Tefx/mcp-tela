import { jsonPage, type JsonPage } from "./project.ts";
import type { CatalogAccess } from "./refresh.ts";

interface HostDefinition {
  readonly name: string;
  readonly parameters: object;
  readonly outputSchema?: object | undefined;
  readonly sourceInfo: { readonly path: string };
}

type SchemaView = "input" | "output" | "mcp-structured-output";

const wrappedOutput = "/properties/structuredContent";

function atPointer(root: object, pointer: string): { value: unknown; embeddedResource: boolean } {
  let value: unknown = root;
  let embeddedResource = false;
  if (pointer === "") return { value, embeddedResource };
  if (!pointer.startsWith("/") || /~(?![01])/.test(pointer)) {
    throw new RangeError("Expected a JSON Pointer (empty string selects the root).");
  }
  for (const part of pointer.slice(1).split("/")) {
    const key = part.replaceAll("~1", "/").replaceAll("~0", "~");
    if (typeof value !== "object" || value === null || !Object.hasOwn(value, key) ||
        (Array.isArray(value) && !/^(0|[1-9][0-9]*)$/.test(key))) {
      throw new RangeError("Schema path does not exist.");
    }
    value = Reflect.get(value, key);
    if (typeof value === "object" && value !== null && Object.hasOwn(value, "$id") &&
        typeof Reflect.get(value, "$id") === "string") embeddedResource = true;
  }
  return { value, embeddedResource };
}

/** Inspect Pi's normalized registry schemas. In Pi 1.10.0, renderToolSignature
 * defaults to 16,000 input characters; Code Mode api() does not use that cutoff
 * but stops expanding local $refs after 32 references. The original
 * wire definition is not public: e.g. Pi adds input type/properties defaults
 * and wraps/rebases MCP output. Never infer whether a default was wire-owned. */
export function inspectSchema(
  access: CatalogAccess,
  definition: HostDefinition,
  callable: readonly { readonly name: string }[],
  selection: { readonly view: SchemaView; readonly path?: string; readonly followRef?: boolean },
): { readonly origin: "host-normalized" | "pi-mcp-wrapper" | "host-relocated";
     readonly wireDefinition: "not-exposed"; read(offset?: number, bytes?: number): JsonPage } {
  access.assertCurrent();
  if (!callable.some(({ name }) => name === definition.name)) throw new Error("Tool is not callable.");
  const mcp = definition.sourceInfo.path === "builtin:mcp";
  const { view, path = "", followRef = false } = selection;
  if (view === "mcp-structured-output" && !mcp) throw new Error("Tool has no Pi MCP wrapper.");
  const root = view === "input" ? definition.parameters : definition.outputSchema;
  if (root === undefined) throw new Error("Tool has no host output schema.");
  if (path !== "" && !path.startsWith("/")) throw new RangeError("Expected a JSON Pointer.");
  const selected = atPointer(root, (view === "mcp-structured-output" ? wrappedOutput : "") + path);
  let value = selected.value;
  if (followRef) {
    const ref: unknown = typeof value === "object" && value !== null && Object.hasOwn(value, "$ref")
      ? Reflect.get(value, "$ref") : undefined;
    // One hop at a time, so cycles and arbitrarily many refs need no expansion
    // budget. Do not guess URI/anchor or embedded schema resource resolution.
    if (selected.embeddedResource || typeof ref !== "string" || (ref !== "#" && !ref.startsWith("#/"))) {
      throw new Error("Reference following requires a document-root local JSON Pointer $ref.");
    }
    value = atPointer(root, decodeURIComponent(ref.slice(1))).value;
  }
  const serialized = JSON.stringify(value);
  if (serialized === undefined) throw new Error("Schema path has no JSON value.");
  return {
    origin: view === "mcp-structured-output" ? "host-relocated" :
      view === "output" && mcp ? "pi-mcp-wrapper" : "host-normalized",
    wireDefinition: "not-exposed",
    read(offset = 0, bytes) {
      access.assertCurrent();
      return jsonPage(serialized, offset, bytes);
    },
  };
}

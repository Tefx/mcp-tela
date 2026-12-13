import type { CatalogAccess } from "./refresh.ts";

// Pi 1.10 sends both direct and executeTool calls through tool_result. A
// returned MCP CallToolResult (even a text-only business error) has server/tool
// details and structuredContent. Thrown errors lose JSON-RPC error.data and
// retain only the message. Match exact bridge/stdio failures on that path only.
const sessionFailures = new Set([
  "Initialize a fresh MCP session", "Complete MCP initialization first", "Session expired",
  "MCP_SESSION_REQUIRED", "MCP_HANDSHAKE_REQUIRED", "MCP session ended before the response",
  "MCP connection closed", "MCP client is closed", "write EPIPE", 'MCP server "tela" is shut down',
  "MCP_FORWARD_FAILED: http 401", "MCP_FORWARD_FAILED: http 403", "MCP_FORWARD_FAILED: http 404",
  "MCP_FORWARD_FAILED: connect failed", "MCP_FORWARD_FAILED: write failed",
  "MCP_FORWARD_FAILED: response_headers failed", "MCP_FORWARD_FAILED: response_body failed",
]);

export function bridgeSessionEnded(event: {
  readonly isError: boolean;
  readonly structuredContent?: unknown;
  readonly details: unknown;
  readonly content: readonly { readonly type: string; readonly text?: string }[];
}): boolean {
  const [block] = event.content;
  return event.isError && event.structuredContent === undefined &&
    typeof event.details === "object" && event.details !== null && Object.keys(event.details).length === 0 &&
    event.content.length === 1 && block?.type === "text" && block.text !== undefined &&
    (sessionFailures.has(block.text) || block.text.startsWith('MCP server "tela" failed to connect: '));
}

interface PiOutcome {
  readonly isError: boolean;
  readonly result: object;
}

interface ToolContext<T extends PiOutcome, U> {
  readonly tools: readonly { readonly name: string }[];
  executeTool(name: string, args: object, options: {
    signal?: AbortSignal;
    onUpdate?: (update: U) => void;
  }): Promise<T>;
}

export class ExecutionGap extends Error {
  readonly code: "protocol-trace-unavailable" | "transport-replay-unverified";

  constructor(code: ExecutionGap["code"], message: string) {
    super(message);
    this.name = "ExecutionGap";
    this.code = code;
  }
}

/** Use ExtensionToolContext.executeTool only (Pi 1.10 docs/extensions.md:2821).
 * Returns the complete post-policy outcome; Pi assigns nested event IDs. Those
 * IDs are not gateway audit IDs. Tela mints its own audit ID at ingress. */
export async function executeIndirect<T extends PiOutcome, U>(
  access: CatalogAccess,
  ctx: ToolContext<T, U>,
  request: {
    readonly name: string;
    readonly arguments: Readonly<Record<string, unknown>>;
    /** Only legacy/stateful MCP through Tela connect stdio is eligible. */
    readonly transport: "tela-stdio" | "other";
    readonly clientTraceId?: string;
  },
  options: { signal?: AbortSignal; onUpdate?: (update: U) => void } = {},
): Promise<T> {
  options.signal?.throwIfAborted();
  if (request.clientTraceId !== undefined) {
    throw new ExecutionGap("protocol-trace-unavailable",
      "Pi 1.10.0 executeTool cannot set MCP params._meta.client_trace_id; arguments._meta belongs to the tool.");
  }
  if (request.transport !== "tela-stdio") {
    throw new ExecutionGap("transport-replay-unverified",
      "Only Tela stateful MCP via stdio is eligible; Pi 1.10.0 can replay on HTTP session expiry.");
  }
  access.assertCurrent();
  if (!ctx.tools.some(({ name }) => name === request.name)) throw new Error("Tool is not callable.");
  // One invocation. Do not infer dispatch or non-dispatch from error text,
  // isError, abort after dispatch, or a refreshed catalog. No automatic retry.
  return ctx.executeTool(request.name, request.arguments, options);
}

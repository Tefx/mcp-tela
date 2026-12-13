const MAX_PAGE_BYTES = 8_192;
const encoder = new TextEncoder();

export interface JsonPage {
  readonly encoding: "json-text";
  /** UTF-16 offset into the serialized JSON, not bytes or an item index. */
  readonly offset: number;
  readonly text: string;
  readonly nextOffset: number | null;
}

function pageBudget(bytes: number): void {
  if (!Number.isSafeInteger(bytes) || bytes < 16 || bytes > MAX_PAGE_BYTES) {
    throw new RangeError(`Page budget must be between 16 and ${MAX_PAGE_BYTES} bytes.`);
  }
}

function encodedBytes(text: string): number {
  return encoder.encode(text).byteLength;
}

/** Budget includes JSON string escaping. Concatenate text slices, then parse once. */
export function jsonPage(serialized: string, offset: number, bytes: number = MAX_PAGE_BYTES): JsonPage {
  pageBudget(bytes);
  if (!Number.isSafeInteger(offset) || offset < 0 || offset >= serialized.length ||
      isLowSurrogate(serialized.charCodeAt(offset))) {
    throw new RangeError("Invalid JSON continuation offset.");
  }
  let low = offset;
  let high = Math.min(serialized.length, offset + bytes);
  while (low < high) {
    const mid = Math.ceil((low + high) / 2);
    if (encodedBytes(JSON.stringify(serialized.slice(offset, mid))) <= bytes) low = mid;
    else high = mid - 1;
  }
  // Never split a Unicode scalar between pages.
  if (isLowSurrogate(serialized.charCodeAt(low))) low--;
  return { encoding: "json-text", offset, text: serialized.slice(offset, low),
    nextOffset: low < serialized.length ? low : null };
}

function isLowSurrogate(code: number): boolean {
  return code >= 0xdc00 && code <= 0xdfff;
}

interface Outcome {
  readonly isError: boolean;
  readonly result: object;
}

type ResultStatus = { readonly isError: boolean; readonly partial?: boolean };

export type ResultProjection<T> = ResultStatus & (
  | { readonly kind: "whole"; readonly value: T }
  | { readonly kind: "paged"; readonly first: JsonPage; read(offset: number): JsonPage & ResultStatus }
);

/** Project the post-policy Pi result, including its full MCP structured
 * envelope, not Pi's already-clipped model text alone. Upstream partial status
 * comes from the tool contract, not from whether this projection is paged.
 * Keep the reader in invocation/session-owned state, not in model output. */
export function projectResult<T extends Outcome>(
  outcome: T,
  options: { readonly partial?: boolean; readonly bytes?: number } = {},
): ResultProjection<T["result"]> {
  const bytes = options.bytes ?? MAX_PAGE_BYTES;
  pageBudget(bytes);
  const status = { isError: outcome.isError,
    ...(options.partial === undefined ? {} : { partial: options.partial }) };
  const serialized = JSON.stringify(outcome.result);
  if (encodedBytes(serialized) <= bytes) return { kind: "whole", value: outcome.result, ...status };
  return {
    kind: "paged", ...status, first: jsonPage(serialized, 0, bytes),
    read: (offset) => ({ ...jsonPage(serialized, offset, bytes), ...status }),
  };
}

import type { CatalogAccess } from "./refresh.ts";

export interface SearchTool {
  readonly name: string;
  readonly description: string;
  readonly namespace?: { readonly name: string; readonly description?: string } | undefined;
  readonly sourceInfo: {
    readonly path: string;
    readonly source: string;
    readonly scope: string;
    readonly origin: string;
    readonly baseDir?: string | undefined;
    readonly changelogPath?: string | undefined;
  };
}

export interface SearchCandidate {
  readonly name: string;
  readonly namespace: string | null;
  readonly summary: string;
  readonly sourceInfo: SearchTool["sourceInfo"];
}

const MAX_CANDIDATES = 20;
const summaryOf = (text: string) => text.split(/\r?\n/, 1)[0] ?? "";

/** Join the exact names in ctx.tools with the public getAllTools() metadata.
 * Use neither the provider declaration set nor Code Mode api() as inventory. */
export function searchTools(
  access: CatalogAccess,
  registry: readonly SearchTool[],
  callable: readonly { readonly name: string }[],
  query: string,
  options: { readonly namespace?: string; readonly limit?: number } = {},
): SearchCandidate[] {
  access.assertCurrent();
  const limit = options.limit ?? 8;
  if (!Number.isSafeInteger(limit) || limit < 1 || limit > MAX_CANDIDATES) {
    throw new RangeError(`Search limit must be between 1 and ${MAX_CANDIDATES}.`);
  }
  const words = query.trim().toLowerCase().split(/\s+/).filter(Boolean);
  if (words.length === 0) return [];
  const exact = query.trim().toLowerCase();
  const names = new Set(callable.map(({ name }) => name));
  const hits: { candidate: SearchCandidate; rank: number }[] = [];
  for (const tool of registry) {
    if (!names.has(tool.name)) continue;
    const namespace = tool.namespace?.name ?? null;
    if (options.namespace !== undefined && options.namespace !== namespace) continue;
    const summary = summaryOf(tool.description);
    const fields = [tool.name, namespace ?? "", summary, summaryOf(tool.namespace?.description ?? "")]
      .map((field) => field.toLowerCase());
    if (!words.every((word) => fields.some((field) => field.includes(word)))) continue;
    const { path, source, scope, origin, baseDir, changelogPath } = tool.sourceInfo;
    const sourceInfo = { path, source, scope, origin,
      ...(baseDir === undefined ? {} : { baseDir }),
      ...(changelogPath === undefined ? {} : { changelogPath }),
    };
    const hit = {
      candidate: { name: tool.name, namespace, summary, sourceInfo },
      rank: fields[0] === exact ? 0 : fields.includes(exact) ? 1 : 2,
    };
    const before = hits.findIndex((other) => hit.rank < other.rank ||
      (hit.rank === other.rank && hit.candidate.name < other.candidate.name));
    if (before !== -1) hits.splice(before, 0, hit);
    else if (hits.length < limit) hits.push(hit);
    if (hits.length > limit) hits.pop();
  }
  return hits.map(({ candidate }) => candidate);
}

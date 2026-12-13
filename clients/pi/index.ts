import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { createCatalog } from "./src/extension/catalog.ts";
import { registerTools } from "./src/extension/tools.ts";
import { registerWorkingSet } from "./src/extension/working-set.ts";

export default function tela(pi: ExtensionAPI) {
  const catalog = createCatalog(pi);
  registerTools(pi, catalog);
  registerWorkingSet(pi, catalog);
}

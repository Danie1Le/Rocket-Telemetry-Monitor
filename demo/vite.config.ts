import { defineConfig, type Plugin } from "vite";
import { parse } from "yaml";
import { recordedRun } from "./recorded-run.ts";

/** Turns an imported .yaml file into its parsed data at build time, so the page never fetches config (ADR 0002). */
const yaml: Plugin = {
  name: "yaml",
  transform(code, id) {
    if (id.endsWith(".yaml")) {
      return { code: `export default ${JSON.stringify(parse(code))};`, map: null };
    }
  },
};

/** `virtual:recorded-run`: the Recorded run's extract (recorded-run.ts), so no results file ships whole. */
const recorded: Plugin = {
  name: "recorded-run",
  resolveId: (id) => (id === "virtual:recorded-run" ? "\0virtual:recorded-run" : undefined),
  load: (id) => (id === "\0virtual:recorded-run" ? `export default ${JSON.stringify(recordedRun)};` : undefined),
};

export default defineConfig({
  plugins: [yaml, recorded],
  // sensors.yaml, scenarios/ and contracts/ live at the repo root, outside demo/. Allow only those:
  // ".." would also serve the repo's untracked deploy secrets (account.env, *.secret.yaml, tfstate).
  server: { fs: { allow: [".", "../sensors.yaml", "../scenarios", "../contracts"] } },
});

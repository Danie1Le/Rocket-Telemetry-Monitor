import { defineConfig, type Plugin } from "vite";
import { parse } from "yaml";

/** Turns an imported .yaml file into its parsed data at build time, so the page never fetches config (ADR 0002). */
const yaml: Plugin = {
  name: "yaml",
  transform(code, id) {
    if (id.endsWith(".yaml")) {
      return { code: `export default ${JSON.stringify(parse(code))};`, map: null };
    }
  },
};

export default defineConfig({
  plugins: [yaml],
  // sensors.yaml, scenarios/ and contracts/ live at the repo root, outside demo/. Allow only those:
  // ".." would also serve the repo's untracked deploy secrets (account.env, *.secret.yaml, tfstate).
  server: { fs: { allow: [".", "../sensors.yaml", "../scenarios", "../contracts"] } },
});

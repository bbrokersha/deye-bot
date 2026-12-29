import { defineConfig } from "vitest/config";

export default defineConfig({
  plugins: [
    {
      // Wrangler imports .html as a string; make the tests do the same.
      name: "html-as-text",
      enforce: "pre",
      transform: (code, id) => (id.endsWith(".html") ? { code: `export default ${JSON.stringify(code)}`, map: null } : null),
    },
  ],
});

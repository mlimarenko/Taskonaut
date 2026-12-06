import { defineConfig } from "vite"
import tailwindcss from "@tailwindcss/vite"
import { resolve } from "node:path"
import { mkdtempSync } from "node:fs"
import { tmpdir } from "node:os"

const appVersion = process.env.VITE_APP_VERSION?.trim() ?? ""

export default defineConfig({
  root: __dirname,
  cacheDir: mkdtempSync(resolve(tmpdir(), "taskonaut-vite-")),
  publicDir: resolve(__dirname, "public"),
  define: {
    __APP_VERSION__: JSON.stringify(appVersion),
  },
  plugins: [
    tailwindcss(),
  ],
  resolve: { alias: { "@": resolve(__dirname, "../../frontend") } },
  build: {
    license: { fileName: "assets/licenses.md" },
    sourcemap: true,
    outDir: "../src/taskonaut/static",
    emptyOutDir: true,
    rollupOptions: {
      onwarn(warning, warn) { if (warning.code !== "MODULE_LEVEL_DIRECTIVE") warn(warning) },
    },
  },
})

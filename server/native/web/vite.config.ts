import { defineConfig } from "vite"
import tailwindcss from "@tailwindcss/vite"
import { resolve } from "node:path"
import { bundledNotices, noticesFileName } from "../../scripts/bundled-notices-vite.mjs"

const appVersion = process.env.VITE_APP_VERSION?.trim() ?? ""

export default defineConfig({
  root: import.meta.dirname,
  publicDir: resolve(import.meta.dirname, "public"),
  define: {
    __APP_VERSION__: JSON.stringify(appVersion),
  },
  plugins: [
    bundledNotices(),
    tailwindcss(),
  ],
  resolve: { alias: { "@": resolve(import.meta.dirname, "../../frontend") } },
  build: {
    license: { fileName: noticesFileName },
    sourcemap: true,
    outDir: "../src/taskonaut/static",
    emptyOutDir: true,
    rolldownOptions: {
      onwarn(warning, warn) { if (warning.code !== "MODULE_LEVEL_DIRECTIVE") warn(warning) },
      output: {
        codeSplitting: {
          groups: [
            { name: "vendor-react", test: /node_modules[\\/](react|react-dom|scheduler)[\\/]/, priority: 30 },
            { name: "vendor-ui", test: /node_modules[\\/](radix-ui|@radix-ui|lucide-react)[\\/]/, priority: 25 },
            { name: "vendor-markdown", test: /node_modules[\\/](react-markdown|remark-|rehype-|unified|mdast-|hast-|micromark|shiki|highlight\.js|prism)/, priority: 20 },
            { name: "vendor-i18n", test: /node_modules[\\/](i18next|react-i18next)[\\/]/, priority: 15 },
            { name: "vendor-charts", test: /node_modules[\\/](recharts|d3-|victory-)/, priority: 15 },
          ],
        },
      },
    },
  },
})

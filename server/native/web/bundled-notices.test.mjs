import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import { createRequire } from "node:module"
import { join } from "node:path"
import test from "node:test"
import { resolveConfig } from "vite"
import { generateNotices } from "../../scripts/bundled-notices.mjs"

const require = createRequire(import.meta.url)

test("Vite config runs notice collection before Tailwind with the JSON inventory", async () => {
  const config = await resolveConfig({
    configFile: join(import.meta.dirname, "vite.config.ts"),
  }, "build")
  const notices = config.plugins.findIndex(plugin => plugin.name === "harness:bundled-notices")
  const tailwind = config.plugins.findIndex(plugin => plugin.name.startsWith("@tailwindcss/vite"))
  assert.ok(notices >= 0 && tailwind > notices)
  assert.equal(config.build.license.fileName, "THIRD-PARTY-LICENSES.json")
})

test("bundled parser and scroll licenses come from the locked npm packages", () => {
  const names = ["react-property", "react-remove-scroll-bar"]
  const contributions = names.map(name => ({ id: require.resolve(name), kind: "javascript" }))
  const notices = generateNotices({ contributions })
  const lock = JSON.parse(readFileSync(new URL("../../package-lock.json", import.meta.url), "utf8"))
  for (const name of names) {
    const notice = notices.find(item => item.name === name)
    assert.ok(notice, `missing notice for ${name}`)
    assert.equal(notice.integrity, lock.packages[`node_modules/${name}`].integrity)
    assert.equal(notice.legalSource, undefined)
    assert.equal(notice.files.find(file => file.file === "LICENSE")?.text,
      readFileSync(new URL(`../../node_modules/${name}/LICENSE`, import.meta.url), "utf8"))
  }
})

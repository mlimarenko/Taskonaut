import assert from "node:assert/strict"
import test from "node:test"
import {
  BRAND_PRESETS, BRAND_PREVIEW_STORAGE_KEY, boundedMonogram, brandFaviconDataUrl, brandMonogram,
  brandOverrideCss, brandPreviewFromIdentity, brandPreviewMarkIcon, brandPreviewTabIcon,
  contrastRatio, deriveBrandPalette, normalizeHexAccent, readStoredBrandPreview,
  resetStoredBrandPreview, sanitizeBrandPreview, sanitizeImageDataUrl, storeBrandPreview,
} from "./brand-preview.ts"

class MemoryStorage {
  private items = new Map<string, string>()
  getItem(key: string) { return this.items.get(key) ?? null }
  setItem(key: string, value: string) { this.items.set(key, value) }
  removeItem(key: string) { this.items.delete(key) }
}

function withStorage<T>(run: (store: MemoryStorage) => T): T {
  const descriptor = Object.getOwnPropertyDescriptor(globalThis, "localStorage")
  const store = new MemoryStorage()
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: store })
  try { return run(store) } finally {
    if (descriptor) Object.defineProperty(globalThis, "localStorage", descriptor)
    else delete (globalThis as { localStorage?: unknown }).localStorage
  }
}

test("a monogram keeps whole graphemes and a stable fallback", () => {
  assert.equal(brandMonogram("  taskonaut"), "T")
  assert.equal(brandMonogram(""), "?")
  assert.equal(boundedMonogram("🚀🌍moon"), "🚀🌍")
  assert.equal(boundedMonogram("a"), "a")
})

test("a preview accepts 7 presets, custom #rrggbb hex and safe image data URLs", () => {
  assert.deepEqual(sanitizeBrandPreview({ name: "  Acme  ", monogram: "ac", accent: "teal" }),
    { name: "Acme", monogram: "ac", accent: "teal" })
  assert.equal(sanitizeBrandPreview({ name: "Acme", monogram: "a", accent: "violet" })?.accent, "violet")
  assert.equal(sanitizeBrandPreview({ name: "Acme", monogram: "a", accent: "plum" })?.accent, "#794079")
  assert.equal(sanitizeBrandPreview({ name: "Acme", monogram: "a", accent: "#894EEF" })?.accent, "#894eef")
  assert.equal(sanitizeBrandPreview({ name: "Acme", monogram: "a", accent: "green" })?.accent, "blue")
  assert.equal(sanitizeBrandPreview({ name: "a".repeat(80), monogram: "a" })?.name.length, 48)
  assert.equal(sanitizeBrandPreview({ name: "", monogram: "a" }), null)
  assert.equal(sanitizeBrandPreview({ name: "Acme", monogram: "" }), null)
  assert.equal(sanitizeBrandPreview(null), null)
  assert.equal(sanitizeBrandPreview("taskonaut"), null)

  const png = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
  const withAssets = sanitizeBrandPreview({ name: "Acme", monogram: "A", accent: "#894eef", logoDataUrl: png, faviconDataUrl: png })
  assert.equal(withAssets?.logoDataUrl, png)
  assert.equal(withAssets?.faviconDataUrl, png)
  assert.equal(sanitizeImageDataUrl("javascript:alert(1)"), null)
  assert.equal(sanitizeImageDataUrl("https://example.com/logo.png"), null)
  assert.equal(normalizeHexAccent("894EEF"), "#894eef")
  assert.equal(normalizeHexAccent("#fff"), null)
})

test("derived light and dark palettes meet WCAG AA 4.5:1 contrast for all 7 presets and extreme custom colors", () => {
  const samples = [...BRAND_PRESETS.map(preset => preset.id), "#894eef", "#ffff00", "#050505", "#ff66aa", "#00ff88"]
  for (const sample of samples) {
    const palette = deriveBrandPalette(sample)
    assert.ok(palette.light.contrastOnSurface >= 4.5, `${sample} light surface contrast ${palette.light.contrastOnSurface}`)
    assert.ok(palette.light.contrastOnAction >= 4.5, `${sample} light action contrast ${palette.light.contrastOnAction}`)
    assert.ok(palette.dark.contrastOnSurface >= 4.5, `${sample} dark surface contrast ${palette.dark.contrastOnSurface}`)
    assert.ok(palette.dark.contrastOnAction >= 4.5, `${sample} dark action contrast ${palette.dark.contrastOnAction}`)
    assert.ok(contrastRatio(palette.light.accent, palette.light.on) >= 4.5)
    assert.ok(contrastRatio(palette.dark.accent, palette.dark.on) >= 4.5)
  }
  const css = brandOverrideCss("#894eef")
  assert.ok(css.includes(":root {"))
  assert.ok(css.includes('html[data-theme="light"] {'))
  assert.ok(css.includes("--ui-primary:"))
  assert.equal(css.includes("--pui-"), false)
  assert.equal(css.includes("--ui-danger"), false)
  assert.equal(css.includes("--ui-success"), false)
})

test("an incomplete installation identity still starts from a valid preview", () => {
  assert.deepEqual(brandPreviewFromIdentity("", "plum"), { name: "Taskonaut", monogram: "T", accent: "#794079" })
  assert.deepEqual(brandPreviewFromIdentity("Acme", "#894EEF"), { name: "Acme", monogram: "A", accent: "#894eef" })
  assert.deepEqual(brandPreviewFromIdentity("Acme", "nonsense"), { name: "Acme", monogram: "A", accent: "blue" })
})

test("the tab icon uses its own favicon and falls back to the monogram, independent of the logo", () => {
  const url = brandFaviconDataUrl("<&", "#315bcb", "#ffffff")
  assert.ok(url.startsWith("data:image/svg+xml,"))
  const svg = decodeURIComponent(url.slice("data:image/svg+xml,".length))
  assert.match(svg, /^<svg /)
  assert.ok(svg.includes('fill="#315bcb"'))
  assert.ok(svg.includes('fill="#ffffff"'))
  assert.ok(svg.includes("&lt;&amp;"))
  assert.equal(svg.includes("<&"), false)

  const logo = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
  const favicon = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII="
  const identity = { name: "Acme", monogram: "A", accent: "violet" } as const

  assert.equal(brandPreviewMarkIcon({ ...identity, logoDataUrl: logo }), logo)
  assert.equal(brandPreviewTabIcon({ ...identity, faviconDataUrl: favicon }), favicon)
  assert.equal(brandPreviewTabIcon({ ...identity, logoDataUrl: logo, faviconDataUrl: favicon }), favicon)

  const monogramTabIcon = brandPreviewTabIcon({ ...identity, logoDataUrl: logo })
  assert.notEqual(monogramTabIcon, logo)
  assert.ok(monogramTabIcon.startsWith("data:image/svg+xml,"))
  assert.equal(brandPreviewTabIcon({ ...identity, logoDataUrl: logo, faviconDataUrl: null }), monogramTabIcon)
  assert.equal(brandPreviewMarkIcon({ ...identity, faviconDataUrl: favicon }).startsWith("data:image/svg+xml,"), true)
})

test("the browser preview round-trips and clears only its own Taskonaut key", () => withStorage(store => {
  const value = { name: "Acme", monogram: "A", accent: "#894eef" }
  assert.equal(storeBrandPreview(value), true)
  assert.deepEqual(JSON.parse(store.getItem(BRAND_PREVIEW_STORAGE_KEY) ?? "null"), value)
  assert.deepEqual(readStoredBrandPreview(), value)
  assert.equal(storeBrandPreview({ name: "", monogram: "", accent: "blue" }), false)
  assert.equal(resetStoredBrandPreview(), true)
  assert.equal(store.getItem(BRAND_PREVIEW_STORAGE_KEY), null)
  store.setItem("taskonaut-appearance", "light")
  storeBrandPreview(value)
  resetStoredBrandPreview()
  assert.equal(store.getItem("taskonaut-appearance"), "light")
}))

test("broken browser storage never fails the page", () => withStorage(store => {
  store.setItem(BRAND_PREVIEW_STORAGE_KEY, "{not json")
  assert.equal(readStoredBrandPreview(), null)
  store.setItem(BRAND_PREVIEW_STORAGE_KEY, JSON.stringify({ name: "", monogram: "" }))
  assert.equal(readStoredBrandPreview(), null)
}))

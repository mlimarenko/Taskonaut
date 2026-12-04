import assert from "node:assert/strict"
import test from "node:test"
import {
  BRAND_PREVIEW_STORAGE_KEY, boundedMonogram, brandFaviconDataUrl, brandMonogram, brandPreviewFromIdentity,
  readStoredBrandPreview, resetStoredBrandPreview, sanitizeBrandPreview, storeBrandPreview,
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

test("a preview accepts only a bounded name and monogram", () => {
  assert.deepEqual(sanitizeBrandPreview({ name: "  Acme  ", monogram: "ac", accent: "teal" }),
    { name: "Acme", monogram: "ac", accent: "teal" })
  assert.equal(sanitizeBrandPreview({ name: "Acme", monogram: "a", accent: "green" })?.accent, "blue")
  assert.equal(sanitizeBrandPreview({ name: "a".repeat(80), monogram: "a" })?.name.length, 48)
  assert.equal(sanitizeBrandPreview({ name: "", monogram: "a" }), null)
  assert.equal(sanitizeBrandPreview({ name: "Acme", monogram: "" }), null)
  assert.equal(sanitizeBrandPreview(null), null)
  assert.equal(sanitizeBrandPreview("taskonaut"), null)
})

test("an incomplete installation identity still starts from a valid preview", () => {
  assert.deepEqual(brandPreviewFromIdentity("", "plum"), { name: "Taskonaut", monogram: "T", accent: "plum" })
  assert.deepEqual(brandPreviewFromIdentity("Acme", "nonsense"), { name: "Acme", monogram: "A", accent: "blue" })
})

test("the tab icon uses the passed tokens and keeps markup out of the glyph", () => {
  const url = brandFaviconDataUrl("<&", "#315bcb", "#ffffff")
  assert.ok(url.startsWith("data:image/svg+xml,"))
  const svg = decodeURIComponent(url.slice("data:image/svg+xml,".length))
  assert.match(svg, /^<svg /)
  assert.ok(svg.includes('fill="#315bcb"'))
  assert.ok(svg.includes('fill="#ffffff"'))
  assert.ok(svg.includes("&lt;&amp;"))
  assert.equal(svg.includes("<&"), false)
})

test("the browser preview round-trips and clears only its own Taskonaut key", () => withStorage(store => {
  const value = { name: "Acme", monogram: "A", accent: "teal" as const }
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

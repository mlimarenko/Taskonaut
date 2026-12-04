/** Installation-brand primitives shared by the shell, preview and tests. */
export const BRAND_ACCENTS = ["blue", "teal", "plum"] as const
export type BrandAccent = (typeof BRAND_ACCENTS)[number]

export const BRAND_PREVIEW_STORAGE_KEY = "taskonaut-brand-preview"
export const BRAND_NAME_LIMIT = 48
export const BRAND_MONOGRAM_LIMIT = 2

export interface BrandPreviewValue {
  name: string
  monogram: string
  accent: BrandAccent
}

export function isBrandAccent(value: unknown): value is BrandAccent {
  return typeof value === "string" && (BRAND_ACCENTS as readonly string[]).includes(value)
}

/** One grapheme for a mark or tab icon, matching the value the server bounds. */
export function brandMonogram(name: string): string {
  const first = Array.from(name.trim())[0]
  return first ? first.toUpperCase() : "?"
}

/** Keep 1–2 graphemes rather than UTF-16 units, so an emoji or accent stays whole. */
export function boundedMonogram(value: string): string {
  return Array.from(value.trim()).slice(0, BRAND_MONOGRAM_LIMIT).join("")
}

/** One valid local preview, or null while the form is still incomplete. */
export function sanitizeBrandPreview(raw: unknown): BrandPreviewValue | null {
  if (!raw || typeof raw !== "object") return null
  const source = raw as Record<string, unknown>
  const name = Array.from(String(source.name ?? "").trim()).slice(0, BRAND_NAME_LIMIT).join("")
  const monogram = boundedMonogram(String(source.monogram ?? ""))
  if (!name || !monogram) return null
  return { name, monogram, accent: isBrandAccent(source.accent) ? source.accent : "blue" }
}

/** The installation identity is always a valid starting preview. */
export function brandPreviewFromIdentity(name: string, accent: string): BrandPreviewValue {
  const clean = Array.from(name.trim()).slice(0, BRAND_NAME_LIMIT).join("") || "Taskonaut"
  return { name: clean, monogram: brandMonogram(clean), accent: isBrandAccent(accent) ? accent : "blue" }
}

function previewStorage(): Storage | undefined {
  try { return globalThis.localStorage } catch { return undefined }
}

export type BrandTheme = "light" | "dark"

/** The installed palette token for one accent in one theme; empty without a document. */
export function brandPalette(accent: BrandAccent, mode: BrandTheme): { accent: string; on: string } {
  if (typeof document === "undefined") return { accent: "", on: "" }
  const style = getComputedStyle(document.documentElement)
  return {
    accent: style.getPropertyValue(`--brand-${accent}-${mode}`).trim(),
    on: style.getPropertyValue(`--brand-${accent}-on-${mode}`).trim(),
  }
}

/** A tab icon from the same light accent token the shell uses, never a second palette. */
export function brandPreviewTabIcon(value: BrandPreviewValue): string {
  const light = brandPalette(value.accent, "light")
  return light.accent && light.on ? brandFaviconDataUrl(value.monogram, light.accent, light.on) : ""
}

export function readStoredBrandPreview(): BrandPreviewValue | null {
  const store = previewStorage()
  if (!store) return null
  try {
    const raw = store.getItem(BRAND_PREVIEW_STORAGE_KEY)
    return raw ? sanitizeBrandPreview(JSON.parse(raw)) : null
  } catch {
    return null
  }
}

export function resetStoredBrandPreview(): boolean {
  return storeBrandPreview(null)
}

export function storeBrandPreview(value: BrandPreviewValue | null): boolean {
  const store = previewStorage()
  if (!store) return false
  try {
    if (value === null) {
      store.removeItem(BRAND_PREVIEW_STORAGE_KEY)
      return true
    }
    const clean = sanitizeBrandPreview(value)
    if (!clean) return false
    store.setItem(BRAND_PREVIEW_STORAGE_KEY, JSON.stringify(clean))
    return true
  } catch {
    return false
  }
}

function escapeXml(value: string): string {
  return value.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;")
}

/** A tab icon built from the same accent tokens as the shell, not a second palette. */
export function brandFaviconDataUrl(monogram: string, accent: string, onAccent: string): string {
  const glyph = escapeXml(boundedMonogram(monogram) || "?")
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect width="32" height="32" rx="7" fill="${escapeXml(accent)}"/><text x="16" y="22" text-anchor="middle" font-family="Medeo Sans, system-ui, sans-serif" font-size="15" font-weight="650" fill="${escapeXml(onAccent)}">${glyph}</text></svg>`
  return `data:image/svg+xml,${encodeURIComponent(svg)}`
}

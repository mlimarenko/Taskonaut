/**
 * White-label branding primitives and WCAG 2.2 AA palette engine.
 *
 * Supports 7 curated Piping.Space presets plus any custom #rrggbb hex color,
 * deriving contrast-checked light and dark accent tokens without altering
 * neutral surfaces or semantic status colors (success/warning/danger/merged).
 */

export interface BrandPreset {
  readonly id: BrandPresetId
  readonly hex: string
  readonly labelKey: `shell.brandAccent${Capitalize<BrandPresetId>}`
}

export const BRAND_PRESET_IDS = ["teal", "amber", "blue", "violet", "emerald", "rose", "cyan"] as const
export type BrandPresetId = (typeof BRAND_PRESET_IDS)[number]

/** Legacy preset kept for existing deployments; new UI presents the 7 curated presets + custom hex. */
export const LEGACY_BRAND_ACCENTS = ["plum"] as const
export type BrandAccent = BrandPresetId | (typeof LEGACY_BRAND_ACCENTS)[number] | `#${string}`

export const BRAND_ACCENTS = BRAND_PRESET_IDS

export const BRAND_PRESETS: readonly BrandPreset[] = [
  { id: "teal", hex: "#0e7469", labelKey: "shell.brandAccentTeal" },
  { id: "amber", hex: "#d97706", labelKey: "shell.brandAccentAmber" },
  { id: "blue", hex: "#315bcb", labelKey: "shell.brandAccentBlue" },
  { id: "violet", hex: "#7c3aed", labelKey: "shell.brandAccentViolet" },
  { id: "emerald", hex: "#0f8a5f", labelKey: "shell.brandAccentEmerald" },
  { id: "rose", hex: "#d42b57", labelKey: "shell.brandAccentRose" },
  { id: "cyan", hex: "#0885a6", labelKey: "shell.brandAccentCyan" },
] as const

const PRESET_HEX: Record<string, string> = {
  ...Object.fromEntries(BRAND_PRESETS.map(preset => [preset.id, preset.hex])),
  plum: "#794079",
}

export const BRAND_PREVIEW_STORAGE_KEY = "taskonaut-brand-preview"
export const BRAND_STYLE_ELEMENT_ID = "taskonaut-brand-overrides"
export const BRAND_NAME_LIMIT = 48
export const BRAND_MONOGRAM_LIMIT = 2
export const BRAND_IMAGE_DATA_LIMIT = 180_000

const HEX_PATTERN = /^#([0-9a-fA-F]{6})$/
const IMAGE_DATA_URL_PATTERN = /^data:image\/(?:png|jpeg|webp|x-icon|vnd\.microsoft\.icon|svg\+xml);base64,[A-Za-z0-9+/=]+$/

export interface BrandPreviewValue {
  name: string
  monogram: string
  accent: string
  logoDataUrl?: string | null
  faviconDataUrl?: string | null
}

export interface Hsl {
  h: number
  s: number
  l: number
}

export interface DerivedThemeTokens {
  accent: string
  on: string
  selection: string
  focusRing: string
  contrastOnSurface: number
  contrastOnAction: number
}

export interface DerivedBrandPalette {
  baseHex: string
  light: DerivedThemeTokens
  dark: DerivedThemeTokens
}

export function normalizeHexAccent(value: unknown): `#${string}` | null {
  if (typeof value !== "string") return null
  const trimmed = value.trim()
  const prefixed = trimmed.startsWith("#") ? trimmed : `#${trimmed}`
  if (!HEX_PATTERN.test(prefixed)) return null
  return prefixed.toLowerCase() as `#${string}`
}

export function isBrandPreset(value: unknown): value is BrandPresetId {
  return typeof value === "string" && (BRAND_PRESET_IDS as readonly string[]).includes(value)
}

export function isBrandAccent(value: unknown): value is BrandAccent {
  if (typeof value !== "string") return false
  const trimmed = value.trim()
  return trimmed in PRESET_HEX || HEX_PATTERN.test(trimmed)
}

export function accentToHex(accent: string): `#${string}` {
  const trimmed = accent.trim()
  if (trimmed in PRESET_HEX) return PRESET_HEX[trimmed] as `#${string}`
  return normalizeHexAccent(trimmed) ?? "#315bcb"
}

export function sanitizeImageDataUrl(value: unknown): string | null {
  if (typeof value !== "string") return null
  const trimmed = value.trim()
  if (!trimmed || trimmed.length > BRAND_IMAGE_DATA_LIMIT) return null
  return IMAGE_DATA_URL_PATTERN.test(trimmed) ? trimmed : null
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
  const rawAccent = typeof source.accent === "string" ? source.accent.trim() : ""
  const accent = rawAccent in PRESET_HEX
    ? rawAccent
    : (normalizeHexAccent(rawAccent) ?? "blue")
  const logoDataUrl = sanitizeImageDataUrl(source.logoDataUrl)
  const faviconDataUrl = sanitizeImageDataUrl(source.faviconDataUrl)
  const result: BrandPreviewValue = { name, monogram, accent }
  if (logoDataUrl) result.logoDataUrl = logoDataUrl
  if (faviconDataUrl) result.faviconDataUrl = faviconDataUrl
  return result
}

/** The installation identity is always a valid starting preview. */
export function brandPreviewFromIdentity(name: string, accent: string): BrandPreviewValue {
  const clean = Array.from(name.trim()).slice(0, BRAND_NAME_LIMIT).join("") || "Taskonaut"
  const trimmed = accent.trim()
  const resolved = trimmed in PRESET_HEX ? trimmed : (normalizeHexAccent(trimmed) ?? "blue")
  return { name: clean, monogram: brandMonogram(clean), accent: resolved }
}

// ── WCAG 2.2 AA color math ──────────────────────────────────────────────────

const clamp = (n: number, lo: number, hi: number): number => Math.min(hi, Math.max(lo, n))
const round = (n: number): number => Math.round(n)

export function hexToHsl(hex: string): Hsl {
  const normalized = normalizeHexAccent(hex) ?? "#315bcb"
  const r = Number.parseInt(normalized.slice(1, 3), 16) / 255
  const g = Number.parseInt(normalized.slice(3, 5), 16) / 255
  const b = Number.parseInt(normalized.slice(5, 7), 16) / 255
  const max = Math.max(r, g, b)
  const min = Math.min(r, g, b)
  const d = max - min
  let h = 0
  if (d !== 0) {
    if (max === r) h = ((g - b) / d) % 6
    else if (max === g) h = (b - r) / d + 2
    else h = (r - g) / d + 4
    h *= 60
    if (h < 0) h += 360
  }
  const l = (max + min) / 2
  const s = d === 0 ? 0 : d / (1 - Math.abs(2 * l - 1))
  return { h: round(h), s: round(s * 100), l: round(l * 100) }
}

export function hslToHex({ h, s, l }: Hsl): `#${string}` {
  const sN = clamp(s, 0, 100) / 100
  const lN = clamp(l, 0, 100) / 100
  const c = (1 - Math.abs(2 * lN - 1)) * sN
  const hp = (((h % 360) + 360) % 360) / 60
  const x = c * (1 - Math.abs((hp % 2) - 1))
  let r: number, g: number, b: number
  if (hp < 1) [r, g, b] = [c, x, 0]
  else if (hp < 2) [r, g, b] = [x, c, 0]
  else if (hp < 3) [r, g, b] = [0, c, x]
  else if (hp < 4) [r, g, b] = [0, x, c]
  else if (hp < 5) [r, g, b] = [x, 0, c]
  else [r, g, b] = [c, 0, x]
  const m = lN - c / 2
  const byte = (v: number) => round(clamp((v + m) * 255, 0, 255)).toString(16).padStart(2, "0")
  return `#${byte(r)}${byte(g)}${byte(b)}` as `#${string}`
}

export function relativeLuminance(hex: string): number {
  const normalized = normalizeHexAccent(hex) ?? "#000000"
  const [r, g, b] = [1, 3, 5].map(offset => {
    const channel = Number.parseInt(normalized.slice(offset, offset + 2), 16) / 255
    return channel <= 0.04045 ? channel / 12.92 : ((channel + 0.055) / 1.055) ** 2.4
  })
  return r * 0.2126 + g * 0.7152 + b * 0.0722
}

export function contrastRatio(firstHex: string, secondHex: string): number {
  const a = relativeLuminance(firstHex)
  const b = relativeLuminance(secondHex)
  return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05)
}

function bestForeground(bgHex: string): { hex: string; ratio: number } {
  const darkInk = "#13203a"
  const lightInk = "#ffffff"
  const darkRatio = contrastRatio(bgHex, darkInk)
  const lightRatio = contrastRatio(bgHex, lightInk)
  return darkRatio >= lightRatio ? { hex: darkInk, ratio: darkRatio } : { hex: lightInk, ratio: lightRatio }
}

function adjustLightnessForContrast(base: Hsl, surfaces: readonly string[], direction: -1 | 1, minRatio = 4.5): Hsl {
  const candidate: Hsl = { h: base.h, s: base.s, l: round(base.l) }
  while (candidate.l > 8 && candidate.l < 92) {
    const hex = hslToHex(candidate)
    if (surfaces.every(surface => contrastRatio(hex, surface) >= minRatio)) break
    candidate.l += direction
  }
  return candidate
}

const LIGHT_SURFACES = ["#ffffff", "#f0f3f8"] as const
const DARK_SURFACES = ["#1d2633", "#151b25"] as const

/** Derive contrast-safe light & dark tokens for any preset id or #rrggbb hex. */
export function deriveBrandPalette(accent: string): DerivedBrandPalette {
  const baseHex = accentToHex(accent)
  const base = hexToHsl(baseHex)

  // Light theme: rich readable primary against white/subtle surfaces with >=4.5:1 text contrast.
  const lightSeed: Hsl = { h: base.h, s: clamp(base.s, 28, 92), l: clamp(base.l, 22, 52) }
  const lightPrimaryHsl = adjustLightnessForContrast(lightSeed, LIGHT_SURFACES, -1, 4.5)
  const lightPrimary = hslToHex(lightPrimaryHsl)
  const lightFg = bestForeground(lightPrimary)
  const lightSelection = hslToHex({ h: base.h, s: clamp(Math.min(base.s, 58), 18, 58), l: 93 })

  // Dark theme: luminous readable primary against dark canvas/surface with >=4.5:1 contrast.
  const darkSeed: Hsl = { h: base.h, s: clamp(base.s, 32, 95), l: clamp(Math.max(base.l, 64), 64, 78) }
  const darkPrimaryHsl = adjustLightnessForContrast(darkSeed, DARK_SURFACES, 1, 4.5)
  const darkPrimary = hslToHex(darkPrimaryHsl)
  const darkFg = bestForeground(darkPrimary)
  const darkSelection = hslToHex({ h: base.h, s: clamp(Math.min(base.s, 48), 18, 48), l: 21 })

  return {
    baseHex,
    light: {
      accent: lightPrimary,
      on: lightFg.hex,
      selection: lightSelection,
      focusRing: `${lightPrimary}38`,
      contrastOnSurface: Number(contrastRatio(lightPrimary, LIGHT_SURFACES[0]).toFixed(2)),
      contrastOnAction: Number(lightFg.ratio.toFixed(2)),
    },
    dark: {
      accent: darkPrimary,
      on: darkFg.hex,
      selection: darkSelection,
      focusRing: `${darkPrimary}44`,
      contrastOnSurface: Number(contrastRatio(darkPrimary, DARK_SURFACES[0]).toFixed(2)),
      contrastOnAction: Number(darkFg.ratio.toFixed(2)),
    },
  }
}

export type BrandTheme = "light" | "dark"

/** The derived palette token for one accent in one theme; works in browser and SSR/tests. */
export function brandPalette(accent: string, mode: BrandTheme): { accent: string; on: string } {
  const derived = deriveBrandPalette(accent)[mode]
  return { accent: derived.accent, on: derived.on }
}

/** Inline CSS variables for scoping a single theme preview card (light or dark). */
export function brandPreviewScopeVars(accent: string, mode: BrandTheme): Record<string, string> {
  const tokens = deriveBrandPalette(accent)[mode]
  return {
    "--ui-primary": tokens.accent,
    "--ui-primary-foreground": tokens.on,
    "--ui-selection": tokens.selection,
    "--ui-focus-border": tokens.accent,
    "--ui-focus-ring": tokens.focusRing,
    "--ui-headline-accent": tokens.accent,
    "--pui-accent": tokens.accent,
    "--pui-accent-fg": tokens.on,
    "--pui-highlight": tokens.selection,
    "--pui-focus": tokens.accent,
  }
}

/** Build the runtime <style> rules for an active accent (preset or custom #rrggbb). */
export function brandOverrideCss(accent: string): string {
  const palette = deriveBrandPalette(accent)
  const block = (tokens: DerivedThemeTokens) => [
    `  --ui-primary: ${tokens.accent};`,
    `  --ui-primary-foreground: ${tokens.on};`,
    `  --ui-selection: ${tokens.selection};`,
    `  --ui-focus-border: ${tokens.accent};`,
    `  --ui-focus-ring: ${tokens.focusRing};`,
    `  --ui-headline-accent: ${tokens.accent};`,
    `  --pui-accent: ${tokens.accent};`,
    `  --pui-accent-fg: ${tokens.on};`,
    `  --pui-highlight: ${tokens.selection};`,
    `  --pui-focus: ${tokens.accent};`,
  ].join("\n")
  return [
    `:root {\n${block(palette.dark)}\n}`,
    `html[data-theme="light"] {\n${block(palette.light)}\n}`,
  ].join("\n")
}

/** Inject or remove the runtime brand palette override stylesheet. */
export function applyBrandOverrideStyle(accent: string | null): void {
  if (typeof document === "undefined") return
  const existing = document.getElementById(BRAND_STYLE_ELEMENT_ID)
  if (!accent || accent === "blue") {
    existing?.remove()
    return
  }
  const css = brandOverrideCss(accent)
  if (existing) {
    existing.textContent = css
    return
  }
  const style = document.createElement("style")
  style.id = BRAND_STYLE_ELEMENT_ID
  style.textContent = css
  document.head.appendChild(style)
}

/** A tab icon from the uploaded favicon/logo or the derived light accent token. */
export function brandPreviewTabIcon(value: BrandPreviewValue): string {
  if (value.faviconDataUrl) return value.faviconDataUrl
  if (value.logoDataUrl) return value.logoDataUrl
  const light = brandPalette(value.accent, "light")
  return brandFaviconDataUrl(value.monogram, light.accent, light.on)
}

/** Primary sidebar/masthead logo: uploaded logo, else monogram SVG in the active accent. */
export function brandPreviewMarkIcon(value: BrandPreviewValue): string {
  if (value.logoDataUrl) return value.logoDataUrl
  const light = brandPalette(value.accent, "light")
  return brandFaviconDataUrl(value.monogram, light.accent, light.on)
}

function previewStorage(): Storage | undefined {
  try { return globalThis.localStorage } catch { return undefined }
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

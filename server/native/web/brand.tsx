import React, { useLayoutEffect, useState, useSyncExternalStore } from "react"
import { PanelLeftClose, PanelLeftOpen } from "lucide-react"
import { Button } from "@piping-space/ui"
import "./brand.css"
import { getBranding, resetSettingsBranding, updateSettingsBranding, type WorkspaceBrandingView } from "./generated/api"
import { useI18n } from "./i18n"
import {
  applyBrandOverrideStyle, brandMonogram, brandPreviewMarkIcon, brandPreviewTabIcon, isBrandAccent,
  sanitizeBrandPreview, type BrandAccent, type BrandPreviewValue,
} from "./brand-preview"

export { BRAND_ACCENTS, BRAND_PRESETS, isBrandAccent, type BrandAccent, type BrandPreset, type BrandPresetId, type BrandPreviewValue } from "./brand-preview"

export interface AppBrand {
  name: string
  icon: string
  iconType: string
  accent: BrandAccent
}

function readBrand(): AppBrand {
  const name = document.title.trim()
  const link = document.querySelector<HTMLLinkElement>("#app-icon")
  const icon = link?.getAttribute("href")
  if (!name || !icon) throw new Error("The web document is missing its brand.")
  const declared = document.documentElement.dataset.brandAccent
  return Object.freeze({
    name, icon, iconType: link?.getAttribute("type") || "image/png",
    accent: isBrandAccent(declared) ? declared : "blue",
  })
}

// Screens and tests can render the brand primitives without a browser document;
// a served document still has to declare every slot before the app starts.
export const appBrand: AppBrand = typeof document === "undefined"
  ? Object.freeze({ name: "Taskonaut", icon: "", iconType: "image/png", accent: "blue" })
  : readBrand()

function viewToValue(view: WorkspaceBrandingView): BrandPreviewValue {
  return {
    name: view.name,
    monogram: view.monogram,
    accent: view.accent,
    logoDataUrl: view.logo_data_url ?? null,
    faviconDataUrl: view.favicon_data_url ?? null,
  }
}

/* Server-persisted workspace branding hydrated via GET /api/branding, plus an
   ephemeral live preview while an administrator is editing the form. */
let serverBranding: WorkspaceBrandingView | null = null
let serverBrandValue: BrandPreviewValue | null = null
let livePreview: BrandPreviewValue | null = null
const previewListeners = new Set<() => void>()

export function currentWorkspaceBranding(): WorkspaceBrandingView | null {
  return serverBranding
}

export function currentBrandPreview(): BrandPreviewValue | null {
  return serverBrandValue
}

export function effectiveBrandPreview(): BrandPreviewValue | null {
  return livePreview ?? serverBrandValue
}

export function subscribeBrandPreview(listener: () => void): () => void {
  previewListeners.add(listener)
  return () => { previewListeners.delete(listener) }
}

function syncDocumentBrand(active: BrandPreviewValue | null) {
  if (typeof document === "undefined") return
  const root = document.documentElement
  const accent = active?.accent ?? serverBranding?.accent ?? appBrand.accent
  root.dataset.brandAccent = accent
  applyBrandOverrideStyle(accent)
  const link = document.querySelector<HTMLLinkElement>("#app-icon")
  if (!link) return
  if (!active) {
    link.setAttribute("type", appBrand.iconType)
    link.setAttribute("href", appBrand.icon)
    return
  }
  const icon = brandPreviewTabIcon(active)
  if (icon) {
    const isSvg = icon.startsWith("data:image/svg+xml")
    link.setAttribute("type", isSvg ? "image/svg+xml" : "image/png")
    link.setAttribute("href", icon)
    return
  }
  link.setAttribute("type", appBrand.iconType)
  link.setAttribute("href", appBrand.icon)
}

function notifyPreview() {
  for (const listener of previewListeners) listener()
}

function applyServerView(view: WorkspaceBrandingView) {
  serverBranding = view
  serverBrandValue = view.customized ? viewToValue(view) : null
  syncDocumentBrand(livePreview ?? serverBrandValue)
  notifyPreview()
}

export async function refreshWorkspaceBranding(signal?: AbortSignal): Promise<WorkspaceBrandingView | null> {
  try {
    const { data } = await getBranding({ signal })
    applyServerView(data)
    return data
  } catch {
    return null
  }
}

/** Temporarily preview an unsaved white-label draft in the live shell; pass null to restore saved state. */
export function setLiveBrandPreview(value: BrandPreviewValue | null): void {
  livePreview = value ? sanitizeBrandPreview(value) : null
  syncDocumentBrand(livePreview ?? serverBrandValue)
  notifyPreview()
}

/** Persist workspace branding on the server for all users (admin only). */
export async function saveWorkspaceBranding(value: BrandPreviewValue): Promise<WorkspaceBrandingView> {
  const clean = sanitizeBrandPreview(value)
  if (!clean) throw new Error("Invalid branding payload.")
  const { data } = await updateSettingsBranding({
    body: {
      name: clean.name,
      monogram: clean.monogram,
      accent: clean.accent,
      logo_data_url: clean.logoDataUrl ?? null,
      favicon_data_url: clean.faviconDataUrl ?? null,
    },
  })
  livePreview = null
  applyServerView(data)
  return data
}

/** Reset workspace branding on the server back to installation defaults (admin only). */
export async function resetWorkspaceBranding(): Promise<WorkspaceBrandingView> {
  const { data } = await resetSettingsBranding()
  livePreview = null
  applyServerView(data)
  return data
}

if (typeof document !== "undefined") {
  // Apply custom/non-blue accent immediately from SSR data-brand-accent before first paint.
  applyBrandOverrideStyle(appBrand.accent)
  void refreshWorkspaceBranding()
}

export function useDocumentTitle(section?: string | null) {
  const preview = useSyncExternalStore(subscribeBrandPreview, effectiveBrandPreview, () => null)
  const name = preview?.name ?? serverBranding?.name ?? appBrand.name
  useLayoutEffect(() => {
    if (section === null) return
    const title = section ? `${section} · ${name}` : name
    document.title = title
    return () => { if (document.title === title) document.title = name }
  }, [section, name])
}

export function BrandMark({ size, className, icon = appBrand.icon, name = appBrand.name }: {
  size: number
  className?: string
  icon?: string
  name?: string
}) {
  const [failedIcon, setFailedIcon] = useState<string | null>(null)
  const classes = className ? `brand-mark ${className}` : "brand-mark"
  if (!icon || failedIcon === icon) {
    return <span className={`${classes} brand-monogram`} style={{ width: size, height: size }} aria-hidden="true">{brandMonogram(name)}</span>
  }
  return <img className={classes} width={size} height={size} src={icon} alt="" onError={() => setFailedIcon(icon)} />
}

export function BrandIdentity({ size = 24 }: { size?: number }) {
  const preview = useSyncExternalStore(subscribeBrandPreview, effectiveBrandPreview, () => null)
  const name = preview?.name ?? serverBranding?.name ?? appBrand.name
  const icon = preview ? brandPreviewMarkIcon(preview) : appBrand.icon
  return <span className="brand-identity"><BrandMark size={size} icon={icon} name={name} /><span className="brand-name">{name}</span></span>
}

export function BrandLink({ onClick }: { onClick?: React.MouseEventHandler<HTMLAnchorElement> }) {
  const preview = useSyncExternalStore(subscribeBrandPreview, effectiveBrandPreview, () => null)
  return <a href="#" className="brand-link" title={preview?.name ?? serverBranding?.name ?? appBrand.name} onClick={onClick}><BrandIdentity /></a>
}

export function SidebarToggle({ collapsed, onToggle }: { collapsed: boolean; onToggle: () => void }) {
  const { t } = useI18n()
  const label = t(collapsed ? "common.openSidebar" : "common.closeSidebar")
  return <Button className="sidebar-toggle" variant="ghost" size="icon-xs" aria-label={label} title={label} aria-expanded={!collapsed} aria-controls="session-sidebar" onClick={onToggle}>
    {collapsed ? <PanelLeftOpen size={16} /> : <PanelLeftClose size={16} />}
  </Button>
}

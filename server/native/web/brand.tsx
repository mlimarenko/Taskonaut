import React, { useLayoutEffect, useState, useSyncExternalStore } from "react"
import { PanelLeftClose, PanelLeftOpen } from "lucide-react"
import { Button } from "@piping-space/ui"
import "./brand.css"
import { useI18n } from "./i18n"
import {
  brandMonogram, brandPreviewTabIcon, isBrandAccent, readStoredBrandPreview, resetStoredBrandPreview,
  sanitizeBrandPreview, storeBrandPreview, type BrandAccent, type BrandPreviewValue,
} from "./brand-preview"

export { BRAND_ACCENTS, isBrandAccent, type BrandAccent, type BrandPreviewValue } from "./brand-preview"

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

/* A browser-local identity preview. It is applied to this tab only and never
   written to the installation, its configuration or another user's session. */
let appliedPreview: BrandPreviewValue | null = typeof document === "undefined" ? null : readStoredBrandPreview()
const previewListeners = new Set<() => void>()

export function currentBrandPreview(): BrandPreviewValue | null {
  return appliedPreview
}

export function subscribeBrandPreview(listener: () => void): () => void {
  previewListeners.add(listener)
  return () => { previewListeners.delete(listener) }
}

function syncDocumentBrand(preview: BrandPreviewValue | null) {
  if (typeof document === "undefined") return
  const root = document.documentElement
  root.dataset.brandAccent = preview?.accent ?? appBrand.accent
  const link = document.querySelector<HTMLLinkElement>("#app-icon")
  if (!link) return
  if (!preview) {
    link.setAttribute("type", appBrand.iconType)
    link.setAttribute("href", appBrand.icon)
    return
  }
  const icon = brandPreviewTabIcon(preview)
  if (icon) {
    link.setAttribute("type", "image/svg+xml")
    link.setAttribute("href", icon)
    return
  }
  link.setAttribute("type", appBrand.iconType)
  link.setAttribute("href", appBrand.icon)
}

function notifyPreview() {
  for (const listener of previewListeners) listener()
}

export function applyBrandPreview(value: BrandPreviewValue): boolean {
  const clean = sanitizeBrandPreview(value)
  if (!clean || !storeBrandPreview(clean)) return false
  appliedPreview = clean
  syncDocumentBrand(clean)
  notifyPreview()
  return true
}

export function resetBrandPreview(): void {
  resetStoredBrandPreview()
  appliedPreview = null
  syncDocumentBrand(null)
  notifyPreview()
}

if (typeof document !== "undefined") syncDocumentBrand(appliedPreview)

export function useDocumentTitle(section?: string | null) {
  const preview = useSyncExternalStore(subscribeBrandPreview, currentBrandPreview, () => null)
  const name = preview?.name ?? appBrand.name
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
  const preview = useSyncExternalStore(subscribeBrandPreview, currentBrandPreview, () => null)
  const name = preview?.name ?? appBrand.name
  const icon = preview ? brandPreviewTabIcon(preview) : appBrand.icon
  return <span className="brand-identity"><BrandMark size={size} icon={icon} name={name} /><span className="brand-name">{name}</span></span>
}

export function BrandLink({ onClick }: { onClick?: React.MouseEventHandler<HTMLAnchorElement> }) {
  const preview = useSyncExternalStore(subscribeBrandPreview, currentBrandPreview, () => null)
  return <a href="#" className="brand-link" title={preview?.name ?? appBrand.name} onClick={onClick}><BrandIdentity /></a>
}

export function SidebarToggle({ collapsed, onToggle }: { collapsed: boolean; onToggle: () => void }) {
  const { t } = useI18n()
  const label = t(collapsed ? "common.openSidebar" : "common.closeSidebar")
  return <Button className="sidebar-toggle" variant="ghost" size="icon-xs" aria-label={label} title={label} aria-expanded={!collapsed} aria-controls="session-sidebar" onClick={onToggle}>
    {collapsed ? <PanelLeftOpen size={16} /> : <PanelLeftClose size={16} />}
  </Button>
}

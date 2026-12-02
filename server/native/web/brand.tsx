import React, { useLayoutEffect } from "react"
import { PanelLeftClose, PanelLeftOpen } from "lucide-react"
import { Button } from "@piping-space/ui"
import "./brand.css"
import { useI18n } from "./i18n"

function readBrand() {
  const name = document.title.trim()
  const icon = document.querySelector<HTMLLinkElement>("#app-icon")?.getAttribute("href")
  if (!name || !icon) throw new Error("The web document is missing its brand.")
  return Object.freeze({ name, icon })
}

export const appBrand = readBrand()

export function useDocumentTitle(section?: string | null) {
  useLayoutEffect(() => {
    if (section === null) return
    const title = section ? `${section} · ${appBrand.name}` : appBrand.name
    document.title = title
    return () => { if (document.title === title) document.title = appBrand.name }
  }, [section])
}

export function BrandMark({ size, className }: { size: number; className?: string }) {
  return <img className={className ? `brand-mark ${className}` : "brand-mark"} width={size} height={size} src={appBrand.icon} alt="" />
}

export function BrandIdentity({ size = 24 }: { size?: number }) {
  return <span className="brand-identity"><BrandMark size={size} /><span className="brand-name">{appBrand.name}</span></span>
}

export function BrandLink({ onClick }: { onClick?: React.MouseEventHandler<HTMLAnchorElement> }) {
  return <a href="#" className="brand-link" title={appBrand.name} onClick={onClick}><BrandIdentity /></a>
}

export function SidebarToggle({ collapsed, onToggle }: { collapsed: boolean; onToggle: () => void }) {
  const { t } = useI18n()
  const label = t(collapsed ? "common.openSidebar" : "common.closeSidebar")
  return <Button className="sidebar-toggle" variant="ghost" size="icon-xs" aria-label={label} title={label} aria-expanded={!collapsed} onClick={onToggle}>
    {collapsed ? <PanelLeftOpen size={16} /> : <PanelLeftClose size={16} />}
  </Button>
}

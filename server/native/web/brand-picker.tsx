import React, { useId, useState, useSyncExternalStore } from "react"
import { RotateCcw } from "lucide-react"
import { Button, Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle, DialogTrigger, Field, Select, TextField } from "@piping-space/ui"
import { currentAppearance, subscribeAppearance, type Appearance } from "./appearance"
import { appBrand, applyBrandPreview, BrandMark, currentBrandPreview, resetBrandPreview, subscribeBrandPreview } from "./brand"
import { useI18n } from "./i18n"
import {
  BRAND_ACCENTS, BRAND_MONOGRAM_LIMIT, BRAND_NAME_LIMIT, boundedMonogram, brandMonogram, brandPalette,
  brandPreviewFromIdentity, brandPreviewTabIcon, sanitizeBrandPreview,
  type BrandAccent, type BrandPreviewValue,
} from "./brand-preview"
import "./brand.css"

interface BrandPreviewLabels {
  trigger: string
  applied: string
  title: string
  description: string
  installation: string
  name: string
  monogram: string
  monogramHint: string
  accent: string
  accents: Record<BrandAccent, string>
  preview: string
  sampleAction: string
  light: string
  dark: string
  tabIcon: string
  apply: string
  applyFailed: string
  invalid: string
  reset: string
  note: string
  close: string
}

type Draft = BrandPreviewValue

function draftFrom(value: BrandPreviewValue): Draft {
  return { name: value.name, monogram: value.monogram, accent: value.accent }
}

/**
 * A browser-local identity preview. Applying it changes this tab's masthead,
 * title, tab icon and semantic accent; it never writes the installation brand
 * or another user's session, and the adjacent reset control returns to the
 * installation identity.
 */
export function BrandPreview() {
  const { t } = useI18n()
  const labels: BrandPreviewLabels = {
    trigger: t("shell.brand"),
    applied: t("shell.brandApplied"),
    title: t("shell.brandTitle"),
    description: t("shell.brandDescription"),
    installation: t("shell.brandInstallation"),
    name: t("shell.brandName"),
    monogram: t("shell.brandMonogram"),
    monogramHint: t("shell.brandMonogramHint"),
    accent: t("shell.brandAccent"),
    accents: { blue: t("shell.brandAccentBlue"), teal: t("shell.brandAccentTeal"), plum: t("shell.brandAccentPlum") },
    preview: t("shell.brandPreview"),
    sampleAction: t("shell.brandSampleAction"),
    light: t("shell.brandLight"),
    dark: t("shell.brandDark"),
    tabIcon: t("shell.brandTabIcon"),
    apply: t("shell.brandApply"),
    applyFailed: t("shell.brandApplyFailed"),
    invalid: t("shell.brandInvalid"),
    reset: t("shell.brandReset"),
    note: t("shell.brandNote"),
    close: t("shell.brandClose"),
  }
  const accentId = useId()
  const appearance = useSyncExternalStore(subscribeAppearance, currentAppearance, () => "dark" as Appearance)
  const applied = useSyncExternalStore(subscribeBrandPreview, currentBrandPreview, () => null)
  const [open, setOpen] = useState(false)
  const [draft, setDraft] = useState<Draft>(() => draftFrom(applied ?? brandPreviewFromIdentity(appBrand.name, appBrand.accent)))
  const [autoMonogram, setAutoMonogram] = useState(() => draft.monogram === brandMonogram(draft.name))
  const [status, setStatus] = useState("")

  const valid = sanitizeBrandPreview(draft)
  const preview: BrandPreviewValue = valid ?? {
    name: draft.name.trim() || appBrand.name,
    monogram: draft.monogram || brandMonogram(draft.name),
    accent: draft.accent,
  }
  const light = brandPalette(preview.accent, "light")
  const dark = brandPalette(preview.accent, "dark")
  const current = brandPalette(preview.accent, appearance)
  const appliedSwatch = applied ? brandPalette(applied.accent, appearance) : null
  const tabIcon = brandPreviewTabIcon(preview)

  const changeName = (name: string) => {
    setDraft(current => ({ ...current, name, monogram: autoMonogram ? brandMonogram(name) : current.monogram }))
    setStatus("")
  }

  const changeOpen = (next: boolean) => {
    setOpen(next)
    if (!next) return
    const active = currentBrandPreview()
    const start = active ?? brandPreviewFromIdentity(appBrand.name, appBrand.accent)
    setDraft(draftFrom(start))
    setAutoMonogram(start.monogram === brandMonogram(start.name))
    setStatus("")
  }

  const apply = () => {
    if (!valid) {
      setStatus(labels.invalid)
      return
    }
    if (!applyBrandPreview(valid)) {
      setStatus(labels.applyFailed)
      return
    }
    setStatus("")
    setOpen(false)
  }

  const reset = () => {
    resetBrandPreview()
    setDraft(draftFrom(brandPreviewFromIdentity(appBrand.name, appBrand.accent)))
    setAutoMonogram(true)
    setStatus("")
    setOpen(false)
  }

  return <span className={`brand-preview-control${applied ? " is-applied" : ""}`}>
    <Dialog open={open} onOpenChange={changeOpen}>
      <DialogTrigger asChild>
        <Button type="button" variant="ghost" size="sm" className="brand-preview-trigger"
          aria-label={applied ? `${labels.applied}: ${applied.name}` : labels.trigger}
          title={applied ? `${labels.applied}: ${applied.name}` : labels.trigger}>
          <span className="brand-preview-swatch" style={appliedSwatch ? { background: appliedSwatch.accent } : undefined} aria-hidden="true" />
          <span className="brand-preview-trigger-label">{applied ? labels.applied : labels.trigger}</span>
        </Button>
      </DialogTrigger>
      <DialogContent className="brand-preview-dialog" closeLabel={labels.close}>
        <DialogHeader>
          <DialogTitle>{labels.title}</DialogTitle>
          <DialogDescription>{labels.description}</DialogDescription>
        </DialogHeader>
        <div className="brand-preview-installation">
          <BrandMark size={32} />
          <div>
            <strong>{appBrand.name}</strong>
            <small>{labels.installation} · {labels.accents[appBrand.accent]}</small>
          </div>
        </div>
        <div className="brand-preview-fields">
          <TextField label={labels.name} value={draft.name} maxLength={BRAND_NAME_LIMIT} autoComplete="off" required onChange={event => changeName(event.target.value)} />
          <TextField label={labels.monogram} value={draft.monogram} maxLength={BRAND_MONOGRAM_LIMIT} autoComplete="off" spellCheck={false}
            description={labels.monogramHint} required onChange={event => {
              setDraft(current => ({ ...current, monogram: boundedMonogram(event.target.value) }))
              setAutoMonogram(false)
              setStatus("")
            }} />
          <Field id={accentId} label={labels.accent}>
            {control => <Select {...control} value={draft.accent} onChange={event => {
              setDraft(current => ({ ...current, accent: event.target.value as BrandAccent }))
              setStatus("")
            }}>
              {BRAND_ACCENTS.map(accent => <option key={accent} value={accent}>{labels.accents[accent]}</option>)}
            </Select>}
          </Field>
        </div>
        <section className="brand-preview-card" aria-label={labels.preview} style={{ "--brand-preview-accent": current.accent, "--brand-preview-on": current.on } as React.CSSProperties}>
          <div className="brand-preview-tab">
            {tabIcon && <img src={tabIcon} width={16} height={16} alt="" />}
            <span>{preview.name}</span>
            <small>{labels.tabIcon}</small>
          </div>
          <div className="brand-preview-surface">
            <span className="brand-monogram brand-preview-mark" aria-hidden="true">{preview.monogram}</span>
            <span className="brand-preview-copy"><strong>{preview.name}</strong><small>{labels.preview}</small></span>
            <span className="brand-preview-action" aria-hidden="true">{labels.sampleAction}</span>
            <span className="brand-preview-focus" aria-hidden="true" />
          </div>
          <dl className="brand-preview-tokens">
            <div><dt>{labels.light}</dt><dd><i style={{ background: light.accent }} aria-hidden="true" /><span>{light.accent}</span></dd></div>
            <div><dt>{labels.dark}</dt><dd><i style={{ background: dark.accent }} aria-hidden="true" /><span>{dark.accent}</span></dd></div>
          </dl>
        </section>
        <p className="brand-preview-note">{labels.note}</p>
        {(status || applied) && <p className="brand-preview-status" role="status" aria-live="polite">{status || `${labels.applied}: ${applied?.name ?? ""}`}</p>}
        <DialogFooter>
          <Button type="button" variant="ghost" onClick={reset}>{labels.reset}</Button>
          <Button type="button" onClick={apply} disabled={!valid}>{labels.apply}</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
    {applied && <Button type="button" variant="ghost" size="icon-sm" className="brand-preview-reset"
      aria-label={labels.reset} title={labels.reset} onClick={resetBrandPreview}>
      <RotateCcw size={14} aria-hidden="true" />
    </Button>}
  </span>
}

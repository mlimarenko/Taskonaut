import React, { useEffect, useId, useRef, useState, useSyncExternalStore } from "react"
import { ArrowRight, Check, MessageSquare, Palette, RotateCcw, Search, Trash2, Upload, Workflow } from "lucide-react"
import { Button, Input, TextField } from "@/components/ui"
import { Card } from "@/components/ui/card"
import {
  appBrand, BrandMark, currentWorkspaceBranding, refreshWorkspaceBranding, resetWorkspaceBranding,
  saveWorkspaceBranding, setLiveBrandPreview, subscribeBrandPreview,
} from "./brand"
import { localizedError, useI18n } from "./i18n"
import {
  accentToHex, BRAND_IMAGE_DATA_LIMIT, BRAND_MONOGRAM_LIMIT, BRAND_NAME_LIMIT, BRAND_PRESETS,
  boundedMonogram, brandMonogram, brandPreviewFromIdentity, brandPreviewMarkIcon,
  brandPreviewScopeVars, brandPreviewTabIcon, deriveBrandPalette, isBrandPreset,
  normalizeHexAccent, sanitizeBrandPreview, sanitizeImageDataUrl,
  type BrandPreviewValue, type BrandTheme,
} from "./brand-preview"
import "./brand.css"

const ACCEPTED_IMAGE_TYPES = "image/png,image/jpeg,image/webp,image/svg+xml,image/x-icon,image/vnd.microsoft.icon,.png,.jpg,.jpeg,.webp,.svg,.ico"
const MAX_UPLOAD_BYTES = 128 * 1024

function readImageFile(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    if (file.size > MAX_UPLOAD_BYTES) {
      reject(new Error("size"))
      return
    }
    const reader = new FileReader()
    reader.onload = () => {
      const result = typeof reader.result === "string" ? reader.result : ""
      const clean = sanitizeImageDataUrl(result)
      if (!clean || clean.length > BRAND_IMAGE_DATA_LIMIT) {
        reject(new Error("format"))
        return
      }
      resolve(clean)
    }
    reader.onerror = () => reject(new Error("format"))
    reader.readAsDataURL(file)
  })
}

function sameBrandValue(a: BrandPreviewValue, b: BrandPreviewValue): boolean {
  return a.name === b.name
    && a.monogram === b.monogram
    && a.accent === b.accent
    && (a.logoDataUrl ?? null) === (b.logoDataUrl ?? null)
    && (a.faviconDataUrl ?? null) === (b.faviconDataUrl ?? null)
}

function DualThemePreviewCard({ mode, preview }: { mode: BrandTheme; preview: BrandPreviewValue }) {
  const { t } = useI18n()
  const markIcon = brandPreviewMarkIcon(preview)
  const tabIcon = brandPreviewTabIcon(preview)
  const scopeVars = brandPreviewScopeVars(preview.accent, mode)
  const label = mode === "light" ? t("shell.brandLightTheme") : t("shell.brandDarkTheme")

  return <section
    className={`wl-preview-card wl-preview-${mode}`}
    data-theme={mode}
    style={scopeVars as React.CSSProperties}
    aria-label={label}>
    <header className="wl-preview-header">
      <div className="wl-preview-tab">
        {tabIcon && <img src={tabIcon} width={14} height={14} alt="" />}
        <span>{preview.name}</span>
      </div>
      <span className="wl-preview-theme-label">{label}</span>
    </header>
    <div className="wl-preview-shell">
      <aside className="wl-preview-sidebar" aria-hidden="true">
        <div className="wl-preview-brand">
          <BrandMark size={20} icon={markIcon} name={preview.name} />
          <span>{preview.name}</span>
        </div>
        <div className="wl-preview-nav">
          <span className="wl-preview-nav-item is-active">
            <MessageSquare size={13} />
            <span>{t("shell.brandPreviewChat")}</span>
          </span>
          <span className="wl-preview-nav-item">
            <Workflow size={13} />
            <span>{t("shell.processes")}</span>
          </span>
        </div>
      </aside>
      <div className="wl-preview-main" aria-hidden="true">
        <div className="wl-preview-main-head">
          <strong>{t("shell.brandPreviewChat")}</strong>
          <span className="wl-preview-primary-btn">{t("shell.brandSampleAction")}</span>
        </div>
        <div className="wl-preview-input">
          <Search size={13} />
          <span>{t("shell.brandPreviewSearch")}</span>
        </div>
        <div className="wl-preview-statuses">
          <span className="wl-preview-status is-success">{t("shell.brandPreviewDone")}</span>
          <span className="wl-preview-status is-warning">{t("shell.brandPreviewRunning")}</span>
          <span className="wl-preview-status is-danger">{t("shell.brandPreviewError")}</span>
        </div>
      </div>
    </div>
  </section>
}

function AssetUploadSlot({
  label,
  dataUrl,
  fallbackUrl,
  disabled,
  onSelect,
  onClear,
}: {
  label: string
  dataUrl: string | null | undefined
  fallbackUrl: string
  disabled?: boolean
  onSelect: (file: File) => void
  onClear: () => void
}) {
  const { t } = useI18n()
  const inputRef = useRef<HTMLInputElement>(null)
  const inputId = useId()

  return <div className="wl-asset-slot">
    <span className="wl-asset-label" id={inputId}>{label}</span>
    <div className="wl-asset-tile">
      {dataUrl
        ? <img src={dataUrl} alt="" className="wl-asset-img" />
        : fallbackUrl
          ? <img src={fallbackUrl} alt="" className="wl-asset-img is-fallback" />
          : <Upload size={20} aria-hidden="true" className="wl-asset-placeholder" />}
    </div>
    <input
      ref={inputRef}
      type="file"
      accept={ACCEPTED_IMAGE_TYPES}
      hidden
      aria-labelledby={inputId}
      disabled={disabled}
      onChange={event => {
        const file = event.target.files?.[0]
        event.target.value = ""
        if (file) onSelect(file)
      }}
    />
    <div className="wl-asset-actions">
      <Button type="button" variant="outline" size="sm" disabled={disabled}
        aria-label={`${t("shell.brandChooseFile")}: ${label}`}
        onClick={() => inputRef.current?.click()}>
        <Upload size={14} aria-hidden="true" />
        <span>{t("shell.brandChooseFile")}</span>
      </Button>
      {dataUrl && !disabled && <Button type="button" variant="ghost" size="sm"
        aria-label={`${t("shell.brandRemoveFile")}: ${label}`}
        onClick={onClear}>
        <Trash2 size={14} aria-hidden="true" />
      </Button>}
    </div>
  </div>
}

/**
 * Full-page server-backed White Label & Appearance studio (`#settings/appearance`),
 * matching Piping.App and Starmin conventions with 7 curated presets,
 * custom #rrggbb color picker, logo/favicon upload and dual-theme preview.
 */
export function AppearancePage({ canEdit = true }: { canEdit?: boolean }) {
  const { t } = useI18n()
  const server = useSyncExternalStore(subscribeBrandPreview, currentWorkspaceBranding, () => null)
  const saved: BrandPreviewValue = server
    ? {
        name: server.name,
        monogram: server.monogram,
        accent: server.accent,
        logoDataUrl: server.logo_data_url ?? null,
        faviconDataUrl: server.favicon_data_url ?? null,
      }
    : brandPreviewFromIdentity(appBrand.name, appBrand.accent)

  const [draft, setDraft] = useState<BrandPreviewValue>(() => ({ ...saved }))
  const [hexInput, setHexInput] = useState<string>(() => accentToHex(saved.accent))
  const [autoMonogram, setAutoMonogram] = useState(() => saved.monogram === brandMonogram(saved.name))
  const [status, setStatus] = useState("")
  const [error, setError] = useState("")
  const [uploadError, setUploadError] = useState("")
  const [busy, setBusy] = useState(false)
  const [liveEnabled, setLiveEnabled] = useState(true)
  const syncedRevisionRef = useRef<string>("")

  const hexInputId = useId()
  const hexErrorId = useId()
  const invalidHex = normalizeHexAccent(hexInput) === null
  const colorPickerId = useId()

  useEffect(() => {
    const controller = new AbortController()
    void refreshWorkspaceBranding(controller.signal)
    return () => controller.abort()
  }, [])

  useEffect(() => {
    if (!server) return
    const key = `${server.name}|${server.monogram}|${server.accent}|${server.logo_data_url ?? ""}|${server.favicon_data_url ?? ""}|${server.customized}`
    if (syncedRevisionRef.current === key) return
    syncedRevisionRef.current = key
    const next: BrandPreviewValue = {
      name: server.name,
      monogram: server.monogram,
      accent: server.accent,
      logoDataUrl: server.logo_data_url ?? null,
      faviconDataUrl: server.favicon_data_url ?? null,
    }
    setDraft(next)
    setHexInput(accentToHex(next.accent))
    setAutoMonogram(next.monogram === brandMonogram(next.name))
  }, [server])

  const valid = sanitizeBrandPreview(draft)
  const preview: BrandPreviewValue = valid ?? {
    name: draft.name.trim() || appBrand.name,
    monogram: draft.monogram || brandMonogram(draft.name),
    accent: draft.accent,
    logoDataUrl: draft.logoDataUrl ?? null,
    faviconDataUrl: draft.faviconDataUrl ?? null,
  }
  const palette = deriveBrandPalette(preview.accent)
  const isCustomAccent = !isBrandPreset(draft.accent)
  const isDirty = !sameBrandValue(preview, saved)
  const customized = server?.customized ?? false
  const controlsDisabled = !canEdit || busy

  useEffect(() => {
    if (canEdit && liveEnabled && valid && isDirty) {
      setLiveBrandPreview(valid)
    } else {
      setLiveBrandPreview(null)
    }
    return () => { setLiveBrandPreview(null) }
  }, [canEdit, liveEnabled, valid?.name, valid?.monogram, valid?.accent, valid?.logoDataUrl, valid?.faviconDataUrl, isDirty])

  const changeName = (name: string) => {
    setDraft(current => ({
      ...current,
      name,
      monogram: autoMonogram ? brandMonogram(name) : current.monogram,
    }))
    setStatus("")
    setError("")
  }

  const selectPreset = (presetId: string, hex: string) => {
    if (controlsDisabled) return
    setDraft(current => ({ ...current, accent: presetId }))
    setHexInput(hex)
    setStatus("")
    setError("")
  }

  const changeCustomHex = (raw: string) => {
    setHexInput(raw)
    setStatus("")
    setError("")
    const normalized = normalizeHexAccent(raw)
    if (normalized) {
      setDraft(current => ({ ...current, accent: normalized }))
    }
  }

  const handleUpload = async (field: "logoDataUrl" | "faviconDataUrl", file: File) => {
    setUploadError("")
    setStatus("")
    setError("")
    try {
      const dataUrl = await readImageFile(file)
      setDraft(current => ({ ...current, [field]: dataUrl }))
    } catch (uploadErr) {
      const kind = uploadErr instanceof Error ? uploadErr.message : "format"
      setUploadError(t(kind === "size" ? "shell.brandFileTooLarge" : "shell.brandFileInvalid"))
    }
  }

  const save = async (event: React.FormEvent) => {
    event.preventDefault()
    if (!canEdit || busy || invalidHex) return
    if (!valid) {
      setError(t("shell.brandInvalid"))
      return
    }
    setBusy(true)
    setError("")
    setStatus("")
    try {
      await saveWorkspaceBranding(valid)
      setStatus(t("shell.brandSaved"))
    } catch (saveErr) {
      setError(localizedError(saveErr) || t("shell.brandApplyFailed"))
    } finally {
      setBusy(false)
    }
  }

  const reset = async () => {
    if (!canEdit || busy) return
    setBusy(true)
    setError("")
    setUploadError("")
    setStatus("")
    try {
      const defaults = await resetWorkspaceBranding()
      const fresh: BrandPreviewValue = {
        name: defaults.name,
        monogram: defaults.monogram,
        accent: defaults.accent,
        logoDataUrl: defaults.logo_data_url ?? null,
        faviconDataUrl: defaults.favicon_data_url ?? null,
      }
      setDraft(fresh)
      setHexInput(accentToHex(fresh.accent))
      setAutoMonogram(fresh.monogram === brandMonogram(fresh.name))
      setStatus(t("shell.brandResetDone"))
    } catch (resetErr) {
      setError(localizedError(resetErr) || t("shell.brandApplyFailed"))
    } finally {
      setBusy(false)
    }
  }

  return <form className="wl-page" onSubmit={event => { void save(event) }} noValidate>
    {!canEdit && <p className="ns-notice" role="status">{t("shell.brandAdminOnly")}</p>}

    <div className="wl-top-grid">
      <Card asChild><section className="wl-card" aria-labelledby="wl-identity-heading">
        <h2 id="wl-identity-heading" className="wl-card-title">{t("shell.brandName")}</h2>
        <div className="wl-identity-fields">
          <TextField
            label={t("shell.brandAppNameLabel")}
            value={draft.name}
            maxLength={BRAND_NAME_LIMIT}
            autoComplete="off"
            required
            disabled={controlsDisabled}
            description={t("shell.brandAppNameHint")}
            onChange={event => changeName(event.target.value)}
          />
          <TextField
            label={t("shell.brandMonogram")}
            value={draft.monogram}
            maxLength={BRAND_MONOGRAM_LIMIT}
            autoComplete="off"
            spellCheck={false}
            required
            disabled={controlsDisabled}
            description={t("shell.brandMonogramHint")}
            onChange={event => {
              setDraft(current => ({ ...current, monogram: boundedMonogram(event.target.value) }))
              setAutoMonogram(false)
              setStatus("")
              setError("")
            }}
          />
        </div>
      </section></Card>

      <Card asChild><section className="wl-card" aria-labelledby="wl-assets-heading">
        <h2 id="wl-assets-heading" className="wl-card-title">{t("shell.brandAssetsTitle")}</h2>
        <div className="wl-assets-grid">
          <AssetUploadSlot
            label={t("shell.brandLogo")}
            dataUrl={draft.logoDataUrl}
            fallbackUrl={brandPreviewMarkIcon(preview)}
            disabled={controlsDisabled}
            onSelect={file => void handleUpload("logoDataUrl", file)}
            onClear={() => { setDraft(current => ({ ...current, logoDataUrl: null })); setUploadError(""); setStatus("") }}
          />
          <AssetUploadSlot
            label={t("shell.brandFavicon")}
            dataUrl={draft.faviconDataUrl}
            fallbackUrl={brandPreviewTabIcon(preview)}
            disabled={controlsDisabled}
            onSelect={file => void handleUpload("faviconDataUrl", file)}
            onClear={() => { setDraft(current => ({ ...current, faviconDataUrl: null })); setUploadError(""); setStatus("") }}
          />
        </div>
        <p className="wl-hint">{t("shell.brandAssetsHint")}</p>
        {uploadError && <p className="wl-error" role="alert">{uploadError}</p>}
      </section></Card>
    </div>

    <Card asChild><section className="wl-card" aria-labelledby="wl-accent-heading">
      <div className="wl-card-head">
        <h2 id="wl-accent-heading" className="wl-card-title">{t("shell.brandAccent")}</h2>
        <p className="wl-hint">{t("shell.brandContrastHint", {
          light: palette.light.contrastOnSurface, dark: palette.dark.contrastOnSurface,
        })}</p>
      </div>

      <div className="wl-presets-grid" role="group" aria-label={t("shell.brandAccent")}>
        {BRAND_PRESETS.map(preset => {
          const selected = draft.accent === preset.id
          return <button
            key={preset.id}
            type="button"
            disabled={controlsDisabled}
            className={`wl-preset-card${selected ? " is-selected" : ""}`}
            aria-pressed={selected}
            onClick={() => selectPreset(preset.id, preset.hex)}>
            <span className="wl-preset-swatch" style={{ background: preset.hex }} aria-hidden="true">
              {selected && <Check size={14} strokeWidth={2.5} />}
            </span>
            <span className="wl-preset-label">{t(preset.labelKey)}</span>
          </button>
        })}
      </div>

      <div className="wl-custom-row">
        <span className={`wl-custom-tag${isCustomAccent ? " is-selected" : ""}`}>
          <Palette size={14} aria-hidden="true" />
          <span>{t("shell.brandCustom")}</span>
        </span>
        <label className="wl-color-picker-wrap" htmlFor={colorPickerId}>
          <span className="visually-hidden">{t("shell.brandCustomColorPicker")}</span>
          <input
            id={colorPickerId}
            type="color"
            className="wl-color-input"
            disabled={controlsDisabled}
            value={palette.baseHex}
            onChange={event => changeCustomHex(event.target.value)}
          />
        </label>
        <label className="visually-hidden" htmlFor={hexInputId}>{t("shell.brandHexLabel")}</label>
        <Input
          id={hexInputId}
          type="text"
          className="wl-hex-input"
          value={hexInput}
          spellCheck={false}
          autoComplete="off"
          disabled={controlsDisabled}
          aria-invalid={invalidHex}
          aria-describedby={invalidHex ? hexErrorId : undefined}
          placeholder="#315bcb"
          onChange={event => changeCustomHex(event.target.value)}
        />
        {canEdit && <Button
          type="button"
          variant="ghost"
          size="sm"
          className="wl-live-toggle"
          aria-pressed={liveEnabled}
          onClick={() => setLiveEnabled(enabled => !enabled)}>
          {liveEnabled ? t("shell.brandLivePreviewOn") : t("shell.brandLivePreviewOff")}
        </Button>}
      </div>

      {invalidHex && <p id={hexErrorId} className="wl-error" role="status">{t("shell.brandHexError")}</p>}

      <div className="wl-dual-preview">
        <DualThemePreviewCard mode="light" preview={preview} />
        <DualThemePreviewCard mode="dark" preview={preview} />
      </div>
    </section></Card>

    <div className="wl-footer">
      {canEdit && <div className="wl-footer-actions">
        <Button type="submit" disabled={!valid || invalidHex || !isDirty || busy}>
          {busy ? t("settings.saving") : t("shell.brandApply")}
        </Button>
        <Button type="button" variant="outline" disabled={(!customized && !isDirty) || busy} onClick={() => { void reset() }}>
          <RotateCcw size={14} aria-hidden="true" />
          <span>{t("shell.brandReset")}</span>
        </Button>
      </div>}
      <p className="wl-note">{t("shell.brandNote")}</p>
      {error && <p className="wl-error" role="alert">{error}</p>}
      {status && <p className="wl-status" role="status" aria-live="polite">{status}</p>}
    </div>
  </form>
}

/** Compact summary link used inside General settings, routing directly to `#settings/appearance`. */
export function BrandPreview({ onOpen }: { onOpen: () => void }) {
  const { t } = useI18n()
  const server = useSyncExternalStore(subscribeBrandPreview, currentWorkspaceBranding, () => null)
  const accent = server?.accent ?? appBrand.accent
  const palette = deriveBrandPalette(accent)

  return <Button type="button" variant="outline" size="sm" onClick={onOpen}>
    <span className="brand-preview-swatch" style={{ background: palette.baseHex }} aria-hidden="true" />
    <span>{server?.customized ? server.name : t("shell.brandCustomize")}</span>
    <ArrowRight size={14} aria-hidden="true" />
  </Button>
}

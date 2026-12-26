import React, { useEffect, useId, useRef, useState } from "react"
import { Button, Textarea } from "@/components/ui"
import { validateProductWebhookConnector } from "./generated/api"
import { validationIssues } from "./api"
import { InterfaceError, localizedError, useI18n } from "./i18n"
import {
  applyWebhookConnector, formatWebhookConnector, isInitialWebhookMapping, parseWebhookConnectorJson,
  removeWebhookConnector, starterWebhookConnector, webhookConnectorConflicts,
  type AutomationEvent, type WebhookConnectorInput,
} from "./product-automation-data"

/**
 * Explicit opt-in for a portable webhook connector. Draft JSON stays local to
 * the editor until the generated SDK validates it on the server.
 */
export function WebhookConnectorEditor({ event, disabled, requireWebhookMapping = false, onChange }: {
  event: AutomationEvent; disabled: boolean; requireWebhookMapping?: boolean; onChange: (event: AutomationEvent) => void
}) {
  const { t } = useI18n()
  const id = useId()
  const [open, setOpen] = useState(false)
  const [draft, setDraft] = useState("")
  const [error, setError] = useState<unknown>(null)
  const [busy, setBusy] = useState(false)
  const [copyStatus, setCopyStatus] = useState<"copied" | "failed" | null>(null)
  const latest = useRef(event)
  latest.current = event
  const mounted = useRef(true)
  const request = useRef<AbortController | null>(null)
  const textarea = useRef<HTMLTextAreaElement>(null)

  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false; request.current?.abort() }
  }, [])
  useEffect(() => {
    if (event.provider !== "webhook") {
      request.current?.abort()
      setBusy(false)
      setError(null)
    }
  }, [event.provider])
  useEffect(() => {
    if (open) textarea.current?.focus()
  }, [open])
  useEffect(() => {
    if (!copyStatus) return
    const timeout = setTimeout(() => setCopyStatus(null), 2500)
    return () => clearTimeout(timeout)
  }, [copyStatus])

  if (event.provider !== "webhook") return null
  const connector = event.webhook_connector ?? null
  const mapping = event.webhook_mapping ?? null
  const editedGraphMapping = requireWebhookMapping && Boolean(mapping) && !isInitialWebhookMapping(mapping)
  if (!connector && mapping && !requireWebhookMapping) return null

  function openEditor() {
    setError(null)
    setCopyStatus(null)
    setDraft(formatWebhookConnector(latest.current.webhook_connector ?? starterWebhookConnector()))
    setOpen(true)
  }
  function cancel() {
    if (busy) return
    request.current?.abort()
    setOpen(false)
    setError(null)
    setCopyStatus(null)
  }
  function remove() {
    if (busy) return
    request.current?.abort()
    setOpen(false)
    setError(null)
    setCopyStatus(null)
    onChange(removeWebhookConnector(latest.current, requireWebhookMapping))
  }
  async function copy(text: string) {
    try {
      await navigator.clipboard.writeText(text)
      if (mounted.current) setCopyStatus("copied")
    } catch {
      if (mounted.current) setCopyStatus("failed")
    }
  }
  async function apply() {
    if (disabled || busy) return
    setError(null)
    setCopyStatus(null)
    let body: WebhookConnectorInput
    try {
      body = parseWebhookConnectorJson(draft)
      if (webhookConnectorConflicts(latest.current, requireWebhookMapping)) throw new InterfaceError("automation.webhookConnectorConflicts")
    } catch (reason) {
      setError(reason)
      return
    }
    const controller = new AbortController()
    request.current?.abort()
    request.current = controller
    setBusy(true)
    try {
      const { data } = await validateProductWebhookConnector({ body, signal: controller.signal })
      if (!mounted.current || controller.signal.aborted) return
      const current = latest.current
      if (current.provider !== "webhook") return
      if (webhookConnectorConflicts(current, requireWebhookMapping)) {
        setError(new InterfaceError("automation.webhookConnectorConflicts"))
        return
      }
      onChange(applyWebhookConnector(current, data))
      setOpen(false)
      setError(null)
    } catch (reason) {
      if (!mounted.current || controller.signal.aborted) return
      if (reason instanceof Error && reason.name === "AbortError") return
      setError(reason)
    } finally {
      if (mounted.current && request.current === controller) {
        setBusy(false)
        request.current = null
      }
    }
  }

  const copyStatusNode = <span role="status" className={copyStatus === "failed" ? "pa-copy-error" : "visually-hidden"}>
    {copyStatus === "failed" ? t("settings.copyFailed") : copyStatus === "copied" ? t("automation.webhookConnectorCopied") : null}
  </span>
  const conflict = webhookConnectorConflicts(event, requireWebhookMapping)
  const issues = validationIssues(error)
  const editor = <div className="pa-connector-editor" id={`${id}-editor`} aria-busy={busy}>
    <div className="ns-field">
      <label htmlFor={`${id}-json`}>{t("automation.webhookConnectorJsonLabel")}</label>
      <Textarea ref={textarea} id={`${id}-json`} rows={14} className="pa-connector-json" value={draft}
        disabled={disabled || busy} spellCheck={false} autoCapitalize="off" autoCorrect="off"
        aria-describedby={`${id}-json-help${conflict ? ` ${id}-json-warning` : ""}${error ? ` ${id}-error` : ""}`}
        aria-invalid={error ? true : undefined}
        onChange={input => { setDraft(input.target.value); setError(null); if (copyStatus) setCopyStatus(null) }} />
      <p id={`${id}-json-help`} className="ns-field-hint">{t("automation.webhookConnectorJsonHelp")}</p>
      {conflict && <p id={`${id}-json-warning`} className="ns-field-hint">{t("automation.webhookConnectorConflicts")}</p>}
      {Boolean(error) && <div role="alert" className="ns-error" id={`${id}-error`}>
        {issues.length ? issues.map(({ loc, type, msg }, index) => <p key={index}>
          <code>{loc.slice(1).join(".") || t("automation.webhookConnectorJsonLabel")}</code>:{" "}
          {type === "missing" ? t("automation.webhookConnectorMissing")
            : type === "extra_forbidden" ? t("automation.webhookConnectorUnknown")
            : msg.replace(/^Value error, /, "")}
        </p>) : localizedError(error)}
      </div>}
    </div>
    <div className="pa-connector-actions">
      <Button type="button" disabled={disabled || busy} onClick={() => void apply()}>
        {busy ? t("automation.webhookConnectorApplying") : t("automation.webhookConnectorApply")}
      </Button>
      <Button type="button" variant="outline" disabled={disabled || busy} onClick={cancel}>{t("settings.cancel")}</Button>
      <Button type="button" variant="outline" disabled={disabled || busy} onClick={() => void copy(draft)}>
        {t("automation.webhookConnectorCopy")}
      </Button>
      {copyStatusNode}
    </div>
  </div>

  if (editedGraphMapping && !connector) return <section className="pa-webhook-connector" aria-labelledby={`${id}-title`}>
    <p id={`${id}-title`} className="pa-connector-title">{t("automation.webhookConnectorTitle")}</p>
    <p className="ns-field-hint">{t("automation.webhookConnectorEditedMapping")}</p>
  </section>

  return <section className="pa-webhook-connector" aria-labelledby={`${id}-title`}>
    <div className="pa-connector-summary">
      <p id={`${id}-title`} className="pa-connector-title">{t("automation.webhookConnectorTitle")}</p>
      {connector && <strong className="pa-connector-name">{connector.name}</strong>}
      <p className="ns-field-hint">{t("automation.webhookConnectorHelp")}</p>
      {!connector && requireWebhookMapping && <p className="ns-field-hint">{t("automation.webhookConnectorReplaceInitial")}</p>}
    </div>
    {connector
      ? <div className="pa-connector-actions">
        <Button type="button" variant="outline" size="sm" aria-expanded={open} aria-controls={`${id}-editor`}
          disabled={disabled || busy || open} onClick={openEditor}>{t("automation.webhookConnectorEdit")}</Button>
        {!open && <Button type="button" variant="outline" size="sm" disabled={disabled || busy}
          onClick={() => void copy(formatWebhookConnector(connector))}>{t("automation.webhookConnectorCopy")}</Button>}
        <Button type="button" variant="ghost" size="sm" disabled={disabled || busy}
          onClick={remove}>{t("automation.webhookConnectorRemove")}</Button>
        {!open && copyStatusNode}
      </div>
      : !open && <div className="pa-connector-actions">
        <Button type="button" variant="outline" size="sm" aria-expanded={open} aria-controls={`${id}-editor`}
          disabled={disabled || busy} onClick={openEditor}>{t("automation.webhookConnectorOpen")}</Button>
      </div>}
    {(conflict && !open) && <p className="ns-field-hint">{t("automation.webhookConnectorConflicts")}</p>}
    {open && editor}
  </section>
}
